"""Offline restoration of synthetic, audited narrow merges."""

# pylint: disable=protected-access

import json
import threading
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, close_old_connections

import pytest
from test_repair_stale_artist_ids import _hold
from test_repair_stale_artist_merge import _db_state, _merge, _report, _scenario

from library_manager.management.commands.repair_stale_artist_ids import Command
from library_manager.models import Artist, ArtistIdAlias, ContributingArtist


def _rollback(source, target):
    out = StringIO()
    call_command(
        "repair_stale_artist_ids",
        rollback_audit=str(source),
        apply=True,
        audit_file=str(target),
        stdout=out,
    )
    return out.getvalue()


@pytest.mark.django_db(transaction=True)
def test_restore_and_reconcile(tmp_path):
    pair = _scenario(tmp_path)
    before = _db_state()
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    assert "rolled_back" in _rollback(source, tmp_path / "rollback.jsonl")
    assert _db_state() == before
    assert "already_rolled_back" in _rollback(source, tmp_path / "retry.jsonl")
    assert _db_state() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["name", "occupied", "alias", "link", "graph"])
def test_refuse_changed_postimage(tmp_path, change):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    if change == "name":
        Artist.objects.filter(pk=pair.tracked.pk).update(name="Changed")
    elif change == "occupied":
        Artist.objects.create(pk=pair.holder.pk, name="New occupant", deezer_id=999999)
    elif change == "alias":
        ArtistIdAlias.objects.create(
            provider="deezer", value="123456789", artist=pair.tracked
        )
    elif change == "link":
        ContributingArtist.objects.create(artist=pair.tracked, song=pair.songs[0])
    else:
        type(pair.songs[0]).objects.filter(pk=pair.songs[0].pk).update(isrc="CHANGED")
    before = _db_state()
    with pytest.raises(CommandError):
        _rollback(source, tmp_path / "rollback.jsonl")
    assert _db_state() == before


@pytest.mark.django_db(transaction=True)
def test_busy_keeper_nowait(tmp_path):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    before = _db_state()
    with _hold(
        lambda: list(Artist.objects.select_for_update().filter(pk=pair.tracked.pk))
    ):
        with pytest.raises(OperationalError):
            _rollback(source, tmp_path / "busy.jsonl")
    assert _db_state() == before


@pytest.mark.django_db(transaction=True)
def test_unknown_commit_outcome_reconciles(tmp_path):
    pair = _scenario(tmp_path)
    before = _db_state()
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    write = Command._write_and_sync

    def fail_complete(handle, record):
        if record["record"] == "rollback_complete":
            raise OSError("completion fsync failed")
        return write(handle, record)

    with patch.object(Command, "_write_and_sync", side_effect=fail_complete):
        with pytest.raises(OSError):
            _rollback(source, tmp_path / "unknown.jsonl")
    assert _db_state() == before
    assert "already_rolled_back" in _rollback(source, tmp_path / "retry.jsonl")


@pytest.mark.django_db(transaction=True)
def test_plan_fsynced_before_writes(tmp_path):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    before = _db_state()
    write = Command._write_and_sync

    def inspect(handle, record):
        if record["record"] == "rollback_plan":
            assert _db_state() == before
        return write(handle, record)

    with patch.object(Command, "_write_and_sync", side_effect=inspect):
        _rollback(source, tmp_path / "rollback.jsonl")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("invalid", ["incomplete", "legacy", "missing_field"])
def test_invalid_journal_refused(tmp_path, invalid):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    records = [json.loads(line) for line in source.read_text().splitlines()]
    if invalid == "incomplete":
        records = [r for r in records if r.get("record") != "complete"]
    else:
        plan = next(r for r in records if r.get("record") == "plan")
        del plan[
            "full_precision_preimages" if invalid == "legacy" else "holder_preimage"
        ]
    source.write_text("".join(json.dumps(r) + "\n" for r in records))
    before = _db_state()
    with pytest.raises(CommandError):
        _rollback(source, tmp_path / "rollback.jsonl")
    assert _db_state() == before


@pytest.mark.django_db(transaction=True)
def test_concurrent_change_before_lock_is_refused(tmp_path):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    lock = Command._rollback_lock
    errors = []

    def writer():
        close_old_connections()
        try:
            Artist.objects.filter(pk=pair.tracked.pk).update(name="Concurrent change")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            errors.append(exc)
        finally:
            close_old_connections()

    def changed(command, plan):
        thread = threading.Thread(target=writer)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert not errors
        return lock(command, plan)

    with patch.object(Command, "_rollback_lock", changed):
        with pytest.raises(CommandError, match="live state differs"):
            _rollback(source, tmp_path / "rollback.jsonl")
    assert Artist.objects.get(pk=pair.tracked.pk).name == "Concurrent change"
    assert not Artist.objects.filter(pk=pair.holder.pk).exists()
    assert ArtistIdAlias.objects.filter(artist=pair.tracked).count() == 1


@pytest.mark.django_db(transaction=True)
def test_directory_fsync_failure_prevents_writes(tmp_path):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    before = _db_state()
    with patch(
        "library_manager.management.commands.repair_stale_artist_ids.os.fsync",
        side_effect=[None, OSError("directory fsync failed")],
    ):
        with pytest.raises(OSError, match="directory fsync"):
            _rollback(source, tmp_path / "rollback.jsonl")
    assert _db_state() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failure", ["plan", "midwrite"])
def test_failure_atomic(tmp_path, failure):
    pair = _scenario(tmp_path)
    source = tmp_path / "merge.jsonl"
    _merge(_report(tmp_path, pair), pair.holder.pk, audit=source)
    before = _db_state()
    method = "_write_and_sync" if failure == "plan" else "_rollback_verify"
    with patch.object(Command, method, side_effect=OSError("synthetic failure")):
        with pytest.raises(OSError):
            _rollback(source, tmp_path / "rollback.jsonl")
    assert _db_state() == before
