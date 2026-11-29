"""repair_stale_artist_ids: evidence-gated swap of empty/gone Deezer artist ids.

All names, ids and ISRCs in this module are synthetic.
"""

import contextlib
import json
import os
import re
import stat
import threading
import time
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

import deezer
import pytest

from library_manager.management.commands import repair_stale_artist_ids as cmd
from library_manager.management.commands.repair_stale_artist_ids import Command
from library_manager.models import (
    Album,
    Artist,
    ContributingArtist,
    Song,
    TrackingTier,
)

STALE = 5000001
REAL = 5000002
OTHER = 5000003
ISRCS = ["ZZTEST000001", "ZZTEST000002", "ZZTEST000003"]


class FakeDeezer:
    """In-memory Deezer. Pages hold tracks as (track id, isrc[, credited ids])."""

    def __init__(self, pages=None, search=None):
        self.pages = pages or {}
        self.search = search or {}
        self.calls = []
        self.error = None
        self.stub_client = None
        self.tracks = {}
        for owner, page in self.pages.items():
            for track in self._page_tracks(page):
                credited = track[2] if len(track) > 2 else [owner]
                self.tracks[track[0]] = {
                    "isrc": track[1],
                    "credits": [[cid, "main"] for cid in credited],
                }

    @staticmethod
    def _page_tracks(page):
        if not page:
            return []
        return list(page["top"]) + [t for a in page["albums"].values() for t in a]

    def patch(self):
        fake = self
        albums = {
            a: t for p in self.pages.values() if p for a, t in p["albums"].items()
        }

        def fetch_artist(_self, deezer_id):
            fake.calls.append(("artist", deezer_id))
            if fake.error is not None:
                raise fake.error
            page = fake.pages.get(deezer_id)
            if page is None:
                raise cmd.ArtistMissing(str(deezer_id))
            return len(page["albums"])

        def pairs(tracks):
            return [[t[0], t[1]] for t in tracks]

        # With a stub client the production ``_fetch_track`` adapter runs on raw
        # Deezer payloads instead of being replaced.
        track_patch = (
            patch.object(Command, "_fetch_track", lambda _s, t: fake.tracks[t])
            if fake.stub_client is None
            else patch.object(Command, "_deezer", lambda _s: fake.stub_client)
        )
        return [
            track_patch,
            patch.object(Command, "_fetch_artist", fetch_artist),
            patch.object(
                Command,
                "_fetch_has_content",
                lambda _s, i: bool(fake.pages[i]["top"] or fake.pages[i]["albums"]),
            ),
            patch.object(
                Command, "_search_artists", lambda _s, name: fake.search.get(name, [])
            ),
            patch.object(
                Command, "_fetch_top", lambda _s, i: pairs(fake.pages[i]["top"])
            ),
            patch.object(
                Command, "_fetch_album_ids", lambda _s, i: list(fake.pages[i]["albums"])
            ),
            patch.object(
                Command, "_fetch_album_tracks", lambda _s, a: pairs(albums[a])
            ),
        ]


def _run(fake, *args, **options):
    out = StringIO()
    patches = fake.patch()
    for p in patches:
        p.start()
    try:
        options.setdefault("scope", "all")
        call_command("repair_stale_artist_ids", *args, stdout=out, sleep=0.0, **options)
    finally:
        for p in patches:
            p.stop()
    return out.getvalue()


def _artist(name="Synthetic Artist", deezer_id=STALE, **extra):
    extra.setdefault("tracking_tier", TrackingTier.TRACKED)
    return Artist.objects.create(name=name, deezer_id=deezer_id, **extra)


def _songs(artist, isrcs=ISRCS[:2], **extra):
    owner = Artist.objects.create(name=f"Owner {artist.pk}", gid=f"{artist.pk:022d}")
    album = Album.objects.create(
        name="Synthetic Album", artist=owner, spotify_gid=f"album-{artist.pk}"
    )
    out = []
    for n, isrc in enumerate(isrcs):
        out.append(
            Song.objects.create(
                name=f"Song {n}",
                primary_artist=artist,
                album=album,
                deezer_id=8000 + artist.pk * 10 + n,
                isrc=isrc,
                downloaded=True,
                **extra,
            )
        )
    return out


EMPTY = {"albums": {}, "top": []}


def _page(*tracks, albums=None):
    return {"albums": albums or {9001: list(tracks)}, "top": []}


REAL_PAGE = _page((101, ISRCS[0]), (102, ISRCS[1]), (103, ISRCS[2]))
SEARCH = {"Synthetic Artist": [(REAL, "Synthetic Artist")]}


def _fake(search=None, real=REAL_PAGE):
    return FakeDeezer(
        pages={STALE: EMPTY, REAL: real}, search=SEARCH if search is None else search
    )


def _plan(artist, fake, incoming=()):
    """Plan one artist with the fake provider (no DB writes)."""
    command = Command()
    patches = fake.patch()
    for p in patches:
        p.start()
    try:
        return command, command._plan_artist(artist, set(incoming), False)
    finally:
        for p in patches:
            p.stop()


@pytest.mark.django_db
def test_empty_page_with_evidence_is_fixed(tmp_path):
    artist = _artist(gid="g" * 22, youtube_id="yt-synthetic")
    songs = _songs(artist)
    audit = tmp_path / "audit.jsonl"

    text = _run(_fake(), apply=True, audit_file=str(audit), print_song_ids=True)

    artist.refresh_from_db()
    assert artist.deezer_id == REAL
    assert artist.tracking_tier == TrackingTier.TRACKED
    assert artist.gid == "g" * 22 and artist.youtube_id == "yt-synthetic"
    assert stat.S_IMODE(os.stat(audit).st_mode) == 0o600
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    plan = next(r for r in records if r["record"] == "plan")
    done = next(r for r in records if r["record"] == "complete")
    assert records.index(plan) < records.index(done)
    assert plan["stale_deezer_id"] == STALE and plan["new_deezer_id"] == REAL
    assert done["outcome"] == "applied"
    assert all(f"--song {s.pk}" in text for s in songs)
    # The durable plan carries the whole pre-image used to authorise the write.
    assert plan["artist_preimage"]["gid"] == "g" * 22
    assert plan["artist_preimage"]["youtube_id"] == "yt-synthetic"
    assert {s["id"] for s in plan["graph_songs"]} == {s.pk for s in songs}
    assert plan["graph_songs"][0]["isrc"] == ISRCS[0]
    assert plan["graph_songs"][0]["file_path_ref_id"] is None
    assert {t["isrc"] for t in plan["evidence_tracks"]} == set(ISRCS[:2])
    assert records[-1]["record"] == "end" and records[-1]["reason"] == "finished"


@pytest.mark.django_db
def test_empty_page_without_evidence_is_only_reported():
    artist = _artist()
    _songs(artist, isrcs=["ZZOTHER00001", "ZZOTHER00002"])
    text = _run(_fake())
    assert "no_evidence: 1" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_single_shared_song_is_not_enough():
    artist = _artist()
    _songs(artist, isrcs=[ISRCS[0], "ZZOTHER00002"])
    text = _run(_fake())
    assert "no_evidence: 1" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_id_held_by_another_row_is_a_merge_candidate(tmp_path):
    artist = _artist()
    _songs(artist)
    other = _artist(name="Synthetic Artist", deezer_id=REAL, tracking_tier=0)

    text = _run(_fake(), apply=True, audit_file=str(tmp_path / "audit.jsonl"))

    assert "merge_candidate: 1" in text
    assert f"held by artist row {other.pk}" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_page_with_albums_is_untouched():
    artist = _artist()
    _songs(artist)
    fake = FakeDeezer(pages={STALE: _page((1, "ZZX")), REAL: REAL_PAGE}, search=SEARCH)
    text = _run(fake)
    assert "page_ok: 1" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE
    assert not any(call == ("artist", REAL) for call in fake.calls)


@pytest.mark.django_db
def test_missing_page_is_a_candidate():
    artist = _artist()
    _songs(artist)
    fake = FakeDeezer(pages={REAL: REAL_PAGE}, search=SEARCH)
    text = _run(fake)
    assert "page_missing: 1" in text and "fix: 1" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_dry_run_writes_nothing(tmp_path):
    artist = _artist()
    _songs(artist)
    report = tmp_path / "report.jsonl"

    with CaptureQueriesContext(connection) as queries:
        text = _run(_fake(), report_file=str(report))

    assert "DRY RUN" in text and "fix: 1" in text
    writes = [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []
    assert not any("FOR UPDATE" in q["sql"].upper() for q in queries)
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE
    assert list(tmp_path.iterdir()) == [report]
    with pytest.raises(CommandError, match="requires --audit-file"):
        call_command("repair_stale_artist_ids", apply=True, stdout=StringIO())
    with pytest.raises(CommandError, match="only applies with --apply"):
        call_command("repair_stale_artist_ids", audit_file="/tmp/x", stdout=StringIO())


@pytest.mark.django_db
def test_two_evidenced_replacements_are_ambiguous():
    artist = _artist()
    _songs(artist)
    second_page = _page((201, ISRCS[0]), (202, ISRCS[1]), albums={9500: []})
    second_page["albums"][9500] = [(201, ISRCS[0]), (202, ISRCS[1])]
    fake = FakeDeezer(
        pages={STALE: EMPTY, REAL: REAL_PAGE, OTHER: second_page},
        search={
            "Synthetic Artist": [
                (REAL, "Synthetic Artist"),
                (OTHER, "Synthetic Artist"),
            ]
        },
    )
    text = _run(fake)
    assert "ambiguous_replacements: 1" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_contributor_songs_count_as_evidence():
    artist = _artist()
    lead = _artist(name="Someone Else", deezer_id=None, gid="9" * 22)
    for song in _songs(lead, isrcs=ISRCS[:2]):
        ContributingArtist.objects.create(song=song, artist=artist)
    assert "fix: 1" in _run(_fake())


# -- review blocker 1: recordings, not rows --------------------------------


@pytest.mark.django_db
def test_exact_duplicate_isrc_rows_count_once():
    artist = _artist()
    _songs(artist, isrcs=[ISRCS[0], ISRCS[0]])
    text = _run(_fake())
    assert "no_evidence: 1" in text


@pytest.mark.django_db
def test_cross_alias_isrc_rows_are_one_recording():
    artist = _artist()
    first, second = _songs(artist, isrcs=[ISRCS[0], ISRCS[1]])
    Song.objects.filter(pk=first.pk).update(alternate_isrcs=[ISRCS[1]])
    Song.objects.filter(pk=second.pk).update(alternate_isrcs=[ISRCS[0]])
    text = _run(_fake())
    assert "no_evidence: 1" in text and "fix:" not in text


@pytest.mark.django_db
def test_transitive_alias_chain_is_one_recording():
    artist = _artist()
    songs = _songs(artist, isrcs=ISRCS)
    Song.objects.filter(pk=songs[0].pk).update(alternate_isrcs=[ISRCS[1]])
    Song.objects.filter(pk=songs[1].pk).update(alternate_isrcs=[ISRCS[2]])
    assert "no_evidence: 1" in _run(_fake())


@pytest.mark.django_db
def test_shared_provider_track_id_is_one_recording():
    artist = _artist()
    first, second = _songs(artist, isrcs=ISRCS[:2])
    # The same track id on another release's row is still one recording.
    other_album = Album.objects.create(
        name="Other Album", artist=first.album.artist, spotify_gid="album-other"
    )
    Song.objects.filter(pk=second.pk).update(
        deezer_id=first.deezer_id, album=other_album
    )
    assert "no_evidence: 1" in _run(_fake())


@pytest.mark.django_db
def test_shared_spotify_gid_or_file_is_one_recording():
    from library_manager.models import FilePath

    artist = _artist()
    first, second = _songs(artist, isrcs=ISRCS[:2])
    shared = FilePath.objects.create(path="/music/synthetic/shared.m4a")
    Song.objects.filter(pk__in=[first.pk, second.pk]).update(file_path_ref=shared)
    assert "no_evidence: 1" in _run(_fake())


@pytest.mark.django_db
def test_one_candidate_recording_repeated_across_releases_counts_once():
    artist = _artist()
    _songs(artist, isrcs=[ISRCS[0], "ZZOTHER00002"])
    real = _page(
        (101, ISRCS[0]),
        albums={9001: [(101, ISRCS[0])], 9002: [(111, ISRCS[0])]},
    )
    assert "no_evidence: 1" in _run(_fake(real=real))


# -- review blocker 2: explicit credit, not album membership ---------------


@pytest.mark.django_db
def test_album_appearance_without_candidate_credit_is_no_evidence():
    artist = _artist()
    _songs(artist)
    # The candidate's albums carry the ISRCs, but the tracks credit someone else.
    real = _page((101, ISRCS[0], [777]), (102, ISRCS[1], [777]))
    text = _run(_fake(real=real))
    assert "no_evidence: 1" in text
    assert "uncredited=" in text


@pytest.mark.django_db
def test_credit_must_match_exact_candidate_id_and_valid_role():
    artist = _artist()
    _songs(artist)
    fake = _fake(real=_page((101, ISRCS[0]), (102, ISRCS[1])))
    fake.tracks[101]["credits"] = [[REAL + 1, "main"]]  # same name, other id
    fake.tracks[102]["credits"] = [[REAL, "composer"]]  # not a performing role
    assert "no_evidence: 1" in _run(fake)


@pytest.mark.django_db
def test_featured_credit_is_valid_evidence():
    artist = _artist()
    _songs(artist)
    fake = _fake(real=_page((101, ISRCS[0]), (102, ISRCS[1])))
    for track in (101, 102):
        fake.tracks[track]["credits"] = [[999, "main"], [REAL, "featured"]]
    assert "fix: 1" in _run(fake)


@pytest.mark.django_db
def test_missing_track_credit_data_fails_closed():
    artist = _artist()
    _songs(artist)

    def gone(_self, _track_id):
        raise cmd.ArtistMissing("track")

    fake = _fake()
    patches = fake.patch() + [patch.object(Command, "_fetch_track", gone)]
    out = StringIO()
    for p in patches:
        p.start()
    try:
        call_command("repair_stale_artist_ids", scope="all", stdout=out, sleep=0.0)
    finally:
        for p in reversed(patches):
            p.stop()
    assert "no_evidence: 1" in out.getvalue()


# -- review blocker 3: revalidation under lock ------------------------------


def _fix_plan():
    artist = _artist(gid="g" * 22)
    songs = _songs(artist)
    command, plan = _plan(artist, _fake())
    assert plan.status == cmd.FIX
    return artist, songs, command, plan


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["isrc", "alias", "delete", "reassign", "unlink"])
def test_evidence_change_skips_apply_without_writing(change):
    artist, songs, command, plan = _fix_plan()
    target = songs[0]
    if change == "isrc":
        Song.objects.filter(pk=target.pk).update(isrc="ZZCHANGED001")
    elif change == "alias":
        Song.objects.filter(pk=target.pk).update(alternate_isrcs=[ISRCS[1]])
    elif change == "delete":
        target.delete()
    elif change == "reassign":
        stranger = _artist(name="Stranger", deezer_id=None, gid="8" * 22)
        Song.objects.filter(pk=target.pk).update(primary_artist=stranger)
    else:
        Song.objects.filter(pk=target.pk).update(gid="s" * 22)

    assert command._apply_plan(plan) == cmd.SKIP_EVIDENCE_CHANGED
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "Renamed"),
        ("tracking_tier", TrackingTier.UNTRACKED),
        ("gid", "h" * 22),
        ("youtube_id", "yt-new"),
    ],
)
def test_artist_identity_change_skips_apply(field, value):
    artist, _songs_, command, plan = _fix_plan()
    Artist.objects.filter(pk=artist.pk).update(**{field: value})
    assert command._apply_plan(plan) == cmd.SKIP_CHANGED
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_apply_skips_when_id_changed_concurrently():
    artist, _songs_, command, plan = _fix_plan()
    Artist.objects.filter(pk=artist.pk).update(deezer_id=424242)
    assert command._apply_plan(plan) == cmd.SKIP_CHANGED
    assert Artist.objects.get(pk=artist.pk).deezer_id == 424242


@pytest.mark.django_db
def test_apply_skips_when_id_taken_meanwhile():
    artist, _songs_, command, plan = _fix_plan()
    _artist(name="Latecomer", deezer_id=REAL, tracking_tier=0)
    assert command._apply_plan(plan) == cmd.SKIP_HELD
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_apply_unchanged_state_swaps_only_deezer_id():
    artist, _songs_, command, plan = _fix_plan()
    assert command._apply_plan(plan) == cmd.APPLIED
    artist.refresh_from_db()
    assert artist.deezer_id == REAL and artist.gid == "g" * 22
    assert artist.tracking_tier == TrackingTier.TRACKED


@pytest.mark.django_db
def test_plan_fsync_failure_prevents_the_write(tmp_path):
    artist = _artist()
    _songs(artist)
    real_write = Command._write_and_sync

    def failing(handle, record):
        if record.get("record") == "plan":
            raise OSError("disk full")
        real_write(handle, record)

    with patch.object(Command, "_write_and_sync", staticmethod(failing)):
        with pytest.raises(OSError, match="disk full"):
            _run(_fake(), apply=True, audit_file=str(tmp_path / "audit.jsonl"))

    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE
    end = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ][-1]
    assert end["record"] == "end" and end["resume_after_id"] == 0


# -- provider failure classes and recovery journal --------------------------


def _quota_error():
    return Exception({"error": {"type": "Exception", "code": 4, "message": "Quota"}})


def test_quota_errors_back_off_then_succeed():
    command = Command()
    command._quota_wait = 0.0  # pylint: disable=protected-access
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise _quota_error()
        return "ok"

    assert command._wrap(flaky) == "ok"  # pylint: disable=protected-access
    assert len(attempts) == 3


def test_failure_classes_are_distinct():
    command = Command()
    command._quota_wait = 0.0  # pylint: disable=protected-access

    class DeezerForbiddenError(Exception):
        pass

    class DeezerNotFoundError(Exception):
        pass

    def raiser(exc):
        def call():
            raise exc

        return call

    wrap = command._wrap  # pylint: disable=protected-access
    with pytest.raises(cmd.ForbiddenStop):
        wrap(raiser(DeezerForbiddenError("403")))
    with pytest.raises(cmd.ArtistMissing):
        wrap(raiser(DeezerNotFoundError("404")))
    with pytest.raises(cmd.QuotaExhausted):
        wrap(raiser(_quota_error()))
    with pytest.raises(cmd.LookupFailed) as plain:
        wrap(raiser(RuntimeError("timeout")))
    assert type(plain.value) is cmd.LookupFailed


@pytest.mark.django_db
def test_forbidden_stops_the_run_and_journals_it(tmp_path):
    first = _artist(deezer_id=STALE)
    second = _artist(name="Second Artist", deezer_id=STALE + 10, gid="b" * 22)
    _songs(first)
    _songs(second)
    fake = _fake()
    fake.error = cmd.ForbiddenStop("403")
    audit = tmp_path / "audit.jsonl"

    text = _run(fake, apply=True, audit_file=str(audit))

    assert "stopped_forbidden: 1" in text
    assert fake.calls == [("artist", STALE)]  # no traffic after the 403
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    assert {
        "record": "failed",
        "artist_id": first.pk,
        "outcome": cmd.STOPPED_FORBIDDEN,
    } in records
    end = records[-1]
    assert end["record"] == "end" and end["reason"] == cmd.STOPPED_FORBIDDEN
    assert end["resume_after_id"] == 0
    assert f"resume with --after-id 0 ({cmd.STOPPED_FORBIDDEN})" in text


@pytest.mark.django_db
def test_persistent_quota_stops_the_run_without_writing():
    artist = _artist()
    _songs(artist)
    fake = _fake()
    fake.error = cmd.QuotaExhausted("quota")
    text = _run(fake)
    assert "stopped_quota_exhausted: 1" in text
    assert "resume with --after-id" in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_transient_failures_trip_the_circuit_breaker(tmp_path):
    for n in range(4):
        _songs(_artist(name=f"Artist {n}", deezer_id=STALE + n * 10, gid=f"{n:022d}"))
    fake = _fake()
    fake.error = cmd.LookupFailed("timeout")
    report = tmp_path / "report.jsonl"

    text = _run(fake, max_consecutive_failures=2, report_file=str(report))

    assert "skip_lookup_failed: 2" in text and "stopped_circuit_breaker: 1" in text
    records = [json.loads(line) for line in report.read_text().splitlines()]
    assert sum(r.get("outcome") == cmd.LOOKUP_FAILED for r in records) == 2
    assert records[-1]["reason"] == cmd.STOPPED_BREAKER


@pytest.mark.django_db
def test_unexpected_error_still_writes_end_record(tmp_path):
    artist = _artist()
    _songs(artist)
    fake = _fake()
    audit = tmp_path / "audit.jsonl"
    patches = fake.patch() + [
        patch.object(Command, "_apply_plan", side_effect=RuntimeError("boom"))
    ]
    for p in patches:
        p.start()
    try:
        with pytest.raises(RuntimeError):
            call_command(
                "repair_stale_artist_ids",
                scope="all",
                apply=True,
                audit_file=str(audit),
                stdout=StringIO(),
                sleep=0.0,
            )
    finally:
        for p in reversed(patches):
            p.stop()
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    kinds = [r["record"] for r in records]
    # A plan with no complete record is outcome-unknown; the end record says so.
    assert "plan" in kinds and "complete" not in kinds
    assert records[-1]["record"] == "end" and records[-1]["reason"] == "exception"
    assert records[-1]["resume_after_id"] == 0  # never past the failed artist


@pytest.mark.django_db
def test_deleted_album_on_candidate_page_is_skipped_not_fatal():
    artist = _artist()
    _songs(artist)
    fake = FakeDeezer(pages={STALE: EMPTY, REAL: _page((101, ISRCS[0]))}, search=SEARCH)

    def gone(_self, _album_id):
        raise cmd.ArtistMissing("album")

    patches = fake.patch() + [patch.object(Command, "_fetch_album_tracks", gone)]
    out = StringIO()
    for p in patches:
        p.start()
    try:
        call_command("repair_stale_artist_ids", scope="all", stdout=out, sleep=0.0)
    finally:
        for p in reversed(patches):
            p.stop()
    assert "no_evidence: 1" in out.getvalue()


@pytest.mark.django_db
def test_credits_audit_flags_untracked_artist_and_supplies_incoming_id(tmp_path):
    artist = _artist(tracking_tier=0)
    songs = _songs(artist, isrcs=ISRCS[:2])
    audit = tmp_path / "credits.jsonl"
    audit.write_text(
        json.dumps({"record": "header"})
        + "\n"
        + json.dumps(
            {
                "song_id": songs[0].pk,
                "status": "skip_same_name_different_id",
                "old_primary_id": artist.pk,
                "lead_deezer_id": REAL,
            }
        )
        + "\n"
    )
    text = _run(
        _fake(search={}), scope="rest", credits_audit=str(audit), print_song_ids=True
    )
    assert "fix: 1" in text
    assert "audit_incoming" not in text  # source is journaled, not printed on fixes
    assert f"--song {songs[0].pk}" in text
    assert f"--song {songs[1].pk}" not in text


# -- R1: raw Deezer payload through the production adapter ------------------


def _raw_track(isrc, contributors, lead_id=999):
    return {
        "id": 1,
        "type": "track",
        "title": "Synthetic",
        "isrc": isrc,
        "duration": 100,
        "artist": {"id": lead_id, "name": "Lead", "type": "artist"},
        "contributors": [
            {
                "id": cid,
                "name": "Name",
                "type": "artist",
                **({"role": role} if role else {}),
            }
            for cid, role in contributors
        ],
    }


class _RawClient:
    """Stands in for deezer.Client: real resource parsing, no network."""

    def __init__(self, raw_by_id):
        self._parser = deezer.Client()
        self._raw = raw_by_id

    def get_track(self, track_id):
        return self._parser._process_json(json.loads(json.dumps(self._raw[track_id])))


def _raw_fake(roles):
    fake = _fake(real=_page((101, ISRCS[0]), (102, ISRCS[1])))
    fake.stub_client = _RawClient(
        {
            101: _raw_track(ISRCS[0], [(REAL, roles[0])]),
            102: _raw_track(ISRCS[1], [(REAL, roles[1])]),
        }
    )
    return fake


@pytest.mark.django_db
@pytest.mark.parametrize("role", ["composer", "Writer", "Lyricist", "Remixer", None])
def test_raw_non_performing_role_does_not_count(role):
    artist = _artist()
    _songs(artist)
    text = _run(_raw_fake([role, role]))
    assert "no_evidence: 1" in text and "fix:" not in text
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_raw_main_and_featured_roles_count():
    artist = _artist()
    _songs(artist)
    assert "fix: 1" in _run(_raw_fake(["Main", "Featured"]))
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE  # dry run


def test_adapter_preserves_unknown_roles_without_touching_shared_adapter():
    from src.providers.deezer import _to_track_result

    client = _RawClient(
        {1: _raw_track(ISRCS[0], [(5, "composer"), (6, "Featured"), (7, None)])}
    )
    command = Command()
    with patch.object(Command, "_deezer", lambda _s: client):
        track = command._fetch_track(1)
    assert track["credits"] == [
        [999, "main"],
        [5, "composer"],
        [6, "Featured"],
        [7, None],
    ]
    # The shared adapter still folds composer into "main": the reason this
    # command reads the raw payload instead.
    shared = _to_track_result(client.get_track(1))
    assert {c.deezer_id: c.role for c in shared.credits}[5] == "main"


# -- R2/R3: real row locks and the complete component graph ------------------


@contextlib.contextmanager
def _hold(lock):
    """Hold row locks in another connection until the block exits."""
    ready, release = threading.Event(), threading.Event()
    errors = []

    def worker():
        try:
            with transaction.atomic():
                lock()
                ready.set()
                release.wait(20)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)
        finally:
            ready.set()
            connection.close()

    thread = threading.Thread(target=worker)
    thread.start()
    assert ready.wait(20)
    assert not errors, errors
    try:
        yield
    finally:
        release.set()
        thread.join(20)


def _graph_plan():
    """A fix plan whose artist also has a non-evidence song and contributor row."""
    artist, songs, command, _ = _fix_plan_unplanned()
    extra_album = Album.objects.create(
        name="Extra Album",
        artist=songs[0].album.artist,
        spotify_gid=f"album-extra-{artist.pk}",
    )
    extra = Song.objects.create(
        name="Unrelated",
        primary_artist=artist,
        album=extra_album,
        deezer_id=777777,
        isrc="ZZEXTRA00001",
    )
    ContributingArtist.objects.create(song=extra, artist=artist)
    _, plan = _plan(artist, _fake())
    assert plan.status == cmd.FIX
    return artist, songs, extra, command, plan


def _fix_plan_unplanned():
    artist = _artist(gid="g" * 22)
    return artist, _songs(artist), Command(), None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "target", ["evidence_song", "other_song", "contributor", "artist"]
)
def test_busy_row_skips_without_waiting_or_writing(target):
    artist, songs, extra, command, plan = _graph_plan()
    locks = {
        "evidence_song": lambda: list(
            Song.objects.select_for_update().filter(pk=songs[0].pk)
        ),
        "other_song": lambda: list(
            Song.objects.select_for_update().filter(pk=extra.pk)
        ),
        "contributor": lambda: list(
            ContributingArtist.objects.select_for_update().filter(artist=artist)
        ),
        "artist": lambda: list(Artist.objects.select_for_update().filter(pk=artist.pk)),
    }
    with _hold(locks[target]):
        started = time.monotonic()
        assert command._apply_plan(plan) == cmd.SKIP_LOCKED
        assert time.monotonic() - started < 5  # NOWAIT: never queues behind a lock
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE
    # Once the writer is gone the same plan applies cleanly.
    assert command._apply_plan(plan) == cmd.APPLIED


@pytest.mark.django_db
def test_apply_locks_songs_then_contributors_then_artist_nowait():
    _artist_, _songs_, _extra, command, plan = _graph_plan()
    with CaptureQueriesContext(connection) as queries:
        assert command._apply_plan(plan) == cmd.APPLIED
    locked = [
        re.search(r'FROM "(\w+)"', q["sql"]).group(1)
        for q in queries
        if "FOR UPDATE NOWAIT" in q["sql"]
    ]
    assert locked == ["songs", "contributing_artists", "artists"]
    assert not any(
        "FOR UPDATE" in q["sql"] and "NOWAIT" not in q["sql"] for q in queries
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        "bridge_alias",
        "bridge_gid",
        "new_primary",
        "new_contributor",
        "drop_contributor",
    ],
)
def test_non_evidence_graph_change_skips_apply(change):
    artist, songs, extra, command, plan = _graph_plan()
    if change == "bridge_alias":
        # An unmatched song now ties both evidence recordings into one.
        Song.objects.filter(pk=extra.pk).update(alternate_isrcs=[ISRCS[0], ISRCS[1]])
    elif change == "bridge_gid":
        Song.objects.filter(pk=extra.pk).update(deezer_id=songs[0].deezer_id)
    elif change == "new_primary":
        Song.objects.create(
            name="Late",
            primary_artist=artist,
            album=songs[0].album,
            deezer_id=888888,
            isrc="ZZLATE000001",
        )
    elif change == "new_contributor":
        ContributingArtist.objects.create(
            song=Song.objects.create(
                name="Late",
                primary_artist=_artist(name="Late Lead", deezer_id=None, gid="c" * 22),
                album=songs[0].album,
                deezer_id=888889,
                isrc="ZZLATE000002",
            ),
            artist=artist,
        )
    else:
        ContributingArtist.objects.filter(song=extra, artist=artist).delete()
    assert command._apply_plan(plan) == cmd.SKIP_EVIDENCE_CHANGED
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db(transaction=True)
def test_contributor_committed_between_contributor_read_and_artist_lock_skips():
    """A link committed in the gap before the artist lock must not be missed.

    A second connection commits a brand-new, non-graph song (so nothing in the
    locked set is touched and nothing deadlocks) as a non-primary contributor of
    the artist, carrying aliases that bridge both evidence recordings. It lands
    after the contributor rows were read and before the artist FOR UPDATE.
    """
    artist, _songs_, _extra, command, plan = _graph_plan()
    album = Song.objects.get(pk=plan.graph_songs[0]["id"]).album
    state = {"fired": False, "errors": []}

    def commit_link():
        try:
            lead = Artist.objects.create(name="Gap Lead", gid="d" * 22)
            late = Song.objects.create(
                name="Gap Song",
                primary_artist=lead,
                album=album,
                deezer_id=999991,
                isrc="ZZGAP0000001",
                alternate_isrcs=[ISRCS[0], ISRCS[1]],
            )
            ContributingArtist.objects.create(song=late, artist=artist)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            state["errors"].append(exc)
        finally:
            connection.close()

    def wrapper(execute, sql, params, many, context):
        if (
            not state["fired"]
            and 'FROM "artists"' in sql
            and "FOR UPDATE NOWAIT" in sql
        ):
            state["fired"] = True
            thread = threading.Thread(target=commit_link)
            thread.start()
            thread.join(20)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        outcome = command._apply_plan(plan)

    assert state["fired"] and not state["errors"], state["errors"]
    assert ContributingArtist.objects.filter(
        artist=artist, song__name="Gap Song"
    ).exists()
    assert outcome == cmd.SKIP_EVIDENCE_CHANGED
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_graph_beyond_the_lock_snapshot_limit_is_report_only():
    artist = _artist()
    _songs(artist)
    with patch.object(cmd, "MAX_GRAPH_SONGS", 1):
        text = _run(_fake())
    assert "graph_too_large: 1" in text and "fix:" not in text


# -- R4: the cursor only passes persisted terminal outcomes -------------------


def _two_fixable():
    first = _artist(deezer_id=STALE)
    second = _artist(name="Second Artist", deezer_id=STALE + 10, gid="b" * 22)
    _songs(first)
    _songs(second)
    second_real = REAL + 20
    fake = FakeDeezer(
        pages={
            STALE: EMPTY,
            STALE + 10: EMPTY,
            REAL: REAL_PAGE,
            second_real: _page(albums={9600: [(301, ISRCS[0]), (302, ISRCS[1])]}),
        },
        search={
            "Synthetic Artist": [(REAL, "Synthetic Artist")],
            "Second Artist": [(second_real, "Second Artist")],
        },
    )
    return first, second, second_real, fake


def _read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.django_db
def test_exception_in_apply_keeps_the_prior_cursor(tmp_path):
    first, second, _real2, fake = _two_fixable()
    real_apply = Command._apply_plan
    calls = []

    def flaky(self, plan):
        calls.append(plan.artist_id)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return real_apply(self, plan)

    audit = tmp_path / "audit.jsonl"
    with patch.object(Command, "_apply_plan", flaky):
        with pytest.raises(RuntimeError, match="boom"):
            _run(fake, apply=True, audit_file=str(audit))

    end = _read(audit)[-1]
    assert end["resume_after_id"] == first.pk and end["reason"] == "exception"
    assert Artist.objects.get(pk=first.pk).deezer_id == REAL
    assert Artist.objects.get(pk=second.pk).deezer_id == STALE + 10


@pytest.mark.django_db
def test_complete_record_failure_after_commit_keeps_cursor_and_retry_is_safe(tmp_path):
    first, second, second_real, fake = _two_fixable()
    real_write = Command._write_and_sync

    def failing(handle, record):
        if record.get("record") == "complete" and record["artist_id"] == second.pk:
            raise OSError("disk full")
        real_write(handle, record)

    audit = tmp_path / "audit.jsonl"
    with patch.object(Command, "_write_and_sync", staticmethod(failing)):
        with pytest.raises(OSError, match="disk full"):
            _run(fake, apply=True, audit_file=str(audit))

    # The swap committed but its outcome was never journaled: unknown outcome.
    assert Artist.objects.get(pk=second.pk).deezer_id == second_real
    assert _read(audit)[-1]["resume_after_id"] == first.pk

    text = _run(
        fake,
        apply=True,
        audit_file=str(tmp_path / "retry.jsonl"),
        retry_failed=str(audit),
    )
    assert "artists examined: 1" in text and "page_ok: 1" in text  # revalidated, no-op
    assert Artist.objects.get(pk=second.pk).deezer_id == second_real


@pytest.mark.django_db(transaction=True)
def test_locked_artist_holds_the_cursor_and_retry_failed_applies_it(tmp_path):
    first, second, _real2, fake = _two_fixable()
    song = Song.objects.filter(primary_artist=first).first()
    audit = tmp_path / "audit.jsonl"

    with _hold(lambda: list(Song.objects.select_for_update().filter(pk=song.pk))):
        text = _run(fake, apply=True, audit_file=str(audit))

    assert "skip_lock_unavailable: 1" in text and "applied: 1" in text
    records = _read(audit)
    assert {
        "record": "failed",
        "artist_id": first.pk,
        "outcome": cmd.SKIP_LOCKED,
    } in records
    # The second artist succeeded, but the cursor stays before the retryable one.
    assert records[-1]["resume_after_id"] == 0
    assert Artist.objects.get(pk=first.pk).deezer_id == STALE

    retry = tmp_path / "retry.jsonl"
    text = _run(fake, apply=True, audit_file=str(retry), retry_failed=str(audit))
    assert "artists examined: 1" in text and "applied: 1" in text
    assert Artist.objects.get(pk=first.pk).deezer_id == REAL
    assert _read(retry)[-1]["resume_after_id"] == first.pk


# -- R5: the end journal never depends on the cache ---------------------------


@pytest.mark.django_db
def test_cache_failure_still_writes_end_journal(tmp_path):
    artist = _artist()
    _songs(artist)
    report = tmp_path / "report.jsonl"
    with patch.object(Command, "_save_cache", side_effect=OSError("cache disk")):
        _run(_fake(), report_file=str(report), cache_file=str(tmp_path / "cache.json"))
    end = _read(report)[-1]
    assert end["record"] == "end" and end["resume_after_id"] == artist.pk
    assert "cache disk" in end["cache_error"]


@pytest.mark.django_db
def test_original_exception_survives_cache_and_journal_failures(tmp_path):
    artist = _artist()
    _songs(artist)
    real_write = Command._write_and_sync

    def failing(handle, record):
        if record.get("record") == "end":
            raise OSError("journal gone")
        real_write(handle, record)

    with (
        patch.object(Command, "_apply_plan", side_effect=RuntimeError("original")),
        patch.object(Command, "_save_cache", side_effect=OSError("cache disk")),
        patch.object(Command, "_write_and_sync", staticmethod(failing)),
    ):
        with pytest.raises(RuntimeError, match="original"):
            _run(
                _fake(),
                apply=True,
                audit_file=str(tmp_path / "audit.jsonl"),
                cache_file=str(tmp_path / "cache.json"),
            )
    assert Artist.objects.get(pk=artist.pk).deezer_id == STALE


@pytest.mark.django_db
def test_end_journal_failure_without_other_error_is_raised(tmp_path):
    artist = _artist()
    _songs(artist)
    real_write = Command._write_and_sync

    def failing(handle, record):
        if record.get("record") == "end":
            raise OSError("journal gone")
        real_write(handle, record)

    with patch.object(Command, "_write_and_sync", staticmethod(failing)):
        with pytest.raises(OSError, match="journal gone"):
            _run(_fake(), report_file=str(tmp_path / "report.jsonl"))
