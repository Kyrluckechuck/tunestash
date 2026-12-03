"""Re-queueing a task must not destroy its terminal TaskHistory rows.

The deterministic task id is unique on TaskHistory, so a finished row has to
give the id up before the next attempt can claim it. It does that by being
archived under another id, not by being deleted.
"""

from datetime import timedelta
from unittest.mock import MagicMock

from django.utils import timezone

import pytest
from django_celery_results.models import TaskResult

from library_manager.helpers import (
    enqueue_deduped,
    generate_task_id,
    is_task_pending_or_running,
)
from library_manager.models import TaskHistory
from library_manager.tasks.core import create_task_history

TASK_NAME = "library_manager.tasks.download_deezer_track"


@pytest.fixture(name="task_id")
def task_id_fixture():
    return generate_task_id(TASK_NAME, 808)


def _row(task_id, status, **extra):
    return TaskHistory.objects.create(
        task_id=task_id,
        type="DOWNLOAD",
        entity_id="808",
        entity_type="TRACK",
        status=status,
        log_messages=[{"timestamp": "t", "message": "provider outcome kept"}],
        **extra,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["FAILED", "COMPLETED", "CANCELLED"])
def test_terminal_row_survives_requeue_under_an_archived_id(task_id, status):
    old = _row(task_id, status, error_message="Failed to download")

    assert is_task_pending_or_running(task_id) == (False, "")

    old.refresh_from_db()
    assert old.status == status
    assert old.error_message == "Failed to download"
    assert old.log_messages[0]["message"] == "provider outcome kept"
    assert old.entity_id == "808"
    assert old.task_id != task_id
    assert not TaskHistory.objects.filter(task_id=task_id).exists()


@pytest.mark.django_db
def test_enqueue_after_a_failure_keeps_history_and_claims_the_id(task_id):
    old = _row(task_id, "FAILED")
    task = MagicMock()

    published = enqueue_deduped(
        task,
        task_id=task_id,
        args=[808],
        task_type="DOWNLOAD",
        entity_type="TRACK",
        entity_id="808",
    )

    assert published
    task.apply_async.assert_called_once()
    claim = TaskHistory.objects.get(task_id=task_id)
    assert claim.pk != old.pk and claim.status == "PENDING"
    old.refresh_from_db()
    assert old.status == "FAILED"
    assert TaskHistory.objects.filter(entity_id="808").count() == 2


@pytest.mark.django_db
def test_repeated_requeues_each_keep_their_own_history_row(task_id):
    task = MagicMock()
    for _ in range(3):
        assert enqueue_deduped(
            task,
            task_id=task_id,
            args=[808],
            task_type="DOWNLOAD",
            entity_type="TRACK",
            entity_id="808",
        )
        TaskHistory.objects.filter(task_id=task_id).update(status="FAILED")

    assert TaskHistory.objects.filter(entity_id="808").count() == 3
    assert len(set(TaskHistory.objects.values_list("task_id", flat=True))) == 3


@pytest.mark.django_db
def test_no_duplicate_concurrent_task_while_a_claim_is_active(task_id):
    task = MagicMock()
    kwargs = {
        "task_id": task_id,
        "args": [808],
        "task_type": "DOWNLOAD",
        "entity_type": "TRACK",
        "entity_id": "808",
    }

    assert enqueue_deduped(task, **kwargs)
    assert not enqueue_deduped(task, **kwargs)

    task.apply_async.assert_called_once()
    assert TaskHistory.objects.filter(entity_id="808").count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["PENDING", "RUNNING"])
def test_active_row_blocks_and_is_left_alone(task_id, status):
    row = _row(task_id, status)

    pending, reason = is_task_pending_or_running(task_id)

    assert pending and f"TaskHistory.status={status}" in reason
    row.refresh_from_db()
    assert row.task_id == task_id


@pytest.mark.django_db
def test_expired_never_started_claim_is_still_reclaimed(task_id):
    claim = _row(task_id, "PENDING")
    TaskHistory.objects.filter(pk=claim.pk).update(
        started_at=timezone.now() - timedelta(hours=7)
    )

    assert is_task_pending_or_running(task_id) == (False, "")

    assert not TaskHistory.objects.filter(entity_id="808").exists()


@pytest.mark.django_db
def test_task_body_gets_a_fresh_row_after_a_non_claiming_dedup_check(task_id):
    # Callers that check and then publish without a claim (periodic sync,
    # subsonic sync) rely on the task body creating its own row.
    old = _row(task_id, "COMPLETED")
    is_task_pending_or_running(task_id)

    fresh = create_task_history(
        task_id=task_id, task_type="DOWNLOAD", entity_id="808", entity_type="TRACK"
    )

    assert fresh.pk != old.pk
    assert fresh.status == "PENDING"
    old.refresh_from_db()
    assert old.status == "COMPLETED"


@pytest.mark.django_db
def test_terminal_task_result_does_not_block_and_is_not_needed_to_requeue(task_id):
    result = TaskResult.objects.create(
        task_id=task_id, task_name=TASK_NAME, status="SUCCESS"
    )

    assert is_task_pending_or_running(task_id) == (False, "")

    assert TaskResult.objects.filter(pk=result.pk).exists()


@pytest.mark.django_db
def test_active_task_result_still_blocks(task_id):
    TaskResult.objects.create(task_id=task_id, task_name=TASK_NAME, status="STARTED")

    pending, reason = is_task_pending_or_running(task_id)

    assert pending and "TaskResult.status=STARTED" in reason
