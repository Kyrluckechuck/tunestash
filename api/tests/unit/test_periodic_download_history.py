"""Periodic retry tasks leave a TaskHistory row with the batch outcome.

Synthetic fixtures only; no provider calls.
"""

from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

import pytest

from library_manager.models import Artist, FailureReason, Song, TaskHistory
from library_manager.tasks.maintenance import (
    DownloadDeferred,
    retry_all_missing_known_songs,
    retry_failed_songs,
    validate_undownloaded_songs,
)

FALLBACK = "library_manager.tasks.maintenance._download_deezer_songs_via_fallback"
CAPABILITY = "library_manager.tasks.maintenance.require_download_capability"


@pytest.fixture(name="artist")
def artist_fixture(db):
    return Artist.objects.create(
        name="Test Artist", gid="artist-periodic", tracking_tier=1
    )


def _failed_song(artist, gid="periodic0song000000001"):
    return Song.objects.create(
        name="Test Song",
        gid=gid,
        primary_artist=artist,
        downloaded=False,
        bitrate=0,
        failed_count=1,
        failure_reason=FailureReason.TEMPORARY_ERROR,
        last_failed_at=timezone.now() - timedelta(days=30),
    )


def _only_history():
    history = TaskHistory.objects.get()
    return history


TASKS = [
    pytest.param(retry_failed_songs, "retry_failed_songs", id="retry_failed"),
    pytest.param(
        validate_undownloaded_songs, "validate_undownloaded_songs", id="validate"
    ),
    pytest.param(
        retry_all_missing_known_songs, "retry_all_missing_known_songs", id="all_missing"
    ),
]


@pytest.mark.parametrize("task,name", TASKS)
@patch(CAPABILITY)
def test_batch_gets_a_completed_history_with_counts(_cap, task, name, artist):
    _failed_song(artist)

    with patch(FALLBACK, return_value=(2, 3)) as fallback:
        task()

    history = _only_history()
    assert fallback.call_args.kwargs["task_history"] == history
    assert history.type == "DOWNLOAD"
    assert history.status == "COMPLETED"
    assert name in history.task_id
    assert any("2 downloaded, 3 failed" in m["message"] for m in history.log_messages)


@pytest.mark.parametrize("task,name", TASKS)
@patch(CAPABILITY)
def test_no_history_when_there_is_nothing_to_download(_cap, task, name, artist):
    with patch(FALLBACK) as fallback:
        task()

    fallback.assert_not_called()
    assert not TaskHistory.objects.exists()


@pytest.mark.parametrize("task,name", TASKS)
@patch(CAPABILITY)
def test_rate_limit_deferral_marks_history_failed(_cap, task, name, artist):
    song = _failed_song(artist)

    with patch(FALLBACK, side_effect=DownloadDeferred("Deezer", [song.id])):
        task()

    history = _only_history()
    assert history.status == "FAILED"
    assert "Deezer" in history.error_message


@patch(CAPABILITY)
def test_validate_restores_attempt_stamp_for_deferred_songs(_cap, artist):
    song = _failed_song(artist)
    assert song.last_download_attempt is None

    with patch(FALLBACK, side_effect=DownloadDeferred("Deezer", [song.id])):
        validate_undownloaded_songs()

    song.refresh_from_db()
    assert song.last_download_attempt is None


@patch(CAPABILITY)
def test_unexpected_error_fails_history_and_still_propagates(_cap, artist):
    _failed_song(artist)

    with patch(FALLBACK, side_effect=RuntimeError("synthetic")):
        with pytest.raises(RuntimeError):
            validate_undownloaded_songs()

    history = _only_history()
    assert history.status == "FAILED"
    assert "synthetic" in history.error_message
