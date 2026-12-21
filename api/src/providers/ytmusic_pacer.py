"""Shared, cross-process pacer for YouTube Music (ytmusicapi) requests.

YouTube Music has no documented quota; the unofficial web client is simply
throttled/blocked when it looks like a bot. Every worker and the web process
share one IP, so pacing is global, using the same slot-reservation pattern as
``deezer_pacer``: each call reserves the next free start slot in one
``APIRateLimitState`` row (``MIN_INTERVAL_SECONDS`` apart), then sleeps until
its slot outside any lock. A database failure raises instead of sending
(fail closed). An HTTP 429 answer blocks every process for a while.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any, Optional

from django.db import connection, transaction
from django.utils import timezone

API_NAME = "ytmusic_pacer"
# Two requests per second: metadata volumes are small, and this stays well
# below anything resembling automated bulk scraping.
MIN_INTERVAL_SECONDS = 0.5
# Longest a caller waits for its slot before being deferred to retry later.
MAX_WAIT_SECONDS = 15.0
# Shared block after YouTube answers 429 / "too many requests".
RATE_LIMIT_BLOCK_SECONDS = 60

_ADVISORY_LOCK_KEY = 0x59544D55_53504143  # "YTMUSPAC"


class YouTubeMusicRateLimited(Exception):
    """No request was answered because of pacing; retry after a delay."""

    retry_after_seconds: int = RATE_LIMIT_BLOCK_SECONDS


class YouTubeMusicPacerDeferred(YouTubeMusicRateLimited):
    """Not admitted: the next slot is too far away. Nothing was sent."""

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class YouTubeMusicPacerUnavailable(YouTubeMusicRateLimited):
    """The pacer's database is unavailable. Nothing was sent."""

    retry_after_seconds = 30


class YouTubeMusicRateLimitExceeded(YouTubeMusicRateLimited):
    """YouTube answered HTTP 429."""


def is_rate_limit_error(exc: BaseException) -> bool:
    """True when a ytmusicapi error is an HTTP 429 / too-many-requests answer."""
    text = str(exc).lower()
    return "429" in text or "too many requests" in text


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
    block. Raises :class:`YouTubeMusicPacerDeferred` without reserving when the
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
                raise YouTubeMusicPacerDeferred(
                    f"YouTube Music slot {wait:.1f}s away; retry later",
                    retry_after_seconds=max(1, int(wait) + 1),
                )
            row.window_start = slot + timedelta(seconds=MIN_INTERVAL_SECONDS)
            row.request_count += 1
            row.save(update_fields=["window_start", "request_count"])
            return wait
    except YouTubeMusicPacerDeferred:
        raise
    except Exception as exc:
        raise YouTubeMusicPacerUnavailable(
            f"YouTube Music pacer unavailable; no request was sent ({exc})"
        ) from exc


def record_rate_limit_block(now: Optional[datetime] = None) -> None:
    """Block every process after a 429 answer; never shortens a block."""
    try:
        with transaction.atomic():
            row = _row()
            current = now or timezone.now()
            until = current + timedelta(seconds=RATE_LIMIT_BLOCK_SECONDS)
            if row.limited_until is None or until > row.limited_until:
                row.limited_until = until
                row.is_rate_limited = True
                row.save(update_fields=["limited_until", "is_rate_limited"])
    except Exception:  # pylint: disable=broad-exception-caught
        # The caller still raises; later reservations keep pacing.
        pass


def paced_request(send: Any) -> Any:
    """Reserve a slot, wait for it outside any lock, then call ``send()``."""
    wait = reserve()
    if wait > 0:
        time.sleep(wait)
    try:
        return send()
    except YouTubeMusicRateLimited:
        raise
    except Exception as exc:
        if is_rate_limit_error(exc):
            record_rate_limit_block()
            raise YouTubeMusicRateLimitExceeded(str(exc)) from exc
        raise
