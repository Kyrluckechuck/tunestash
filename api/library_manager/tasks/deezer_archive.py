"""Archive Deezer metadata locally before its public API ends (January 2027).

Downloads fetch durations, ISRCs and album details from Deezer at run time.
Once the API is gone, songs without a Spotify id or YouTube Music video
would lose their reference duration, so this stores it now: one tracklist
request per album covers every track, one album request covers the rest.
"""

from typing import Any

from django.utils import timezone

from celery_app import app as celery_app

from ..models import Album, Song
from .core import logger

_CHAIN_COUNTDOWN_SECONDS = 2


def _archive_album(album: Album, provider: Any) -> None:
    """Store one album's Deezer metadata. Raises on any failed read."""
    from src.providers.deezer import is_not_found

    try:
        info, tracks = provider.get_album_with_tracks(album.deezer_id)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        if not is_not_found(exc):
            raise
        tracks, info = [], None  # Deezer says it is gone: nothing to keep

    by_deezer_id = {t.deezer_id: t for t in tracks if t.deezer_id}
    for song in Song.objects.filter(album=album, deezer_id__in=list(by_deezer_id)):
        track = by_deezer_id[song.deezer_id]
        fields = []
        if not song.source_duration_ms and track.duration_ms:
            song.source_duration_ms = track.duration_ms
            fields.append("source_duration_ms")
        if not song.isrc and track.isrc:
            song.isrc = track.isrc
            fields.append("isrc")
        if fields:
            song.save(update_fields=fields)

    unmatched = Song.objects.filter(album=album, deezer_id__isnull=True).count()
    if unmatched:
        # Never matched by name or position; these keep Spotify or YouTube
        # Music durations instead.
        logger.info(
            "[DEEZER ARCHIVE] album id=%d: %d songs without a Deezer id skipped",
            album.id,
            unmatched,
        )

    fields = ["deezer_archived_at"]
    if info is not None:
        for attr, value in (
            ("upc", info.upc),
            ("release_date", info.release_date),
            ("cover_url", info.image_url),
        ):
            if value and not getattr(album, attr):
                setattr(album, attr, value)
                fields.append(attr)
        if info.genres and not album.genres:
            album.genres = list(info.genres)
            fields.append("genres")
    album.deezer_archived_at = timezone.now()
    album.save(update_fields=fields)


@celery_app.task(bind=True, name="library_manager.tasks.archive_deezer_metadata")
def archive_deezer_metadata(
    self: Any, after_id: int = 0, batch_size: int = 100
) -> None:
    """Archive Deezer metadata for every album with a Deezer id, in batches.

    Resumable: archived albums are skipped. A rate limit retries the same
    album later; any other failure leaves that album for a later run.
    """
    from src.providers.deezer import DeezerMetadataProvider
    from src.providers.deezer_pacer import DeezerRateLimited

    albums = list(
        Album.objects.filter(
            deezer_id__isnull=False, deezer_archived_at__isnull=True, id__gt=after_id
        ).order_by("id")[:batch_size]
    )
    if not albums:
        logger.info("[DEEZER ARCHIVE] Complete")
        return

    provider = DeezerMetadataProvider()
    cursor = after_id
    archived = failed = 0
    for album in albums:
        try:
            _archive_album(album, provider)
            archived += 1
        except DeezerRateLimited as exc:
            self.apply_async(
                kwargs={"after_id": cursor, "batch_size": batch_size},
                countdown=max(int(exc.retry_after_seconds), 10),
            )
            return
        except Exception as exc:  # pylint: disable=broad-exception-caught
            failed += 1
            logger.warning(
                "[DEEZER ARCHIVE] album id=%d deezer_id=%s failed: %s",
                album.id,
                album.deezer_id,
                type(exc).__name__,
            )
        cursor = album.id

    remaining = Album.objects.filter(
        deezer_id__isnull=False, deezer_archived_at__isnull=True
    ).count()
    logger.info(
        "[DEEZER ARCHIVE] Through album id %d: %d archived, %d failed, %d remaining",
        cursor,
        archived,
        failed,
        remaining,
    )
    self.apply_async(
        kwargs={"after_id": cursor, "batch_size": batch_size},
        countdown=_CHAIN_COUNTDOWN_SECONDS,
    )


@celery_app.task(bind=True, name="library_manager.tasks.backfill_deezer_song_durations")
def backfill_deezer_song_durations(
    self: Any, after_id: int = 0, batch_size: int = 200
) -> None:
    """Fill missing durations from Deezer, one paced track request per song.

    The album archive can only store tracks that were in the album's Deezer
    tracklist, so a song whose track was missing there keeps no source
    duration. Resumable: songs that already have one are skipped. A rate limit
    retries the same song later; any other failure leaves that song for a
    later run.
    """
    from src.providers.deezer import DeezerMetadataProvider
    from src.providers.deezer_pacer import DeezerRateLimited

    songs = list(
        Song.objects.filter(
            deezer_id__isnull=False,
            source_duration_ms__isnull=True,
            youtube_id__isnull=True,
            id__gt=after_id,
        ).order_by("id")[:batch_size]
    )
    if not songs:
        logger.info("[DEEZER ARCHIVE] Song durations complete")
        return

    provider = DeezerMetadataProvider()
    cursor = after_id
    filled = failed = 0
    for song in songs:
        try:
            track = provider.get_track(song.deezer_id, raise_errors=True)
            fields = []
            if track and track.duration_ms and track.duration_ms > 0:
                song.source_duration_ms = track.duration_ms
                fields.append("source_duration_ms")
            if track and track.isrc and not song.isrc:
                song.isrc = track.isrc
                fields.append("isrc")
            if fields:
                song.save(update_fields=fields)
                filled += 1
        except DeezerRateLimited as exc:
            self.apply_async(
                kwargs={"after_id": cursor, "batch_size": batch_size},
                countdown=max(int(exc.retry_after_seconds), 10),
            )
            return
        except Exception as exc:  # pylint: disable=broad-exception-caught
            failed += 1
            logger.warning(
                "[DEEZER ARCHIVE] song id=%d deezer_id=%s failed: %s",
                song.id,
                song.deezer_id,
                type(exc).__name__,
            )
        cursor = song.id

    remaining = Song.objects.filter(
        deezer_id__isnull=False,
        source_duration_ms__isnull=True,
        youtube_id__isnull=True,
    ).count()
    logger.info(
        "[DEEZER ARCHIVE] Through song id %d: %d filled, %d failed, %d remaining",
        cursor,
        filled,
        failed,
        remaining,
    )
    self.apply_async(
        kwargs={"after_id": cursor, "batch_size": batch_size},
        countdown=_CHAIN_COUNTDOWN_SECONDS,
    )


@celery_app.task(name="library_manager.tasks.check_deezer_health")
def check_deezer_health() -> None:
    """Daily probe; disables Deezer after repeated confirmed failures."""
    from src.providers.deezer_health import run_check

    run_check()
