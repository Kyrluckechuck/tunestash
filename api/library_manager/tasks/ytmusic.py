"""YouTube Music artist linking, album discovery and scan cadence."""

import unicodedata
from datetime import timedelta
from typing import Any, Optional

from django.db.models import Q, QuerySet
from django.utils import timezone

from celery_app import app as celery_app

from ..models import Album, Artist, TaskHistory, TrackingTier
from .core import logger, normalize_name, raise_if_cancelled, update_task_progress

# Favourites are re-checked daily, other tracked artists a couple of times a
# week; YouTube Music has no published quota, so the load is kept modest.
FAVOURITE_SCAN_INTERVAL = timedelta(hours=20)
TRACKED_SCAN_INTERVAL = timedelta(days=3)
_DISCOGRAPHY_LIMIT = 200
# Per-fetch cap on tracklist matching, which costs a request per candidate.
_MATCH_PER_FETCH = 10
_MATCH_ALL = 10_000


# Letters NFKD does not decompose; channel names often drop them (Wølf/Wolf).
_FOLD = str.maketrans({"ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "ß": "ss", "đ": "d"})


def _key(name: str) -> str:
    """Normalized name with diacritics removed, for cross-catalog matching."""
    decomposed = unicodedata.normalize("NFKD", (name or "").translate(_FOLD))
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return normalize_name(stripped)


def ytmusic_artists_due(sync_all: bool) -> QuerySet[Artist]:
    """Tracked artists whose YouTube Music check is due, stalest first."""
    now = timezone.now()
    favourites_due = Q(tracking_tier=TrackingTier.FAVOURITE) & (
        Q(last_synced_at__isnull=True)
        | Q(last_synced_at__lt=now - FAVOURITE_SCAN_INTERVAL)
    )
    if sync_all:
        tracked_due = Q(tracking_tier=TrackingTier.TRACKED) & (
            Q(last_synced_at__isnull=True)
            | Q(last_synced_at__lt=now - TRACKED_SCAN_INTERVAL)
        )
        condition = favourites_due | tracked_due
    else:
        condition = favourites_due
    return Artist.objects.filter(condition, youtube_id__isnull=False).order_by(
        "last_synced_at", "id"
    )


def try_link_artist_to_ytmusic(artist: Artist) -> bool:
    """Link if the evidence allows; any failure leaves the artist unlinked."""
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    try:
        linked = link_artist_to_ytmusic(
            artist, YouTubeMusicMetadataProvider(raise_errors=True)
        )
    except YouTubeMusicRateLimited:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.debug("YouTube Music link attempt for %s failed: %s", artist.name, exc)
        return False
    # Only a completed attempt counts toward the retry cooldown.
    Artist.objects.filter(pk=artist.pk).update(ytmusic_link_attempted_at=timezone.now())
    return linked


def _absorb_bare_holder(holder: Artist, artist: Artist) -> bool:
    """Merge an artist known only by this channel (e.g. created by a QueueTip
    contribution) into the artist the evidence just confirmed for it.

    A holder with any other identity or tracking is a real, separate row.
    """
    import io

    from ..management.commands.merge_duplicate_artists import _merge_artist

    if (
        holder.tracking_tier != TrackingTier.UNTRACKED
        or holder.deezer_id
        or holder.gid
        or _key(holder.name) != _key(artist.name)
    ):
        return False
    _merge_artist(holder, artist, io.StringIO())
    artist.refresh_from_db()
    return True


# Titles shared by unrelated artists; matching them is no evidence.
_GENERIC_TITLES = frozenset(
    _key(t)
    for t in (
        "intro",
        "outro",
        "interlude",
        "live",
        "remix",
        "remixes",
        "christmas",
        "greatest hits",
        "best of",
        "the best of",
        "acoustic",
        "demo",
        "demos",
        "untitled",
        "unplugged",
        "instrumentals",
    )
)
_SEARCH_LIMIT = 8
_MIN_SOLE_SHARED = 2
# Several same-name channels may share titles (splits, namesakes); one links
# only if it clearly dominates and covers much of the local catalog.
_MIN_DOMINANT_SHARED = 8
_DOMINANCE_RATIO = 4
_MAX_RUNNER_UP_SHARED = 3
_MIN_COVERAGE = 0.3
# Albums synced from the followed Spotify artist are that artist's own, so a
# channel holding most of them is ours even when a namesake shares more
# Deezer-sourced titles (Deezer often merges namesakes into one artist).
_MIN_SPOTIFY_SHARED = 3
_SPOTIFY_RATIO = 2


def _evidence_title(key: str) -> bool:
    return len(key) >= 4 and key not in _GENERIC_TITLES


def _pick_by_spotify(scored: list[dict[str, Any]]) -> Optional[str]:
    ranked = sorted(scored, key=lambda c: c.get("spotify_shared", 0), reverse=True)
    best = ranked[0].get("spotify_shared", 0)
    runner_up = ranked[1].get("spotify_shared", 0) if len(ranked) > 1 else 0
    if best >= _MIN_SPOTIFY_SHARED and best >= _SPOTIFY_RATIO * runner_up:
        return ranked[0]["channel_id"]
    return None


def _pick_channel(scored: list[dict[str, Any]], local_count: int) -> Optional[str]:
    if any(c.get("spotify_shared", 0) for c in scored):
        # Spotify evidence decides alone: shared Deezer titles cannot outvote it.
        return _pick_by_spotify(scored)
    confirmed = [c for c in scored if c["shared"] > 0]
    if len(confirmed) == 1:
        # One shared title can be coincidence once namesakes are searched.
        if confirmed[0]["shared"] >= _MIN_SOLE_SHARED:
            return confirmed[0]["channel_id"]
        return None
    if len(confirmed) < 2:
        return None
    best, runner_up = confirmed[0], confirmed[1]
    if (
        best["shared"] >= _MIN_DOMINANT_SHARED
        and best["shared"] >= _DOMINANCE_RATIO * runner_up["shared"]
        and runner_up["shared"] <= _MAX_RUNNER_UP_SHARED
        and best["shared"] >= _MIN_COVERAGE * local_count
    ):
        return best["channel_id"]
    return None


def link_artist_to_chosen_channel(artist: Artist, channel_id: str) -> str | None:
    """Link to a channel the owner picked from the recorded candidates.

    Returns an error message, or None on success. The same holder checks as
    automatic linking apply; only a recorded candidate is accepted, so no
    unseen channel can be attached by a typo.
    """
    from ..artist_credits import _attach_id

    chosen = next(
        (
            c
            for c in artist.ytmusic_link_candidates or []
            if c.get("channel_id") == channel_id
        ),
        None,
    )
    if chosen is None:
        return "That channel is not one of this artist's candidates"
    if artist.youtube_id:
        return f"{artist.name} is already linked"
    holder = Artist.objects.filter(youtube_id=channel_id).exclude(pk=artist.pk).first()
    if holder is not None:
        # Merging moves the holder's songs here for good; without a shared
        # release a same-name holder may be a different artist.
        if not chosen.get("shared"):
            return (
                f'That channel belongs to "{holder.name}" and shares no releases '
                "with this artist; merge them manually if they are the same"
            )
        if not _absorb_bare_holder(holder, artist):
            return f'That channel already belongs to "{holder.name}"'
    if artist.youtube_id != channel_id and not _attach_id(
        artist, "youtube_id", channel_id
    ):
        return "That channel was claimed by another artist"
    return None


def link_artist_to_ytmusic(artist: Artist, provider: Any) -> bool:
    """Attach a YouTube Music channel id backed by a shared release title.

    A same-name channel alone may be a namesake; exactly one candidate must
    list a release whose title this artist already has.
    """
    from ..artist_credits import _attach_id

    local_titles = {
        k
        for k in (
            _key(n)
            for n in Album.objects.filter(artist=artist).values_list("name", flat=True)
        )
        if _evidence_title(k)
    }
    spotify_titles = {
        k
        for k in (
            _key(n)
            for n in Album.objects.filter(artist=artist)
            .exclude(spotify_gid__isnull=True)
            .exclude(spotify_gid="")
            .values_list("name", flat=True)
        )
        if _evidence_title(k)
    }
    wanted = _key(artist.name)
    scored: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in provider.search_artists(artist.name, limit=_SEARCH_LIMIT):
        channel = candidate.youtube_id
        if not channel or channel in seen or _key(candidate.name) != wanted:
            continue
        seen.add(channel)
        releases = provider.get_artist_albums(channel, limit=_DISCOGRAPHY_LIMIT)
        shared = sorted(
            {r.name for r in releases if _key(r.name) in local_titles}, key=str.lower
        )
        spotify_shared = len({_key(r.name) for r in releases} & spotify_titles)
        holder_id = (
            Artist.objects.filter(youtube_id=channel)
            .exclude(pk=artist.pk)
            .values_list("id", flat=True)
            .first()
        )
        scored.append(
            {
                "channel_id": channel,
                "name": candidate.name,
                "shared": len(shared),
                "spotify_shared": spotify_shared,
                "coverage": (
                    round(len(shared) / len(local_titles), 3) if local_titles else 0.0
                ),
                "sample_titles": shared[:5],
                "held_by_artist_id": holder_id,
            }
        )
    scored.sort(key=lambda c: c["shared"], reverse=True)
    Artist.objects.filter(pk=artist.pk).update(ytmusic_link_candidates=scored)
    artist.ytmusic_link_candidates = scored
    chosen = _pick_channel(scored, len(local_titles)) if local_titles else None
    if chosen is None:
        if sum(1 for c in scored if c["shared"]) > 1:
            logger.info(
                "YouTube Music link for '%s' (id=%d) ambiguous: %s",
                artist.name,
                artist.id,
                [(c["channel_id"], c["shared"]) for c in scored],
            )
        return False
    confirmed = [chosen]
    holder = (
        Artist.objects.filter(youtube_id=confirmed[0]).exclude(pk=artist.pk).first()
    )
    if holder is not None and not _absorb_bare_holder(holder, artist):
        logger.info(
            "YouTube Music channel %s for '%s' (id=%d) already belongs to id=%d",
            confirmed[0],
            artist.name,
            artist.id,
            holder.id,
        )
        return False
    if artist.youtube_id == confirmed[0]:
        return True  # the merge moved the channel onto this artist
    if not _attach_id(artist, "youtube_id", confirmed[0]):
        return False
    artist.youtube_id = confirmed[0]
    return True


def import_ytmusic_artist(youtube_id: str, name: str) -> tuple[Artist, str]:
    """Track the artist behind a YouTube Music channel the user picked.

    The channel id is the identity; a same-name row without it may be a
    namesake, so it is never adopted by name.
    """
    from .. import helpers

    artist = Artist.objects.filter(youtube_id=youtube_id).first()
    created = artist is None
    if artist is None:
        artist = Artist.objects.create(
            name=name, youtube_id=youtube_id, tracking_tier=TrackingTier.TRACKED
        )
    elif artist.tracking_tier < TrackingTier.TRACKED:
        artist.tracking_tier = TrackingTier.TRACKED
        artist.save(update_fields=["tracking_tier"])
    helpers.enqueue_fetch_all_albums_for_artist(artist.id)
    verb = "Imported and tracking" if created else "Now tracking"
    return artist, f'{verb} "{artist.name}"'


def import_ytmusic_album(youtube_id: str) -> tuple[Optional[Album], str]:
    """Mark a YouTube Music release wanted, creating it when it is new.

    A same-titled local album is reused only when it is the artist's single
    album of that title; with several, the release cannot be told apart.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider

    existing = Album.objects.filter(youtube_id=youtube_id).first()
    if existing is None:
        data = YouTubeMusicMetadataProvider(raise_errors=True).get_album(youtube_id)
        if data is None:
            return None, "Album not found on YouTube Music"
        artist = None
        if data.artist_youtube_id:
            artist = Artist.objects.filter(youtube_id=data.artist_youtube_id).first()
            if artist is None:
                artist = Artist.objects.create(
                    name=data.artist_name or "Unknown Artist",
                    youtube_id=data.artist_youtube_id,
                )
        if artist is None:
            return None, "Album has no artist on YouTube Music"
        title = normalize_name(data.name)
        # An album holding another release id is a proven different release.
        unlinked = [
            a
            for a in Album.objects.filter(artist=artist, youtube_id__isnull=True)
            if normalize_name(a.name) == title
        ]
        refusal = (
            f'Not imported: "{data.name}" matches an existing album that could '
            "not be verified as the same or a different release"
        )
        if len(unlinked) > 1:
            return None, refusal
        if unlinked:
            existing = unlinked[0]
            if (
                existing.total_tracks
                and data.total_tracks
                and existing.total_tracks != data.total_tracks
            ):
                return None, refusal
            existing.youtube_id = youtube_id
            existing.save(update_fields=["youtube_id"])
        else:
            album = Album.objects.create(
                name=data.name,
                youtube_id=youtube_id,
                artist=artist,
                spotify_uri="",
                total_tracks=data.total_tracks or 0,
                album_type=data.album_type,
                album_group=data.album_group or data.album_type,
                wanted=True,
            )
            return album, f'Imported "{data.name}" by {artist.name}'
    if not existing.wanted:
        existing.wanted = True
        existing.save(update_fields=["wanted"])
    return existing, f'Album "{existing.name}" marked as wanted'


@celery_app.task(
    bind=True, name="library_manager.tasks.link_tracked_artists_to_ytmusic"
)
def link_tracked_artists_to_ytmusic(
    self: Any, after_id: int = 0, batch_size: int = 25
) -> None:
    """Pre-link tracked artists and their albums to YouTube Music ids.

    Run before switching the catalog so downloads and scans need no Deezer
    lookups. Chains itself in batches; a rate limit retries the same batch.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    provider = YouTubeMusicMetadataProvider(raise_errors=True)
    batch = list(
        Artist.objects.filter(
            tracking_tier__gte=TrackingTier.TRACKED, id__gt=after_id
        ).order_by("id")[:batch_size]
    )
    if not batch:
        logger.info("[YTM LINK] All tracked artists processed")
        return
    linked_artists = linked_albums = 0
    cursor = after_id
    for artist in batch:
        try:
            if not artist.youtube_id and link_artist_to_ytmusic(artist, provider):
                linked_artists += 1
            if artist.youtube_id:
                releases = provider.get_artist_albums(
                    artist.youtube_id, limit=_DISCOGRAPHY_LIMIT
                )
                linked_albums += _link_existing_release_ids(artist, releases)
        except YouTubeMusicRateLimited as exc:
            self.apply_async(
                kwargs={"after_id": cursor, "batch_size": batch_size},
                countdown=max(exc.retry_after_seconds, 30),
            )
            return
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("[YTM LINK] %s failed: %s", artist.name, exc)
        cursor = artist.id
    logger.info(
        "[YTM LINK] Through artist id %d: %d artists, %d albums linked",
        cursor,
        linked_artists,
        linked_albums,
    )
    self.apply_async(kwargs={"after_id": cursor, "batch_size": batch_size}, countdown=5)


def _link_existing_release_ids(artist: Artist, releases: list[Any]) -> int:
    """Give existing albums their YouTube Music release id.

    Only a title unique on both sides links, and a known track count must
    agree; anything else may be another edition and stays unlinked.
    """
    remote: dict[str, list[Any]] = {}
    for release in releases:
        remote.setdefault(normalize_name(release.name), []).append(release)
    local: dict[str, list[Album]] = {}
    for album in Album.objects.filter(artist=artist):
        local.setdefault(normalize_name(album.name), []).append(album)

    linked = 0
    for title, albums in local.items():
        matches = remote.get(title, [])
        if len(albums) != 1 or len(matches) != 1:
            continue
        album, release = albums[0], matches[0]
        if album.youtube_id or not release.youtube_id:
            continue
        if album.total_tracks and release.total_tracks:
            if album.total_tracks != release.total_tracks:
                continue
        if Album.objects.filter(youtube_id=release.youtube_id).exists():
            continue
        album.youtube_id = release.youtube_id
        album.save(update_fields=["youtube_id"])
        linked += 1
    return linked


def _unlinked_wanted_albums(artist: Artist) -> QuerySet[Album]:
    return Album.objects.filter(
        artist=artist, youtube_id__isnull=True, wanted=True, downloaded=False
    ).order_by("id")


def _match_unlinked_albums(
    artist: Artist, releases: list[Any], provider: Any, limit: int
) -> int:
    """Link wanted, undownloaded albums the title rule declined, by tracklist.

    Without a release id these albums depend on Deezer, whose API ends in
    January 2027. Each candidate costs one album request, so ``limit``
    bounds the work per artist.
    """
    from ..release_matching import match_album_release

    matched = 0
    for album in _unlinked_wanted_albums(artist)[:limit]:
        browse_id = match_album_release(album, releases, provider)
        if browse_id and not Album.objects.filter(youtube_id=browse_id).exists():
            Album.objects.filter(pk=album.pk, youtube_id__isnull=True).update(
                youtube_id=browse_id
            )
            matched += 1
    return matched


@celery_app.task(
    bind=True, name="library_manager.tasks.match_unlinked_albums_to_ytmusic"
)
def match_unlinked_albums_to_ytmusic(
    self: Any, after_id: int = 0, batch_size: int = 10
) -> None:
    """Tracklist-match wanted albums of linked artists that lack a release id.

    Chains through artists in id order; a rate limit retries the same artist.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
    from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

    provider = YouTubeMusicMetadataProvider(raise_errors=True)
    artists = list(
        Artist.objects.filter(
            youtube_id__isnull=False,
            id__gt=after_id,
            album__youtube_id__isnull=True,
            album__wanted=True,
            album__downloaded=False,
        )
        .distinct()
        .order_by("id")[:batch_size]
    )
    if not artists:
        logger.info("[YTM MATCH] All artists processed")
        return
    cursor, matched = after_id, 0
    for artist in artists:
        try:
            releases = provider.get_artist_albums(
                artist.youtube_id, limit=_DISCOGRAPHY_LIMIT
            )
            matched += _match_unlinked_albums(
                artist, releases, provider, limit=_MATCH_ALL
            )
        except YouTubeMusicRateLimited as exc:
            self.apply_async(
                kwargs={"after_id": cursor, "batch_size": batch_size},
                countdown=max(exc.retry_after_seconds, 30),
            )
            return
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("[YTM MATCH] %s failed: %s", artist.name, exc)
        cursor = artist.id
    logger.info("[YTM MATCH] Through artist id %d: %d albums matched", cursor, matched)
    self.apply_async(kwargs={"after_id": cursor, "batch_size": batch_size}, countdown=2)


def _fetch_albums_via_ytmusic(
    artist: Artist, task_history: Optional[TaskHistory] = None
) -> tuple[int, int]:
    """Fetch an artist's releases from YouTube Music and create/link records.

    A browse id is an exact release identity. A new title becomes a new
    album; a title the artist already has is never duplicated.

    Returns:
        (created_count, linked_count) tuple.
    """
    from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider

    if not artist.youtube_id:
        return 0, 0
    if task_history:
        raise_if_cancelled(task_history)

    provider = YouTubeMusicMetadataProvider(raise_errors=True)
    albums = provider.get_artist_albums(artist.youtube_id, limit=_DISCOGRAPHY_LIMIT)

    if task_history:
        update_task_progress(
            task_history,
            50.0,
            f"Found {len(albums)} albums, processing...",
        )

    linked_count = _link_existing_release_ids(artist, albums)
    linked_count += _match_unlinked_albums(
        artist, albums, provider, limit=_MATCH_PER_FETCH
    )
    known_titles = {
        normalize_name(n)
        for n in Album.objects.filter(artist=artist).values_list("name", flat=True)
    }
    created_count = 0
    for album_data in albums:
        if task_history:
            raise_if_cancelled(task_history)
        if not album_data.youtube_id:
            continue
        if Album.objects.filter(youtube_id=album_data.youtube_id).exists():
            continue
        title = normalize_name(album_data.name)
        if title in known_titles:
            continue
        Album.objects.create(
            name=album_data.name,
            youtube_id=album_data.youtube_id,
            artist=artist,
            spotify_uri="",
            total_tracks=album_data.total_tracks or 0,
            album_type=album_data.album_type,
            album_group=album_data.album_group or album_data.album_type,
            wanted=True,
        )
        known_titles.add(title)
        created_count += 1

    return created_count, linked_count


@celery_app.task(name="library_manager.tasks.check_ytmusic_canary")
def check_ytmusic_canary() -> None:
    """Daily read of reference catalogs; alerts on silent breakage."""
    from src.providers.ytmusic_canary import run_canary

    run_canary()
