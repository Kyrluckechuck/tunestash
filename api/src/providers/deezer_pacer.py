"""Shared, cross-process pacer for Deezer public API requests.

Deezer allows about 50 requests per 5 seconds per IP and answers excess with
``{"error": {"code": 4, "message": "Quota limit exceeded"}}``. Every worker,
the web process and queuetip share that IP, so pacing must be global.

Each request reserves the next free start slot in one ``APIRateLimitState``
row before it is sent; slots are ``MIN_INTERVAL_SECONDS`` apart, so no 5s
window can hold more than ``5 / MIN_INTERVAL_SECONDS`` starts. The row lock is
held only for the reservation; the caller sleeps until its slot afterwards.
Any database failure raises instead of sending (fail closed).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any, Optional

from django.db import connection, transaction
from django.utils import timezone

import deezer.exceptions  # pylint: disable=import-error

API_NAME = "deezer_pacer"
# 40 starts per 5s leaves 20% headroom under Deezer's 50.
MIN_INTERVAL_SECONDS = 5.0 / 40
# Longest a caller will wait for its slot; beyond this it is deferred so
# Celery tasks reschedule instead of occupying a worker.
MAX_WAIT_SECONDS = 15.0
# Deezer's window is 5s; a code-4 answer blocks every process for two windows.
QUOTA_BLOCK_SECONDS = 10

QUOTA_ERROR_CODE = 4

_ADVISORY_LOCK_KEY = 0x44454552_50414345  # "DEERPACE"


class DeezerRateLimited(deezer.exceptions.DeezerAPIException):
    """No request was answered because of pacing; retry after a delay.

    Subclasses ``DeezerAPIException`` so callers that already degrade on
    Deezer errors keep doing so; task code catches this to reschedule.
    """

    retry_after_seconds: int = QUOTA_BLOCK_SECONDS


class DeezerDisabled(deezer.exceptions.DeezerAPIException):
    """Deezer is switched off; unlike a rate limit, retrying will not help."""


class DeezerPacerDeferred(DeezerRateLimited):
    """Not admitted: the next slot is too far away. Nothing was sent."""

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class DeezerPacerUnavailable(DeezerRateLimited):
    """The pacer's database is unavailable. Nothing was sent."""

    retry_after_seconds = 30


class DeezerQuotaExceeded(DeezerRateLimited, deezer.exceptions.DeezerErrorResponse):
    """Deezer answered error code 4 (Quota limit exceeded)."""

    def __init__(self, json_data: Any) -> None:
        super().__init__(json_data)
        self.args = (json_data,)


def is_quota_error(exc: BaseException) -> bool:
    data = getattr(exc, "json_data", None)
    if not isinstance(data, dict):
        return False
    error = data.get("error")
    return isinstance(error, dict) and error.get("code") == QUOTA_ERROR_CODE


def _row() -> Any:
    from library_manager.models import APIRateLimitState

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_ADVISORY_LOCK_KEY])
    return (
        APIRateLimitState.objects.select_for_update().get_or_create(
            api_name=API_NAME,
            defaults={"max_requests_per_second": 1.0 / MIN_INTERVAL_SECONDS},
        )
    )[0]


def get_state() -> Any:
    with transaction.atomic():
        return _row()


def reserve(
    *, max_wait_seconds: float = MAX_WAIT_SECONDS, now: Optional[datetime] = None
) -> float:
    """Reserve the next request slot; return seconds to wait before sending.

    ``window_start`` holds the next free slot and ``limited_until`` a shared
    quota block. Raises :class:`DeezerPacerDeferred` without reserving when the
    slot is more than ``max_wait_seconds`` away.
    """
    try:
        with transaction.atomic():
            row = _row()
            current = now or timezone.now()
            slot = current
            for bound in (row.window_start, row.limited_until):
                if bound is not None and bound > slot:
                    slot = bound
            wait = (slot - current).total_seconds()
            if wait > max_wait_seconds:
                raise DeezerPacerDeferred(
                    f"Deezer slot {wait:.1f}s away; retry later",
                    retry_after_seconds=max(1, int(wait) + 1),
                )
            row.window_start = slot + timedelta(seconds=MIN_INTERVAL_SECONDS)
            row.request_count += 1
            row.save(update_fields=["window_start", "request_count"])
            return wait
    except DeezerPacerDeferred:
        raise
    except Exception as exc:
        raise DeezerPacerUnavailable(
            f"Deezer pacer unavailable; no request was sent ({exc})"
        ) from exc


def record_quota_block(now: Optional[datetime] = None) -> None:
    """Block every process after a code-4 answer; never shortens a block."""
    try:
        with transaction.atomic():
            row = _row()
            current = now or timezone.now()
            until = current + timedelta(seconds=QUOTA_BLOCK_SECONDS)
            if row.limited_until is None or until > row.limited_until:
                row.limited_until = until
                row.is_rate_limited = True
                row.save(update_fields=["limited_until", "is_rate_limited"])
    except Exception:  # pylint: disable=broad-exception-caught
        # The caller still raises; later reservations keep pacing.
        pass


def paced_request(send: Any) -> Any:
    """Reserve a slot, wait for it outside any lock, then call ``send()``."""
    from .deezer import deezer_enabled  # pylint: disable=import-outside-toplevel

    if not deezer_enabled():
        raise DeezerDisabled("Deezer is disabled")
    wait = reserve()
    if wait > 0:
        time.sleep(wait)
    try:
        return send()
    except deezer.exceptions.DeezerErrorResponse as exc:
        if is_quota_error(exc) and not isinstance(exc, DeezerQuotaExceeded):
            record_quota_block()
            raise DeezerQuotaExceeded(exc.json_data) from exc
        raise
