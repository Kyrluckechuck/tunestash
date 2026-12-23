"""YouTube Music metadata provider using the unofficial ``ytmusicapi`` library.

Unauthenticated (public catalog only). ``ytmusicapi`` scrapes YouTube Music's
web client, so response shapes can drift without notice; every mapping below is
defensive (``.get`` with fallbacks) and pinned by recorded-fixture tests.
Every request goes through the shared pacer in ``ytmusic_pacer``.

Identifiers are strings: artists are channel browseIds (``UC...``), albums are
``MPRE...`` browseIds, tracks are videoIds. ``deezer_id`` fields stay ``None``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from .metadata_base import (
    AlbumResult,
    ArtistCredit,
    ArtistResult,
    MetadataProvider,
    PlaylistResult,
    TrackResult,
)
from .ytmusic_pacer import YouTubeMusicRateLimited, paced_request

logger = logging.getLogger(__name__)

_CREDITS_PREFIX = "MPTC"


def _best_thumbnail(thumbnails: Any) -> str | None:
    """Largest thumbnail URL; YouTube lists thumbnails smallest first."""
    if isinstance(thumbnails, list) and thumbnails:
        last = thumbnails[-1]
        if isinstance(last, dict):
            return last.get("url")
    return None


def _artist_names(item: dict[str, Any]) -> list[str]:
    """Artist names from either an ``artists`` list or a plain ``artist`` string."""
    names = [
        a["name"]
        for a in (item.get("artists") or [])
        if isinstance(a, dict) and a.get("name")
    ]
    if names:
        return names
    single = item.get("artist")
    if isinstance(single, str) and single:
        return [single]
    return []


def _normalize_album_type(kind: str | None) -> str | None:
    """Map YouTube Music release types to our album_type values."""
    if not kind:
        return None
    kind = kind.lower()
    if kind == "ep":
        return "single"
    return kind


def _year(item: dict[str, Any]) -> str | None:
    year = item.get("year")
    return str(year) if year else None


def _newest_first_key(album: AlbumResult) -> int:
    year = album.release_date or ""
    return -int(year) if year.isdigit() else 1


def _duration_ms(item: dict[str, Any]) -> int:
    seconds = item.get("duration_seconds")
    if isinstance(seconds, (int, float)):
        return int(seconds) * 1000
    # watch-playlist tracks only carry "length" ("3:07" or "1:02:03")
    length = item.get("length") or item.get("duration")
    if isinstance(length, str):
        try:
            total = 0
            for part in length.split(":"):
                total = total * 60 + int(part)
            return total * 1000
        except ValueError:
            return 0
    return 0


def _to_artist_result(name: str, browse_id: str, thumbnails: Any) -> ArtistResult:
    return ArtistResult(
        name=name, youtube_id=browse_id, image_url=_best_thumbnail(thumbnails)
    )


def _to_search_artist(item: dict[str, Any]) -> ArtistResult | None:
    # Search results name the artist under "artist"; get_artist uses "name".
    name = item.get("artist") or item.get("name") or item.get("title")
    browse_id = item.get("browseId")
    if not name or not browse_id:
        return None
    return _to_artist_result(name, browse_id, item.get("thumbnails"))


def _to_album_result(
    item: dict[str, Any],
    *,
    fallback_artist: str = "",
    fallback_type: str | None = None,
) -> AlbumResult | None:
    browse_id = item.get("browseId")
    title = item.get("title")
    if not browse_id or not title:
        return None
    names = _artist_names(item)
    album_type = _normalize_album_type(item.get("type")) or fallback_type
    lead = next(
        (a for a in item.get("artists") or [] if isinstance(a, dict) and a.get("id")),
        None,
    )
    return AlbumResult(
        name=title,
        artist_name=names[0] if names else fallback_artist,
        artist_youtube_id=lead["id"] if lead else None,
        youtube_id=browse_id,
        image_url=_best_thumbnail(item.get("thumbnails")),
        release_date=_year(item),
        album_type=album_type,
        album_group=album_type,
    )


def _to_track_result(
    item: dict[str, Any],
    *,
    album_name: str | None = None,
    fallback_artists: list[str] | None = None,
    track_number: int | None = None,
) -> TrackResult:
    names = _artist_names(item) or (fallback_artists or [])
    album = item.get("album")
    album_browse_id = None
    if isinstance(album, dict):
        album_name = album.get("name") or album_name
        album_browse_id = album.get("id") or None
    elif isinstance(album, str) and album:
        album_name = album
    # Each artist entry carries its YouTube Music channel id; that is the
    # only stable artist id this source supplies.
    credits = [
        ArtistCredit(name=a["name"], youtube_id=a.get("id"), role="main")
        for a in item.get("artists") or []
        if isinstance(a, dict) and a.get("name")
    ]
    return TrackResult(
        name=item.get("title") or "",
        artist_name=names[0] if names else "",
        album_name=album_name,
        youtube_id=item.get("videoId"),
        duration_ms=_duration_ms(item),
        track_number=track_number,
        album_youtube_id=album_browse_id,
        credits=credits,
    )


class YouTubeMusicMetadataProvider(MetadataProvider):
    """Metadata provider backed by ``ytmusicapi`` (public, unauthenticated)."""

    def __init__(self, client: Any | None = None, raise_errors: bool = False) -> None:
        # Callers that record results (scans, imports, downloads) pass
        # ``raise_errors`` so a failed read is never mistaken for "nothing".
        self._client_instance = client
        self._raise_errors = raise_errors

    @property
    def _client(self) -> Any:
        if self._client_instance is None:
            from ytmusicapi import YTMusic  # pylint: disable=import-outside-toplevel

            self._client_instance = YTMusic()
        return self._client_instance

    @property
    def name(self) -> str:
        return "YouTube Music"

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """One paced ytmusicapi call (looked up by name so tests can fake it)."""
        func: Callable[..., Any] = getattr(self._client, method)
        return paced_request(lambda: func(*args, **kwargs))

    # -- search ----------------------------------------------------------

    def _search(self, query: str, kind: str, limit: int) -> list[dict[str, Any]]:
        try:
            return list(self._call("search", query, filter=kind, limit=limit) or [])
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning("YouTube Music search(%s) failed for query=%s", kind, query)
            return []

    def search_artists(self, query: str, limit: int = 10) -> list[ArtistResult]:
        results = (_to_search_artist(r) for r in self._search(query, "artists", limit))
        return [r for r in results if r is not None][:limit]

    def search_albums(self, query: str, limit: int = 10) -> list[AlbumResult]:
        results = (_to_album_result(r) for r in self._search(query, "albums", limit))
        return [r for r in results if r is not None][:limit]

    def search_tracks(self, query: str, limit: int = 10) -> list[TrackResult]:
        return [
            _to_track_result(r)
            for r in self._search(query, "songs", limit)
            if r.get("videoId")
        ][:limit]

    # -- artists ---------------------------------------------------------

    def _artist_page(self, provider_id: int | str) -> dict[str, Any] | None:
        try:
            page = self._call("get_artist", str(provider_id))
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning("YouTube Music get_artist failed for %s", provider_id)
            return None
        return page if isinstance(page, dict) else None

    def get_artist(self, provider_id: int | str) -> ArtistResult | None:
        page = self._artist_page(provider_id)
        if not page or not page.get("name"):
            return None
        return _to_artist_result(page["name"], str(provider_id), page.get("thumbnails"))

    def _section_albums(
        self,
        section: Any,
        artist_name: str,
        fallback_type: str,
        limit: int,
    ) -> list[AlbumResult]:
        """Full list for one artist-page section, else the page's own results.

        ``get_artist_albums`` must receive the *section's own* ``browseId`` and
        ``params`` (the section ``browseId`` differs from the page's
        ``channelId``); anything else lands on the wrong shelf. It is also the
        most fragile ytmusicapi call, so a parse failure degrades to the
        handful of releases the artist page itself embeds.
        """
        if not isinstance(section, dict):
            return []
        embedded = [
            r
            for r in (
                _to_album_result(
                    item, fallback_artist=artist_name, fallback_type=fallback_type
                )
                for item in section.get("results") or []
            )
            if r is not None
        ]
        browse_id, params = section.get("browseId"), section.get("params")
        if not browse_id or not params:
            return embedded
        try:
            full = self._call("get_artist_albums", browse_id, params, limit=limit)
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning(
                "YouTube Music get_artist_albums failed; using artist-page results"
            )
            return embedded
        parsed = [
            r
            for r in (
                _to_album_result(
                    item, fallback_artist=artist_name, fallback_type=fallback_type
                )
                for item in full or []
            )
            if r is not None
        ]
        if not parsed and embedded and self._raise_errors:
            # The page lists releases but the full list parsed to nothing:
            # a layout change, not an empty catalog.
            raise ValueError("YouTube Music release list parsed to nothing")
        return parsed or embedded

    def get_artist_albums(
        self, provider_id: int | str, limit: int = 100
    ) -> list[AlbumResult]:
        """Albums, EPs and singles for an artist, newest first.

        Reads the artist page, then expands its ``albums`` and ``singles``
        sections. If expansion fails the page's own (shorter) lists are used,
        so very large catalogs may be truncated in that degraded mode.
        """
        page = self._artist_page(provider_id)
        if not page:
            return []
        artist_name = page.get("name") or ""
        merged: dict[str, AlbumResult] = {}
        for key, kind in (("albums", "album"), ("singles", "single")):
            for album in self._section_albums(page.get(key), artist_name, kind, limit):
                if album.youtube_id and album.youtube_id not in merged:
                    merged[album.youtube_id] = album
        # Stable sort: newest year first, undated last, section order kept.
        ordered = sorted(merged.values(), key=_newest_first_key)
        return ordered[:limit]

    def get_new_releases(self) -> list[AlbumResult]:
        """Explore's new releases; each names its lead artist's channel."""
        page = self._call("get_explore")
        items = page.get("new_releases") if isinstance(page, dict) else None
        results = (_to_album_result(i) for i in items or [] if isinstance(i, dict))
        return [r for r in results if r is not None]

    # -- albums ----------------------------------------------------------

    def _album_page(self, provider_id: int | str) -> dict[str, Any] | None:
        try:
            album = self._call("get_album", str(provider_id))
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning("YouTube Music get_album failed for %s", provider_id)
            return None
        return album if isinstance(album, dict) else None

    def get_album(self, provider_id: int | str) -> AlbumResult | None:
        page = self._album_page(provider_id)
        if not page or not page.get("title"):
            return None
        return self._album_from_page(page, provider_id)

    @staticmethod
    def _album_from_page(page: dict[str, Any], provider_id: int | str) -> AlbumResult:
        names = _artist_names(page)
        tracks = page.get("tracks") or []
        total = page.get("trackCount")
        album_type = _normalize_album_type(page.get("type"))
        lead = next(
            (
                a
                for a in page.get("artists") or []
                if isinstance(a, dict) and a.get("id")
            ),
            None,
        )
        return AlbumResult(
            name=page["title"],
            artist_name=names[0] if names else "",
            artist_youtube_id=lead["id"] if lead else None,
            youtube_id=str(provider_id),
            image_url=_best_thumbnail(page.get("thumbnails")),
            total_tracks=total if isinstance(total, int) else (len(tracks) or None),
            release_date=_year(page),
            album_type=album_type,
            album_group=album_type,
        )

    def get_album_with_tracks(
        self, provider_id: int | str
    ) -> tuple[AlbumResult | None, list[TrackResult]]:
        """Album info and its ordered tracks from one request. Raises on errors."""
        page = self._call("get_album", str(provider_id))
        if not isinstance(page, dict) or not page.get("title"):
            return None, []
        return self._album_from_page(page, provider_id), self._tracks_from_page(page)

    def get_album_tracks(self, provider_id: int | str) -> list[TrackResult]:
        """Tracks in album order. Raises on API errors."""
        page = self._call("get_album", str(provider_id))
        return self._tracks_from_page(page) if isinstance(page, dict) else []

    @staticmethod
    def _tracks_from_page(page: dict[str, Any]) -> list[TrackResult]:
        album_title = page.get("title")
        album_artists = _artist_names(page)
        indexed = []
        for position, item in enumerate(page.get("tracks") or [], start=1):
            number = item.get("trackNumber")
            indexed.append((number if isinstance(number, int) else position, item))
        indexed.sort(key=lambda pair: pair[0])
        return [
            _to_track_result(
                item,
                album_name=album_title,
                fallback_artists=album_artists,
                track_number=number,
            )
            for number, item in indexed
        ]

    # -- tracks ----------------------------------------------------------

    def get_track(self, provider_id: int | str) -> TrackResult | None:
        """Single-track lookup via the watch playlist (title, artists, album).

        ``credits`` carries every credited artist from the listing (all
        ``main``; YouTube Music does not distinguish featured artists).
        """
        video_id = str(provider_id)
        try:
            watch = self._call("get_watch_playlist", videoId=video_id, limit=1)
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning("YouTube Music get_watch_playlist failed for %s", video_id)
            return None
        tracks = (watch or {}).get("tracks") or []
        item = next((t for t in tracks if t.get("videoId") == video_id), None)
        if item is None:
            return None
        return _to_track_result(item)

    def get_track_credits(self, video_id: str) -> dict[str, list[str]]:
        """Performer/writer/producer names for a track ({} when unavailable).

        ytmusicapi requires the ``MPTC`` browseId prefix; a bare videoId raises.
        """
        browse_id = (
            video_id
            if video_id.startswith(_CREDITS_PREFIX)
            else _CREDITS_PREFIX + video_id
        )
        try:
            raw = self._call("get_song_credits", browse_id)
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            logger.warning("YouTube Music get_song_credits failed for %s", video_id)
            return {}
        return {
            key: list(section.get("data") or [])
            for key, section in (raw or {}).items()
            if key in ("performed_by", "written_by", "produced_by")
            and isinstance(section, dict)
        }

    def get_track_by_isrc(self, isrc: str) -> TrackResult | None:
        """Always ``None``: YouTube Music exposes no ISRC lookup or field.

        Callers treat ``None`` as "no evidence", never as a negative match.
        """
        return None

    # -- playlists -------------------------------------------------------

    def get_playlist(self, playlist_id: int | str) -> PlaylistResult | None:
        try:
            data = self._call("get_playlist", str(playlist_id), limit=0)
        except YouTubeMusicRateLimited:
            raise
        except Exception:  # pylint: disable=broad-exception-caught
            if self._raise_errors:
                raise
            return None
        if not isinstance(data, dict) or not data.get("title"):
            return None
        author = data.get("author")
        return PlaylistResult(
            name=data["title"],
            description=data.get("description"),
            creator_name=author.get("name") if isinstance(author, dict) else None,
            track_count=data.get("trackCount") or 0,
            image_url=_best_thumbnail(data.get("thumbnails")),
        )

    def get_playlist_tracks(self, playlist_id: int | str) -> list[TrackResult]:
        """Get tracks for a playlist. Raises on API errors."""
        data = self._call("get_playlist", str(playlist_id), limit=None)
        return [
            _to_track_result(t, track_number=i)
            for i, t in enumerate(data.get("tracks") or [], start=1)
            if t.get("videoId")
        ]
