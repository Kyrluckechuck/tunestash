"""Merge mode keeps a valid audio file instead of deleting and re-downloading it.

Synthetic data only; the audio validator is faked and nothing touches the network.
"""

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

import pytest
from downloader.providers.validation import (
    AudioFormat,
    AudioInfo,
    ValidationResult,
)

from library_manager.management.commands.repair_song_identity import TrackTruth
from library_manager.models import Album, Artist, Song
from library_manager.tasks import TaskPriority

COMMAND = "library_manager.management.commands.repair_song_identity"
TRUTH_DURATION_MS = 147_000


@pytest.fixture(autouse=True)
def same_release(monkeypatch):
    monkeypatch.setattr(
        f"{COMMAND}.fetch_album_identity",
        lambda album: SimpleNamespace(upc="197190945775"),
    )


@pytest.fixture(name="durations")
def durations_fixture(monkeypatch):
    """Map of file path -> measured duration (ms); absent means unparseable."""
    measured: dict[str, int] = {}

    class FakeValidator:
        def validate(self, file_path, expected_duration_ms=None, expected_format=None):
            duration = measured.get(str(file_path))
            if duration is None:
                return ValidationResult(False, None, ["unparseable"], [])
            info = AudioInfo(
                format=AudioFormat.AAC,
                duration_ms=duration,
                bitrate_kbps=256,
                sample_rate=44100,
                channels=2,
                bits_per_sample=None,
                file_size_bytes=5,
            )
            return ValidationResult(True, info, [], [])

    monkeypatch.setattr(f"{COMMAND}.AudioValidator", FakeValidator)
    return measured


def _truth(duration_ms=TRUTH_DURATION_MS):
    return TrackTruth(
        title="Test Track One",
        isrc="TEST00000001",
        deezer_track_id=900101,
        deezer_album_id=900103,
        artist_name="Test Artist A",
        artist_deezer_id=1650547,
        all_artist_names=("Test Artist A",),
        duration_ms=duration_ms,
        local_album_ok=False,
        reason=None,
        sp_album_id="synthetic-album-gid-b",
        sp_album_upc="197190945775",
    )


@pytest.fixture(name="pair")
def pair_fixture(db):
    artist = Artist.objects.create(name="Merge artist", deezer_id=9902001)
    wrong = Album.objects.create(name="Wrong", artist=artist, deezer_id=900104)
    right = Album.objects.create(name="Right", artist=artist, deezer_id=900103)
    keep = Song.objects.create(
        id=900003,
        name="Test Track One",
        gid="synthetic-track-gid",
        primary_artist=artist,
        isrc="TEST00000001",
        deezer_id=900102,
        album=wrong,
        downloaded=False,
    )
    drop = Song.objects.create(
        id=900002,
        name="Test Track One",
        primary_artist=artist,
        isrc="TEST00000001",
        deezer_id=900101,
        album=right,
        downloaded=False,
    )
    return keep, drop


def _attach(song, path, *, bitrate=256, matched_title="evidence"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio")
    song.set_file_path(str(path))
    song.downloaded = True
    song.bitrate = bitrate
    song.matched_title = matched_title
    song.save(update_fields=["file_path_ref", "downloaded", "bitrate", "matched_title"])


def _merge(tmp_path, root, *, apply=True, truth=None):
    output = StringIO()
    audit = tmp_path / "audit.json"
    with (
        patch(f"{COMMAND}.fetch_truth", return_value=truth or _truth()),
        patch(
            "library_manager.helpers.enqueue_download_deezer_track", return_value=True
        ) as queue,
        override_settings(OUTPUT_PATH=str(root)),
    ):
        kwargs = {"audit_file": str(audit)} if apply else {}
        call_command(
            "repair_song_identity",
            merge_into="900003:900002",
            apply=apply,
            stdout=output,
            **kwargs,
        )
    record = json.loads(audit.read_text())[0] if apply else None
    return queue, record, output.getvalue()


@pytest.mark.django_db
def test_keep_file_is_preferred_and_duplicate_copy_is_removed(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    keep_file, drop_file = root / "a" / "keep.m4a", root / "a" / "drop.m4a"
    _attach(keep, keep_file)
    _attach(drop, drop_file, matched_title="drop evidence")
    durations[str(keep_file)] = TRUTH_DURATION_MS + 500
    durations[str(drop_file)] = TRUTH_DURATION_MS

    queue, record, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    assert keep.downloaded is True and keep.bitrate == 256
    assert keep.matched_title == "evidence"
    assert keep.file_path == str(keep_file)
    assert keep_file.exists()
    assert not drop_file.exists()
    queue.assert_not_called()
    assert record["merge"]["survivor_file"]["source"] == "keep"


@pytest.mark.django_db
def test_duplicate_file_is_adopted_when_keep_has_none(pair, durations, tmp_path):
    keep, drop = pair
    root = tmp_path / "music"
    drop_file = root / "a" / "drop.m4a"
    _attach(drop, drop_file, bitrate=320, matched_title="drop evidence")
    drop_ref_id = drop.file_path_ref_id
    durations[str(drop_file)] = TRUTH_DURATION_MS

    queue, record, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    assert keep.file_path_ref_id == drop_ref_id
    assert keep.file_path == str(drop_file)
    assert keep.downloaded is True and keep.bitrate == 320
    assert keep.matched_title == "drop evidence"
    assert drop_file.exists()
    assert not Song.objects.filter(id=900002).exists()
    queue.assert_not_called()
    survivor = record["merge"]["survivor_file"]
    assert survivor["source"] == "drop" and survivor["file_path_ref_id"] == drop_ref_id
    assert record["rollback"]["drop"]["file_path_ref_id"] == drop_ref_id
    assert record["rollback"]["keep"]["file_path_ref_id"] is None
    assert record["changes"]["song"]["file_path_ref_id"] == drop_ref_id


@pytest.mark.django_db
def test_invalid_keep_file_is_replaced_by_the_verified_duplicate(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    keep_file, drop_file = root / "a" / "keep.m4a", root / "a" / "drop.m4a"
    _attach(keep, keep_file)
    _attach(drop, drop_file)
    durations[str(keep_file)] = 300_000  # a different edit of the recording
    durations[str(drop_file)] = TRUTH_DURATION_MS

    queue, _, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    assert keep.file_path == str(drop_file)
    assert drop_file.exists()
    assert not keep_file.exists()
    queue.assert_not_called()


@pytest.mark.django_db
def test_without_a_valid_file_the_old_reset_and_redownload_still_happen(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    keep_file, drop_file = root / "a" / "keep.m4a", root / "a" / "drop.m4a"
    _attach(keep, keep_file)
    _attach(drop, drop_file)

    queue, _, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    assert keep.downloaded is False and keep.bitrate == 0
    assert keep.file_path is None and keep.matched_title is None
    assert not keep_file.exists() and not drop_file.exists()
    queue.assert_called_once_with(keep.id, priority=TaskPriority.TRACK_DOWNLOAD)


@pytest.mark.django_db
def test_file_still_referenced_by_another_song_is_never_deleted(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    shared = root / "a" / "shared.m4a"
    _attach(drop, shared)
    other = Song.objects.create(
        name="other",
        gid="g-other",
        primary_artist=keep.primary_artist,
        deezer_id=777,
        file_path_ref=drop.file_path_ref,
    )
    durations[str(shared)] = TRUTH_DURATION_MS

    queue, _, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    other.refresh_from_db()
    assert shared.exists()
    assert keep.file_path == str(shared) and other.file_path == str(shared)
    queue.assert_not_called()


@pytest.mark.django_db
def test_unknown_duration_never_verifies_a_file(pair, durations, tmp_path):
    keep, drop = pair
    root = tmp_path / "music"
    keep_file, drop_file = root / "a" / "keep.m4a", root / "a" / "drop.m4a"
    _attach(keep, keep_file)
    _attach(drop, drop_file)
    durations[str(keep_file)] = TRUTH_DURATION_MS
    durations[str(drop_file)] = TRUTH_DURATION_MS

    queue, record, _ = _merge(tmp_path, root, truth=_truth(duration_ms=0))

    keep.refresh_from_db()
    assert record["merge"]["survivor_file"]["source"] is None
    assert keep.downloaded is False and keep.file_path is None
    queue.assert_called_once_with(keep.id, priority=TaskPriority.TRACK_DOWNLOAD)


@pytest.mark.django_db
def test_symlink_to_the_survivor_file_never_removes_the_real_file(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    real = root / "a" / "real.m4a"
    link = root / "b" / "link.m4a"
    _attach(drop, real)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    keep.set_file_path(str(link))
    keep.downloaded = True
    keep.save(update_fields=["file_path_ref", "downloaded"])
    durations[str(real)] = TRUTH_DURATION_MS
    durations[str(link)] = TRUTH_DURATION_MS

    queue, record, _ = _merge(tmp_path, root)

    keep.refresh_from_db()
    assert record["merge"]["survivor_file"]["source"] == "keep"
    assert real.exists() and Path(keep.file_path).resolve() == real.resolve()
    queue.assert_not_called()


@pytest.mark.django_db
def test_duplicate_symlinked_to_the_survivor_leaves_the_real_file(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    real = root / "a" / "real.m4a"
    link = root / "b" / "link.m4a"
    _attach(keep, real)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    drop.set_file_path(str(link))
    drop.save(update_fields=["file_path_ref"])
    durations[str(real)] = TRUTH_DURATION_MS
    durations[str(link)] = TRUTH_DURATION_MS

    _merge(tmp_path, root)

    keep.refresh_from_db()
    assert real.exists() and keep.file_path == str(real)


@pytest.mark.django_db
def test_dry_run_reports_the_survivor_file_and_changes_nothing(
    pair, durations, tmp_path
):
    keep, drop = pair
    root = tmp_path / "music"
    drop_file = root / "a" / "drop.m4a"
    _attach(drop, drop_file)
    durations[str(drop_file)] = TRUTH_DURATION_MS

    queue, _, text = _merge(tmp_path, root, apply=False)

    assert "survivor file" in text and "drop" in text
    keep.refresh_from_db()
    assert keep.file_path is None
    assert Song.objects.filter(id=900002).exists()
    assert drop_file.exists()
    queue.assert_not_called()
