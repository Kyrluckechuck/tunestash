"""Budget-aware throttling and targeted selection for the repair commands.

Synthetic integration tests: no provider traffic, no production data. Every
test names the production behaviour that would break it.
"""

import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

import pytest

from library_manager.management.commands import repair_album_ids as album_cmd
from library_manager.management.commands import repair_release_ids as release_cmd
from library_manager.models import Album, Artist, Song, SpotifyRateLimitState

VALID_UPC = "5901234123457"
ISRC = "TESTISRC0001"


def _artist():
    return Artist.objects.create(name="Budget Artist", deezer_id=9900001)


def _album(artist, idx, deezer_id=None):
    if deezer_id is None:
        deezer_id = 9910000 + idx
    return Album.objects.create(
        artist=artist,
        name=f"Budget Album {idx}",
        deezer_id=deezer_id,
        spotify_gid=f"budget-gid-{idx}",
    )


def _song(artist, album, deezer_id, isrc=ISRC):
    return Song.objects.create(
        name=f"Budget Song {deezer_id}",
        primary_artist=artist,
        album=album,
        deezer_id=deezer_id,
        isrc=isrc,
    )


def _run_release(sleeps, sp_upc_cache=None, **options):
    out = StringIO()
    sp_upc_cache = dict(sp_upc_cache or {})
    tracks = {}
    for album in Album.objects.exclude(spotify_gid=""):
        gid = str(album.spotify_gid).rsplit(":", 1)[-1]
        sp_upc_cache.setdefault(gid, VALID_UPC)
        tracks[album.deezer_id] = [
            release_cmd.TrackResult(
                name="Synthetic Track",
                artist_name="",
                deezer_id=album.deezer_id,
                isrc=ISRC,
                track_number=1,
                disc_number=1,
            )
        ]
    with (
        patch("library_manager.spotify_budget.time.sleep", sleeps.append),
        patch.object(
            release_cmd.Command,
            "_fetch_spotify_upc",
            lambda self, gid: sp_upc_cache.get(gid),
        ),
        patch.object(
            release_cmd.Command, "_fetch_spotify_position", lambda self, gid: None
        ),
        patch.object(
            release_cmd.Command,
            "_fetch_album",
            lambda self, aid: (tracks.get(aid, []), VALID_UPC),
        ),
        patch.object(
            release_cmd.Command,
            "_fetch_album_id_by_upc",
            lambda self, upc: aid_for_upc(upc),
        ),
    ):
        call_command("repair_release_ids", stdout=out, sleep=0.0, show=10, **options)
    return out.getvalue()


def aid_for_upc(upc):
    """Hand-derived Deezer album id for the one synthetic UPC."""
    return 9930001


def _run_album(sleeps, sp=None, **options):
    out = StringIO()
    sp = dict(sp or {})
    for album in Album.objects.exclude(spotify_gid=""):
        gid = str(album.spotify_gid).rsplit(":", 1)[-1]
        sp.setdefault(
            gid,
            {
                "name": album.name,
                "artists": [{"name": "Budget Artist"}],
                "total_tracks": 10,
                "external_ids": {"upc": VALID_UPC},
            },
        )
    with (
        patch("library_manager.spotify_budget.time.sleep", sleeps.append),
        patch.object(
            album_cmd.Command, "_fetch_spotify_album", lambda self, gid: sp[gid]
        ),
        patch.object(
            album_cmd.Command,
            "_fetch_album_id_by_upc",
            lambda self, upc: 9920001,
        ),
        patch.object(
            album_cmd.Command,
            "_fetch_deezer_album",
            lambda self, aid: {
                "title": "Budget Album",
                "artist": "Budget Artist",
                "tracks": 10,
                "upc": VALID_UPC,
            },
        ),
    ):
        call_command("repair_album_ids", stdout=out, sleep=0.0, show=10, **options)
    return out.getvalue()


def _count(text, key):
    for line in text.splitlines():
        if line.strip().startswith(f"{key}:"):
            return int(line.split(":")[1].split()[0])
    return 0


# -- release command: cap pauses instead of failing ----------------------


@pytest.mark.django_db
def test_release_budget_cap_pauses_instead_of_recording_lookup_failure():
    """Without a pause the second uncached Spotify call would be a new call."""
    artist = _artist()
    first = _album(artist, 1)
    second = _album(artist, 2)
    _song(artist, first, 999)
    _song(artist, second, 998, isrc="TESTISRC0002")
    sleeps = []
    text = _run_release(sleeps, spotify_budget_per_hour=1)
    assert sleeps, "own hourly cap must pause before the next Spotify call"
    assert _count(text, "skip_lookup_failed") == 0


@pytest.mark.django_db
def test_release_budget_pause_is_logged_once_per_window(capsys):
    """Logging every call would flood the log during a long pause."""
    artist = _artist()
    first = _album(artist, 1)
    second = _album(artist, 2)
    _song(artist, first, 999)
    _song(artist, second, 998, isrc="TESTISRC0002")
    sleeps = []
    with patch("library_manager.spotify_budget.time.monotonic", return_value=1000.0):
        text = _run_release(sleeps, spotify_budget_per_hour=1)
    pauses = [
        line
        for line in text.splitlines()
        if "spotify budget" in line.lower() and "paused" in line.lower()
    ]
    assert len(pauses) == 1


@pytest.mark.django_db
def test_release_production_share_pause_uses_global_hourly_count():
    """A dry run must not spend the app's share of the Spotify budget."""
    artist = _artist()
    album = _album(artist, 1)
    _song(artist, album, 999)
    state = SpotifyRateLimitState.get_instance()
    state.hourly_call_count = 501  # 600 - 100 budget -> above the 500 threshold
    state.hourly_window_start = timezone.now()
    state.save(update_fields=["hourly_call_count", "hourly_window_start"])
    sleeps = []
    text = _run_release(
        sleeps,
        spotify_budget_per_hour=100,
        sp_upc_cache={album.spotify_gid: VALID_UPC},
    )
    assert sleeps and sleeps[0] > 0
    assert _count(text, "skip_lookup_failed") == 0


# -- album command: cap pauses instead of failing ------------------------


@pytest.mark.django_db
def test_album_budget_cap_pauses_instead_of_recording_lookup_failure():
    """The album retry must wait for budget, never mark a retryable failure."""
    artist = _artist()
    _album(artist, 1, deezer_id=9919999)
    _album(artist, 2, deezer_id=9919998)
    sleeps = []
    text = _run_album(sleeps, spotify_budget_per_hour=1)
    assert sleeps
    assert _count(text, "skip_lookup_failed") == 0


@pytest.mark.django_db
def test_album_production_share_pause_uses_global_hourly_count():
    """The album retry must yield to production's share of Spotify calls."""
    artist = _artist()
    _album(artist, 1, deezer_id=9919999)
    state = SpotifyRateLimitState.get_instance()
    state.hourly_call_count = 501
    state.hourly_window_start = timezone.now()
    state.save(update_fields=["hourly_call_count", "hourly_window_start"])
    sleeps = []
    text = _run_album(sleeps, spotify_budget_per_hour=100)
    assert sleeps and sleeps[0] > 0
    assert _count(text, "skip_lookup_failed") == 0


@pytest.mark.django_db
def test_global_share_threshold_is_strictly_above_reserve():
    """At exactly the reserve boundary the dry run may still spend its share."""
    artist = _artist()
    _album(artist, 1)
    state = SpotifyRateLimitState.get_instance()
    state.hourly_call_count = 500  # 600 - 100: exactly the threshold
    state.hourly_window_start = timezone.now()
    state.save(update_fields=["hourly_call_count", "hourly_window_start"])
    sleeps = []
    _run_release(sleeps, spotify_budget_per_hour=100)
    assert sleeps == []


@pytest.mark.django_db
def test_default_has_no_spotify_cap():
    """Existing callers must keep working with no budget option at all."""
    artist = _artist()
    album = _album(artist, 1)
    _song(artist, album, 999)
    sleeps = []
    text = _run_release(sleeps)
    assert sleeps == []
    assert "DRY RUN" in text


def test_outcome_requires_songs_from_audit(tmp_path):
    """A bare --outcome must not silently select every song."""
    with pytest.raises(CommandError, match="requires --songs-from-audit"):
        call_command(
            "repair_release_ids",
            outcome="skip_release_mismatch",
            stdout=StringIO(),
        )


# -- targeting -----------------------------------------------------------


@pytest.mark.django_db
def test_songs_from_audit_selects_exactly_the_matching_outcome(tmp_path):
    """A decoy outcome must never be included in the targeted run."""
    artist = _artist()
    album = _album(artist, 1)
    wanted = _song(artist, album, 2001)
    decoy = _song(artist, album, 2002, isrc="OTHERISRC0002")
    audit = tmp_path / "credits.jsonl"
    audit.write_text(
        "".join(
            json.dumps({"song_id": sid, "status": status, "name": "synthetic"}) + "\n"
            for sid, status in (
                (wanted.pk, "skip_release_mismatch"),
                (decoy.pk, "fix"),
                (0, "skip_release_mismatch"),
            )
        ),
        encoding="utf-8",
    )
    text = _run_release(
        [],
        songs_from_audit=str(audit),
        outcome="skip_release_mismatch",
        sp_upc_cache={album.spotify_gid: VALID_UPC},
    )
    assert "albums examined" not in text
    assert "songs examined: 1" in text


@pytest.mark.django_db
def test_only_with_downloaded_songs_excludes_albums_without_downloads():
    """An album whose songs are all undownloaded must not be retried."""
    artist = _artist()
    with_download = _album(artist, 1)
    without = _album(artist, 2)
    _song(artist, with_download, 3001)
    Song.objects.filter(album=with_download).update(downloaded=True)
    _song(artist, without, 3002)
    sleeps = []
    text = _run_album(sleeps, only_with_downloaded_songs=True)
    assert "albums examined: 1" in text


@pytest.mark.django_db
def test_retry_failed_from_cache_skips_albums_already_resolved(tmp_path):
    """Resolved gids in the existing cache must not be looked up again."""
    artist = _artist()
    cached = _album(artist, 1)
    unresolved = _album(artist, 2)
    cache = tmp_path / "album-cache.json"
    cache.write_text(
        json.dumps(
            {
                "sp_album": {cached.spotify_gid: {"upc": VALID_UPC}},
                "upc_album": {VALID_UPC: 9920001},
                "dz_album": {"9920001": {}},
            }
        ),
        encoding="utf-8",
    )
    sleeps = []
    text = _run_album(sleeps, retry_failed_from_cache=True, cache_file=str(cache))
    assert "albums examined: 1" in text
    assert unresolved.name in text
    assert cached.name not in text
