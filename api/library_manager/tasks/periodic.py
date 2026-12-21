"""Periodic tasks for the Tunestash."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional, Set  # noqa: E402

from django.db.models import Case, Exists, IntegerField, OuterRef, Value, When
from django.utils import timezone

from celery_app import app as celery_app

from src.providers.deezer_pacer import DeezerRateLimited

from .. import helpers
from ..helpers import generate_task_id, is_task_pending_or_running
from ..models import (
    Album,
    Artist,
    PlaylistStatus,
    Song,
    TaskHistory,
    TrackedPlaylist,
    TrackingTier,
    get_album_groups_to_ignore,
    get_album_types_to_download,
)
from .core import extract_deezer_playlist_id as _extract_deezer_playlist_id
from .core import logger, normalize_name
from .download import download_single_album

if TYPE_CHECKING:
    from src.providers.deezer import DeezerMetadataProvider

# Rate limiting: delay between Spotify API calls (in seconds)
_API_CALL_DELAY_SECONDS = 1.0

# Max albums to backfill metadata for per run (to avoid API quota issues)
_MAX_METADATA_BACKFILL_PER_RUN = 20

# Deezer-based sync constants
_DEEZER_ARTIST_CHECK_BATCH_SIZE = 50
_DEEZER_ALBUMS_TO_CHECK = 20
_MAX_PENDING_ARTIST_SYNCS = 100
# Spread the full fetches a sync run queues so they do not all start at :00
# alongside the run's own listing calls.
_ARTIST_FETCH_STAGGER_SECONDS = 5


def backfill_album_metadata(limit: int = _MAX_METADATA_BACKFILL_PER_RUN) -> int:
    """Backfill metadata for albums with album_type=None using Deezer API.

    Returns the number of albums updated.
    """
    from src.providers.deezer import DeezerMetadataProvider

    albums_needing_metadata = Album.objects.filter(
        artist__tracking_tier__gte=1,
        downloaded=False,
        wanted=True,
        album_type__isnull=True,
        deezer_id__isnull=False,
    ).order_by("id")[:limit]

    if not albums_needing_metadata.exists():
        return 0

    provider = DeezerMetadataProvider()
    updated_count = 0

    for album in albums_needing_metadata:
        try:
            album_data = provider.get_album(album.deezer_id)
            if album_data:
                update_fields: list[str] = []
                if album_data.album_type:
                    album.album_type = album_data.album_type
                    update_fields.append("album_type")
                if album_data.album_group:
                    album.album_group = album_data.album_group
                    update_fields.append("album_group")
                elif album_data.album_type:
                    album.album_group = album_data.album_type
                    update_fields.append("album_group")
                if update_fields:
                    album.save(update_fields=update_fields)
                    updated_count += 1
        except DeezerRateLimited:
            # Every remaining album would hit the same limit; the next run
            # picks them up.
            logger.warning("Deezer rate limited album metadata backfill; stopping")
            break
        except Exception as e:
            logger.warning(
                f"Failed to backfill metadata for album {album.name} "
                f"(deezer_id={album.deezer_id}): {e}"
            )

    if updated_count > 0:
        logger.info(f"Backfilled metadata for {updated_count} album(s) via Deezer")

    return updated_count


def get_albums_with_pending_tasks() -> Set[str]:
    """Get set of album entity_ids (DB IDs) that have pending/running download tasks."""
    return set(
        TaskHistory.objects.filter(
            entity_type="ALBUM",
            type="DOWNLOAD",
            status__in=["PENDING", "RUNNING"],
        ).values_list("entity_id", flat=True)
    )


@celery_app.task(
    bind=True, name="library_manager.tasks.sync_tracked_playlists"
)  # Scheduled via Celery Beat
def sync_tracked_playlists(self: Any, task_id: Optional[str] = None) -> None:
    all_enabled_playlists = TrackedPlaylist.objects.filter(
        status=PlaylistStatus.ACTIVE,
    ).order_by("last_synced_at", "id")

    # Split by provider
    spotify_playlists = [p for p in all_enabled_playlists if p.provider != "deezer"]
    deezer_playlists = [p for p in all_enabled_playlists if p.provider == "deezer"]

    # --- Spotify playlists ---
    if spotify_playlists:
        from ..models import SpotifyRateLimitState

        rate_status = SpotifyRateLimitState.get_status()
        if rate_status["is_rate_limited"]:
            seconds_remaining = rate_status.get("seconds_until_clear", 0) or 0
            logger.info(
                f"Skipping Spotify playlist sync - rate limited for {seconds_remaining}s"
            )
        else:
            playlists_to_sync = _filter_changed_playlists(spotify_playlists)
            if playlists_to_sync:
                logger.info(
                    f"Queueing {len(playlists_to_sync)} Spotify playlists for sync "
                    f"(skipped {len(spotify_playlists) - len(playlists_to_sync)} unchanged)"
                )
                helpers.enqueue_playlists(playlists_to_sync, priority=None)
            else:
                logger.info("All Spotify playlists unchanged, nothing to sync")

    # --- Deezer playlists ---
    if deezer_playlists:
        deezer_to_sync = _filter_changed_deezer_playlists(deezer_playlists)
        if deezer_to_sync:
            from .core import TaskPriority

            logger.info(
                f"Queueing {len(deezer_to_sync)} Deezer playlists for sync "
                f"(skipped {len(deezer_playlists) - len(deezer_to_sync)} unchanged)"
            )
            for playlist in deezer_to_sync:
                helpers.enqueue_sync_deezer_playlist(
                    playlist.pk, priority=TaskPriority.PLAYLIST_DOWNLOAD
                )
        else:
            logger.info("All Deezer playlists unchanged, nothing to sync")

    if not spotify_playlists and not deezer_playlists:
        logger.info("No active playlists to sync")


def _filter_changed_playlists(
    playlists: list[TrackedPlaylist],
) -> list[TrackedPlaylist]:
    """Filter playlists to only those that have changed since last sync.

    Uses Spotify's snapshot_id to efficiently detect changes without fetching
    full playlist data. Playlists without a stored snapshot_id are always included.

    Args:
        playlists: List of playlists to check

    Returns:
        List of playlists that need syncing (changed or never synced)
    """
    from downloader.downloader import SpotifyPlaylistClient

    if not playlists:
        return []

    client = SpotifyPlaylistClient.create()
    if not client.is_available():
        logger.info("Spotify OAuth not available, skipping playlist change detection")
        return list(playlists)

    # Separate playlists that need snapshot_id check vs. those that must sync
    playlists_to_check = []
    playlists_to_sync = []

    for playlist in playlists:
        # Always sync if no snapshot_id or never synced
        if not playlist.snapshot_id or not playlist.last_synced_at:
            playlists_to_sync.append(playlist)
        else:
            playlists_to_check.append(playlist)

    if not playlists_to_check:
        return playlists_to_sync

    from ..models import SpotifyRateLimitState

    try:
        for playlist in playlists_to_check:
            playlist_id = None
            if "spotify:playlist:" in playlist.url:
                playlist_id = playlist.url.split("spotify:playlist:", 1)[1]
            elif "/playlist/" in playlist.url:
                playlist_id = playlist.url.split("/playlist/", 1)[1].split("?")[0]

            if not playlist_id:
                playlists_to_sync.append(playlist)
                continue

            delay = SpotifyRateLimitState.get_delay_seconds()
            if delay > 0:
                time.sleep(delay)

            current_snapshot = client.get_playlist_snapshot_id(playlist_id)

            SpotifyRateLimitState.record_call()

            if current_snapshot is None:
                playlists_to_sync.append(playlist)
            elif current_snapshot != playlist.snapshot_id:
                logger.info(f"Playlist '{playlist.name}' changed, queueing for sync")
                playlists_to_sync.append(playlist)
            else:
                logger.debug(f"Playlist '{playlist.name}' unchanged, skipping")

    except Exception as e:
        logger.warning(f"Error checking playlist snapshots: {e}, syncing all")
        playlists_to_sync.extend(playlists_to_check)

    return playlists_to_sync


def _filter_changed_deezer_playlists(
    playlists: list[TrackedPlaylist],
) -> list[TrackedPlaylist]:
    """Filter Deezer playlists to only those that have changed since last sync.

    Uses Deezer's checksum (stored in snapshot_id) to detect changes.
    Playlists synced within the last hour are skipped to avoid unnecessary API calls.
    """
    from datetime import timedelta

    from src.providers.deezer import DeezerMetadataProvider

    if not playlists:
        return []

    playlists_to_sync: list[TrackedPlaylist] = []
    one_hour_ago = timezone.now() - timedelta(hours=1)
    provider = DeezerMetadataProvider()

    for playlist in playlists:
        # Always sync if no snapshot_id or never synced
        if not playlist.snapshot_id or not playlist.last_synced_at:
            playlists_to_sync.append(playlist)
            continue

        # Skip recently synced playlists
        if playlist.last_synced_at > one_hour_ago:
            logger.debug(f"Deezer playlist '{playlist.name}' synced recently, skipping")
            continue

        # Extract Deezer playlist ID from URL
        deezer_pid = _extract_deezer_playlist_id(playlist.url)
        if not deezer_pid:
            playlists_to_sync.append(playlist)
            continue

        try:
            playlist_info = provider.get_playlist(deezer_pid)
            if playlist_info is None:
                playlists_to_sync.append(playlist)
            elif playlist_info.checksum != playlist.snapshot_id:
                logger.info(
                    f"Deezer playlist '{playlist.name}' changed, queueing for sync"
                )
                playlists_to_sync.append(playlist)
            else:
                logger.debug(f"Deezer playlist '{playlist.name}' unchanged, skipping")
        except Exception as e:
            logger.warning(
                f"Error checking Deezer playlist '{playlist.name}': {e}, "
                f"including for sync"
            )
            playlists_to_sync.append(playlist)

    return playlists_to_sync


@celery_app.task(
    bind=True, name="library_manager.tasks.queue_missing_albums_for_tracked_artists"
)  # Scheduled via Celery Beat - Every 30 minutes
def queue_missing_albums_for_tracked_artists(self: Any) -> None:
    """
    Periodically find tracked artists with missing music and queue downloads.

    Two-tier fill so FAVOURITE artists (tier=2) always get first dibs:
      Phase 1: fill up to max_downloads slots with FAVOURITE artist albums.
      Phase 2: fill any remaining download slots with TRACKED artist albums.

    Each phase scans the queryset in TWO directions per tier (newest-first
    AND oldest-first) to prevent queue starvation: with default ordering by
    -id, low-id albums never reach the top of the scan and were never
    attempted. The download budget is split: ``oldest_download_budget``
    slots are reserved for oldest-first queueing so old backlog drains
    steadily even when fresh releases keep arriving.

    Re-checks (albums where all songs are already downloaded) are queued
    freely without consuming the download budget.
    """
    max_downloads = 150
    # Reserve part of the budget for oldest-first scans so old backlog
    # doesn't get permanently starved by fresh releases.
    oldest_download_budget = 50
    newest_download_budget = max_downloads - oldest_download_budget
    max_scan_per_direction = 250

    has_unfinished_songs = Exists(
        Song.objects.filter(
            album=OuterRef("pk"),
            downloaded=False,
            unavailable=False,
        )
    )
    has_any_songs = Exists(Song.objects.filter(album=OuterRef("pk")))

    def _build_queryset(tracking_tier: int, oldest_first: bool) -> Any:
        """Build annotated queryset for a tracking tier in one direction."""
        ordering = (
            "download_priority",
            "failed_count",
            "id" if oldest_first else "-id",
        )
        return (
            Album.objects.filter(
                artist__tracking_tier=tracking_tier,
                downloaded=False,
                wanted=True,
                album_type__in=get_album_types_to_download(),
            )
            .exclude(album_group__in=get_album_groups_to_ignore())
            .exclude(unavailable=True)
            .annotate(
                needs_download=has_unfinished_songs,
                has_songs=has_any_songs,
                download_priority=Case(
                    When(has_songs=True, needs_download=False, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
            )
            .order_by(*ordering)[:max_scan_per_direction]
        )

    def _queue_albums(
        queryset: Any,
        pending_tasks: Set[str],
        queued_ids: set[int],
        download_budget: int,
    ) -> tuple[int, int, int]:
        """Queue albums, rechecks freely and downloads up to budget.

        ``queued_ids`` is shared across passes so an album surfaced in both
        the newest-first and oldest-first scans is only queued once.

        Returns (recheck_count, download_count, skipped_count).
        """
        rechecks = 0
        downloads = 0
        skipped = 0
        for album in queryset.iterator():
            if album.id in queued_ids:
                skipped += 1
                continue
            if str(album.id) in pending_tasks:
                skipped += 1
                continue
            if not album.is_ready_for_retry():
                skipped += 1
                continue

            is_recheck = album.has_songs and not album.needs_download
            if not is_recheck and downloads >= download_budget:
                continue

            try:
                from ..helpers import enqueue_deduped, generate_task_id

                # Deduped by claim so a backlogged downloads queue is not
                # re-flooded with the same album on every beat run.
                published = enqueue_deduped(
                    download_single_album,
                    task_id=generate_task_id(
                        "library_manager.tasks.download_single_album", album.id
                    ),
                    args=[album.id],
                    task_type="DOWNLOAD",
                    entity_type="ALBUM",
                    entity_id=str(album.id),
                )
                queued_ids.add(album.id)
                if not published:
                    skipped += 1
                    continue
                if is_recheck:
                    rechecks += 1
                else:
                    downloads += 1
            except Exception as e:
                logger.warning(f"Failed to queue album {album.name} ({album.id}): {e}")
        return rechecks, downloads, skipped

    try:
        logger.info("Starting periodic queue of missing albums for tracked artists")

        albums_with_pending_tasks = get_albums_with_pending_tasks()
        if albums_with_pending_tasks:
            logger.info(
                f"Found {len(albums_with_pending_tasks)} albums with pending/running tasks, will skip"
            )

        queued_ids: set[int] = set()

        # Phase 1a: FAVOURITE newest-first
        fav_n_recheck, fav_n_dl, fav_n_skip = _queue_albums(
            _build_queryset(TrackingTier.FAVOURITE, oldest_first=False),
            albums_with_pending_tasks,
            queued_ids,
            newest_download_budget,
        )
        # Phase 1b: FAVOURITE oldest-first
        fav_o_recheck, fav_o_dl, fav_o_skip = _queue_albums(
            _build_queryset(TrackingTier.FAVOURITE, oldest_first=True),
            albums_with_pending_tasks,
            queued_ids,
            oldest_download_budget,
        )

        # Phase 2a: TRACKED newest-first, remaining newest budget
        newest_remaining = max(newest_download_budget - fav_n_dl, 0)
        tr_n_recheck, tr_n_dl, tr_n_skip = _queue_albums(
            _build_queryset(TrackingTier.TRACKED, oldest_first=False),
            albums_with_pending_tasks,
            queued_ids,
            newest_remaining,
        )
        # Phase 2b: TRACKED oldest-first, remaining oldest budget
        oldest_remaining = max(oldest_download_budget - fav_o_dl, 0)
        tr_o_recheck, tr_o_dl, tr_o_skip = _queue_albums(
            _build_queryset(TrackingTier.TRACKED, oldest_first=True),
            albums_with_pending_tasks,
            queued_ids,
            oldest_remaining,
        )

        fav_rechecks = fav_n_recheck + fav_o_recheck
        fav_downloads = fav_n_dl + fav_o_dl
        tracked_rechecks = tr_n_recheck + tr_o_recheck
        tracked_downloads = tr_n_dl + tr_o_dl

        total_rechecks = fav_rechecks + tracked_rechecks
        total_downloads = fav_downloads + tracked_downloads
        total_queued = total_rechecks + total_downloads
        total_skipped = fav_n_skip + fav_o_skip + tr_n_skip + tr_o_skip

        if total_queued > 0:
            logger.info(
                "Queued %d albums (%d rechecks, %d downloads; "
                "%d favourite, %d tracked, %d newest, %d oldest, skipped %d)",
                total_queued,
                total_rechecks,
                total_downloads,
                fav_rechecks + fav_downloads,
                tracked_rechecks + tracked_downloads,
                fav_n_recheck + fav_n_dl + tr_n_recheck + tr_n_dl,
                fav_o_recheck + fav_o_dl + tr_o_recheck + tr_o_dl,
                total_skipped,
            )

        # Use remaining download capacity to backfill metadata
        remaining_capacity = max_downloads - total_downloads
        if remaining_capacity > 0:
            backfilled = backfill_album_metadata(limit=remaining_capacity)
            if backfilled == 0 and total_queued == 0:
                logger.info(
                    "No missing albums found for tracked artists to queue for download"
                )

    except Exception as e:
        logger.error(
            f"Error in queue_missing_albums_for_tracked_artists: {e}", exc_info=True
        )


_EVIDENCE_SONG_LIMIT = 25


def _artist_evidence(artist: Artist) -> tuple[frozenset[str], frozenset[int]]:
    """ISRCs of ``artist``'s songs, plus every song that is not independent of them.

    Songs sharing a file or provider track id with one of these are the same
    recording under another row and must never vouch for an identity.
    """
    from ..artist_credits import related_song_ids
    from ..release_ids import known_isrcs

    isrcs: set[str] = set()
    excluded: set[int] = set()
    for song in Song.objects.filter(primary_artist=artist).order_by("id")[
        :_EVIDENCE_SONG_LIMIT
    ]:
        isrcs |= known_isrcs(song)
        excluded |= related_song_ids(song.pk)
    return frozenset(isrcs), frozenset(excluded)


def _independent_isrc_link(artist: Artist, other: Artist) -> bool:
    """True if a different, independent song of ``other`` shares an ISRC with ``artist``."""
    from ..artist_credits import _linked_by_isrc

    isrcs, excluded = _artist_evidence(artist)
    return _linked_by_isrc(other, isrcs, excluded)


def _lookup_isrc(provider: DeezerMetadataProvider, isrc: str) -> Any:
    """ISRC lookup for linking: any failure is "no evidence" except a rate
    limit, which raises so the sync stops instead of marking the artist."""
    try:
        return provider.get_track_by_isrc(isrc, raise_errors=True)
    except DeezerRateLimited:
        raise
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _deezer_artist_confirmed_by_isrc(
    artist: Artist, deezer_id: int, provider: DeezerMetadataProvider
) -> bool:
    """Does Deezer attribute one of ``artist``'s own recordings to ``deezer_id``?

    A name search only proposes a candidate; this is the evidence. The Deezer
    track's lead artist must carry the proposed id and the same normalized name.
    """
    isrcs, _ = _artist_evidence(artist)
    normalized = normalize_name(artist.name)
    compact = normalized.replace(" ", "")
    for isrc in sorted(isrcs)[:4]:
        found = _lookup_isrc(provider, isrc)
        if not found or found.artist_deezer_id != deezer_id:
            continue
        norm = normalize_name(found.artist_name or "")
        if norm == normalized or norm.replace(" ", "") == compact:
            return True
    return False


def _resolve_artist_via_isrc(
    artist: Artist, provider: DeezerMetadataProvider
) -> int | None:
    """Resolve an artist's Deezer ID by looking up their songs' ISRCs.

    Uses a quorum approach: look up 2 songs first. If both agree on
    the same Deezer artist ID, return it. If they disagree, look up 2
    more and pick the most common result.

    Only counts votes where the Deezer track's primary artist name matches
    the artist we're resolving — this prevents featured/contributing artists
    from being misidentified as the primary artist of a collaboration.

    Returns a deezer artist ID, or None if not enough data.
    """
    from ..models import Song

    songs_with_isrc = (
        Song.objects.filter(primary_artist=artist, isrc__isnull=False)
        .exclude(isrc="")
        .values_list("isrc", flat=True)[:4]
    )

    isrcs = list(songs_with_isrc)
    if not isrcs:
        return None

    normalized_artist = normalize_name(artist.name)
    compact_artist = normalized_artist.replace(" ", "")
    votes: list[int] = []

    def _name_matches(deezer_name: str) -> bool:
        """Check if the Deezer artist name matches our local artist.

        Exact normalized match is preferred. If that fails, a whitespace-
        insensitive match is accepted because the ISRC evidence provides
        the track-level validation (e.g. "Sound Breakers" vs "Soundbreakers").
        """
        norm = normalize_name(deezer_name)
        if norm == normalized_artist:
            return True
        return norm.replace(" ", "") == compact_artist

    # First pass: check 2 ISRCs
    for isrc in isrcs[:2]:
        result = _lookup_isrc(provider, isrc)
        if result and result.artist_deezer_id:
            if _name_matches(result.artist_name or ""):
                votes.append(result.artist_deezer_id)

    if not votes:
        return None

    # If both agree, we're done
    if len(votes) >= 2 and votes[0] == votes[1]:
        return votes[0]

    # Disagreement or only 1 result — check remaining ISRCs
    for isrc in isrcs[2:]:
        result = _lookup_isrc(provider, isrc)
        if result and result.artist_deezer_id:
            if _name_matches(result.artist_name or ""):
                votes.append(result.artist_deezer_id)

    if not votes:
        return None

    # Pick the most common deezer artist ID
    from collections import Counter

    counts = Counter(votes)
    winner, winner_count = counts.most_common(1)[0]

    # Require at least 2 votes for the winner (quorum)
    if winner_count < 2:
        logger.debug(
            f"ISRC lookup for '{artist.name}': no quorum " f"(votes: {dict(counts)})"
        )
        return None

    return winner


def _assign_deezer_id_to_artist(
    artist: Artist, deezer_id: int, method: str
) -> Artist | None:
    """Give ``artist`` the Deezer id it was resolved for; never move it by name.

    If another row already owns the id, the two rows are merged only when their
    names match *and* an independent song of the owner shares an ISRC with the
    artist's recordings. Name equality alone is not identity: distinct artists
    share names. Without that evidence the id stays where it is and the
    artist is left unlinked. Returns the linked Artist or None.
    """
    from ..artist_credits import _attach_id

    existing = Artist.objects.filter(deezer_id=deezer_id).first()
    if existing is not None and existing.pk == artist.pk:
        return artist
    if existing is not None:
        norm_a = normalize_name(artist.name)
        norm_b = normalize_name(existing.name)
        names_match = norm_a == norm_b or norm_a.replace(" ", "") == norm_b.replace(
            " ", ""
        )
        if not names_match or not _independent_isrc_link(artist, existing):
            logger.warning(
                "Not merging '%s' (id=%d) into '%s' (id=%d) for deezer_id %s via "
                "%s: no independent ISRC evidence (names match: %s)",
                artist.name,
                artist.id,
                existing.name,
                existing.id,
                deezer_id,
                method,
                names_match,
            )
            return None

        from library_manager.management.commands.merge_duplicate_artists import (
            _merge_artist,
        )

        try:
            stats = _merge_artist(source=artist, target=existing, stdout=None)
            logger.info(
                "Merged '%s' (id=%d) into '%s' (id=%d) via %s: "
                "%d songs, %d albums moved",
                artist.name,
                artist.id,
                existing.name,
                existing.id,
                method,
                stats["songs_moved"],
                stats["albums_moved"] + stats["albums_merged"],
            )
            return existing
        except Exception:
            logger.exception(
                "Failed to merge '%s' (id=%d) into '%s' (id=%d)",
                artist.name,
                artist.id,
                existing.name,
                existing.id,
            )
            return None

    if not _attach_id(artist, "deezer_id", deezer_id):
        logger.info(
            "Deezer ID %s or artist id=%d changed concurrently; not linked",
            deezer_id,
            artist.id,
        )
        return None
    artist.refresh_from_db(fields=["deezer_id"])
    logger.info(f"Linked '{artist.name}' to Deezer ID {deezer_id} via {method}")
    return artist


def _try_link_artist_to_deezer(
    artist: Artist, provider: DeezerMetadataProvider
) -> Artist | None:
    """Try to link an artist to their Deezer ID.

    Resolution order:
    1. ISRC reverse-lookup (quorum of 2+ songs agreeing on same artist)
    2. Name search, which only proposes a candidate: it is accepted only when
       Deezer attributes one of the artist's own ISRCs to that id.

    The id is only ever written to ``artist`` itself; a same-name row is never
    chosen in its place.

    Returns the Artist that was linked, or None if no match found.
    """
    isrc_result = _resolve_artist_via_isrc(artist, provider)
    if isrc_result:
        return _assign_deezer_id_to_artist(artist, isrc_result, "ISRC")

    results = provider.search_artists(artist.name, limit=3)
    normalized = normalize_name(artist.name)
    compact = normalized.replace(" ", "")
    match = next(
        (
            r
            for r in results
            if r.deezer_id
            and (
                normalize_name(r.name) == normalized
                or normalize_name(r.name).replace(" ", "") == compact
            )
        ),
        None,
    )
    if not match or not match.deezer_id:
        return None

    if not _deezer_artist_confirmed_by_isrc(artist, match.deezer_id, provider):
        logger.info(
            "Name search proposed Deezer ID %s for '%s' (id=%d) but no ISRC "
            "evidence confirms it; not linked",
            match.deezer_id,
            artist.name,
            artist.id,
        )
        return None

    return _assign_deezer_id_to_artist(artist, match.deezer_id, "name search + ISRC")


# Retry cadence for artists the evidence could not link to YouTube Music.
_YTMUSIC_LINK_RETRY = timedelta(days=7)


def _deezer_editorial_artist_ids() -> set[int]:
    """Tracked Deezer artists not yet linked: linked ones come from Explore,
    and an editorial hit would add a second row for the same release."""
    return set(
        Artist.objects.filter(
            tracking_tier__gte=1, deezer_id__isnull=False, youtube_id__isnull=True
        ).values_list("deezer_id", flat=True)
    )


@celery_app.task(
    bind=True, name="library_manager.tasks.sync_tracked_artists_metadata"
)  # Scheduled via Celery Beat — :00 syncs all tracked, :30 syncs favourites only
def sync_tracked_artists_metadata(
    self: Any, batch_size: int = _DEEZER_ARTIST_CHECK_BATCH_SIZE, sync_all: bool = True
) -> None:
    """
    Periodically sync metadata for tracked artists to discover new releases.

    Uses Deezer API to check for new albums. For each tracked artist:
    1. If no deezer_id: search Deezer by name and link if found
    2. Fetch recent albums from Deezer
    3. Compare against DB albums (by deezer_id or name match)
    4. Queue full Deezer sync for artists with new albums

    Deezer's generous rate limits (~10 req/s) allow checking many artists per run.
    """
    from django.db.models import Q

    from src.providers.deezer import DeezerMetadataProvider

    # Linked artists are checked on YouTube Music; the rest try to link and
    # otherwise keep the Deezer check while its public API lasts.
    _sync_tracked_artists_ytmusic(batch_size, sync_all)

    try:
        # Backpressure: check pending artist syncs
        pending_syncs = TaskHistory.objects.filter(
            task_id__startswith="library_manager.tasks.fetch_all_albums_for_artist",
            status__in=["PENDING", "RUNNING"],
        ).count()

        if pending_syncs >= _MAX_PENDING_ARTIST_SYNCS:
            logger.info(
                f"Skipping artist metadata sync - {pending_syncs} syncs already pending "
                f"(cap: {_MAX_PENDING_ARTIST_SYNCS})"
            )
            return

        if sync_all:
            artists_to_check = Artist.objects.filter(
                tracking_tier__gte=TrackingTier.TRACKED, youtube_id__isnull=True
            ).order_by("last_synced_at", "id")[:batch_size]
            tier_label = "all tracked"
        else:
            artists_to_check = Artist.objects.filter(
                tracking_tier=TrackingTier.FAVOURITE, youtube_id__isnull=True
            ).order_by("last_synced_at", "id")[:batch_size]
            tier_label = "favourites only"

        if not artists_to_check.exists():
            logger.info(f"No {tier_label} artists found to sync")
            return

        if sync_all:
            total_count = Artist.objects.filter(
                tracking_tier__gte=TrackingTier.TRACKED
            ).count()
        else:
            total_count = Artist.objects.filter(
                tracking_tier=TrackingTier.FAVOURITE
            ).count()
        logger.info(
            f"Starting Deezer-based artist metadata sync ({tier_label}): "
            f"checking {len(artists_to_check)} of {total_count} tracked artists"
        )

        provider = DeezerMetadataProvider()
        queued_count = 0
        skipped_unchanged = 0
        skipped_pending = 0
        linked_count = 0
        checked_count = 0

        from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

        from .ytmusic import try_link_artist_to_ytmusic

        link_cutoff = timezone.now() - _YTMUSIC_LINK_RETRY
        linking = True

        for artist in artists_to_check:
            # Generate deterministic task ID for deduplication
            task_id = generate_task_id(
                "library_manager.tasks.fetch_all_albums_for_artist", artist.id
            )

            is_pending, reason = is_task_pending_or_running(task_id)
            if is_pending:
                logger.debug(
                    f"[DEDUP] Skipping artist {artist.name}: "
                    f"task already queued ({reason})"
                )
                skipped_pending += 1
                continue

            if linking and (
                artist.ytmusic_link_attempted_at is None
                or artist.ytmusic_link_attempted_at < link_cutoff
            ):
                try:
                    if try_link_artist_to_ytmusic(artist):
                        # Checked on YouTube Music from the next run on.
                        linked_count += 1
                        continue
                except YouTubeMusicRateLimited:
                    # Further attempts would only extend the block.
                    linking = False

            # Link Deezer ID if missing (one-time per artist)
            if not artist.deezer_id:
                try:
                    linked_artist = _try_link_artist_to_deezer(artist, provider)
                    if not linked_artist:
                        artist.last_synced_at = timezone.now()
                        artist.save(update_fields=["last_synced_at"])
                        skipped_unchanged += 1
                        continue
                    linked_count += 1
                    # If a different artist got the deezer_id, skip this one
                    if linked_artist.id != artist.id:
                        artist.last_synced_at = timezone.now()
                        artist.save(update_fields=["last_synced_at"])
                        continue
                except DeezerRateLimited as e:
                    logger.warning(f"Deezer rate limited; stopping metadata sync: {e}")
                    break
                except Exception as e:
                    logger.warning(
                        f"Failed to search Deezer for artist '{artist.name}': {e}"
                    )
                    artist.last_synced_at = timezone.now()
                    artist.save(update_fields=["last_synced_at"])
                    skipped_unchanged += 1
                    continue

            checked_count += 1

            try:
                recent_albums = provider.get_artist_albums(
                    artist.deezer_id, limit=_DEEZER_ALBUMS_TO_CHECK
                )
            except DeezerRateLimited as e:
                # Leave this and the remaining artists unsynced so the next
                # run picks them up first; more calls now only extend the block.
                logger.warning(f"Deezer rate limited; stopping metadata sync: {e}")
                break
            except Exception as e:
                logger.debug(f"Failed to fetch Deezer albums for {artist.name}: {e}")
                continue

            if not recent_albums:
                artist.last_synced_at = timezone.now()
                artist.save(update_fields=["last_synced_at"])
                skipped_unchanged += 1
                continue

            # Check if any fetched albums are missing from our database
            deezer_album_ids = [
                a.deezer_id for a in recent_albums if a.deezer_id is not None
            ]
            album_names = [a.name for a in recent_albums]

            known_albums = Album.objects.filter(
                Q(artist=artist, deezer_id__in=deezer_album_ids)
                | Q(artist=artist, name__in=album_names)
            )
            known_deezer_ids = set(
                known_albums.filter(deezer_id__isnull=False).values_list(
                    "deezer_id", flat=True
                )
            )
            known_names = set(known_albums.values_list("name", flat=True))

            new_album_count = 0
            for album_data in recent_albums:
                is_known = (
                    album_data.deezer_id and album_data.deezer_id in known_deezer_ids
                ) or album_data.name in known_names
                if not is_known:
                    new_album_count += 1

            if new_album_count > 0:
                logger.info(
                    f"Artist '{artist.name}' has {new_album_count} new album(s), "
                    f"queueing Deezer sync"
                )
                try:
                    from .core import TaskPriority

                    if helpers.enqueue_fetch_all_albums_for_artist(
                        artist.id,
                        priority=TaskPriority.ARTIST_SYNC,
                        countdown=queued_count * _ARTIST_FETCH_STAGGER_SECONDS,
                    ):
                        queued_count += 1
                    else:
                        skipped_pending += 1
                except Exception as e:
                    logger.warning(
                        f"Failed to queue Deezer sync for artist {artist.name}: {e}"
                    )
            else:
                artist.last_synced_at = timezone.now()
                artist.save(update_fields=["last_synced_at"])
                skipped_unchanged += 1

        logger.info(
            f"Artist metadata sync complete ({tier_label}): "
            f"checked {checked_count} artists, "
            f"queued {queued_count} for Deezer sync, "
            f"linked {linked_count} new Deezer IDs, "
            f"skipped {skipped_unchanged} unchanged, "
            f"skipped {skipped_pending} with pending tasks"
        )

    except Exception as e:
        logger.error(f"Error in sync_tracked_artists_metadata: {e}", exc_info=True)


def _sync_tracked_artists_ytmusic(batch_size: int, sync_all: bool) -> None:
    """Check due tracked artists on YouTube Music; queue a fetch on news.

    An empty or failed discography read is not recorded as a check, so a
    parser or network failure is retried instead of hiding new releases.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    from .core import TaskPriority
    from .ytmusic import ytmusic_artists_due

    pending_syncs = TaskHistory.objects.filter(
        task_id__startswith="library_manager.tasks.fetch_all_albums_for_artist",
        status__in=["PENDING", "RUNNING"],
    ).count()
    if pending_syncs >= _MAX_PENDING_ARTIST_SYNCS:
        logger.info("Skipping YouTube Music artist scan - %d pending", pending_syncs)
        return

    provider = YouTubeMusicMetadataProvider(raise_errors=True)
    checked = queued = unchanged = 0
    for artist in list(ytmusic_artists_due(sync_all)[:batch_size]):
        task_id = generate_task_id(
            "library_manager.tasks.fetch_all_albums_for_artist", artist.id
        )
        if is_task_pending_or_running(task_id)[0]:
            continue
        try:
            recent = provider.get_artist_albums(
                artist.youtube_id, limit=_DEEZER_ALBUMS_TO_CHECK
            )
        except YouTubeMusicRateLimited as exc:
            logger.warning("YouTube Music rate limited; stopping scan: %s", exc)
            break
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("YouTube Music scan failed for %s: %s", artist.name, exc)
            continue
        if not recent:
            continue
        checked += 1

        local = Album.objects.filter(artist=artist)
        known_ids = set(
            local.filter(youtube_id__isnull=False).values_list("youtube_id", flat=True)
        )
        known_titles = {normalize_name(n) for n in local.values_list("name", flat=True)}
        unlinked_titles = {
            normalize_name(n)
            for n in local.filter(youtube_id__isnull=True).values_list(
                "name", flat=True
            )
        }
        news = [
            r
            for r in recent
            if r.youtube_id not in known_ids
            and (
                normalize_name(r.name) not in known_titles
                or normalize_name(r.name) in unlinked_titles
            )
        ]
        if news and helpers.enqueue_fetch_all_albums_for_artist(
            artist.id,
            priority=TaskPriority.ARTIST_SYNC,
            countdown=queued * _ARTIST_FETCH_STAGGER_SECONDS,
        ):
            queued += 1
            continue
        artist.last_synced_at = timezone.now()
        artist.save(update_fields=["last_synced_at"])
        unchanged += 1

    logger.info(
        "YouTube Music artist scan: checked %d, queued %d, unchanged %d",
        checked,
        queued,
        unchanged,
    )


def _scan_ytmusic_new_releases() -> None:
    """Create and queue Explore new releases by tracked artists.

    Explore is a short global list, so this only speeds up discovery; the
    per-artist scan remains the complete check.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    tracked = {
        a.youtube_id: a
        for a in Artist.objects.filter(
            tracking_tier__gte=TrackingTier.TRACKED, youtube_id__isnull=False
        )
    }
    if not tracked:
        logger.info("[NEW RELEASES] No tracked artists with YouTube Music ids")
        return
    try:
        releases = YouTubeMusicMetadataProvider(raise_errors=True).get_new_releases()
    except YouTubeMusicRateLimited as exc:
        logger.warning("[NEW RELEASES] YouTube Music rate limited: %s", exc)
        return
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("[NEW RELEASES] YouTube Music Explore failed: %s", exc)
        return

    queued = 0
    for release in releases:
        artist = tracked.get(release.artist_youtube_id or "")
        if artist is None or not release.youtube_id:
            continue
        if Album.objects.filter(youtube_id=release.youtube_id).exists():
            continue
        title = normalize_name(release.name)
        if any(
            normalize_name(n) == title
            for n in Album.objects.filter(artist=artist).values_list("name", flat=True)
        ):
            continue
        album = Album.objects.create(
            name=release.name,
            youtube_id=release.youtube_id,
            artist=artist,
            spotify_uri="",
            total_tracks=release.total_tracks or 0,
            album_type=release.album_type,
            album_group=release.album_group or release.album_type,
            wanted=True,
        )
        if helpers.enqueue_download_single_album(album.id):
            queued += 1
    logger.info(
        "[NEW RELEASES] YouTube Music Explore: %d releases, %d queued",
        len(releases),
        queued,
    )


@celery_app.task(
    bind=True, name="library_manager.tasks.scan_new_releases_for_tracked_artists"
)
def scan_new_releases_for_tracked_artists(self: Any) -> None:
    """Scan Deezer editorial new releases for tracked artists.

    Fetches recent releases from Deezer's editorial endpoints and checks
    if any belong to tracked artists. New albums are created and queued
    for download. This catches new releases faster than the per-artist
    hourly metadata scan since it covers all releases in a single API call.
    """
    import time

    from src.app_settings.registry import get_setting_with_default
    from src.providers.deezer import get_deezer_json

    from ..models import Album

    # Explore covers linked artists; Deezer's editorial lists stay as a
    # supplement while its public API lasts.
    _scan_ytmusic_new_releases()

    genre_ids = get_setting_with_default("new_releases_genre_ids", [0])

    tracked_deezer_ids = _deezer_editorial_artist_ids()
    if not tracked_deezer_ids:
        logger.info("[NEW RELEASES] No tracked artists with Deezer IDs")
        return

    matched_albums: list[dict] = []
    seen_album_ids: set[int] = set()

    for genre_id in genre_ids:
        try:
            data = get_deezer_json(
                f"editorial/{genre_id}/releases", params={"limit": 200}
            )

            for album_data in data.get("data", []):
                artist_deezer_id = album_data.get("artist", {}).get("id")
                album_deezer_id = album_data.get("id")
                if (
                    artist_deezer_id in tracked_deezer_ids
                    and album_deezer_id not in seen_album_ids
                ):
                    matched_albums.append(album_data)
                    seen_album_ids.add(album_deezer_id)

            time.sleep(0.5)
        except DeezerRateLimited as exc:
            # Later genres would only extend the block; use what was fetched.
            logger.warning("[NEW RELEASES] Deezer rate limited; stopping: %s", exc)
            break
        except Exception as exc:
            logger.warning("[NEW RELEASES] Failed to fetch genre %s: %s", genre_id, exc)

    if not matched_albums:
        logger.info(
            "[NEW RELEASES] Scanned %d genre(s), no new releases for tracked artists",
            len(genre_ids),
        )
        return

    queued = 0
    skipped = 0
    for album_data in matched_albums:
        album_deezer_id = album_data["id"]
        if Album.objects.filter(deezer_id=album_deezer_id).exists():
            skipped += 1
            continue

        if helpers.enqueue_download_album_by_deezer_id(album_deezer_id):
            queued += 1

    logger.info(
        "[NEW RELEASES] Scanned %d genre(s): %d matched, %d queued, %d already known",
        len(genre_ids),
        len(matched_albums),
        queued,
        skipped,
    )


@celery_app.task(bind=True, name="library_manager.tasks.retry_missing_lyrics")
def retry_missing_lyrics(self: Any) -> None:
    """Retry fetching lyrics for songs that didn't have them previously.

    Uses adaptive batch sizing:
    - While fresh songs exist (attempt_count <= 1): 500 per run (backlog mode)
    - Once all have 2+ attempts: 50 per run (maintenance mode)

    Queries SongLyricsStatus records where has_lyrics=False and the backoff
    period has expired. Fetches from LRClib and updates status accordingly.
    """
    from src.app_settings.registry import get_setting_with_default

    if not get_setting_with_default("lyrics_enabled", False):
        return

    from pathlib import Path

    from django.utils import timezone as tz

    from downloader.lyrics import fetch_and_save_lyrics

    from ..models import SongLyricsStatus

    # Adaptive batch size: large while clearing backlog, small for retries
    fresh_count = SongLyricsStatus.objects.filter(
        has_lyrics=False, attempt_count__lte=1
    ).count()
    batch_size = 500 if fresh_count > 0 else 50

    candidates = (
        SongLyricsStatus.objects.filter(has_lyrics=False)
        .select_related("song", "song__file_path_ref", "song__primary_artist")
        .order_by("attempt_count", "-song__primary_artist__tracking_tier", "id")[
            :batch_size
        ]
    )

    ready = [c for c in candidates if c.is_ready_for_retry()]
    if not ready:
        logger.info("No songs ready for lyrics retry")
        return

    fetched = 0
    failed = 0

    for status in ready:
        song = status.song
        if not song.file_path_ref:
            continue

        audio_path = Path(song.file_path_ref.path)
        album_name = song.album.name if song.album else None

        success = fetch_and_save_lyrics(
            file_path=audio_path,
            track_name=song.name,
            artist_name=song.primary_artist.name,
            album_name=album_name,
        )

        if success:
            status.has_lyrics = True
            status.last_attempt = tz.now()
            status.save(update_fields=["has_lyrics", "last_attempt"])
            fetched += 1
        else:
            status.attempt_count += 1
            status.last_attempt = tz.now()
            status.save(update_fields=["attempt_count", "last_attempt"])
            failed += 1

    logger.info(
        "Lyrics retry (%s mode, batch=%d): %d fetched, %d still missing",
        "backlog" if fresh_count > 0 else "maintenance",
        batch_size,
        fetched,
        failed,
    )


@celery_app.task(bind=True, name="library_manager.tasks.trigger_navidrome_rescan")
def trigger_navidrome_rescan(self: Any) -> None:
    """Trigger a Navidrome library rescan if new music was downloaded recently.

    Checks if any FilePath records were created in the last hour (meaning new
    downloads occurred). If so, triggers a rescan via the Subsonic API.
    """
    from datetime import timedelta

    from src.app_settings.registry import get_setting_with_default

    if not get_setting_with_default("navidrome_enabled", False):
        return

    from ..models import FilePath

    one_hour_ago = timezone.now() - timedelta(hours=1)
    if not FilePath.objects.filter(created_at__gte=one_hour_ago).exists():
        logger.debug("No new music in the last hour, skipping Navidrome rescan")
        return

    from src.services.navidrome import NavidromeService

    service = NavidromeService()
    if service.trigger_rescan():
        logger.info("Navidrome library rescan triggered successfully")
    else:
        logger.warning("Failed to trigger Navidrome library rescan")


@celery_app.task(bind=True, name="library_manager.tasks.refresh_cached_stats")
def refresh_cached_stats(self: Any) -> None:
    """Refresh cached statistics. Fast stats every run, expensive stats every 3 hours."""
    from datetime import timedelta

    from library_manager.models import CachedStat
    from src.services.cached_stat import (
        EXPENSIVE_STATS,
        refresh_expensive_stats,
        refresh_fast_stats,
    )

    refresh_fast_stats()
    logger.info("Refreshed fast stats")

    oldest_expensive = (
        CachedStat.objects.filter(key__in=EXPENSIVE_STATS.keys())
        .order_by("updated_at")
        .first()
    )

    needs_expensive = oldest_expensive is None or (
        oldest_expensive.updated_at < timezone.now() - timedelta(hours=3)
    )

    if needs_expensive:
        refresh_expensive_stats()
        logger.info("Refreshed expensive stats")
