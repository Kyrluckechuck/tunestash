"""Retry album tracks the catalog lists but cannot play.

Such a track has no catalog id, so the download providers are searched by
artist, title and length. The download chain's own match validation decides;
a song is created only for a validated download, attributed to the lead
artist the catalog named. Failures back off and the album stays partial.
"""

import asyncio
from datetime import timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

from celery_app import app as celery_app

from ..models import Album, AlbumFailureReason, AlbumMissingTrack, Artist, Song
from .core import logger

MAX_ATTEMPTS = 6
BATCH_SIZE = 20


def _backoff(attempts: int) -> timedelta:
    # 1, 2, 4, 8, 16 days between attempts.
    return timedelta(days=2 ** max(attempts - 1, 0))


def _due() -> list[AlbumMissingTrack]:
    now = timezone.now()
    candidates = (
        AlbumMissingTrack.objects.filter(
            resolved_song__isnull=True,
            attempts__lt=MAX_ATTEMPTS,
            duration_ms__isnull=False,
            artist_youtube_id__isnull=False,
        )
        .filter(Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lt=now))
        .select_related("album", "album__artist")
        .order_by("last_attempt_at", "id")
    )
    due = []
    for missing in candidates.iterator():
        if missing.last_attempt_at is None or (
            missing.last_attempt_at + _backoff(missing.attempts) <= now
        ):
            due.append(missing)
        if len(due) >= BATCH_SIZE:
            break
    return due


def _metadata(missing: AlbumMissingTrack) -> Any:
    from downloader.providers.base import TrackMetadata

    album = missing.album
    return TrackMetadata(
        spotify_id="",
        title=missing.name,
        artist=missing.artist_name,
        album=album.name,
        album_artist=album.artist.name,
        duration_ms=missing.duration_ms,
        track_number=missing.position,
        disc_number=missing.disc_number,
        cover_url=getattr(album, "cover_url", None),
    )


def _store(missing: AlbumMissingTrack, artist: Artist, result: Any) -> Song:
    from ..models import DownloadProvider as DownloadProviderEnum
    from .download import FALLBACK_PROVIDER_MAP, _finalize_provider_diagnostics

    match = result.track_match
    song = Song.objects.create(
        name=missing.name,
        primary_artist=artist,
        album=missing.album,
        matched_provider=match.provider,
        matched_provider_track_id=match.provider_track_id,
        source_duration_ms=missing.duration_ms,
    )
    song.mark_downloaded(
        bitrate=256,
        file_path=str(result.file_path),
        provider=FALLBACK_PROVIDER_MAP.get(
            result.provider_used or "", DownloadProviderEnum.UNKNOWN
        ),
    )
    _finalize_provider_diagnostics(song, result, source_duration_ms=missing.duration_ms)
    return song


def _close_partial_album(album: Album) -> None:
    pending = AlbumMissingTrack.objects.filter(
        album=album, resolved_song__isnull=True, attempts__lt=MAX_ATTEMPTS
    ).exists()
    if not pending and album.failure_reason == AlbumFailureReason.PARTIAL_FAILURE:
        album.clear_failure_state()
        album.save()


@celery_app.task(name="library_manager.tasks.retry_missing_album_tracks")
def retry_missing_album_tracks() -> None:
    """Search download providers for due missing tracks, with backoff."""
    from downloader.providers.fallback import FallbackDownloader

    batch = _due()
    if not batch:
        return
    downloader = FallbackDownloader()
    loop = asyncio.new_event_loop()
    found = 0
    try:
        for missing in batch:
            artist = Artist.objects.filter(youtube_id=missing.artist_youtube_id).first()
            if artist is None:
                # Never attribute a track to anyone the catalog did not name.
                continue
            missing.attempts += 1
            missing.last_attempt_at = timezone.now()
            try:
                result = loop.run_until_complete(
                    downloader.download_track(_metadata(missing))
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "[MISSING TRACKS] '%s' failed: %s", missing.name, type(exc).__name__
                )
                missing.save(update_fields=["attempts", "last_attempt_at"])
                continue
            if result.success and result.file_path and result.track_match:
                missing.resolved_song = _store(missing, artist, result)
                found += 1
                logger.info(
                    "[MISSING TRACKS] '%s' found via %s",
                    missing.name,
                    result.provider_used,
                )
            missing.save(update_fields=["attempts", "last_attempt_at", "resolved_song"])
            _close_partial_album(missing.album)
    finally:
        try:
            loop.run_until_complete(downloader.close())
        finally:
            loop.close()
    logger.info("[MISSING TRACKS] %d of %d found", found, len(batch))
