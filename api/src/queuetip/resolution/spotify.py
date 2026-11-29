"""Spotify resolution — client-credentials reads of public tracks and albums.

Uses TuneStash's existing registered Spotify app (DB settings spotipy_client_id /
spotipy_client_secret). Every Web API call goes through the shared request gate.

Playlist *contents* are a current-user owner/collaborator operation in 2026
Development Mode, so a 403 is surfaced as a clear error rather than an empty
playlist. Editorial playlists remain a documented 404 case.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import requests
import spotipy
from downloader import spotify_gate
from spotipy.oauth2 import SpotifyClientCredentials

from src.app_settings.registry import get_setting
from src.queuetip import spotify_admission
from src.queuetip.resolution.candidate import TrackCandidate
from src.queuetip.resolution.errors import (
    EditorialPlaylistError,
    PlaylistNotFoundError,
    ResolutionError,
    TrackNotFoundError,
)

_PLAYLIST_ID_RE = re.compile(r"(?:playlist[:/])([A-Za-z0-9]+)")
_ALBUM_ID_RE = re.compile(r"(?:album[:/])([A-Za-z0-9]+)")
_TRACK_ID_RE = re.compile(r"(?:track[:/])([A-Za-z0-9]+)")

# GET /playlists/{id}/items documents default 20 and a maximum of 50.
PLAYLIST_PAGE_LIMIT = 50
# Bound pagination so a corrupt or huge playlist cannot fan out requests.
MAX_PLAYLIST_PAGES = 100

_T = TypeVar("_T")


@dataclass(frozen=True)
class ResolutionScope:
    """Optional cooperative-cancellation token shared with the caller.

    `cancel_event` is a threading.Event; `claim_check` is a sync callable that
    returns False once the caller no longer owns the work. Both are checked
    before every page and again after the gate permit is held.
    """

    cancel_event: Any = None
    claim_check: Callable[[], bool] | None = None


_NO_SCOPE = ResolutionScope()


def _no_retry_session() -> requests.Session:
    """A plain session: no urllib3 retries for 429, 5xx or connect errors.

    Spotipy's default session retries those internally under a single gate
    permit and re-labels exhausted 5xx as a header-less 429. Without it, each
    HTTP attempt is one `_gated_call`, and 429 keeps its real headers/reason.
    """
    return requests.Session()


def _build_client() -> spotipy.Spotify:
    client_id = get_setting("spotipy_client_id")
    client_secret = get_setting("spotipy_client_secret")
    if not client_id or not client_secret:
        raise ResolutionError("Spotify app credentials are not configured")
    auth = SpotifyClientCredentials(client_id=client_id, client_secret=client_secret)
    return spotipy.Spotify(auth_manager=auth, requests_session=_no_retry_session())


def _admit(scope: ResolutionScope) -> Any:
    """Return an admission holding a real permit, or raise sending nothing."""
    try:
        return spotify_admission.admit(scope.cancel_event, scope.claim_check)
    except spotify_admission.AdmissionRefused as exc:  # includes cancellation
        raise ResolutionError(str(exc)) from exc


def _check_not_cancelled(scope: ResolutionScope) -> None:
    if spotify_admission.cancelled(scope.cancel_event, scope.claim_check):
        raise ResolutionError("Spotify resolution was cancelled")


def _gated_call(
    scope: ResolutionScope, fn: Callable[..., _T], *args: Any, **kwargs: Any
) -> _T:
    """Run one Spotipy call (one HTTP attempt) between gate reserve/finish."""
    admission = _admit(scope)
    try:
        result = fn(*args, **kwargs)
    except BaseException as exc:  # base class keeps gate accounting on abort
        # spotipy.SpotifyException carries http_status, the structured
        # error.reason (e.g. QUOTA_EXCEEDED) and the response headers.
        status = getattr(exc, "http_status", None)
        headers = getattr(exc, "headers", None) or {}
        retry_after = headers.get("Retry-After")
        reason = getattr(exc, "reason", None) if status == 429 else None
        spotify_gate.finish(
            admission,
            status_code=status if status == 429 else None,
            retry_after=retry_after,
            reason=reason if isinstance(reason, str) else None,
        )
        raise
    spotify_gate.finish(admission)
    return result


def _failure_message(exc: spotipy.SpotifyException) -> str:
    """Status-only text; SpotifyException's own text embeds the request URL."""
    if exc.http_status == 429:
        return "Spotify is rate limiting requests; try again later"
    return f"Spotify request failed (HTTP {exc.http_status})"


def _candidate_from_spotify_track(track: dict) -> TrackCandidate:
    artists = [a["name"] for a in track.get("artists", []) if a.get("name")]
    return TrackCandidate(
        track_name=track.get("name", "Unknown Track"),
        artist_name=artists[0] if artists else "Unknown Artist",
        source="spotify",
        isrc=(track.get("external_ids") or {}).get("isrc"),
        source_id=track.get("id"),
        all_artists=artists,
    )


def _check_page(page: Any) -> None:
    """Reject a malformed page instead of treating it as an empty result."""
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise ResolutionError("Spotify returned a malformed playlist page")


def _track_from_entry(entry: dict | None) -> dict | None:
    """Read the 2026 `item` field, with legacy `track` as a compatibility path."""
    if not isinstance(entry, dict):
        return None
    track = entry.get("item") or entry.get("track")
    if not isinstance(track, dict) or not track.get("id"):
        return None
    if entry.get("is_local") or track.get("is_local"):
        return None
    if track.get("type") not in (None, "track"):
        return None
    return track


def resolve_spotify_playlist(
    url: str, scope: ResolutionScope = _NO_SCOPE
) -> list[TrackCandidate]:
    match = _PLAYLIST_ID_RE.search(url)
    if not match:
        raise PlaylistNotFoundError(f"Not a Spotify playlist URL: {url}")
    playlist_id = match.group(1)
    sp = _build_client()
    try:
        page = _gated_call(
            scope, sp.playlist_items, playlist_id, limit=PLAYLIST_PAGE_LIMIT
        )
    except spotipy.SpotifyException as exc:
        if exc.http_status == 404:
            raise EditorialPlaylistError(
                "This Spotify playlist is not readable — Spotify blocks API access "
                "to editorial playlists. Use a user-created public playlist."
            ) from exc
        if exc.http_status == 403:
            raise PlaylistNotFoundError(
                "Spotify only exposes playlist contents for playlists you own or "
                "collaborate on (HTTP 403). Import an owned playlist or use a "
                "user-provided export instead."
            ) from exc
        raise PlaylistNotFoundError(_failure_message(exc)) from exc

    candidates: list[TrackCandidate] = []
    for _ in range(MAX_PLAYLIST_PAGES):
        _check_page(page)
        for entry in page.get("items") or []:
            track = _track_from_entry(entry)
            if track:
                candidates.append(_candidate_from_spotify_track(track))
        if not page.get("next"):
            return candidates
        _check_not_cancelled(scope)
        page = _gated_call(scope, sp.next, page)
    raise ResolutionError(
        "Spotify playlist is too large to resolve completely "
        f"(more than {MAX_PLAYLIST_PAGES} pages); refusing to import a partial playlist"
    )


def resolve_spotify_album(
    url: str, scope: ResolutionScope = _NO_SCOPE
) -> list[TrackCandidate]:
    match = _ALBUM_ID_RE.search(url)
    if not match:
        raise PlaylistNotFoundError(f"Not a Spotify album URL: {url}")
    album_id = match.group(1)
    sp = _build_client()
    try:
        page = _gated_call(scope, sp.album_tracks, album_id, limit=PLAYLIST_PAGE_LIMIT)
    except spotipy.SpotifyException as exc:
        raise PlaylistNotFoundError(_failure_message(exc)) from exc

    candidates: list[TrackCandidate] = []
    for _ in range(MAX_PLAYLIST_PAGES):
        _check_page(page)
        candidates.extend(
            _candidate_from_spotify_track(track)
            for track in page.get("items", [])
            if isinstance(track, dict)
            and track.get("id")
            and not track.get("is_local")
            and track.get("type") in (None, "track")
        )
        if not page.get("next"):
            return candidates
        _check_not_cancelled(scope)
        page = _gated_call(scope, sp.next, page)
    raise ResolutionError(
        "Spotify album is too large to resolve completely "
        f"(more than {MAX_PLAYLIST_PAGES} pages); refusing to import a partial album"
    )


def resolve_spotify_track(
    url: str, scope: ResolutionScope = _NO_SCOPE
) -> TrackCandidate:
    match = _TRACK_ID_RE.search(url)
    if not match:
        raise TrackNotFoundError(f"Not a Spotify track URL: {url}")
    sp = _build_client()
    try:
        track = _gated_call(scope, sp.track, match.group(1))
    except spotipy.SpotifyException as exc:
        raise TrackNotFoundError(_failure_message(exc)) from exc
    return _candidate_from_spotify_track(track)
