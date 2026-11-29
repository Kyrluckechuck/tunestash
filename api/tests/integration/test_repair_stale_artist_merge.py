"""repair_stale_artist_ids merge mode and retired-id aliases.

All names, ids and ISRCs in this module are synthetic.
"""

import hashlib
import json
import os
import stat
import threading
import time
from dataclasses import asdict
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext

import pytest

# Sibling test module: pytest puts this directory on sys.path (no packages).
from test_repair_stale_artist_ids import (  # pylint: disable=wrong-import-order
    EMPTY,
    STALE,
    FakeDeezer,
    _artist,
    _fake,
    _hold,
    _page,
    _plan,
    _read,
    _songs,
)

from library_manager import artist_aliases
from library_manager.artist_aliases import RetiredArtistIdError, find_artist
from library_manager.artist_credits import _attach_id, resolve_credit
from library_manager.management.commands import repair_stale_artist_ids as cmd
from library_manager.management.commands.link_artist import Command as LinkCommand
from library_manager.management.commands.merge_duplicate_artists import _merge_artist
from library_manager.management.commands.repair_stale_artist_ids import Command
from library_manager.management.commands.resolve_artist_identity import _find_incoming
from library_manager.models import (
    Album,
    Artist,
    ArtistIdAlias,
    ContributingArtist,
    PendingMetadataUpdate,
    Song,
    TaskHistory,
    TrackingTier,
)

REAL_ID = 5000002
DEDUP_MODULE = "library_manager.management.commands.merge_duplicate_artists"


def _scenario(tmp_path, n=0, links=2, holder_tier=TrackingTier.UNTRACKED, **extra):
    """A tracked artist with a stale id, and an empty holder of the real id.

    ``setup(tracked, holder, link_songs)`` runs before the dry-run plan is made;
    ``holder_name`` renames the holder.
    """
    setup = extra.pop("setup", None)
    holder_name = extra.pop("holder_name", None)
    stale, real = STALE + 100 * n, REAL_ID + 100 * n
    name = f"Merge Artist {n}"
    isrcs = [f"ZZM{n}{i:08d}" for i in range(3)]
    tracked = _artist(name=name, deezer_id=stale, gid=f"g{n}" + "g" * 20)
    songs = _songs(tracked, isrcs=isrcs[:2])
    holder = Artist.objects.create(
        name=holder_name or name,
        deezer_id=real,
        tracking_tier=holder_tier,
        **extra,
    )
    lead = Artist.objects.create(name=f"Lead {n}", gid=f"l{n}" + "l" * 20)
    album = Album.objects.create(
        name="Holder Album", artist=lead, spotify_gid=f"holder-album-{n}"
    )
    link_songs = [
        Song.objects.create(
            name=f"Link {i}",
            primary_artist=lead,
            album=album,
            deezer_id=70000 + n * 100 + i,
            isrc=f"ZZL{n}{i:08d}",
        )
        for i in range(links)
    ]
    for song in link_songs:
        ContributingArtist.objects.create(song=song, artist=holder)
    if setup:
        setup(tracked, holder, link_songs)
    fake = FakeDeezer(
        pages={
            stale: EMPTY,
            real: _page(*[(n * 1000 + i, isrc) for i, isrc in enumerate(isrcs)]),
        },
        search={name: [(real, name)]},
    )
    _, plan = _plan(tracked, fake, incoming={real})
    assert plan.status == cmd.MERGE_CANDIDATE, plan
    return SimpleNamespace(
        tracked=tracked,
        holder=holder,
        songs=songs,
        link_songs=link_songs,
        plan=plan,
        stale=stale,
        real=real,
    )


def _report(tmp_path, *pairs):
    path = tmp_path / "report.jsonl"
    path.write_text(
        "".join(
            json.dumps({**asdict(p.plan), "outcome": p.plan.status}) + "\n"
            for p in pairs
        )
    )
    return path


def _merge(report, *holders, audit=None, **options):
    """Run merge mode; any provider call fails the test."""
    if audit is not None:
        options.update(apply=True, audit_file=str(audit))
    out = StringIO()
    with patch.object(Command, "_deezer", side_effect=AssertionError("provider")):
        with patch.object(Command, "_wrap", side_effect=AssertionError("provider")):
            call_command(
                "repair_stale_artist_ids",
                merge_candidates=str(report),
                merge_holder=list(holders),
                stdout=out,
                **options,
            )
    return out.getvalue()


def _db_state():
    return {
        "artists": list(Artist.objects.order_by("pk").values()),
        "links": list(ContributingArtist.objects.order_by("pk").values()),
        "songs": list(Song.objects.order_by("pk").values_list("pk", "primary_artist")),
        "albums": list(Album.objects.order_by("pk").values_list("pk", "artist")),
        "aliases": list(ArtistIdAlias.objects.order_by("pk").values()),
    }


def _plain(tmp_path, name="audit.jsonl"):
    return tmp_path / name


# -- dry run -------------------------------------------------------------------


@pytest.mark.django_db
def test_merge_dry_run_writes_nothing_and_calls_no_provider(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    before = _db_state()

    with CaptureQueriesContext(connection) as queries:
        text = _merge(report, pair.holder.pk)

    assert "DRY RUN (merge)" in text and "merge_ready: 1" in text
    link_ids = list(
        ContributingArtist.objects.filter(artist=pair.holder).values_list(
            "pk", flat=True
        )
    )
    assert f"would move 2 contributor link(s) {link_ids}" in text
    sql = [q["sql"].upper() for q in queries]
    assert not [s for s in sql if s.lstrip().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert not any("FOR UPDATE" in s or "ADVISORY" in s for s in sql)
    assert _db_state() == before
    assert list(tmp_path.iterdir()) == [report]


# -- success -------------------------------------------------------------------


def _duplicate_song(pair):
    """A same-ISRC/same-album twin on the tracked artist: must stay untouched."""
    first = pair.songs[0]
    return Song.objects.create(
        name="Twin",
        primary_artist=pair.tracked,
        album=first.album,
        deezer_id=first.deezer_id + 5000,
        isrc=first.isrc,
    )


@pytest.mark.django_db
def test_merge_applies_exactly_the_narrow_change(tmp_path):
    pair = _scenario(tmp_path)
    twin = _duplicate_song(pair)
    # The twin joins the graph after planning would change it: plan afterwards.
    _, pair.plan = _plan(pair.tracked, _fake_for(pair), incoming={pair.real})
    report = _report(tmp_path, pair)
    tracked_before = Artist.objects.values().get(pk=pair.tracked.pk)
    songs_before = sorted(Song.objects.values_list("pk", "primary_artist_id", "album"))
    albums_before = sorted(Album.objects.values_list("pk", "artist_id"))
    links_before = list(
        ContributingArtist.objects.filter(artist=pair.holder)
        .order_by("pk")
        .values("pk", "song_id")
    )
    audit = _plain(tmp_path)
    boom = AssertionError("song/album dedup must not run")

    with (
        patch(f"{DEDUP_MODULE}._merge_artist", side_effect=boom),
        patch(f"{DEDUP_MODULE}._dedup_songs_for_artist", side_effect=boom),
    ):
        text = _merge(report, pair.holder.pk, audit=audit)

    assert "merged: 1" in text
    assert not Artist.objects.filter(pk=pair.holder.pk).exists()
    tracked_after = Artist.objects.values().get(pk=pair.tracked.pk)
    assert tracked_after == {**tracked_before, "deezer_id": pair.real}
    assert tracked_after["tracking_tier"] == TrackingTier.TRACKED
    assert (
        sorted(Song.objects.values_list("pk", "primary_artist_id", "album"))
        == songs_before
    )
    assert sorted(Album.objects.values_list("pk", "artist_id")) == albums_before
    moved = list(
        ContributingArtist.objects.filter(pk__in=[x["pk"] for x in links_before])
        .order_by("pk")
        .values("pk", "song_id", "artist_id")
    )
    assert moved == [
        {"pk": x["pk"], "song_id": x["song_id"], "artist_id": pair.tracked.pk}
        for x in links_before
    ]
    assert Song.objects.filter(pk=twin.pk, isrc=pair.songs[0].isrc).exists()
    assert not Artist.objects.filter(deezer_id=pair.stale).exists()
    assert find_artist("deezer", pair.stale) == Artist.objects.get(pk=pair.tracked.pk)
    alias = ArtistIdAlias.objects.get()
    assert (alias.value, alias.merged_artist_id) == (str(pair.stale), pair.holder.pk)

    records = _read(audit)
    kinds = [r["record"] for r in records]
    assert kinds == ["header", "plan", "complete", "end"]
    header, plan, done, end = records
    assert stat.S_IMODE(os.stat(audit).st_mode) == 0o600
    assert (
        header["source_report_sha256"]
        == hashlib.sha256(report.read_bytes()).hexdigest()
    )
    assert plan["tracked_preimage"]["deezer_id"] == pair.stale
    assert plan["holder_preimage"]["deezer_id"] == pair.real
    assert plan["holder_preimage"]["added_at"] and plan["tracked_preimage"]["added_at"]
    assert [x["id"] for x in plan["holder_links"]] == [x["pk"] for x in links_before]
    assert plan["alias_to_create"]["value"] == str(pair.stale)
    assert plan["unchanged_duplicate_groups"] == [
        {
            "isrc": pair.songs[0].isrc,
            "album_id": pair.songs[0].album_id,
            "song_ids": sorted([pair.songs[0].pk, twin.pk]),
        }
    ]
    assert plan["evidence"]["candidate_isrcs"]
    assert done["outcome"] == cmd.MERGED
    assert done["postimage"]["tracked"]["deezer_id"] == pair.real
    assert end["reason"] == "finished" and end["resume_after_id"] == pair.tracked.pk


def _fake_for(pair):
    isrcs = sorted({s.isrc for s in pair.songs})
    return FakeDeezer(
        pages={
            pair.stale: EMPTY,
            pair.real: _page(*[(9000 + i, isrc) for i, isrc in enumerate(isrcs)]),
        },
        search={pair.tracked.name: [(pair.real, pair.tracked.name)]},
    )


@pytest.mark.django_db
def test_plan_is_durable_before_the_first_write(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    before = _db_state()
    seen = []
    real_write = Command._write_and_sync

    def spy(handle, record):
        if record.get("record") == "plan":
            seen.append(_db_state() == before)
        real_write(handle, record)

    with patch.object(Command, "_write_and_sync", staticmethod(spy)):
        _merge(report, pair.holder.pk, audit=_plain(tmp_path))
    assert seen == [True]


@pytest.mark.django_db
def test_merge_retired_id_is_never_recreated_after_apply(tmp_path):
    pair = _scenario(tmp_path)
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=_plain(tmp_path))
    count = Artist.objects.count()

    resolved = resolve_credit("Merge Artist 0", deezer_id=pair.stale)

    assert (resolved.status, resolved.artist.pk) == ("found", pair.tracked.pk)
    assert Artist.objects.count() == count
    with pytest.raises(IntegrityError):
        Artist.objects.create(name="Merge Artist 0", deezer_id=pair.stale)


# -- refusals: nothing is written ------------------------------------------------


def _holder_song(_tracked, holder, _links):
    lead = Artist.objects.create(name="Other Lead", gid="o" * 22)
    album = Album.objects.create(name="Own", artist=lead, spotify_gid="own-album")
    Song.objects.create(
        name="Held",
        primary_artist=holder,
        album=album,
        deezer_id=1,
        isrc="ZZH000000001",
    )


def _holder_album(_tracked, holder, _links):
    Album.objects.create(name="Held Album", artist=holder, spotify_gid="held-album")


def _collision(tracked, _holder, links):
    ContributingArtist.objects.create(song=links[0], artist=tracked)


def _pending_update(_tracked, holder, _links):
    PendingMetadataUpdate.objects.create(
        content_type=ContentType.objects.get_for_model(Artist),
        object_id=holder.pk,
        old_value="a",
        new_value="b",
    )


def _task_history(_tracked, holder, _links):
    TaskHistory.objects.create(
        task_id="synthetic-task",
        type="SYNC",
        entity_type="ARTIST",
        entity_id=str(holder.pk),
    )


def _holder_alias_row(tracked, holder, _links):
    ArtistIdAlias.objects.create(provider="deezer", value="42", artist=holder)


def _existing_alias(tracked, holder, _links):
    other = Artist.objects.create(name="Elsewhere", gid="e" * 22)
    ArtistIdAlias.objects.create(provider="deezer", value=str(STALE), artist=other)


REFUSALS = {
    "holder_primary_song": ({}, _holder_song),
    "holder_album": ({}, _holder_album),
    "equal_tier": ({"holder_tier": TrackingTier.TRACKED}, None),
    "holder_gid": ({"gid": "h" * 22}, None),
    "holder_youtube": ({"youtube_id": "yt-holder"}, None),
    "link_collision": ({}, _collision),
    "pending_update": ({}, _pending_update),
    "task_history": ({}, _task_history),
    "holder_alias_row": ({}, _holder_alias_row),
    "existing_alias": ({}, _existing_alias),
    "name_differs": ({"holder_name": "Someone Else Entirely"}, None),
}


@pytest.mark.django_db
@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_ineligible_holder_shapes_are_refused_without_writes(tmp_path, case):
    extra, setup = REFUSALS[case]
    pair = _scenario(tmp_path, setup=setup, **extra)
    report = _report(tmp_path, pair)
    before = _db_state()
    audit = _plain(tmp_path)

    text = _merge(report, pair.holder.pk, audit=audit)

    assert "refused_ineligible: 1" in text, text
    assert _db_state() == before
    records = _read(audit)
    assert "plan" not in [r["record"] for r in records]
    assert [r["outcome"] for r in records if r["record"] == "complete"] == [
        cmd.REFUSED_INELIGIBLE
    ]
    # A terminal refusal does not hold the cursor.
    assert records[-1]["resume_after_id"] == pair.tracked.pk


def _change_isrc(pair):
    Song.objects.filter(pk=pair.songs[0].pk).update(isrc="ZZCHANGED001")


CHANGES = {
    "evidence_isrc": (_change_isrc, cmd.SKIP_EVIDENCE_CHANGED),
    "tracked_name": (
        lambda p: Artist.objects.filter(pk=p.tracked.pk).update(name="Renamed"),
        cmd.SKIP_CHANGED,
    ),
    "tracked_tier": (
        lambda p: Artist.objects.filter(pk=p.tracked.pk).update(tracking_tier=0),
        cmd.SKIP_CHANGED,
    ),
    "holder_name": (
        lambda p: Artist.objects.filter(pk=p.holder.pk).update(name="Renamed"),
        cmd.SKIP_CHANGED,
    ),
    "holder_deezer_id": (
        lambda p: Artist.objects.filter(pk=p.holder.pk).update(deezer_id=424242),
        cmd.SKIP_CHANGED,
    ),
    "tracked_deezer_id": (
        lambda p: Artist.objects.filter(pk=p.tracked.pk).update(deezer_id=424243),
        cmd.SKIP_CHANGED,
    ),
    "holder_gone": (
        lambda p: Artist.objects.filter(pk=p.holder.pk).delete(),
        cmd.SKIP_CHANGED,
    ),
    "tracked_graph_gains_song": (
        lambda p: Song.objects.create(
            name="Late",
            primary_artist=p.tracked,
            album=p.songs[0].album,
            deezer_id=888888,
            isrc="ZZLATE000001",
        ),
        cmd.SKIP_EVIDENCE_CHANGED,
    ),
}


@pytest.mark.django_db
@pytest.mark.parametrize("case", sorted(CHANGES))
def test_state_that_differs_from_the_report_is_skipped_and_held(tmp_path, case):
    change, outcome = CHANGES[case]
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    change(pair)
    before = _db_state()
    audit = _plain(tmp_path)

    text = _merge(report, pair.holder.pk, audit=audit)

    assert f"{outcome}: 1" in text, text
    assert _db_state() == before
    records = _read(audit)
    assert {
        "record": "failed",
        "artist_id": pair.tracked.pk,
        "outcome": outcome,
    } in records
    assert records[-1]["resume_after_id"] == 0


@pytest.mark.django_db
def test_applied_merge_is_reconciled_not_replayed(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    _merge(report, pair.holder.pk, audit=_plain(tmp_path, "first.jsonl"))
    before = _db_state()

    retry = _plain(tmp_path, "second.jsonl")
    text = _merge(report, pair.holder.pk, audit=retry)

    assert "already_merged: 1" in text
    assert _db_state() == before
    assert _read(retry)[-1]["resume_after_id"] == pair.tracked.pk


# -- argument and report validation ----------------------------------------------


@pytest.mark.django_db
def test_merge_mode_argument_and_report_errors(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    with pytest.raises(CommandError, match="requires --merge-holder"):
        _merge(report)
    with pytest.raises(CommandError, match="expected exactly one"):
        _merge(report, pair.holder.pk + 999)
    with pytest.raises(CommandError, match="does not apply to merge mode"):
        _merge(report, pair.holder.pk, retry_failed=str(report))
    with pytest.raises(CommandError, match="requires --merge-candidates"):
        call_command("repair_stale_artist_ids", merge_holder=[1], stdout=StringIO())
    # Another tracked artist named with --artist hides the record.
    with pytest.raises(CommandError, match="expected exactly one"):
        _merge(report, pair.holder.pk, artist=[pair.tracked.pk + 999])
    broken = {**asdict(pair.plan), "graph_songs": []}
    report.write_text(json.dumps(broken) + "\n")
    with pytest.raises(CommandError, match="lacks"):
        _merge(report, pair.holder.pk)


@pytest.mark.django_db
def test_only_named_holders_are_merged(tmp_path):
    first = _scenario(tmp_path, n=0)
    second = _scenario(tmp_path, n=1)
    report = _report(tmp_path, first, second)

    _merge(report, second.holder.pk, audit=_plain(tmp_path))

    assert Artist.objects.filter(pk=first.holder.pk).exists()
    assert not Artist.objects.filter(pk=second.holder.pk).exists()


# -- locks -----------------------------------------------------------------------


@pytest.mark.django_db
def test_merge_locks_alias_then_songs_contributors_artists_nowait(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    with CaptureQueriesContext(connection) as queries:
        _merge(report, pair.holder.pk, audit=_plain(tmp_path))
    sql = [q["sql"] for q in queries]
    locked = [
        (i, s.split('FROM "')[1].split('"')[0])
        for i, s in enumerate(sql)
        if "FOR UPDATE NOWAIT" in s
    ]
    assert [t for _, t in locked] == ["songs", "contributing_artists", "artists"]
    advisory = next(i for i, s in enumerate(sql) if "pg_try_advisory_xact_lock" in s)
    assert advisory < locked[0][0]
    assert not any("FOR UPDATE" in s and "NOWAIT" not in s for s in sql)


def _lock_song(pair):
    return lambda: list(
        Song.objects.select_for_update().filter(pk=pair.link_songs[0].pk)
    )


def _lock_links(pair):
    return lambda: list(
        ContributingArtist.objects.select_for_update().filter(artist=pair.holder)
    )


def _lock_artist(pair):
    return lambda: list(Artist.objects.select_for_update().filter(pk=pair.holder.pk))


def _lock_aliases(_pair):
    def hold():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock_shared(%s)", [artist_aliases._LOCK_KEY]
            )

    return hold


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("target", ["song", "links", "artist", "aliases"])
def test_busy_rows_skip_without_waiting_or_writing_then_retry(tmp_path, target):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    before = _db_state()
    audit = _plain(tmp_path, "busy.jsonl")
    lock = {
        "song": _lock_song,
        "links": _lock_links,
        "artist": _lock_artist,
        "aliases": _lock_aliases,
    }[target](pair)

    with _hold(lock):
        started = time.monotonic()
        text = _merge(report, pair.holder.pk, audit=audit)
        assert time.monotonic() - started < 5

    assert "skip_lock_unavailable: 1" in text
    assert _db_state() == before
    records = _read(audit)
    assert records[-1]["resume_after_id"] == 0
    assert {
        "record": "failed",
        "artist_id": pair.tracked.pk,
        "outcome": cmd.SKIP_LOCKED,
    } in records

    assert "merged: 1" in _merge(
        report, pair.holder.pk, audit=_plain(tmp_path, "b.jsonl")
    )


@pytest.mark.django_db(transaction=True)
def test_resolver_cannot_slip_a_stale_id_in_while_the_merge_holds_the_lock():
    thread, release = _hold_exclusive()
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '300ms'")
            with pytest.raises(OperationalError):
                Artist.objects.create(name="Racer", deezer_id=STALE + 77)
        assert not Artist.objects.filter(deezer_id=STALE + 77).exists()
    finally:
        release.set()
        thread.join(20)


def _hold_exclusive():
    started, release = threading.Event(), threading.Event()

    def worker():
        try:
            with transaction.atomic():
                assert artist_aliases.try_lock_aliases_exclusive()
                started.set()
                release.wait(20)
        finally:
            started.set()
            connection.close()

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(20)
    return thread, release


# -- audit failures and rollback ---------------------------------------------------


@pytest.mark.django_db
def test_plan_fsync_failure_leaves_every_row_unchanged(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    before = _db_state()
    real_write = Command._write_and_sync

    def failing(handle, record):
        if record.get("record") == "plan":
            raise OSError("disk full")
        real_write(handle, record)

    with patch.object(Command, "_write_and_sync", staticmethod(failing)):
        with pytest.raises(OSError, match="disk full"):
            _merge(report, pair.holder.pk, audit=_plain(tmp_path))

    assert _db_state() == before
    end = _read(_plain(tmp_path))[-1]
    assert end["reason"] == "exception" and end["resume_after_id"] == 0


@pytest.mark.django_db
def test_failed_verification_rolls_back_every_write_and_stops(tmp_path):
    first = _scenario(tmp_path, n=0)
    second = _scenario(tmp_path, n=1)
    report = _report(tmp_path, first, second)
    before = _db_state()
    audit = _plain(tmp_path)

    def broken(_self, _plan, _state):
        raise cmd.MergeStop(cmd.MERGE_VERIFY_FAILED, "synthetic mismatch")

    with patch.object(Command, "_merge_verify", broken):
        text = _merge(report, first.holder.pk, second.holder.pk, audit=audit)

    assert "failed_verification: 1" in text and "merge pairs examined: 1" in text
    assert _db_state() == before
    records = _read(audit)
    assert records[-1]["reason"] == cmd.MERGE_VERIFY_FAILED
    assert records[-1]["resume_after_id"] == 0
    # The pre-image was durable even though the transaction rolled back.
    assert "plan" in [r["record"] for r in records]


@pytest.mark.django_db
def test_failure_after_the_writes_rolls_the_whole_pair_back(tmp_path):
    pair = _scenario(tmp_path)
    report = _report(tmp_path, pair)
    before = _db_state()
    stub = SimpleNamespace(
        objects=SimpleNamespace(
            create=lambda **_kw: (_ for _ in ()).throw(RuntimeError("alias write"))
        )
    )

    with patch.object(cmd, "ArtistIdAlias", stub):
        with pytest.raises(RuntimeError, match="alias write"):
            _merge(report, pair.holder.pk, audit=_plain(tmp_path))

    assert _db_state() == before


# -- cursor and audit ----------------------------------------------------------------


@pytest.mark.django_db
def test_cursor_passes_only_durably_completed_pairs_and_after_id_resumes(tmp_path):
    first = _scenario(tmp_path, n=0)
    second = _scenario(tmp_path, n=1)
    report = _report(tmp_path, first, second)
    real_write = Command._write_and_sync

    def failing(handle, record):
        if (
            record.get("record") == "complete"
            and record["artist_id"] == second.tracked.pk
        ):
            raise OSError("disk full")
        real_write(handle, record)

    audit = _plain(tmp_path)
    with patch.object(Command, "_write_and_sync", staticmethod(failing)):
        with pytest.raises(OSError, match="disk full"):
            _merge(report, first.holder.pk, second.holder.pk, audit=audit)

    # The second merge committed but its outcome never became durable.
    assert not Artist.objects.filter(pk=second.holder.pk).exists()
    records = _read(audit)
    assert records[-1]["resume_after_id"] == first.tracked.pk
    assert records[-1]["reason"] == "exception"
    assert [r["record"] for r in records].count("plan") == 2

    before = _db_state()
    text = _merge(
        report,
        first.holder.pk,
        second.holder.pk,
        audit=_plain(tmp_path, "retry.jsonl"),
        after_id=first.tracked.pk,
    )
    assert "already_merged: 1" in text and "merge pairs examined: 1" in text
    assert _db_state() == before


# -- aliases ---------------------------------------------------------------------------


def _alias(artist, value=STALE + 500, provider="deezer"):
    return ArtistIdAlias.objects.create(
        provider=provider, value=str(value), artist=artist, merged_artist_id=1
    )


@pytest.mark.django_db
def test_retired_deezer_id_resolves_to_the_survivor_and_never_creates():
    survivor = Artist.objects.create(name="Survivor Artist", deezer_id=1, gid="s" * 22)
    _alias(survivor)
    before = Artist.objects.count()

    result = resolve_credit("Survivor Artist", deezer_id=STALE + 500)

    assert (result.status, result.artist.pk) == ("found", survivor.pk)
    assert Artist.objects.count() == before


@pytest.mark.django_db
def test_retired_spotify_id_is_generic():
    survivor = Artist.objects.create(name="Survivor Artist", deezer_id=1)
    _alias(survivor, value="q" * 22, provider="spotify")
    assert resolve_credit("Whoever", gid="q" * 22).artist.pk == survivor.pk


@pytest.mark.django_db
def test_retired_id_is_never_attached_or_saved_onto_another_row():
    survivor = Artist.objects.create(name="Survivor Artist", deezer_id=1)
    _alias(survivor)
    other = Artist.objects.create(name="Unrelated Namesake", gid="n" * 22)

    assert _attach_id(other, "deezer_id", STALE + 500) is False
    other.deezer_id = STALE + 500
    with pytest.raises(RetiredArtistIdError):
        other.save(update_fields=["deezer_id"])
    with pytest.raises(RetiredArtistIdError):
        Artist.objects.create(name="Fresh", deezer_id=STALE + 500)
    # Saves that do not write provider ids never consult the alias table.
    survivor.name = "Survivor Renamed"
    survivor.save(update_fields=["name"])
    assert Artist.objects.get(pk=other.pk).deezer_id is None


@pytest.mark.django_db
def test_link_artist_and_identity_resolver_see_retired_ids():
    survivor = Artist.objects.create(name="Survivor Artist", deezer_id=1)
    other = Artist.objects.create(name="Unrelated Namesake", gid="n" * 22)
    _alias(survivor)

    with pytest.raises(CommandError, match="already assigned"):
        # handle() cannot be used: it already passes artist_id twice (pre-existing).
        LinkCommand()._handle_link(other.pk, STALE + 500, dry_run=False, force=False)

    case = SimpleNamespace(incoming_deezer_id=STALE + 500, incoming_gid=None)
    assert _find_incoming(case).pk == survivor.pk


@pytest.mark.django_db
def test_merging_the_survivor_away_moves_its_aliases():
    survivor = Artist.objects.create(name="Survivor Artist", deezer_id=1)
    target = Artist.objects.create(name="Survivor Artist", gid="t" * 22)
    alias = _alias(survivor)

    _merge_artist(survivor, target, StringIO())

    alias.refresh_from_db()
    assert alias.artist_id == target.pk
    assert not Artist.objects.filter(pk=survivor.pk).exists()


@pytest.mark.django_db
def test_stale_id_swap_refuses_an_id_retired_onto_another_artist():
    tracked = _artist()
    songs = _songs(tracked)
    command, plan = _plan(tracked, _fake())
    assert plan.status == cmd.FIX and songs
    other = Artist.objects.create(name="Elsewhere", gid="e" * 22)
    _alias(other, value=plan.new_deezer_id)

    assert command._apply_plan(plan) == cmd.SKIP_HELD
    assert Artist.objects.get(pk=tracked.pk).deezer_id == STALE
