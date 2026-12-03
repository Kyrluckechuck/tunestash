import logging
import time
from typing import Any, Callable, Dict, Optional

import spotipy
from spotipy.exceptions import SpotifyException

# Rate limiting: delay between Spotify API calls (in seconds)
_API_CALL_DELAY_SECONDS = 0.5

logger = logging.getLogger(__name__)


class SpotifyPlaylistItemsUnavailable(RuntimeError):
    """The playlist response has no item page.

    Spotify omits playlist items for playlists the current user does not own
    or collaborate on. Treating that as an empty track list would look like a
    legitimate "all tracks removed" change to sync callers, so it is an error.
    """


class SpotifyPlaylistClient:
    """Lightweight Spotify client for playlist operations only.

    Used for playlist sync (snapshot change detection, track list fetching).
    OAuth is preferred for private playlists; the public client is a fallback.
    Both clients share one application-wide request gate in Spotipy's adapter.
    """

    def __init__(
        self,
        spotipy_client: Optional[spotipy.Spotify] = None,
        public_client: Optional[spotipy.Spotify] = None,
        on_auth_error: Optional[Callable[[], Optional[spotipy.Spotify]]] = None,
    ):
        self.spotipy_client = spotipy_client
        self.public_client = public_client if public_client else spotipy_client
        self._on_auth_error = on_auth_error

    @classmethod
    def create(cls) -> "SpotifyPlaylistClient":
        """Factory method that creates a client using configured credentials."""
        from .spotipy_tasks import OAuthSpotifyClient, PublicSpotifyClient

        try:
            oauth = OAuthSpotifyClient()
            public = PublicSpotifyClient()
            if oauth.sp is None and public.sp is None:
                logger.warning("No Spotify clients available")
                return cls()
            return cls(
                spotipy_client=oauth.sp,
                public_client=public.sp,
                on_auth_error=oauth.refresh_token,
            )
        except Exception:
            logger.warning("Failed to create SpotifyPlaylistClient")
            return cls()

    def is_available(self) -> bool:
        """Check if at least one Spotify client is configured."""
        return self.spotipy_client is not None

    @staticmethod
    def _page_key(playlist: Dict[str, Any]) -> str | None:
        """Locate the playlist's item page in either the 2026 or legacy shape."""
        for key in ("items", "tracks"):
            page = playlist.get(key)
            if isinstance(page, dict) and isinstance(page.get("items"), list):
                return key
        return None

    @staticmethod
    def _normalize_entry(entry: Any) -> Dict[str, Any] | None:
        """Return one entry with both `item` and `track` keys, or None to skip.

        `item` replaced `track` in 2026; entries can also be null, local files,
        or episodes. Those carry no usable catalog metadata and are skipped.
        """
        if not isinstance(entry, dict):
            return None
        track = entry.get("item") or entry.get("track")
        if not isinstance(track, dict) or not track.get("id"):
            return None
        if entry.get("is_local") or track.get("is_local"):
            return None
        if track.get("type") not in (None, "track"):
            return None
        return {**entry, "item": track, "track": track}

    def get_playlist(self, playlist_id: str) -> Dict[str, Any]:
        """Get a playlist with all usable tracks, in a shape both old and new
        callers can read.

        Spotify's 2026 response uses `items.items[].item`; older responses use
        `tracks.items[].track`. Both are normalized into one page exposed under
        both keys, so callers can read either without another migration.
        """
        oauth_client = self.spotipy_client
        public_client = self.public_client
        # public_client falls back to spotipy_client, so a missing OAuth client
        # is the only way both can be unusable; checking both narrows the types.
        if oauth_client is None or public_client is None:
            raise RuntimeError("No Spotify client available")

        playlist = None
        used_client = public_client

        # Prefer OAuth client - it can access both public and private playlists
        if public_client != oauth_client:
            try:
                playlist = oauth_client.playlist(playlist_id)
                used_client = oauth_client
            except Exception:
                pass

        # Fall back to public client (unauthenticated users syncing public playlists)
        if playlist is None:
            playlist = public_client.playlist(playlist_id)
            used_client = public_client

        if playlist is None:
            raise Exception(f"Failed to fetch playlist {playlist_id}")

        key = self._page_key(playlist)
        if key is None and public_client != oauth_client:
            other = public_client if used_client is oauth_client else oauth_client
            try:
                candidate = other.playlist(playlist_id)
                if self._page_key(candidate) is not None:
                    playlist, used_client, key = (
                        candidate,
                        other,
                        self._page_key(candidate),
                    )
            except Exception:
                pass
        if key is None:
            raise SpotifyPlaylistItemsUnavailable(
                f"Spotify did not return playlist items for {playlist_id}; "
                "only playlists owned by (or shared with) the current user "
                "expose their contents."
            )

        # Paginate through all items using the client that succeeded.
        first_page = playlist[key]
        normalized: list[Dict[str, Any]] = []
        page = first_page
        while True:
            for entry in page.get("items") or []:
                item = self._normalize_entry(entry)
                if item is not None:
                    normalized.append(item)
            next_page = used_client.next(page) if page.get("next") else None
            if next_page is None:
                break
            time.sleep(_API_CALL_DELAY_SECONDS)
            page = next_page

        unified = {**first_page, "items": normalized}
        playlist[key] = unified
        playlist["items" if key == "tracks" else "tracks"] = unified
        return playlist

    def get_playlist_snapshot_id(self, playlist_id: str) -> str | None:
        """Get only the snapshot_id of a playlist (lightweight API call).

        This allows checking if a playlist has changed without fetching all tracks.
        Uses the fields parameter to minimize API response size.
        """
        oauth_client = self.spotipy_client
        public_client = self.public_client
        if oauth_client is None or public_client is None:
            return None

        # Prefer OAuth client - it can access both public AND private playlists
        if public_client != oauth_client:
            try:
                result = oauth_client.playlist(playlist_id, fields="snapshot_id")
                return result.get("snapshot_id")
            except SpotifyException as e:
                if e.http_status == 401 and self._on_auth_error:
                    logger.warning(
                        "OAuth token expired during playlist snapshot check, refreshing..."
                    )
                    new_client = self._on_auth_error()
                    if new_client is not None:
                        # Replace the captured reference; the singleton's .sp
                        # was rebuilt and our old reference still holds the
                        # expired token.
                        self.spotipy_client = new_client
                        try:
                            result = new_client.playlist(
                                playlist_id, fields="snapshot_id"
                            )
                            return result.get("snapshot_id")
                        except SpotifyException as retry_err:
                            if retry_err.http_status == 401:
                                logger.error(
                                    "OAuth token still invalid after refresh - "
                                    "possible auth configuration issue"
                                )
                        except Exception:
                            pass
                    else:
                        logger.warning(
                            "OAuth token refresh failed, trying public client"
                        )
            except Exception:
                pass

        # Fall back to public client
        try:
            result = public_client.playlist(playlist_id, fields="snapshot_id")
            return result.get("snapshot_id")
        except Exception:
            pass

        return None
