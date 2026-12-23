"""Deezer metadata provider using the deezer-python library.

Public API (no auth needed). Deezer allows ~50 requests per 5s per IP; every
request goes through the shared pacer in ``deezer_pacer``.
"""

from __future__ import annotations

import itertools
import logging
from typing import Any

import deezer  # pylint: disable=import-error
import deezer.exceptions  # pylint: disable=import-error
import httpx  # pylint: disable=import-error

from .deezer_pacer import DeezerDisabled, DeezerRateLimited, paced_request
from .metadata_base import (
    AlbumResult,
    ArtistCredit,
    ArtistResult,
    MetadataProvider,
    PlaylistResult,
    TrackResult,
)

logger = logging.getLogger(__name__)

# Deezer's largest accepted page size for list endpoints.
_MAX_PAGE_SIZE = 100


class RateLimitedDeezerClient(deezer.Client):
    """Deezer API client paced by the shared cross-process Deezer pacer."""

    def request(self, *args: Any, **kwargs: Any) -> Any:
        send = super().request
        return paced_request(lambda: send(*args, **kwargs))


def gated_deezer_client() -> RateLimitedDeezerClient:
    """The only way to build a deezer-python client: every call is paced."""
    return RateLimitedDeezerClient()


def deezer_enabled() -> bool:
    """Whether Deezer may be called at all (owner setting / health check)."""
    from src.app_settings.registry import get_setting_with_default

    return bool(get_setting_with_default("deezer_enabled", True))


def get_deezer_json(
    path: str, params: dict[str, Any] | None = None, timeout: float = 15.0
) -> Any:
    """Paced GET of a raw Deezer JSON endpoint (e.g. ``editorial``).

    An error body raises ``DeezerErrorResponse`` so code 4 is recorded by the
    pacer like any other Deezer call.
    """
    import requests  # pylint: disable=import-outside-toplevel

    def send() -> Any:
        resp = requests.get(
            f"https://api.deezer.com/{path}",
            params=params,
            timeout=timeout,
            headers={"User-Agent": "TuneStash/1.0"},
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise deezer.exceptions.DeezerErrorResponse(data)
        return data

    return paced_request(send)


def is_not_found(exc: BaseException) -> bool:
    """True when Deezer answered "no such object" (a definitive negative)."""
    if isinstance(exc, deezer.exceptions.DeezerNotFoundError):
        return True
    payload = exc.args[0] if exc.args else None
    if isinstance(payload, dict):
        error = payload.get("error")
        return isinstance(error, dict) and error.get("code") == 800
    return False


def _normalize_album_type(record_type: str | None) -> str | None:
    """Map Deezer record_type to our album_type values."""
    if not record_type:
        return None
    record_type = record_type.lower()
    if record_type == "ep":
        return "single"
    if record_type in ("album", "single", "compilation"):
        return record_type
    return record_type


def _to_artist_result(artist: deezer.Artist) -> ArtistResult:
    return ArtistResult(
        name=artist.name,
        deezer_id=artist.id,
        image_url=artist.picture_xl or artist.picture_big,
    )


def _to_album_result(album: deezer.Album) -> AlbumResult:
    # Check _fields to avoid triggering lazy loads for fields only present
    # on full album responses (label, genres are absent from search/list results)
    fields = album._fields

    artist_name = ""
    artist_deezer_id = None
    if "artist" in fields and album.artist:
        artist_name = album.artist.name
        artist_deezer_id = album.artist.id

    genres: list[str] = []
    if "genres" in fields and album.genres:
        genres = [g.name for g in album.genres]

    return AlbumResult(
        name=album.title,
        artist_name=artist_name,
        deezer_id=album.id,
        image_url=album.cover_xl or album.cover_big,
        total_tracks=album.nb_tracks if "nb_tracks" in fields else None,
        release_date=(
            str(album.release_date)
            if "release_date" in fields and album.release_date
            else None
        ),
        album_type=_normalize_album_type(
            album.record_type if "record_type" in fields else None
        ),
        artist_deezer_id=artist_deezer_id,
        label=album.label if "label" in fields else None,
        upc=str(album.upc) if "upc" in fields and album.upc else None,
        genres=genres,
    )


def _to_track_result(track: deezer.Track) -> TrackResult:
    # Check _fields to avoid triggering lazy loads for fields not in partial
    # responses (e.g. disk_number/track_position absent from search results,
    # album absent from album-track listings)
    fields = track._fields

    artist_name = ""
    artist_deezer_id = None
    if "artist" in fields and track.artist:
        artist_name = track.artist.name
        artist_deezer_id = track.artist.id

    album_name = None
    album_deezer_id = None
    if "album" in fields and track.album:
        album_name = track.album.title
        album_deezer_id = track.album.id

    credits: list[ArtistCredit] = []
    if "contributors" in fields and track.contributors:
        for contributor in track.contributors:
            role = (
                getattr(contributor, "role", None)
                if "role" in contributor._fields
                else None
            )
            credits.append(
                ArtistCredit(
                    name=contributor.name,
                    deezer_id=contributor.id,
                    role="featured" if str(role).lower() == "featured" else "main",
                )
            )

    return TrackResult(
        name=track.title,
        artist_name=artist_name,
        album_name=album_name,
        deezer_id=track.id,
        isrc=track.isrc if "isrc" in fields else None,
        duration_ms=(track.duration or 0) * 1000,
        track_number=(track.track_position if "track_position" in fields else None),
        disc_number=track.disk_number if "disk_number" in fields else None,
        artist_deezer_id=artist_deezer_id,
        album_deezer_id=album_deezer_id,
        credits=credits,
    )


def _to_playlist_result(playlist: deezer.Playlist) -> PlaylistResult:
    creator_name = None
    if "creator" in playlist._fields and playlist.creator:
        creator_name = playlist.creator.name

    return PlaylistResult(
        name=playlist.title,
        deezer_id=playlist.id,
        description=playlist.description if "description" in playlist._fields else None,
        creator_name=creator_name,
        track_count=playlist.nb_tracks if "nb_tracks" in playlist._fields else 0,
        checksum=playlist.checksum if "checksum" in playlist._fields else None,
        image_url=playlist.picture_xl or playlist.picture_big,
    )


class DeezerMetadataProvider(MetadataProvider):
    """Deezer metadata provider using deezer-python library.

    For bulk operations (e.g., migration), use `client` to access the
    underlying deezer-python Client directly — this avoids redundant API
    calls when you already have a deezer.Album or deezer.Artist object.
    """

    def __init__(self) -> None:
        self._client = gated_deezer_client()

    @property
    def client(self) -> RateLimitedDeezerClient:
        """Expose the underlying deezer-python client for direct API access."""
        return self._client

    @property
    def name(self) -> str:
        return "Deezer"

    def search_artists(self, query: str, limit: int = 10) -> list[ArtistResult]:
        """Search artists; a rate limit raises so it never reads as "no match"."""
        try:
            results = list(itertools.islice(self._client.search_artists(query), limit))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError):
            logger.warning("Deezer search_artists failed for query=%s", query)
            return []
        return [_to_artist_result(a) for a in results]

    def search_albums(
        self, query: str, limit: int = 10, raise_errors: bool = False
    ) -> list[AlbumResult]:
        """Search albums. A rate limit always raises; with ``raise_errors`` any
        other outage raises too, so it never reads as "no match"."""
        try:
            results = list(self._client.search_albums(query)[:limit])
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            logger.warning("Deezer search_albums failed for query=%s", query)
            return []
        return [_to_album_result(a) for a in results]

    def search_tracks(
        self, query: str, limit: int = 10, raise_errors: bool = False
    ) -> list[TrackResult]:
        """Search tracks. A rate limit always raises; with ``raise_errors`` any
        other outage raises too, so it never reads as "no match"."""
        try:
            results = list(self._client.search(query)[:limit])
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            logger.warning("Deezer search_tracks failed for query=%s", query)
            return []
        return [_to_track_result(t) for t in results]

    def get_artist(
        self, provider_id: int | str, raise_errors: bool = False
    ) -> ArtistResult | None:
        try:
            artist = self._client.get_artist(int(provider_id))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return None
        return _to_artist_result(artist)

    def get_artist_albums(
        self,
        provider_id: int | str,
        limit: int = 100,
        raise_errors: bool = False,
    ) -> list[AlbumResult]:
        """List an artist's albums, newest first, in as few requests as possible.

        Reads ``artist/{id}/albums`` directly (no artist lookup) with a page
        size of up to 100, and stops at ``limit`` without fetching another
        page. Pacing/quota errors always raise so callers reschedule rather
        than treating the artist as having no albums; ``raise_errors`` extends
        that to every failure except "not found".
        """
        artist_id = int(provider_id)
        pages: deezer.PaginatedList[deezer.Album] = deezer.PaginatedList(
            client=self._client,
            base_path=f"artist/{artist_id}/albums",
            params={"limit": min(max(limit, 1), _MAX_PAGE_SIZE)},
        )
        try:
            albums = list(itertools.islice(pages, limit))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return []
        results = []
        for album in albums:
            result = _to_album_result(album)
            if result.artist_deezer_id is None:
                result.artist_deezer_id = artist_id
            results.append(result)
        return results

    def get_album(
        self, provider_id: int | str, raise_errors: bool = False
    ) -> AlbumResult | None:
        try:
            album = self._client.get_album(int(provider_id))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return None
        return _to_album_result(album)

    def get_album_tracks(self, provider_id: int | str) -> list[TrackResult]:
        """Get tracks for an album. Raises on API errors.

        A genuinely missing album raises an error for which
        :func:`is_not_found` is true; an existing album with no tracks returns
        ``[]``. Everything else (rate limit, HTTP failure) is an outage.
        """
        album = self._client.get_album(int(provider_id))
        return [_to_track_result(t) for t in album.get_tracks()]

    def get_album_with_tracks(
        self, provider_id: int | str
    ) -> tuple[AlbumResult, list[TrackResult]]:
        """Album details and its tracklist from one album request.

        Raises like :meth:`get_album_tracks`.
        """
        album = self._client.get_album(int(provider_id))
        return _to_album_result(album), [
            _to_track_result(t) for t in album.get_tracks()
        ]

    def get_track(
        self, provider_id: int | str, raise_errors: bool = False
    ) -> TrackResult | None:
        try:
            track = self._client.get_track(int(provider_id))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return None
        return _to_track_result(track)

    def get_track_by_isrc(
        self, isrc: str, raise_errors: bool = False
    ) -> TrackResult | None:
        """Look a track up by ISRC.

        With ``raise_errors`` only a definitive "no such track" returns None;
        any other API/HTTP failure (including a rate limit) raises so callers
        can retry later. Without it every failure degrades to None, which
        callers that cannot defer (queuetip ingest, duplicate-artist merge)
        rely on.
        """
        try:
            track = self._client.request(
                "GET", f"track/isrc:{isrc}", resource_type=deezer.Track
            )
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return None
        if not track or not getattr(track, "id", None):
            return None
        return _to_track_result(track)

    def get_playlist(
        self, playlist_id: int | str, raise_errors: bool = False
    ) -> PlaylistResult | None:
        try:
            playlist = self._client.get_playlist(int(playlist_id))
        except (DeezerRateLimited, DeezerDisabled):
            raise
        except (deezer.exceptions.DeezerAPIException, httpx.HTTPError) as exc:
            if raise_errors and not is_not_found(exc):
                raise
            return None
        return _to_playlist_result(playlist)

    def get_playlist_tracks(self, playlist_id: int | str) -> list[TrackResult]:
        """Get tracks for a playlist. Raises on API errors."""
        playlist = self._client.get_playlist(int(playlist_id))
        return [_to_track_result(t) for t in playlist.get_tracks()]
