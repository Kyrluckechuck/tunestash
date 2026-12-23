"""Daily check that YouTube Music reads still return real data.

ytmusicapi parses unofficial page JSON. A layout change tends to surface as
short or empty results rather than an error, which would quietly stop new
release detection. A few long-standing catalogs are read with the strict
provider; a failed read or a list far below its known size alerts the owner.
"""

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# (channel id, label, releases listed when this was written, Dec 2026)
REFERENCE_ARTISTS = (
    ("UCRr1xG_2WIDs18a6cIiCxeA", "Daft Punk", 37),
    ("UC2XdaAVUannpujzv32jcouQ", "The Beatles", 51),
    ("UCPC0L1d253x-KuMNwa05TpA", "Taylor Swift", 123),
)
REFERENCE_ALBUM = ("MPREb_7ltM34kr0mH", "Discovery", 14)
# Catalogs change a little; losing half is a parsing problem.
MIN_FRACTION = 0.5


@dataclass
class CanaryResult:
    ok: bool
    problems: list[str]


def run_canary(provider=None) -> CanaryResult:  # type: ignore[no-untyped-def]
    from .ytmusic_metadata import YouTubeMusicMetadataProvider
    from .ytmusic_pacer import YouTubeMusicRateLimited

    provider = provider or YouTubeMusicMetadataProvider(raise_errors=True)
    problems: list[str] = []
    try:
        for channel, label, expected in REFERENCE_ARTISTS:
            count = len(provider.get_artist_albums(channel, limit=200))
            if count < expected * MIN_FRACTION:
                problems.append(f"{label}: {count} releases (expected ~{expected})")
        browse_id, label, expected = REFERENCE_ALBUM
        _, tracks = provider.get_album_with_tracks(browse_id)
        timed = [t for t in tracks if t.duration_ms]
        if len(tracks) < expected * MIN_FRACTION or len(timed) < len(tracks) // 2:
            problems.append(
                f"{label}: {len(tracks)} tracks, {len(timed)} with durations "
                f"(expected ~{expected})"
            )
    except YouTubeMusicRateLimited:
        # Throttling is not breakage; the next run will tell.
        return CanaryResult(ok=True, problems=[])
    except Exception as exc:  # pylint: disable=broad-exception-caught
        problems.append(f"read failed: {type(exc).__name__}: {exc}")

    if problems:
        logger.error("[YTM CANARY] %s", "; ".join(problems))
        from src.services.notification import NotificationService

        NotificationService().notify_ytmusic_canary_failed(problems=problems)
    else:
        logger.info("[YTM CANARY] YouTube Music reads look healthy")
    return CanaryResult(ok=not problems, problems=problems)
