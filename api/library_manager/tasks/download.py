"""Download tasks for the Tunestash."""

import asyncio
import time
from typing import Any, NoReturn, Optional

from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone

from asgiref.sync import sync_to_async
from celery.exceptions import Retry as CeleryRetry
from celery_app import app as celery_app
from downloader.providers.base import TrackMatch, rejected_key
from downloader.providers.fallback import DownloadChainResult, sanitize_provider_detail
from downloader.spotify_gate import Priority
from downloader.spotipy_tasks import SpotifyRateLimitError
from downloader.utils import sanitize_and_strip_url

from src.providers.metadata_base import ArtistCredit

from ..artist_aliases import DEEZER, find_artist
from ..artist_credits import (
    create_song_with_credits,
    credits_for_song_release,
    ensure_song_credits,
    record_contributors,
    resolve_artist,
    source_credit_for,
)
from ..models import (
    Album,
    AlbumFailureReason,
    Artist,
)
from ..models import DownloadProvider as DownloadProviderEnum
from ..models import (
    Song,
    TaskHistory,
    TrackingTier,
    get_album_groups_to_ignore,
    get_album_types_to_download,
)
from ..task_priorities import TaskPriority
from .core import (
    TaskCancelledException,
    check_and_update_progress,
    check_spotify_rate_limit,
    check_task_cancellation,
    complete_task,
    create_task_history,
    is_task_cancelled,
    logger,
    normalize_name,
    raise_if_cancelled,
    require_download_capability,
    update_task_progress,
)
from .song_identity import apply_identifier_updates, identifier_updates

# Mapping from FallbackDownloader provider name strings to model enum values
FALLBACK_PROVIDER_MAP = {
    "youtube": DownloadProviderEnum.YOUTUBE,
    "tidal": DownloadProviderEnum.TIDAL,
    "qobuz": DownloadProviderEnum.QOBUZ,
    "monochrome": DownloadProviderEnum.MONOCHROME,
}

# Provider diagnostics share one bounded, explicit summary line per track.
_MAX_HISTORY_MESSAGES = 45  # leave room for the 95% progress entry (cap is 50)

_MATCH_DETAIL_FIELDS = (
    "matched_provider",
    "matched_provider_track_id",
    "matched_title",
    "matched_artist",
    "matched_duration_ms",
    "matched_isrc",
    "match_confidence",
    "matched_at",
)
_MAX_REJECTED_MATCHES = 20


def _record_successful_match(
    song: Song,
    result: DownloadChainResult,
    source_duration_ms: int = 0,
) -> None:
    """Persist the provider's match evidence for a successful download.

    File tags mirror the source metadata, so without this record a later audit
    cannot tell which recording the provider actually picked.
    """
    match = result.track_match
    if not isinstance(match, TrackMatch):
        # Test doubles and malformed provider results must never reach the
        # database: model fields cannot store arbitrary objects.
        logger.info(
            "song_id=%s match_success without a TrackMatch; skipping match fields",
            song.id,
        )
        return

    measured_duration_ms = (
        result.validation_result.audio_info.duration_ms
        if result.validation_result and result.validation_result.audio_info
        else None
    )
    matched_duration_ms = measured_duration_ms or match.duration_ms or None
    values = {
        "matched_provider": result.provider_used or match.provider,
        "matched_provider_track_id": match.provider_track_id or None,
        "matched_title": match.title or None,
        "matched_artist": match.artist or None,
        "matched_duration_ms": matched_duration_ms,
        "matched_isrc": match.isrc or None,
        "match_confidence": match.confidence,
        "matched_at": timezone.now(),
    }
    for field, value in values.items():
        setattr(song, field, value)
    song.save(update_fields=list(_MATCH_DETAIL_FIELDS))

    logger.info(
        "song_id=%s match_success provider=%s provider_track_id=%s "
        "title=%s artist=%s duration_ms=%s isrc=%s confidence=%.2f "
        "measured_duration_ms=%s source_duration_ms=%s",
        song.id,
        sanitize_provider_detail(values["matched_provider"]),
        sanitize_provider_detail(values["matched_provider_track_id"]),
        sanitize_provider_detail(values["matched_title"]),
        sanitize_provider_detail(values["matched_artist"]),
        matched_duration_ms,
        sanitize_provider_detail(values["matched_isrc"]),
        match.confidence,
        measured_duration_ms,
        source_duration_ms,
    )


def _record_rejected_matches(song: Song, result: DownloadChainResult) -> None:
    """Remember rejected candidates so retries do not download them again."""
    if not result.rejected_matches:
        return
    now = timezone.now().isoformat()
    entries = [
        {
            "provider": str(rejected.get("provider") or ""),
            "provider_track_id": str(rejected.get("provider_track_id") or ""),
            "reason": str(rejected.get("reason") or "rejected"),
            "at": str(rejected.get("at") or now),
        }
        for rejected in result.rejected_matches
        if rejected.get("provider_track_id")
    ]
    if not entries:
        return
    existing = list(song.rejected_matches or [])
    song.rejected_matches = [*existing, *entries][-_MAX_REJECTED_MATCHES:]
    song.save(update_fields=["rejected_matches"])


def _rejected_ids(song: Song) -> set[str]:
    """Return exclusion keys derived from a song's persisted rejections."""
    return {
        rejected_key(
            str(entry.get("provider") or ""), str(entry.get("provider_track_id") or "")
        )
        for entry in (song.rejected_matches or [])
        if entry.get("provider") and entry.get("provider_track_id")
    }


def _finalize_provider_diagnostics(
    song: Song,
    result: DownloadChainResult,
    *,
    task_history: Optional[TaskHistory] = None,
    source_duration_ms: int = 0,
) -> None:
    """Shared success/failure finalizer for every fallback download path.

    Success persists match evidence; failure records rejected candidates and
    emits provider outcomes, with task-history persistence when available.
    """
    if result.success:
        _record_successful_match(song, result, source_duration_ms)
        _record_rejected_matches(song, result)
        return

    _record_rejected_matches(song, result)
    for message in _provider_outcome_log_messages(song.id or 0, result):
        logger.warning(message)
    if task_history is not None:
        _persist_provider_history(task_history, [(song.id or 0, result)])


def _is_metadata_unavailable_error(message: str) -> bool:
    """True only for genuine metadata-source absence verdicts.

    Generic exceptions, provider failures and "not in database" lookup errors
    must never be relabeled as content being unavailable.
    """
    lowered = (message or "").lower()
    return (
        "no tracks found on deezer" in lowered
        or "not found on deezer" in lowered
        or "couldn't be found on deezer" in lowered
        or "has no deezer_id" in lowered
    )


def _content_unavailable_prefix(message: str) -> str:
    return "Content unavailable: " if _is_metadata_unavailable_error(message) else ""


def _provider_outcome_log_messages(
    song_id: int, result: DownloadChainResult | BaseException
) -> list[str]:
    """Build one bounded, credential-free diagnostic line per outcome.

    File logs keep every outcome; only the task-history summary is bounded.
    """
    if isinstance(result, BaseException):
        detail = sanitize_provider_detail(result)
        return [
            f"song_id={song_id} provider=unknown stage=chain "
            f"outcome=error detail={detail}"
        ]

    messages: list[str] = []
    for outcome in result.provider_outcomes:
        detail = sanitize_provider_detail(outcome.detail)
        messages.append(
            f"song_id={song_id} provider={outcome.provider} "
            f"stage={outcome.stage} outcome={outcome.outcome} detail={detail}"
        )
    if not messages:
        messages.append(
            f"song_id={song_id} provider="
            f"{result.provider_used or 'unknown'} stage=chain "
            f"outcome=error detail="
            f"{sanitize_provider_detail(result.error_message or 'download failed')}"
        )
    return messages


def _remove_pending_downloads(paired_results: list[tuple], start_index: int) -> None:
    """Delete files from a cancelled batch that were never published to the DB."""
    for _, pending_result in paired_results[start_index:]:
        if (
            isinstance(pending_result, DownloadChainResult)
            and pending_result.success
            and pending_result.file_path
        ):
            try:
                pending_result.file_path.unlink(missing_ok=True)
            except OSError:
                pass


def _build_provider_failure_summary(
    failed: list[tuple[int, DownloadChainResult | BaseException]],
) -> str:
    """Summarize failed tracks by provider for file logs and task history."""
    messages: list[str] = []
    for song_id, result in failed:
        messages.extend(_provider_outcome_log_messages(song_id, result))
    return "; ".join(messages)


def _persist_provider_history(
    task_history: TaskHistory,
    failed: list[tuple[int, DownloadChainResult | BaseException]],
) -> None:
    """Persist provider diagnostics with ONE save, preserving progress logs.

    Existing progress entries are kept. If there are more messages than fit in
    the reserved capacity, the last slot holds an explicit "+N more" marker whose
    N counts every dropped diagnostic, so omissions are never silent.
    """
    messages: list[str] = []
    for song_id, result in failed:
        messages.extend(_provider_outcome_log_messages(song_id, result))
    if not messages:
        return

    existing = list(task_history.log_messages or [])
    available = max(0, _MAX_HISTORY_MESSAGES - len(existing))
    kept = messages
    if len(messages) > available:
        # Reserve one slot for the marker so the omitted count is exact.
        kept = messages[: max(0, available - 1)]
        omitted = len(messages) - len(kept)
        kept.append(
            f"[provider diagnostics] +{omitted} more provider outcome(s) omitted "
            f"from task history (see file logs)"
        )

    timestamp = task_history.started_at.isoformat()
    entries = [{"timestamp": timestamp, "message": m} for m in kept]
    task_history.log_messages = [*existing, *entries]
    task_history.save(update_fields=["log_messages"])


# Per-album track-download concurrency. Worker concurrency × this value =
# global yt-dlp parallelism. Default 3 keeps us well under YouTube rate
# limits with worker concurrency=2 (6 concurrent processes max).
PER_ALBUM_TRACK_CONCURRENCY = 3


def _get_fallback_order() -> list[str]:
    """Read the configured provider order from app settings.

    Reads at call time so changes to the ``download_provider_order`` app
    setting take effect on the next task without a worker restart.
    """
    from src.app_settings.registry import get_setting_with_default

    order = get_setting_with_default("download_provider_order", ["youtube"])
    return list(order) if order else ["youtube"]


def _record_missing_track(album: Album, track: Any) -> None:
    from ..models import AlbumMissingTrack

    lead = next((c for c in getattr(track, "credits", []) if c.youtube_id), None)
    AlbumMissingTrack.objects.get_or_create(
        album=album,
        name=track.name,
        position=track.track_number,
        defaults={
            "artist_name": lead.name if lead else track.artist_name,
            "artist_youtube_id": lead.youtube_id if lead else None,
            "disc_number": track.disc_number,
            "duration_ms": track.duration_ms or None,
        },
    )
    logger.info("Recorded unplayable track '%s' on album %s", track.name, album.name)


def _mark_album_complete(album: Album) -> None:
    """Complete, or partial while listed tracks are still missing."""
    from ..models import AlbumMissingTrack

    album.downloaded = True
    if AlbumMissingTrack.objects.filter(
        album=album, resolved_song__isnull=True
    ).exists():
        album.failure_reason = AlbumFailureReason.PARTIAL_FAILURE
        album.last_failed_at = timezone.now()
    else:
        album.clear_failure_state()
    album.save()


def _deezer_outage_deferral(exc: BaseException) -> Any:
    """A ``DownloadDeferred`` when ``exc`` is a Deezer outage, else None.

    An outage (rate limit, HTTP/transport failure, any API error other than
    "no such object") says nothing about the catalog, so callers defer and
    retry instead of recording a verdict. A definitive not-found is not an
    outage.
    """
    import deezer.exceptions  # pylint: disable=import-error
    import httpx

    from src.providers.deezer import is_not_found
    from src.providers.deezer_pacer import DeezerDisabled, DeezerRateLimited

    from .maintenance import DownloadDeferred

    # Switched off is not an outage: deferring would retry forever.
    if isinstance(exc, DeezerDisabled):
        return None
    if is_not_found(exc) or not isinstance(
        exc,
        (DeezerRateLimited, deezer.exceptions.DeezerAPIException, httpx.HTTPError),
    ):
        return None
    return DownloadDeferred(
        "Deezer", [], int(getattr(exc, "retry_after_seconds", 0) or 0)
    )


def _confirmed_album_tracks(provider: Any, deezer_id: int) -> list[Any]:
    """Track list for a Deezer album; ``[]`` only when Deezer says there are none.

    Both an existing album with no tracks and a definitive not-found return
    ``[]``. An outage raises ``DownloadDeferred`` and anything unexpected
    propagates, so neither can look like "no tracks".
    """
    from src.providers.deezer import is_not_found

    try:
        return list(provider.get_album_tracks(deezer_id))
    except Exception as exc:
        if is_not_found(exc):
            logger.info("Deezer reports album %s does not exist", deezer_id)
            return []
        deferral = _deezer_outage_deferral(exc)
        if deferral is not None:
            logger.warning(
                "Deezer unavailable fetching tracks for album %s (%s); deferring",
                deezer_id,
                type(exc).__name__,
            )
            raise deferral from exc
        raise


def _resolve_album_to_deezer(album: Album) -> Optional[int]:
    """Search Deezer for an album that only has a Spotify ID.

    Returns deezer_id if a confident match is found, else None. A Deezer
    outage raises ``DownloadDeferred`` instead of reading as "no match".
    """
    from src.providers.deezer import DeezerMetadataProvider

    artist_name = album.artist.name if album.artist else ""
    if not artist_name or not album.name:
        return None

    try:
        provider = DeezerMetadataProvider()
        results = provider.search_albums(
            f"{artist_name} {album.name}", limit=5, raise_errors=True
        )
        norm_album = normalize_name(album.name)
        norm_artist = normalize_name(artist_name)
        for result in results:
            if (
                normalize_name(result.name) == norm_album
                and normalize_name(result.artist_name or "") == norm_artist
                and result.deezer_id
            ):
                return result.deezer_id
    except Exception as e:
        deferral = _deezer_outage_deferral(e)
        if deferral is not None:
            raise deferral from e
        logger.debug("Deezer album search failed for '%s': %s", album.name, e)

    return None


class _AlbumMerged(Exception):
    """Raised when a dead album is merged into an existing one during re-resolution."""

    def __init__(self, target: Album) -> None:
        self.target = target
        super().__init__(f"Merged into album id={target.id}")


def _needs_deezer_resolution(album: Album) -> bool:
    """A YouTube Music release id already identifies the track list."""
    from src.providers.deezer import deezer_enabled

    return not album.deezer_id and not album.youtube_id and deezer_enabled()


def _resolve_and_assign_deezer_id(album: Album) -> bool:
    """Resolve an album to Deezer and assign the deezer_id.

    If the resolved deezer_id is already claimed by another album,
    merges this album into the existing one and raises _AlbumMerged.

    Returns True if a deezer_id was assigned, False if no match found.
    Raises _AlbumMerged if merged into an existing album.
    """
    deezer_id = _resolve_album_to_deezer(album)
    if not deezer_id:
        return False

    existing = Album.objects.filter(deezer_id=deezer_id).first()
    if existing:
        src_aid = album.artist_id
        tgt_aid = existing.artist_id
        if src_aid != tgt_aid:
            logger.warning(
                "Resolved deezer_id %d for album '%s' (artist_id=%s) but "
                "it belongs to '%s' (artist_id=%s). "
                "Skipping to prevent cross-artist merge.",
                deezer_id,
                album.name,
                src_aid,
                existing.name,
                tgt_aid,
            )
            return False
        _merge_duplicate_album(album, existing)
        raise _AlbumMerged(existing)

    album.deezer_id = deezer_id
    album.save(update_fields=["deezer_id"])
    return True


def _merge_duplicate_album(source: Album, target: Album) -> None:
    """Merge a duplicate album record into the canonical one, then delete the source.

    Reassigns songs from source to target and carries over any external IDs
    the target is missing. Wrapped in a transaction so a crash between the
    delete and update can't lose unique-constrained fields.
    """
    source_id = source.id
    source_deezer_id = source.deezer_id
    source_name = source.name

    with transaction.atomic():
        reassigned = Song.objects.filter(album=source).update(album=target)

        carry_spotify_gid = source.spotify_gid if not target.spotify_gid else None
        carry_youtube_id = source.youtube_id if not target.youtube_id else None
        carry_wanted = source.wanted and not target.wanted

        source.delete()

        updated_fields: list[str] = []
        if carry_spotify_gid:
            target.spotify_gid = carry_spotify_gid
            updated_fields.append("spotify_gid")
        if carry_youtube_id:
            target.youtube_id = carry_youtube_id
            updated_fields.append("youtube_id")
        if carry_wanted:
            target.wanted = True
            updated_fields.append("wanted")
        if updated_fields:
            target.save(update_fields=updated_fields)

    logger.info(
        f"Merged album '{source_name}' (id={source_id}, deezer_id={source_deezer_id}) "
        f"into id={target.id} (deezer_id={target.deezer_id}), "
        f"reassigned {reassigned} song(s)"
    )


@celery_app.task(
    bind=True, name="library_manager.tasks.download_missing_albums_for_artist"
)
def download_missing_albums_for_artist(
    self: Any, artist_id: int, delay: int = 0
) -> None:
    # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements,too-many-nested-blocks
    from .maintenance import DownloadDeferred

    task_history = None
    try:
        time.sleep(delay)

        try:
            artist = Artist.objects.get(id=artist_id)
        except Artist.DoesNotExist:
            logger.warning(f"Artist with ID {artist_id} does not exist. Skipping task.")
            return

        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=str(artist.id),
            entity_type="ARTIST",
        )
        update_task_progress(
            task_history, 0.0, f"Starting download for artist {artist.name}"
        )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for artist {artist.name}")
            return

        missing_albums = (
            Album.objects.filter(
                artist=artist,
                downloaded=False,
                wanted=True,
                album_type__in=get_album_types_to_download(),
            )
            .exclude(album_group__in=get_album_groups_to_ignore())
            .exclude(unavailable=True)
        )
        logger.info(
            f"missing albums search for artist {artist.id} found {missing_albums.count()}"
        )

        if check_and_update_progress(
            task_history, 25.0, f"Found {missing_albums.count()} missing albums"
        ):
            return

        if missing_albums.count() > 0:
            albums_to_download = []
            for album in missing_albums.iterator():
                if _needs_deezer_resolution(album):
                    try:
                        if not _resolve_and_assign_deezer_id(album):
                            album.increment_failed_count(
                                AlbumFailureReason.TEMPORARY_ERROR
                            )
                            logger.warning(
                                f"Album '{album.name}' has no deezer_id and "
                                f"couldn't be found on Deezer, skipping"
                            )
                            continue
                    except _AlbumMerged:
                        continue
                albums_to_download.append(album)

            if albums_to_download:
                logger.info(
                    f"Downloading {len(albums_to_download)} albums "
                    f"for artist {artist.name}"
                )
                update_task_progress(
                    task_history,
                    50.0,
                    f"Downloading {len(albums_to_download)} albums via fallback providers",
                )
                for dl_album in albums_to_download:
                    if check_task_cancellation(task_history):
                        logger.info(
                            f"Download cancelled by user for artist {artist.name}"
                        )
                        return
                    try:
                        _download_deezer_album(dl_album, task_history)
                    except _AlbumMerged:
                        pass
                    except (TaskCancelledException, DownloadDeferred):
                        raise
                    except Exception as e:
                        logger.error(f"Failed to download album '{dl_album.name}': {e}")
        else:
            logger.info(f"No missing albums for artist {artist.id}, skipping")
            if task_history:
                update_task_progress(
                    task_history, 100.0, "No missing albums to download"
                )

        if check_task_cancellation(task_history):
            return

        artist.last_downloaded_at = Now()
        artist.save()

        if task_history:
            complete_task(task_history, success=True)

    except (SpotifyRateLimitError, CeleryRetry, TaskCancelledException):
        raise
    except DownloadDeferred as deferred:
        # A Deezer outage is not a verdict on any album: leave failure state and
        # last_downloaded_at untouched and retry the whole artist later.
        _retry_when_rate_limited(self, deferred, task_history)
    except Exception as e:
        logger.error(
            "Error in download_missing_albums_for_artist: %s", e, exc_info=True
        )
        if task_history:
            complete_task(task_history, success=False, error_message=str(e))
        raise


@celery_app.task(bind=True, name="library_manager.tasks.download_single_album")
def download_single_album(self: Any, album_id: int) -> None:
    # pylint: disable=too-many-return-statements
    """Download a single specific album by ID.

    Resolves to Deezer if needed, then downloads via FallbackDownloader
    (YouTube/Tidal/Qobuz).
    """
    from .maintenance import DownloadDeferred

    task_history = None
    try:
        try:
            album = Album.objects.get(id=album_id)
        except Album.DoesNotExist:
            logger.warning(f"Album with ID {album_id} does not exist. Skipping task.")
            return

        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=str(album.id),
            entity_type="ALBUM",
        )
        update_task_progress(
            task_history, 0.0, f"Starting download for album {album.name}"
        )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for album {album.name}")
            return

        if not album.wanted:
            album.wanted = True
            album.save()

        if _needs_deezer_resolution(album):
            if not _resolve_and_assign_deezer_id(album):
                album.increment_failed_count(AlbumFailureReason.TEMPORARY_ERROR)
                msg = (
                    f"Content unavailable: Album '{album.name}' has no "
                    f"deezer_id and couldn't be found on Deezer"
                )
                logger.error(msg)
                complete_task(task_history, success=False, error_message=msg)
                return

        dl_count, fail_count = _download_deezer_album(album, task_history)
        total = dl_count + fail_count
        if fail_count > 0:
            # Zero downloads from provider failures are temporary, not a
            # catalog verdict; never attach "Content unavailable:" here.
            prefix = ""
            msg = f"{prefix}Downloaded {dl_count}/{total} tracks"
            complete_task(task_history, success=False, error_message=msg)
            logger.warning(f"Partial failure for album {album.name}: {msg}")
            return

        if check_and_update_progress(task_history, 100.0, "Download completed"):
            return

        complete_task(task_history, success=True)
        logger.info(f"Successfully downloaded album: {album.name}")

    except _AlbumMerged as e:
        if task_history:
            complete_task(
                task_history,
                success=True,
                error_message=f"Merged duplicate into album id={e.target.id}",
            )
    except CeleryRetry:
        raise
    except TaskCancelledException:
        pass
    except DownloadDeferred as deferred:
        _retry_when_rate_limited(self, deferred, task_history)
    except ValueError as e:
        error_msg = f"{_content_unavailable_prefix(str(e))}{str(e)}"
        logger.warning(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
    except Exception as e:
        error_msg = f"Error downloading album: {str(e)}"
        logger.error(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
        raise


def _ytmusic_album_tracks(
    album: Album,
) -> tuple[list[Any], Optional[str]]:
    """Fetch tracks for an identified release; names cannot distinguish editions.

    A failed read defers the download: it says nothing about the release.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    from .maintenance import DownloadDeferred

    if not album.youtube_id:
        return [], None
    ytm = YouTubeMusicMetadataProvider(raise_errors=True)
    try:
        info, tracks = ytm.get_album_with_tracks(album.youtube_id)
    except YouTubeMusicRateLimited:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning(
            "YouTube Music unavailable for album %s (%s); deferring",
            album.name,
            type(exc).__name__,
        )
        raise DownloadDeferred("YouTube Music", [], 0) from exc
    return tracks, info.image_url if info else None


def _download_deezer_album(album: Album, task_history: TaskHistory) -> tuple[int, int]:
    """Download a Deezer-only album via YouTube/Tidal/Qobuz fallback providers.

    Fetches track listing from Deezer, creates Song records, and downloads
    each track using the FallbackDownloader pipeline.

    Returns:
        (downloaded_count, failed_count) tuple.
    """
    from downloader.providers.base import TrackMetadata
    from downloader.providers.fallback import FallbackDownloader

    from src.providers.deezer import DeezerMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    from .maintenance import DownloadDeferred

    update_task_progress(task_history, 10.0, f"Fetching track listing for {album.name}")
    raise_if_cancelled(task_history)

    provider = DeezerMetadataProvider()
    tracks: list[Any] = []
    source = "deezer"
    deezer_outage = None
    cover_url: Optional[str] = None
    album_genres: tuple[str, ...] = ()

    # A linked release uses YouTube Music; Deezer is the fallback for albums
    # not linked yet, while its public API lasts.
    from src.providers.deezer import deezer_enabled

    use_deezer = bool(album.deezer_id) and not album.youtube_id and deezer_enabled()
    if use_deezer:
        # An outage is not a catalog verdict: fall through to YouTube Music
        # and defer only if that source has nothing either.
        try:
            tracks = _confirmed_album_tracks(provider, album.deezer_id)
        except DownloadDeferred as deferral:
            logger.warning(
                "Deezer unavailable for album %s; trying YouTube Music", album.name
            )
            deezer_outage = deferral

    if use_deezer and not tracks and not deezer_outage:
        old_deezer_id = album.deezer_id
        new_deezer_id = _resolve_album_to_deezer(album)
        if new_deezer_id and new_deezer_id != old_deezer_id:
            existing = Album.objects.filter(deezer_id=new_deezer_id).first()
            if existing:
                src_aid = album.artist_id
                tgt_aid = existing.artist_id
                if src_aid != tgt_aid:
                    logger.warning(
                        "Re-resolved deezer_id %d for '%s' "
                        "(artist_id=%s) belongs to different artist "
                        "(artist_id=%s). Skipping merge.",
                        new_deezer_id,
                        album.name,
                        src_aid,
                        tgt_aid,
                    )
                else:
                    _merge_duplicate_album(album, existing)
                    raise _AlbumMerged(existing)

            logger.info(
                f"Album '{album.name}' deezer_id {old_deezer_id} returned no "
                f"tracks, re-resolved to {new_deezer_id}"
            )
            album.deezer_id = new_deezer_id
            album.save(update_fields=["deezer_id"])
            tracks = _confirmed_album_tracks(provider, new_deezer_id)

    if not tracks:
        source = "ytmusic"
        try:
            tracks, cover_url = _ytmusic_album_tracks(album)
        except YouTubeMusicRateLimited as exc:
            raise DownloadDeferred(
                "YouTube Music", [], int(getattr(exc, "retry_after_seconds", 0) or 0)
            ) from exc
        if not tracks:
            source = "deezer"

    if not tracks:
        if deezer_outage is not None:
            raise deezer_outage
        if use_deezer:
            album.increment_failed_count(AlbumFailureReason.DEEZER_NO_TRACKS)
            raise ValueError(f"No tracks found on Deezer for album {album.deezer_id}")
        raise ValueError(f"No tracks found for album {album.name}")

    update_task_progress(
        task_history,
        20.0,
        f"Found {len(tracks)} tracks, creating song records",
    )

    album_artist_name = album.artist.name

    if source == "deezer" and use_deezer:
        try:
            album_data = provider.get_album(album.deezer_id, raise_errors=True)
        except Exception as exc:
            # Nothing is written yet, so deferring costs nothing and avoids
            # building songs without cover art or genres.
            deferral = _deezer_outage_deferral(exc)
            if deferral is not None:
                raise deferral from exc
            raise
        cover_url = album_data.image_url if album_data else None
        album_genres = (
            tuple(album_data.genres) if album_data and album_data.genres else ()
        )

    songs_to_download: list[tuple[Song, TrackMetadata]] = []

    for track in tracks:
        raise_if_cancelled(task_history)
        # A provider id must be a real string, never an incidental value.
        raw_yt_id = getattr(track, "youtube_id", None)
        yt_id = raw_yt_id if isinstance(raw_yt_id, str) else None
        if not track.deezer_id and not yt_id:
            # YouTube Music lists tracks it cannot play without a video id.
            # With no catalog id there is no Song to store; record the gap so
            # the album shows as partial and the track is searched elsewhere.
            _record_missing_track(album, track)
            continue

        # 1. Already on this album? Use it (idempotent re-download)
        song = None
        if track.deezer_id:
            song = Song.objects.filter(deezer_id=track.deezer_id, album=album).first()
        if not song and yt_id:
            song = Song.objects.filter(youtube_id=yt_id, album=album).first()

        # 2. Orphan with matching provider id? Adopt it
        if not song and track.deezer_id:
            song = Song.objects.filter(
                deezer_id=track.deezer_id, album__isnull=True
            ).first()
            if song:
                song.album = album
                song.save(update_fields=["album_id"])
        if not song and yt_id:
            song = Song.objects.filter(youtube_id=yt_id, album__isnull=True).first()
            if song:
                song.album = album
                song.save(update_fields=["album_id"])

        # 3. Orphan with matching ISRC? Adopt it
        if not song and track.isrc:
            song = Song.objects.filter(
                isrc=track.isrc,
                primary_artist=album.artist,
                album__isnull=True,
            ).first()
            if song:
                update_fields: list[str] = ["album_id"]
                song.album = album
                updates = identifier_updates(song, track.deezer_id, track.isrc)
                apply_identifier_updates(song, updates, tuple(update_fields))
                logger.debug(
                    f"Linked deezer_id to existing song '{song.name}' via ISRC"
                )

        # 3c. Already on THIS album under another source (e.g. a Spotify-sourced
        # row with the same ISRC, gid set, no deezer_id)? Reuse it and link the
        # deezer_id rather than creating a same-(isrc, album) duplicate.
        if not song and track.isrc:
            song = Song.objects.filter(isrc=track.isrc, album=album).first()
            if song:
                updates = identifier_updates(song, track.deezer_id, track.isrc)
                apply_identifier_updates(song, updates)
                logger.debug(
                    f"Reused same-album song '{song.name}' via ISRC "
                    "(linked deezer_id)"
                )

        # 4. Create new Song for this album (even if deezer_id exists elsewhere)
        if not song:
            # The album's artist is only the discography we fetched; the
            # track's own lead (and every credit) comes from the provider.
            song = create_song_with_credits(track, album=album)
            if song is None:
                # No source-confirmed lead: never fall back to album.artist.
                continue
            if yt_id and not song.youtube_id:
                song.youtube_id = yt_id
                song.save(update_fields=["youtube_id"])
        elif song.pk is not None:
            # Reused rows refresh credits only from a complete source payload;
            # a failed lookup leaves the existing identity untouched.
            ensure_song_credits(song, credits_for_song_release(song, track))
            song.refresh_from_db(fields=["primary_artist"])

        if song.downloaded:
            logger.debug(f"Song '{track.name}' already downloaded, skipping")
            continue

        # Build metadata for fallback providers
        metadata = TrackMetadata(
            spotify_id="",
            title=track.name,
            # Only this track's own credits (lead first), never album artists.
            artist=source_credit_for(song),
            album=album.name,
            album_artist=album_artist_name,
            duration_ms=track.duration_ms,
            isrc=track.isrc,
            alternate_isrcs=tuple(song.alternate_isrcs or ()),
            track_number=track.track_number,
            total_tracks=len(tracks),
            disc_number=track.disc_number,
            cover_url=cover_url,
            genres=album_genres,
        )
        songs_to_download.append((song, metadata))

    if not songs_to_download:
        logger.info(f"All tracks for album '{album.name}' already downloaded")
        _mark_album_complete(album)
        return 0, 0

    update_task_progress(
        task_history,
        30.0,
        f"Downloading {len(songs_to_download)} tracks via fallback providers",
    )
    raise_if_cancelled(task_history)

    downloader = FallbackDownloader(
        provider_order=_get_fallback_order(),
    )

    downloaded_count = 0
    failed_count = 0
    failed_results: list[tuple[int, DownloadChainResult | BaseException]] = []

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _check_cancelled() -> None:
            # The cancellation read hits Django ORM, so run it off the event
            # loop at every provider boundary.
            await sync_to_async(raise_if_cancelled)(task_history, force_refresh=True)

        async def _download_all() -> list[DownloadChainResult | BaseException]:
            sem = asyncio.Semaphore(PER_ALBUM_TRACK_CONCURRENCY)

            async def _one(song: Song, metadata: TrackMetadata) -> DownloadChainResult:
                async with sem:
                    await _check_cancelled()
                    rejected = _rejected_ids(song)
                    return await downloader.download_track(
                        metadata,
                        rejected_track_ids=rejected,
                        cancellation_check=_check_cancelled,
                    )

            return await asyncio.gather(
                *(_one(song, metadata) for song, metadata in songs_to_download),
                return_exceptions=True,
            )

        results = loop.run_until_complete(_download_all())

        # Django ORM is sync-only; process results in this sync context after
        # the async batch finishes.
        paired_results = list(zip(songs_to_download, results))
        for index, ((song, _metadata), result) in enumerate(paired_results):
            if is_task_cancelled(task_history.task_id):
                # The batch already downloaded every track; anything from here
                # on has not been published to the DB.
                _remove_pending_downloads(paired_results, index)
                raise TaskCancelledException()

            if isinstance(result, TaskCancelledException):
                raise result

            if isinstance(result, BaseException):
                failed_count += 1
                failed_results.append((song.id or 0, result))
                song.increment_failed_count()
                song.save()
                logger.warning(
                    f"Failed to download '{song.name}' "
                    f"(song_id={song.id}): {sanitize_provider_detail(result)}"
                )
                continue

            if result.success and result.file_path:
                raise_if_cancelled(task_history, force_refresh=True)
                dl_provider = FALLBACK_PROVIDER_MAP.get(
                    result.provider_used or "", DownloadProviderEnum.UNKNOWN
                )
                song.mark_downloaded(
                    bitrate=256,
                    file_path=str(result.file_path),
                    provider=dl_provider,
                )
                _finalize_provider_diagnostics(
                    song, result, source_duration_ms=_metadata.duration_ms
                )
                downloaded_count += 1
                logger.info(f"Downloaded '{song.name}' via {result.provider_used}")
                try:
                    from downloader.m3u_writer import regenerate_m3u_for_song

                    regenerate_m3u_for_song(song.id)
                except Exception as m3u_err:
                    logger.debug(f"M3U regen failed (non-fatal): {m3u_err}")
            else:
                failed_count += 1
                failed_results.append((song.id or 0, result))
                song.increment_failed_count()  # TEMPORARY_ERROR: no catalog verdict
                song.save()
                _finalize_provider_diagnostics(song, result)
                logger.warning(
                    f"Failed to download '{song.name}' (song_id={song.id}): "
                    f"{sanitize_provider_detail(result.error_message)}"
                )

    finally:
        try:
            loop.run_until_complete(downloader.close())
        finally:
            loop.close()

    if failed_count == 0:
        _mark_album_complete(album)
    elif downloaded_count == 0:
        # Zero downloaded tracks is not evidence that the catalog lacks the
        # album. Only a genuine metadata-source verdict (DEEZER_NO_TRACKS,
        # raised earlier) may mark content permanently unavailable.
        # No downloaded tracks is not a catalog verdict.
        album.increment_failed_count(AlbumFailureReason.TEMPORARY_ERROR)
    else:
        album.increment_failed_count(AlbumFailureReason.PARTIAL_FAILURE)

    if failed_results:
        summary = _build_provider_failure_summary(failed_results)
        logger.warning(
            "Provider failure summary for album '%s' (album_id=%s): %s",
            album.name,
            album.id,
            summary[:3000],
        )
        _persist_provider_history(task_history, failed_results)

    update_task_progress(
        task_history,
        95.0,
        f"Completed: {downloaded_count} downloaded, {failed_count} failed",
    )

    return downloaded_count, failed_count


def _handle_deezer_playlist_download(
    playlist_url: str, tracking_tier: Optional[int], task_id: str
) -> None:
    """Handle a Deezer playlist URL by routing to the Deezer sync pipeline."""
    from ..models import PlaylistStatus, TrackedPlaylist
    from .core import extract_deezer_playlist_id

    deezer_playlist_id = extract_deezer_playlist_id(playlist_url)
    if not deezer_playlist_id:
        logger.error(f"Could not extract Deezer playlist ID from URL: {playlist_url}")
        return
    canonical_url = f"https://www.deezer.com/playlist/{deezer_playlist_id}"

    playlist, created = TrackedPlaylist.objects.get_or_create(
        url=canonical_url,
        defaults={
            "name": f"Deezer Playlist {deezer_playlist_id}",
            "provider": "deezer",
            "status": PlaylistStatus.ACTIVE,
            "auto_track_tier": tracking_tier,
        },
    )

    if not created and tracking_tier is not None and playlist.auto_track_tier is None:
        playlist.auto_track_tier = tracking_tier
        playlist.save(update_fields=["auto_track_tier"])

    from src.providers.deezer import DeezerMetadataProvider

    provider = DeezerMetadataProvider()
    playlist_info = provider.get_playlist(deezer_playlist_id)
    if playlist_info and playlist_info.name and created:
        playlist.name = playlist_info.name
        playlist.save(update_fields=["name"])

    # Call sync_deezer_playlist via .delay() to get proper Celery context
    from .playlist import sync_deezer_playlist

    sync_deezer_playlist.delay(playlist.id, task_id=task_id)


def _spotify_credits(track_data: dict) -> list[ArtistCredit]:
    """Spotify's artists[] is source-confirmed, lead first; no roles given."""
    from library_manager.validators import extract_spotify_id_from_uri

    result = []
    for entry in track_data.get("artists", []):
        artist_id = entry.get("id")
        name = (entry.get("name") or "Unknown Artist").strip()
        if not artist_id:
            return []
        gid = extract_spotify_id_from_uri(artist_id) or artist_id
        result.append(ArtistCredit(name=name, gid=gid, role="main"))
    return result


def _reconcile_spotify_song(song: Song, credits: list[ArtistCredit]) -> None:
    """Refresh a reused song from Spotify credits only when provably the same lead.

    Spotify artist ids cannot be mapped to Deezer artist rows, so identity is
    replaced only when the song's current primary already carries the same
    Spotify id as the source lead. Anything else is left untouched.
    """
    primary_gid = getattr(song.primary_artist, "gid", None)
    if credits and primary_gid and primary_gid == getattr(credits[0], "gid", None):
        ensure_song_credits(song, credits)
    elif credits:
        logger.info(
            "Song %s: Spotify lead not verifiable against its primary; "
            "credits left unchanged",
            song.pk,
        )


def _match_or_create_song_from_spotify_track(
    track_data: dict, tracking_tier: Optional[int] = None
) -> Optional[Song]:
    """Match or create a Song from a Spotify track dict.

    Returns the Song instance, or None if the track data is invalid.
    """
    from library_manager.validators import extract_spotify_id_from_uri

    track_id = track_data.get("id")
    if not track_id:
        return None

    gid = extract_spotify_id_from_uri(track_id) or track_id

    credits = _spotify_credits(track_data)

    # Match by Spotify GID
    song = Song.objects.filter(gid=gid).first()
    if song:
        _reconcile_spotify_song(song, credits)
        return song

    # Match by ISRC
    isrc = track_data.get("external_ids", {}).get("isrc")
    if isrc:
        song = Song.objects.filter(isrc=isrc).first()
        if song:
            if not song.gid:
                song.gid = gid
                song.save(update_fields=["gid"])
            _reconcile_spotify_song(song, credits)
            return song

    # Create new Song
    track_name = track_data.get("name", "Unknown Track")
    artists = track_data.get("artists", [])
    artist_name = (
        (artists[0].get("name") or "Unknown Artist").strip()
        if artists
        else "Unknown Artist"
    )
    artist_gid = artists[0].get("id", "") if artists else ""

    artist = None
    if artist_gid:
        artist = Artist.objects.filter(gid=artist_gid).first()
    if not artist:
        artist, _ = Artist.objects.get_or_create(
            gid=artist_gid or f"unknown-{gid}",
            defaults={
                "name": artist_name,
                "tracking_tier": (
                    tracking_tier
                    if tracking_tier is not None
                    else TrackingTier.UNTRACKED
                ),
            },
        )

    song = Song.objects.create(
        name=track_name,
        gid=gid,
        isrc=isrc,
        primary_artist=artist,
    )
    # Spotify lists every credited artist with an id; the first is the lead.
    credited: list[Optional[Artist]] = [artist]
    for credit in artists[1:]:
        credit_gid = extract_spotify_id_from_uri(credit.get("id") or "") or credit.get(
            "id"
        )
        if credit_gid:
            credited.append(
                resolve_artist(
                    (credit.get("name") or "Unknown Artist").strip(),
                    gid=credit_gid,
                    evidence_isrcs=[isrc],
                    # Guests are not auto-tracked by the playlist's tier.
                )
            )
    record_contributors(song, credited)
    return song


@celery_app.task(bind=True, name="library_manager.tasks.download_playlist")
def download_playlist(
    self: Any,
    playlist_url: str,
    tracking_tier: Optional[int] = None,
    force_playlist_resync: bool = False,
    task_id: Optional[str] = None,
) -> None:
    if "deezer.com" in playlist_url:
        _handle_deezer_playlist_download(
            playlist_url, tracking_tier, task_id or self.request.id
        )
        return

    # Check Spotify rate limit FIRST, before creating task history or doing any work.
    rate_limit_delay = check_spotify_rate_limit()
    if rate_limit_delay is not None:
        logger.info(
            f"Skipping playlist {playlist_url} download - rate limited, "
            f"rescheduling in {rate_limit_delay}s"
        )
        raise self.retry(
            exc=SpotifyRateLimitError(
                f"Rate limited for {rate_limit_delay}s", rate_limit_delay
            ),
            countdown=rate_limit_delay,
            max_retries=2,
        )

    task_history = None
    try:
        # Use the Celery task ID if no task_id is provided
        if task_id is None:
            task_id = self.request.id

        playlist_url = sanitize_and_strip_url(playlist_url)

        # Extract playlist ID from URL for task history
        playlist_id = (
            playlist_url.split(":")[-1] if ":" in playlist_url else playlist_url
        )

        # Create task history record (always create, even without Celery context)
        task_history = create_task_history(
            task_id=task_id,
            task_type="DOWNLOAD",
            entity_id=playlist_id,
            entity_type="PLAYLIST",
            task_name="download_playlist",
        )

        # Check authentication before proceeding
        require_download_capability(task_history)

        update_task_progress(
            task_history, 0.0, f"Starting playlist download: {playlist_url}"
        )

        if check_task_cancellation(task_history):
            logger.info(f"Playlist download cancelled: {playlist_url}")
            return

        # Fetch tracks from Spotify via spotipy
        from downloader.downloader import SpotifyPlaylistClient

        client = SpotifyPlaylistClient.create()
        if not client.is_available():
            raise RuntimeError("Spotify OAuth not available for playlist sync")

        update_task_progress(
            task_history, 25.0, "Fetching playlist tracks from Spotify"
        )

        # Extract playlist ID
        sp_playlist_id = None
        if "spotify:playlist:" in playlist_url:
            sp_playlist_id = playlist_url.split("spotify:playlist:", 1)[1]
        elif "/playlist/" in playlist_url:
            sp_playlist_id = playlist_url.split("/playlist/", 1)[1].split("?")[0]

        if not sp_playlist_id:
            raise ValueError(f"Could not extract playlist ID from: {playlist_url}")

        if is_task_cancelled(task_history.task_id):
            logger.info(f"Playlist download cancelled: {playlist_url}")
            return

        playlist_data = client.get_playlist(sp_playlist_id)
        raw_tracks = playlist_data.get("tracks", {}).get("items", [])

        update_task_progress(
            task_history,
            50.0,
            f"Processing {len(raw_tracks)} tracks from playlist",
        )

        from .maintenance import _download_deezer_songs_via_fallback

        songs_to_download: list[Song] = []
        ordered_songs = []
        for item in raw_tracks:
            if is_task_cancelled(task_history.task_id):
                logger.info(f"Playlist download cancelled: {playlist_url}")
                return

            track = item.get("track")
            if not track or track.get("is_local"):
                continue

            song = _match_or_create_song_from_spotify_track(track, tracking_tier)
            if song:
                ordered_songs.append(song)
                if not song.downloaded:
                    songs_to_download.append(song)

        if songs_to_download:
            if is_task_cancelled(task_history.task_id):
                logger.info(f"Playlist download cancelled: {playlist_url}")
                return
            update_task_progress(
                task_history,
                60.0,
                f"Downloading {len(songs_to_download)} tracks via fallback providers",
            )
            downloaded, failed = _download_deezer_songs_via_fallback(
                songs_to_download, task_history=task_history
            )
            logger.info(f"Playlist download: {downloaded} downloaded, {failed} failed")

        # Store snapshot_id for change detection
        snapshot_id = playlist_data.get("snapshot_id")
        from ..models import TrackedPlaylist

        tp = TrackedPlaylist.objects.filter(url__contains=sp_playlist_id).first()
        if tp:
            if snapshot_id:
                tp.snapshot_id = snapshot_id
                tp.save(update_fields=["snapshot_id"])

            # Update PlaylistSong records and generate M3U
            from .playlist import _generate_m3u_if_enabled, _update_playlist_songs

            _update_playlist_songs(tp, ordered_songs)
            _generate_m3u_if_enabled(tp)

        complete_task(task_history, success=True)

    except (SpotifyRateLimitError, CeleryRetry):
        raise
    except Exception as e:
        if task_history:
            complete_task(task_history, success=False, error_message=str(e))
        raise


@celery_app.task(
    bind=True, name="library_manager.tasks.download_extra_album_types_for_artist"
)
def download_extra_album_types_for_artist(
    self: Any, artist_id: int, task_id: Optional[str] = None
) -> None:
    # pylint: disable=too-many-branches,too-many-statements
    from .maintenance import DownloadDeferred

    # Check authentication before proceeding with any DB queries
    require_download_capability()

    try:
        artist = Artist.objects.get(id=artist_id)
    except Artist.DoesNotExist:
        logger.warning(f"Artist with ID {artist_id} does not exist. Skipping task.")
        return

    missing_albums = Album.objects.filter(
        artist=artist,
        downloaded=False,
        wanted=True,
        album_group__in=get_album_groups_to_ignore(),
    ).exclude(unavailable=True)
    logger.info(
        f"extra album missing albums search for artist {artist.id} "
        f"found {missing_albums.count()}"
    )

    if missing_albums.count() == 0:
        logger.info(
            f"extra album missing albums search for artist {artist.id} "
            f"is skipping since there are none missing"
        )
        artist.last_downloaded_at = Now()
        artist.save()
        return

    task_history = None
    if task_id:
        task_history = TaskHistory.objects.filter(task_id=task_id).first()
    if not task_history:
        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=str(artist.id),
            entity_type="ARTIST",
        )

    try:
        albums_to_download = []
        for album in missing_albums.iterator():
            if _needs_deezer_resolution(album):
                try:
                    if not _resolve_and_assign_deezer_id(album):
                        album.increment_failed_count(AlbumFailureReason.TEMPORARY_ERROR)
                        logger.warning(
                            f"Extra album '{album.name}' not found on Deezer, skipping"
                        )
                        continue
                except _AlbumMerged:
                    continue
            albums_to_download.append(album)

        if albums_to_download:
            logger.info(
                f"Downloading {len(albums_to_download)} extra albums "
                f"for artist {artist.name}"
            )
            for dl_album in albums_to_download:
                try:
                    _download_deezer_album(dl_album, task_history)
                except _AlbumMerged:
                    pass
                except (TaskCancelledException, DownloadDeferred):
                    raise
                except Exception as e:
                    logger.error(
                        f"Failed to download extra album '{dl_album.name}': {e}"
                    )

        artist.last_downloaded_at = Now()
        artist.save()
        complete_task(task_history, success=True)
    except TaskCancelledException:
        pass
    except CeleryRetry:
        raise
    except DownloadDeferred as deferred:
        _retry_when_rate_limited(self, deferred, task_history)
    except Exception as e:
        logger.error(f"Error downloading extra album types for artist {artist_id}: {e}")
        if task_history:
            complete_task(task_history, success=False, error_message=str(e))
        raise


@celery_app.task(bind=True, name="library_manager.tasks.download_album_by_spotify_id")
def download_album_by_spotify_id(self: Any, spotify_album_id: str) -> None:
    """Download an album by its Spotify ID (not database ID).

    Looks up the album in the database and resolves to Deezer if needed.
    """
    from .maintenance import DownloadDeferred

    task_history = None
    try:
        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=spotify_album_id,
            entity_type="ALBUM",
        )
        update_task_progress(
            task_history, 0.0, f"Starting download for album {spotify_album_id}"
        )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for album {spotify_album_id}")
            return

        album = Album.objects.filter(spotify_gid=spotify_album_id).first()
        if not album:
            raise ValueError(
                f"Album with Spotify ID {spotify_album_id} not in database — "
                f"import via Deezer URL instead"
            )

        if not album.wanted:
            album.wanted = True
            album.save()

        if _needs_deezer_resolution(album):
            if not _resolve_and_assign_deezer_id(album):
                album.increment_failed_count(AlbumFailureReason.TEMPORARY_ERROR)
                raise ValueError(f"Album '{album.name}' not found on Deezer")

        update_task_progress(task_history, 50.0, f"Downloading album: {album.name}")

        _download_deezer_album(album, task_history)

        complete_task(task_history, success=True)
        logger.info(f"Successfully downloaded album: {album.name}")

    except _AlbumMerged as e:
        if task_history:
            complete_task(
                task_history,
                success=True,
                error_message=f"Merged duplicate into album id={e.target.id}",
            )
    except CeleryRetry:
        raise
    except TaskCancelledException:
        pass
    except DownloadDeferred as deferred:
        _retry_when_rate_limited(self, deferred, task_history)
    except ValueError as e:
        error_msg = f"{_content_unavailable_prefix(str(e))}{str(e)}"
        logger.warning(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
    except Exception as e:
        error_msg = f"Error downloading album: {str(e)}"
        logger.error(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
        raise


@celery_app.task(bind=True, name="library_manager.tasks.download_album_by_deezer_id")
def download_album_by_deezer_id(self: Any, deezer_album_id: int) -> None:
    """Download an album by its Deezer ID (not database ID).

    Fetches album metadata from Deezer if needed, creates/gets the album
    in the database, and downloads via fallback providers.
    """
    from .maintenance import DownloadDeferred

    task_history = None
    try:
        from src.providers.deezer import DeezerMetadataProvider

        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=str(deezer_album_id),
            entity_type="ALBUM",
        )
        update_task_progress(
            task_history, 0.0, f"Starting download for Deezer album {deezer_album_id}"
        )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for Deezer album {deezer_album_id}")
            return

        album = Album.objects.filter(deezer_id=deezer_album_id).first()

        if not album:
            update_task_progress(
                task_history, 25.0, "Fetching album metadata from Deezer"
            )

            provider = DeezerMetadataProvider()
            try:
                album_data = provider.get_album(deezer_album_id, raise_errors=True)
            except Exception as exc:
                deferral = _deezer_outage_deferral(exc)
                if deferral is not None:
                    raise deferral from exc
                raise
            if not album_data:
                raise ValueError(f"Album {deezer_album_id} not found on Deezer")

            if not album_data.artist_deezer_id:
                raise ValueError(
                    f"Album {deezer_album_id} has no artist data on Deezer"
                )

            artist = find_artist(DEEZER, album_data.artist_deezer_id)
            if artist is None:
                artist, _ = Artist.objects.get_or_create(
                    deezer_id=album_data.artist_deezer_id,
                    defaults={"name": album_data.artist_name or "Unknown Artist"},
                )

            album = Album.objects.create(
                name=album_data.name,
                deezer_id=deezer_album_id,
                artist=artist,
                spotify_uri="",
                total_tracks=album_data.total_tracks or 0,
                album_type=album_data.album_type,
                album_group=album_data.album_type or "",
                wanted=True,
            )
            logger.info(f"Created album: {album.name}")

        if not album.wanted:
            album.wanted = True
            album.save()

        update_task_progress(task_history, 50.0, f"Downloading album: {album.name}")

        dl_count, fail_count = _download_deezer_album(album, task_history)
        total = dl_count + fail_count
        if fail_count > 0:
            # Zero downloads from provider failures are temporary, not a
            # catalog verdict; never attach "Content unavailable:" here.
            prefix = ""
            msg = f"{prefix}Downloaded {dl_count}/{total} tracks"
            complete_task(task_history, success=False, error_message=msg)
            logger.warning(f"Partial failure for album {album.name}: {msg}")
            return

        complete_task(task_history, success=True)
        logger.info(f"Successfully downloaded Deezer album: {album.name}")

    except _AlbumMerged as e:
        if task_history:
            complete_task(
                task_history,
                success=True,
                error_message=f"Merged duplicate into album id={e.target.id}",
            )
    except TaskCancelledException:
        pass
    except CeleryRetry:
        raise
    except DownloadDeferred as deferred:
        _retry_when_rate_limited(self, deferred, task_history)
    except Exception as e:
        error_msg = f"Error downloading Deezer album {deezer_album_id}: {str(e)}"
        logger.error(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
        raise


def _spotify_priority(interactive: bool) -> Priority:
    """Spotify gate priority for a single-song task.

    Only the user-facing enqueue paths pass ``interactive=True``. The Celery
    priority is not a usable signal: playlist syncs and repair commands queue
    at the same priority as a user's click. Everything else is background work
    and runs as BULK.
    """
    return Priority.INTERACTIVE if interactive else Priority.BULK


# Longest a single rate-limit wait may be. A longer provider ban is retried in
# slices, each of which re-checks the limit, instead of parking the task.
MAX_RETRY_COUNTDOWN_SECONDS = 15 * 60
_MIN_RETRY_COUNTDOWN_SECONDS = 30


def _retry_when_rate_limited(
    task: Any, exc: BaseException, task_history: Optional[TaskHistory] = None
) -> NoReturn:
    """Reschedule a single-song task after a provider rate limit.

    The song is untouched (no failure counted). The history row stays RUNNING
    for the retry to adopt, and its heartbeat is refreshed so the stuck-task
    cleanup does not fail it while the task waits.
    """
    retry_after = min(
        max(
            int(getattr(exc, "retry_after_seconds", 0) or 0),
            _MIN_RETRY_COUNTDOWN_SECONDS,
        ),
        MAX_RETRY_COUNTDOWN_SECONDS,
    )
    if task_history is not None:
        update_task_progress(
            task_history,
            task_history.progress_percentage,
            f"Provider rate limit; retrying in {retry_after}s",
        )
    raise task.retry(exc=exc, countdown=retry_after, max_retries=3)


@celery_app.task(bind=True, name="library_manager.tasks.download_track_by_spotify_gid")
def download_track_by_spotify_gid(
    self: Any, track_gid: str, interactive: bool = False
) -> None:
    """Download a single track by its Spotify GID.

    Looks up the Song in the database, resolves to Deezer if possible,
    then downloads via FallbackDownloader. ``interactive`` marks a
    user-initiated request, whose Spotify lookups use the interactive priority.
    """
    task_history = None
    try:
        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=track_gid,
            entity_type="TRACK",
        )
        update_task_progress(
            task_history, 0.0, f"Starting download for track {track_gid}"
        )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for track {track_gid}")
            return

        from .. import helpers

        song = Song.objects.filter(gid=track_gid).first()
        if not song:
            raise ValueError(f"No song in database with Spotify GID {track_gid}")

        if song.deezer_id:
            helpers.enqueue_download_deezer_track(
                song.id,
                priority=TaskPriority.TRACK_DOWNLOAD,
                interactive=interactive,
            )
            complete_task(task_history, success=True)
            return

        # Try to resolve to Deezer before downloading
        from .maintenance import _try_resolve_to_deezer

        _try_resolve_to_deezer(song)

        if song.deezer_id:
            helpers.enqueue_download_deezer_track(
                song.id,
                priority=TaskPriority.TRACK_DOWNLOAD,
                interactive=interactive,
            )
            complete_task(task_history, success=True)
            return

        # Fall back to FallbackDownloader with Song model fields
        from .maintenance import DownloadDeferred, _download_deezer_songs_via_fallback

        update_task_progress(task_history, 25.0, f"Downloading track: {song.name}")
        try:
            downloaded, failed = _download_deezer_songs_via_fallback(
                [song],
                task_history=task_history,
                spotify_priority=_spotify_priority(interactive),
            )
        except DownloadDeferred as deferred:
            _retry_when_rate_limited(self, deferred, task_history)
        if downloaded > 0:
            complete_task(task_history, success=True)
        else:
            complete_task(task_history, success=False, error_message="Download failed")

    except CeleryRetry:
        raise
    except TaskCancelledException:
        pass
    except ValueError as e:
        error_msg = f"{_content_unavailable_prefix(str(e))}{str(e)}"
        logger.warning(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
    except Exception as e:
        error_msg = f"Error downloading track: {str(e)}"
        logger.error(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
        raise


# Keep old name as alias for backwards compatibility with queued tasks
download_single_track = download_track_by_spotify_gid


@celery_app.task(bind=True, name="library_manager.tasks.download_deezer_track")
def download_deezer_track(self: Any, song_id: int, interactive: bool = False) -> None:
    """Download a single track by Song database ID using FallbackDownloader.

    Used for songs sourced from Deezer that don't have a Spotify URI.
    Fetches metadata from Deezer API and downloads via YouTube/Tidal/Qobuz.
    ``interactive`` marks a user-initiated request, whose Spotify lookups use
    the interactive priority.
    """
    from downloader.providers.fallback import FallbackDownloader

    task_history = None
    try:
        song = Song.objects.select_related("primary_artist", "album").get(id=song_id)

        task_history = create_task_history(
            task_id=self.request.id,
            task_type="DOWNLOAD",
            entity_id=str(song_id),
            entity_type="TRACK",
        )
        update_task_progress(
            task_history, 0.0, f"Starting Deezer download for: {song.name}"
        )

        if not song.deezer_id and not song.youtube_id:
            raise ValueError(
                f"Song {song_id} ({song.name}) has no deezer_id or youtube_id"
            )

        require_download_capability(task_history)

        if check_task_cancellation(task_history):
            logger.info(f"Task cancelled for song {song_id}")
            return

        from .maintenance import _is_rate_limit_error, _single_song_metadata

        try:
            metadata = _single_song_metadata(song, _spotify_priority(interactive))
        except Exception as exc:
            if _is_rate_limit_error(exc):
                _retry_when_rate_limited(self, exc, task_history)
            raise

        update_task_progress(
            task_history, 25.0, f"Downloading: {song.name} via fallback providers"
        )

        downloader = FallbackDownloader(
            provider_order=_get_fallback_order(),
        )

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            raise_if_cancelled(task_history, force_refresh=True)

            def _check_sync() -> None:
                raise_if_cancelled(task_history, force_refresh=True)

            async def _check_cancelled() -> None:
                await loop.run_in_executor(None, _check_sync)

            rejected = _rejected_ids(song)
            result = loop.run_until_complete(
                downloader.download_track(
                    metadata,
                    rejected_track_ids=rejected,
                    cancellation_check=_check_cancelled,
                )
            )
        finally:
            try:
                loop.run_until_complete(downloader.close())
            finally:
                loop.close()

        if result.success and result.file_path:
            if is_task_cancelled(task_history.task_id, force_refresh=True):
                try:
                    result.file_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise TaskCancelledException()
            dl_provider = FALLBACK_PROVIDER_MAP.get(
                result.provider_used or "", DownloadProviderEnum.UNKNOWN
            )
            song.mark_downloaded(
                bitrate=256,
                file_path=str(result.file_path),
                provider=dl_provider,
            )
            _finalize_provider_diagnostics(
                song,
                result,
                task_history=task_history,
                source_duration_ms=metadata.duration_ms,
            )
            complete_task(task_history, success=True)
            logger.info(f"Downloaded '{song.name}' via {result.provider_used}")
            # Regenerate M3U for any playlists containing this song
            try:
                from downloader.m3u_writer import regenerate_m3u_for_song

                regenerate_m3u_for_song(song.id)
            except Exception as m3u_err:
                logger.debug(f"M3U regen failed (non-fatal): {m3u_err}")
        else:
            song.increment_failed_count()
            song.save()
            _finalize_provider_diagnostics(song, result, task_history=task_history)
            error_msg = (
                f"Failed to download '{song.name}' (song_id={song.id}): "
                f"{sanitize_provider_detail(result.error_message)}"
            )
            logger.warning(error_msg)
            complete_task(task_history, success=False, error_message=error_msg)

    except CeleryRetry:
        raise
    except Exception as e:
        error_msg = f"Error downloading Deezer track {song_id}: {str(e)}"
        logger.error(error_msg)
        if task_history:
            complete_task(task_history, success=False, error_message=error_msg)
        raise
