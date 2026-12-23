"""Match a local album to a YouTube Music release by its tracklist.

Titles alone cannot tell a standard album from its deluxe or regional
editions, so a release is accepted only when its track titles and lengths
agree with the album's stored songs. Anything less stays unresolved.
"""

from typing import Any, Optional

from .models import Album, Song
from .tasks.core import normalize_name

MIN_TITLE_OVERLAP = 0.8
MIN_DURATION_AGREEMENT = 0.8
DURATION_TOLERANCE_MS = 3000
MIN_TIMED_PAIRS = 3
# Bounds the requests one album may cost.
MAX_CANDIDATES = 4


def _related(local: str, remote: str) -> bool:
    """Same title, or one is the other plus an edition suffix (whole words)."""
    if not local or not remote:
        return False
    short, long_ = sorted((local, remote), key=len)
    return long_ == short or long_.startswith(short + " ")


def _counted(names: list[tuple[str, Optional[int]]]) -> dict[str, Optional[int]]:
    """Title -> duration, numbering repeats so reprises stay distinct."""
    seen: dict[str, int] = {}
    out: dict[str, Optional[int]] = {}
    for name, ms in names:
        key = normalize_name(name)
        if not key:
            continue
        seen[key] = seen.get(key, 0) + 1
        out[key if seen[key] == 1 else f"{key}#{seen[key]}"] = ms
    return out


def _evidence(
    songs: list[tuple[str, Optional[int]]], tracks: list[Any]
) -> Optional[bool]:
    """True if the tracklists agree, False if they do not, None if too thin."""
    local = _counted(songs)
    remote = _counted([(t.name, t.duration_ms) for t in tracks])
    if not local or not remote:
        return None
    union = local.keys() | remote.keys()
    shared = local.keys() & remote.keys()
    if len(shared) / len(union) < MIN_TITLE_OVERLAP:
        return False
    timed: list[tuple[int, int]] = []
    for k in shared:
        a, b = local[k], remote[k]
        if a and b:
            timed.append((a, b))
    if len(timed) < min(MIN_TIMED_PAIRS, len(local)):
        return None
    close = sum(1 for a, b in timed if abs(a - b) <= DURATION_TOLERANCE_MS)
    return close / len(timed) >= MIN_DURATION_AGREEMENT


def match_album_release(
    album: Album, releases: list[Any], provider: Any
) -> Optional[str]:
    """The one release whose tracklist matches ``album``, else None.

    ``provider`` must raise on failed reads: a failed candidate read could
    otherwise leave a lookalike edition as the only match.
    """
    title = normalize_name(album.name)
    taken = set(
        Album.objects.filter(youtube_id__isnull=False)
        .exclude(pk=album.pk)
        .filter(youtube_id__in=[r.youtube_id for r in releases if r.youtube_id])
        .values_list("youtube_id", flat=True)
    )
    related = [
        r for r in releases if r.youtube_id and _related(title, normalize_name(r.name))
    ]
    candidates = [r for r in related if r.youtube_id not in taken][:MAX_CANDIDATES]
    # An edition held elsewhere or beyond the cap was never compared, so a
    # lookalike passing alone proves nothing.
    uncompared = len(related) > len(candidates)
    if not candidates:
        return None

    songs = list(
        Song.objects.filter(album=album).values_list("name", "source_duration_ms")
    )
    if not songs:
        return None

    accepted: list[tuple[str, int]] = []
    for release in candidates:
        _, tracks = provider.get_album_with_tracks(release.youtube_id)
        if _evidence(songs, tracks):
            accepted.append((release.youtube_id, len(tracks)))

    exact = [bid for bid, count in accepted if count == len(songs)]
    if len(exact) == 1:
        return exact[0]
    if len(accepted) == 1 and not exact and not uncompared:
        return accepted[0][0]
    return None
