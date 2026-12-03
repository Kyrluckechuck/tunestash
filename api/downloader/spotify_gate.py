"""Shared, cross-process admission gate for Spotify Web API requests.

The old adapter did ``check -> send -> record``: the check released its DB
transaction before the network call, so several Celery workers could all pass
the check and send before any response was recorded. This module replaces that
with an atomic pre-send reservation. All state lives in one Postgres row and is
serialized with an advisory lock; the lock is held only for a short DB
transaction, never across a network call or sleep.

Concurrency bound is soft: a permit's lease (``LEASE_SECONDS``) is not
renewed, and ``requests`` timeouts bound connect and each read, not total
response time. A response that drips past the lease frees its slot early, so
``MAX_IN_FLIGHT`` is best-effort; start spacing and the rolling-window cap are
enforced at admission and remain exact.

The gate is intentionally additive: it does not change ``SpotifyRateLimitState``
or any queue's HTTP paths. Callers opt in by wrapping a provider call with
:func:`reserve` and :func:`finish`.
"""

from __future__ import annotations

import logging
import math
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone_utc
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Generator, Optional

from django.db import connection, transaction
from django.utils import timezone

from library_manager.models import SpotifyGateState, SpotifyRateLimitState

logger = logging.getLogger(__name__)

# Maximum time an *interactive caller* will wait in one admission attempt.
# This is a caller-side budget only. It must never shorten a server-provided
# Retry-After persisted as blocked_until: a 429 with Retry-After: 21600 (six
# hours) blocks every process for the full six hours even though no single
# interactive request waits more than 300s.
MAX_RATE_LIMIT_WAIT_SECONDS = 300

# Validation guardrail for absurd/overflowing Retry-After values. This is not
# a shortening cap: every plausible server delay (including multi-hour quota
# blocks) is preserved verbatim. Only values beyond one week are rejected.
MAX_VALID_RETRY_AFTER_SECONDS = 7 * 24 * 3600
DEFAULT_RETRY_AFTER_SECONDS = 60

# Smallest wait returned when a limit applies (never a zero "go" without a permit).
MIN_POSITIVE_WAIT_SECONDS = 0.001

# One advisory lock key for the whole application (shared by every process).
_ADVISORY_LOCK_KEY = 0x53504F54_59474954  # "SPOTIGIT"


class Priority(Enum):
    """Admission priority. Interactive work may wait; bulk work stops."""

    INTERACTIVE = "interactive"
    BULK = "bulk"


_current_priority: ContextVar[Priority] = ContextVar(
    "spotify_gate_priority", default=Priority.INTERACTIVE
)


def get_priority() -> Priority:
    return _current_priority.get()


@contextmanager
def set_priority(priority: Priority) -> Generator[None]:
    """Set the gate priority for this context and always restore the prior one.

    ContextVars are per-thread/per-async-task, so this is safe with both plain
    workers and ``sync_to_async`` execution.
    """
    token = _current_priority.set(priority)
    try:
        yield
    finally:
        _current_priority.reset(token)


class SpotifyGateError(RuntimeError):
    """Base class for fail-closed gate outcomes."""

    def __init__(self, message: str, retry_after_seconds: int = 0):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class SpotifyGateUnavailable(SpotifyGateError):
    """The gate's database is unavailable; the caller must not send."""


class SpotifyGateDeferred(SpotifyGateError):
    """The request was not admitted; the caller should stop, not retry."""


@dataclass(frozen=True)
class Admission:
    """Result of :func:`reserve`.

    ``permit_id`` is set only when a request was actually reserved. When only
    ``wait_seconds`` is set, the caller should sleep outside the DB transaction
    and call :func:`reserve` once more before sending.
    """

    wait_seconds: float
    permit_id: Optional[str] = None

    def __post_init__(self) -> None:
        # Invariant: a request is admitted if and only if it holds a permit.
        # A permit-less admission must be a real (positive) wait, never "go".
        if self.permit_id is None and not self.wait_seconds > 0:
            raise ValueError("an Admission without a permit must have wait > 0")

    @property
    def admitted(self) -> bool:
        return self.permit_id is not None


def parse_retry_after(
    value: Optional[str],
    *,
    default: int = DEFAULT_RETRY_AFTER_SECONDS,
) -> int:
    """Parse a Retry-After header (delta-seconds or HTTP-date) in full.

    This never shortens a server-provided delay, even beyond the one-week
    guardrail. Values above the guardrail are handled in :func:`finish` by
    failing closed for manual review, never by an early automatic retry.
    """
    if not value:
        return default
    value = value.strip()
    seconds: Optional[float] = None
    try:
        seconds = float(value)
    except ValueError:
        pass
    if seconds is None:
        try:
            when = parsedate_to_datetime(value)
            seconds = (
                when - datetime.now(tz=when.tzinfo or dt_timezone_utc.utc)
            ).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = None
    # NaN/Inf (e.g. "nan", "inf", "1e999") are not valid delays: use the
    # conservative default rather than raising or treating them as zero.
    if seconds is None or not math.isfinite(seconds):
        return default
    return max(0, int(seconds))


def _gate_transaction():
    """Serialize all admissions across processes, then lock the singleton row."""
    return transaction.atomic()


def _row() -> SpotifyGateState:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_ADVISORY_LOCK_KEY])
    return SpotifyGateState.objects.select_for_update().get_or_create(
        key="spotify_request_gate"
    )[0]


def _prune(row: SpotifyGateState, now: datetime) -> None:
    """Drop start timestamps outside the rolling window."""
    cutoff = (now - timedelta(seconds=row.ROLLING_WINDOW_SECONDS)).timestamp()
    # Strict: a start exactly at the cutoff has aged out, so the oldest kept
    # start always yields a strictly positive wait.
    row.rolling_starts = [ts for ts in row.rolling_starts if float(ts) > cutoff]


def _effective_block(row: SpotifyGateState, now: datetime) -> Optional[datetime]:
    """Latest active block across the gate and the legacy limiter row.

    Old (pre-gate) workers still write ``SpotifyRateLimitState.rate_limited_until``
    during a rolling deploy, so both stores are honored until they drain. The
    legacy row is only read here, never cleared or modified.
    """
    legacy_until = (
        SpotifyRateLimitState.objects.filter(key="spotify_rate_limit")
        .values_list("rate_limited_until", flat=True)
        .first()
    )
    candidates = [
        until
        for until in (row.blocked_until, legacy_until)
        if until is not None and until > now
    ]
    return max(candidates) if candidates else None


def _live_permits(row: SpotifyGateState, now: datetime) -> dict[str, datetime]:
    """Return live permits, dropping those whose lease has expired."""
    live: dict[str, datetime] = {}
    for token, raw_expiry in (row.permits or {}).items():
        try:
            expiry = datetime.fromisoformat(str(raw_expiry))
        except (TypeError, ValueError):
            continue  # malformed lease: drop it
        if expiry > now:
            live[token] = expiry
    row.permits = {token: expiry.isoformat() for token, expiry in live.items()}
    return live


def _deferred_or_wait(
    priority: Priority,
    wait_seconds: float,
    *,
    retry_after: int,
    max_wait_seconds: float,
) -> Admission:
    """Interactive callers get a bounded wait; bulk callers stop immediately."""
    # Callers only reach here when a limit applies, so the wait is never zero:
    # a sub-millisecond remainder still must not be treated as admission.
    wait_seconds = max(wait_seconds, MIN_POSITIVE_WAIT_SECONDS)
    if priority is Priority.BULK or wait_seconds > max_wait_seconds:
        raise SpotifyGateDeferred(
            "Spotify request not admitted; stop this job and retry later "
            f"(wait {wait_seconds:.1f}s)",
            retry_after_seconds=max(retry_after, int(wait_seconds)),
        )
    return Admission(wait_seconds=wait_seconds)


def reserve(
    priority: Priority = Priority.INTERACTIVE,
    *,
    max_wait_seconds: float = MAX_RATE_LIMIT_WAIT_SECONDS,
    now: Optional[datetime] = None,
) -> Admission:
    """Atomically admit (or bound-wait) one request.

    Never performs network I/O or sleeps while holding a DB transaction.
    """
    try:
        with _gate_transaction():
            row = _row()
            current = now or timezone.now()

            blocked_until = _effective_block(row, current)
            if blocked_until is not None:
                wait = (blocked_until - current).total_seconds()
                return _deferred_or_wait(
                    priority,
                    wait,
                    retry_after=int(wait),
                    max_wait_seconds=max_wait_seconds,
                )

            permits = _live_permits(row, current)
            if len(permits) >= row.MAX_IN_FLIGHT:
                wait = (min(permits.values()) - current).total_seconds()
                return _deferred_or_wait(
                    priority,
                    wait,
                    retry_after=int(wait),
                    max_wait_seconds=max_wait_seconds,
                )

            _prune(row, current)
            if len(row.rolling_starts) >= row.MAX_STARTS_PER_WINDOW:
                oldest = datetime.fromtimestamp(
                    float(row.rolling_starts[0]), tz=dt_timezone_utc.utc
                )
                wait = (
                    oldest + timedelta(seconds=row.ROLLING_WINDOW_SECONDS) - current
                ).total_seconds()
                return _deferred_or_wait(
                    priority,
                    wait,
                    retry_after=max(0, int(wait)),
                    max_wait_seconds=max_wait_seconds,
                )

            if row.started_at is not None:
                elapsed = (current - row.started_at).total_seconds()
                if elapsed < row.MIN_START_SPACING_SECONDS:
                    wait = row.MIN_START_SPACING_SECONDS - elapsed
                    return _deferred_or_wait(
                        priority,
                        wait,
                        retry_after=0,
                        max_wait_seconds=max_wait_seconds,
                    )

            permit = uuid.uuid4().hex
            permits[permit] = current + timedelta(seconds=row.LEASE_SECONDS)
            row.permits = {
                token: expiry.isoformat() for token, expiry in permits.items()
            }
            row.started_at = current
            row.rolling_starts = [*row.rolling_starts, current.timestamp()]
            row.usage_count += 1
            row.save()
            return Admission(wait_seconds=0.0, permit_id=permit)
    except SpotifyGateDeferred:
        raise
    except Exception as exc:  # fail closed: never send without a reservation
        raise SpotifyGateUnavailable(
            "Spotify request gate unavailable; no request was sent. "
            f"Check the database connection and retry later ({exc})"
        ) from exc


def finish(
    admission: Admission,
    *,
    status_code: Optional[int] = None,
    retry_after: Optional[str] = None,
    reason: Optional[str] = None,
) -> None:
    """Release the in-flight reservation and record any shared 429 block."""
    try:
        with _gate_transaction():
            row = _row()
            current = timezone.now()

            # Release only this attempt's own permit. A late finish of an
            # already-expired permit is a no-op and cannot free another's slot.
            permits = _live_permits(row, current)
            if admission.permit_id:
                permits.pop(admission.permit_id, None)
                row.permits = {
                    token: expiry.isoformat() for token, expiry in permits.items()
                }

            if status_code == 429:
                seconds = parse_retry_after(retry_after)
                if seconds > MAX_VALID_RETRY_AFTER_SECONDS:
                    # Beyond the guardrail we neither shorten the delay nor
                    # auto-retry early: block indefinitely for manual review.
                    until = current + timedelta(days=365 * 10)
                    reason_value = "MANUAL_REVIEW"
                    logger.error(
                        "[SPOTIFY GATE] 429 Retry-After %ss exceeds %ss guardrail; "
                        "blocking for manual review",
                        seconds,
                        MAX_VALID_RETRY_AFTER_SECONDS,
                    )
                else:
                    until = current + timedelta(seconds=seconds)
                    reason_value = (
                        "QUOTA_EXCEEDED"
                        if (reason or "").upper() == "QUOTA_EXCEEDED"
                        else "RATE_LIMIT"
                    )
                # A newer, longer 429 block from another worker must win; this
                # finish must never shorten or relabel it.
                if row.blocked_until is None or until > row.blocked_until:
                    row.blocked_until = until
                    row.block_reason = reason_value
                    row.blocked_at = current
                logger.warning(
                    "[SPOTIFY GATE] 429 (%s): blocking for %ss",
                    row.block_reason,
                    seconds,
                )

            row.save()
    except Exception as exc:
        # Releasing a lease is best-effort; leases expire on their own.
        logger.warning("Failed to finalize Spotify gate reservation: %s", exc)
