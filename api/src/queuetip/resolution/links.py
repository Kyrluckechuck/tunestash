"""resolve_link — resolve a single pasted track URL to a TrackCandidate.

Supported: Spotify, Apple Music, Deezer and YouTube Music track URLs. YouTube
Music exposes no ISRC, so its tracks are identified by video and channel id,
never by name.
"""

from __future__ import annotations

import re

from src.providers.deezer import DeezerMetadataProvider
from src.providers.deezer_pacer import DeezerRateLimited
from src.queuetip.resolution.apple import resolve_apple_track
from src.queuetip.resolution.candidate import TrackCandidate
from src.queuetip.resolution.errors import (
    ProviderUnavailableError,
    TrackNotFoundError,
    UnsupportedURLError,
)
from src.queuetip.resolution.spotify import resolve_spotify_track

_DEEZER_TRACK_RE = re.compile(r"deezer\.com/(?:\w+/)?track/(\d+)")
_YOUTUBE_VIDEO_RE = re.compile(r"(?:[?&]v=|youtu\.be/)([A-Za-z0-9_-]{11})")


def _resolve_deezer_track(url: str) -> TrackCandidate:
    match = _DEEZER_TRACK_RE.search(url)
    if not match:
        raise TrackNotFoundError(f"Not a Deezer track URL: {url}")
    deezer_id = match.group(1)
    try:
        track = DeezerMetadataProvider().get_track(deezer_id)
    except DeezerRateLimited as exc:
        raise ProviderUnavailableError(
            "Deezer is temporarily unavailable; please try again in a moment."
        ) from exc
    if track is None:
        raise TrackNotFoundError(f"Deezer track not found: {url}")
    return TrackCandidate(
        track_name=track.name,
        artist_name=track.artist_name,
        source="deezer",
        isrc=track.isrc,
        source_id=str(deezer_id),
        all_artists=[track.artist_name],
    )


def resolve_ytmusic_track(video_id: str) -> TrackCandidate:
    """Candidate for a YouTube Music video, anchored by its lead artist's channel."""
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    try:
        track = YouTubeMusicMetadataProvider(raise_errors=True).get_track(video_id)
    except YouTubeMusicRateLimited as exc:
        raise ProviderUnavailableError(
            "YouTube Music is temporarily unavailable; please try again in a moment."
        ) from exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise ProviderUnavailableError(
            "YouTube Music could not be reached; please try again in a moment."
        ) from exc
    if track is None:
        raise TrackNotFoundError(f"YouTube Music track not found: {video_id}")
    lead = next((c for c in track.credits if c.youtube_id), None)
    return TrackCandidate(
        track_name=track.name,
        artist_name=lead.name if lead else track.artist_name,
        source="ytmusic",
        source_id=video_id,
        all_artists=[c.name for c in track.credits] or [track.artist_name],
        artist_youtube_id=lead.youtube_id if lead else None,
    )


def resolve_link(url: str) -> TrackCandidate:
    lowered = url.lower()
    if "music.youtube.com" in lowered or "youtu.be" in lowered:
        match = _YOUTUBE_VIDEO_RE.search(url)
        if not match:
            raise UnsupportedURLError(
                "Only YouTube Music track links are supported — search instead."
            )
        return resolve_ytmusic_track(match.group(1))
    if ("open.spotify.com" in lowered and "/track/" in lowered) or lowered.startswith(
        "spotify:track"
    ):
        return resolve_spotify_track(url)
    if "music.apple.com" in lowered:
        return resolve_apple_track(url)
    if "deezer.com" in lowered:
        return _resolve_deezer_track(url)
    raise UnsupportedURLError(f"Unsupported track URL: {url}")
