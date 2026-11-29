"""Focused tests for the shared Spotify request gate.

No live provider calls are made. Time is synthetic (the gate's clock is
patched) and cross-process admission uses real Postgres advisory locks.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.utils import timezone

import pytest
from downloader import spotify_gate as gate
from downloader.spotify_gate import (
    MAX_RATE_LIMIT_WAIT_SECONDS,
    MAX_VALID_RETRY_AFTER_SECONDS,
    Priority,
    SpotifyGateDeferred,
    SpotifyGateState,
    SpotifyGateUnavailable,
    finish,
    parse_retry_after,
    reserve,
)


@pytest.fixture(autouse=True)
def clean_gate_state():
    """Reset the singleton gate row and module constants around each test."""
    SpotifyGateState.objects.all().delete()
    original_spacing = SpotifyGateState.MIN_START_SPACING_SECONDS
    original_max = SpotifyGateState.MAX_STARTS_PER_WINDOW
    original_inflight = SpotifyGateState.MAX_IN_FLIGHT
    yield
    SpotifyGateState.objects.all().delete()
    SpotifyGateState.MIN_START_SPACING_SECONDS = original_spacing
    SpotifyGateState.MAX_STARTS_PER_WINDOW = original_max
    SpotifyGateState.MAX_IN_FLIGHT = original_inflight


class TestParseRetryAfter:
    def test_delta_seconds(self) -> None:
        assert parse_retry_after("12") == 12

    def test_http_date(self) -> None:
        future = datetime.now(dt_timezone.utc) + timedelta(seconds=30)
        value = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        assert 28 <= parse_retry_after(value) <= 30

    def test_invalid_uses_default(self) -> None:
        assert parse_retry_after("garbage", default=60) == 60

    def test_long_valid_delay_is_never_shortened(self) -> None:
        """A delay beyond the guardrail is returned in full, not clamped."""
        eight_days = 8 * 24 * 3600
        assert parse_retry_after(str(eight_days)) == eight_days

    def test_negative_clamped(self) -> None:
        assert parse_retry_after("-5") == 0


class TestReservationBasics:
    def test_first_call_is_admitted_immediately(self) -> None:
        admission = reserve(Priority.INTERACTIVE)

        assert admission.wait_seconds == 0.0
        assert admission.permit_id
        row = SpotifyGateState.objects.get()
        assert len(row.permits) == 1
        assert row.started_at is not None

    def test_spacing_waits_until_minimum_gap(self) -> None:
        # First call is admitted; second in the same instant must wait.
        first = reserve(Priority.INTERACTIVE)
        finish(first, status_code=200)

        admission = reserve(Priority.INTERACTIVE)

        assert admission.permit_id is None
        assert admission.wait_seconds > 0
        assert (
            admission.wait_seconds <= SpotifyGateState.MIN_START_SPACING_SECONDS + 0.1
        )

    def test_bulk_defers_instead_of_waiting(self) -> None:
        first = reserve(Priority.INTERACTIVE)
        finish(first, status_code=200)

        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.BULK)

    def test_finish_releases_own_permit(self) -> None:
        admission = reserve(Priority.INTERACTIVE)
        assert len(SpotifyGateState.objects.get().permits) == 1

        finish(admission, status_code=200)

        assert SpotifyGateState.objects.get().permits == {}

    def test_no_send_when_db_unavailable(self) -> None:
        """A broken DB fails closed: the caller gets an actionable error."""
        import django.db

        with patch.object(
            gate, "_gate_transaction", side_effect=django.db.DatabaseError("db down")
        ):
            with pytest.raises(SpotifyGateUnavailable, match="unavailable"):
                reserve(Priority.INTERACTIVE)


class TestRateLimitHandling:
    def test_429_blocks_shared_state_and_preserves_counters(self) -> None:
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after="45", reason="RATE_LIMIT")

        row = SpotifyGateState.objects.get()
        assert row.block_reason == "RATE_LIMIT"
        assert row.blocked_until is not None
        assert row.usage_count == 1  # never reset on a 429

        # A different caller sees the shared block and is deferred.
        with pytest.raises(SpotifyGateDeferred) as exc:
            reserve(Priority.INTERACTIVE, max_wait_seconds=10)
        assert exc.value.retry_after_seconds >= 40

    def test_quota_exceeded_is_classified_distinctly(self) -> None:
        admission = reserve(Priority.INTERACTIVE)
        finish(
            admission,
            status_code=429,
            retry_after="120",
            reason="QUOTA_EXCEEDED",
        )

        row = SpotifyGateState.objects.get()
        assert row.block_reason == "QUOTA_EXCEEDED"

    def test_six_hour_delta_is_persisted_in_full(self) -> None:
        """A six-hour Retry-After is never shortened to the interactive cap."""
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after="21600")

        row = SpotifyGateState.objects.get()
        assert row.blocked_until is not None
        remaining = (row.blocked_until - timezone.now()).total_seconds()
        assert 21595 <= remaining <= 21600
        assert parse_retry_after("21600") == 21600

    def test_six_hour_http_date_is_persisted_in_full(self) -> None:
        """An HTTP-date six hours out is preserved verbatim."""
        future = datetime.now(dt_timezone.utc) + timedelta(seconds=21600)
        value = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after=value)

        row = SpotifyGateState.objects.get()
        assert row.blocked_until is not None
        remaining = (row.blocked_until - timezone.now()).total_seconds()
        assert 21595 <= remaining <= 21600

    def test_no_admission_after_interactive_cap_for_six_hour_block(self) -> None:
        """Six-hour block outlives the 300s interactive wait budget."""
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after="21600")

        # Even with the interactive budget at its maximum, no request is sent.
        with pytest.raises(SpotifyGateDeferred) as exc:
            reserve(
                Priority.INTERACTIVE,
                max_wait_seconds=MAX_RATE_LIMIT_WAIT_SECONDS,
            )
        assert exc.value.retry_after_seconds > 20000

        # Quota blocks must never be fast-retried.
        assert SpotifyGateState.objects.get().usage_count == 1

    def test_delay_above_one_week_is_not_shortened(self) -> None:
        """A delay above the guardrail never becomes an early automatic retry."""
        eight_days = 8 * 24 * 3600
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after=str(eight_days))

        row = SpotifyGateState.objects.get()
        # Either the full delay is persisted, or we fail closed for manual
        # review; both are longer than eight days. No early retry is allowed.
        remaining = (row.blocked_until - timezone.now()).total_seconds()
        assert remaining >= eight_days - 10
        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.INTERACTIVE, max_wait_seconds=MAX_RATE_LIMIT_WAIT_SECONDS)

    def test_beyond_guardrail_fails_closed_for_manual_review(self) -> None:
        """No automatic early retry for an absurd delay: block indefinitely."""
        absurd = MAX_VALID_RETRY_AFTER_SECONDS + 86400
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after=str(absurd))

        row = SpotifyGateState.objects.get()
        assert row.block_reason == "MANUAL_REVIEW"
        assert (row.blocked_until - timezone.now()).days > 3000
        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.INTERACTIVE, max_wait_seconds=MAX_RATE_LIMIT_WAIT_SECONDS)
        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.BULK)


class TestNoTransactionAcrossSleep:
    def test_adapter_does_not_hold_transaction_while_sleeping(self) -> None:
        """The HTTP adapter sleeps outside any gate transaction."""
        from downloader.spotipy_tasks import RateLimitedHTTPAdapter

        adapter = RateLimitedHTTPAdapter()
        request = MagicMock()
        request.url = "https://api.spotify.com/v1/tracks/abc"

        calls = []
        baseline = gate.connection.in_atomic_block

        def fake_reserve(*args, **kwargs):
            calls.append(("reserve", gate.connection.in_atomic_block))
            return gate.Admission(wait_seconds=0.0, permit_id="permit")

        def fake_finish(*args, **kwargs):
            calls.append(("finish", gate.connection.in_atomic_block))

        with (
            patch.object(gate, "reserve", side_effect=fake_reserve),
            patch.object(gate, "finish", side_effect=fake_finish),
            patch(
                "downloader.spotipy_tasks.requests.adapters.HTTPAdapter.send",
                return_value=MagicMock(status_code=200),
            ),
        ):
            adapter.send(request)

        # Reserve and finish must run at the caller's transaction depth: the
        # gate opens its own short transaction internally, never around send.
        assert [name for name, _ in calls] == ["reserve", "finish"]
        assert all(depth == baseline for _, depth in calls)


class TestCrossProcessAdmission:
    """Bounded, synthetic-time proof that admission is atomic across processes."""

    @staticmethod
    def _run_worker(start: datetime) -> tuple[int, str]:
        """Run one fresh interpreter that tries to reserve at ``start``."""
        import subprocess
        import sys

        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("gate_worker.py")),
                start.isoformat(),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=str(Path(__file__).resolve().parents[2]),
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        parts = completed.stdout.strip().split(" ", 1)
        return int(parts[0]), parts[1] if len(parts) > 1 else ""

    def test_concurrent_workers_cannot_exceed_start_spacing(self) -> None:
        """With synthetic time frozen, only one process can reserve a start."""
        start = timezone.now()
        results = [self._run_worker(start) for _ in range(4)]

        # Every process uses the same synthetic now; spacing allows exactly one.
        assert sum(count for count, _ in results) == 1, results
        row = SpotifyGateState.objects.get()
        assert row.usage_count == 1


class TestIndependentPermits:
    """Overlapping reservations must be independently releasable."""

    def test_overlapping_permits_release_out_of_order(self) -> None:
        # Allow two concurrent starts by relaxing spacing for this test.
        SpotifyGateState.MIN_START_SPACING_SECONDS = 0
        a = reserve(Priority.INTERACTIVE)
        b = reserve(Priority.INTERACTIVE)
        assert len(SpotifyGateState.objects.get().permits) == 2

        finish(a, status_code=200)
        assert set(SpotifyGateState.objects.get().permits) == {b.permit_id}

        finish(b, status_code=200)
        assert SpotifyGateState.objects.get().permits == {}

    def test_late_finish_after_expiry_does_not_free_another_permit(self) -> None:
        SpotifyGateState.MIN_START_SPACING_SECONDS = 0
        old = reserve(Priority.INTERACTIVE)
        # Force old permit to expire, then reserve a fresh one.
        row = SpotifyGateState.objects.get()
        expired = (timezone.now() - timedelta(seconds=1)).isoformat()
        row.permits = {old.permit_id: expired}
        row.save()
        fresh = reserve(Priority.INTERACTIVE)

        finish(old, status_code=200)  # late completion of an expired permit
        assert set(SpotifyGateState.objects.get().permits) == {fresh.permit_id}

    def test_never_exceeds_max_in_flight_live_permits(self) -> None:
        SpotifyGateState.MIN_START_SPACING_SECONDS = 0
        SpotifyGateState.MAX_IN_FLIGHT = 2
        admissions = [reserve(Priority.INTERACTIVE) for _ in range(2)]
        assert len(SpotifyGateState.objects.get().permits) == 2
        third = reserve(Priority.INTERACTIVE)
        assert third.permit_id is None and third.wait_seconds > 0
        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.BULK)
        finish(admissions[0], status_code=200)
        assert reserve(Priority.INTERACTIVE).permit_id


class TestBlockPrecedence:
    def test_later_finish_cannot_erase_newer_429_block(self) -> None:
        SpotifyGateState.MIN_START_SPACING_SECONDS = 0
        older = reserve(Priority.INTERACTIVE)
        newer = reserve(Priority.INTERACTIVE)
        finish(newer, status_code=429, retry_after="3600", reason="QUOTA_EXCEEDED")
        before = SpotifyGateState.objects.get().blocked_until

        finish(older, status_code=429, retry_after="5", reason="RATE_LIMIT")

        row = SpotifyGateState.objects.get()
        assert row.blocked_until == before
        assert row.block_reason == "QUOTA_EXCEEDED"


class TestPriorityContext:
    def test_context_manager_restores_prior_priority(self) -> None:
        assert gate.get_priority() is Priority.INTERACTIVE
        with gate.set_priority(Priority.BULK):
            assert gate.get_priority() is Priority.BULK
        assert gate.get_priority() is Priority.INTERACTIVE

    def test_context_manager_restores_on_exception(self) -> None:
        with pytest.raises(ValueError):
            with gate.set_priority(Priority.BULK):
                raise ValueError("boom")
        assert gate.get_priority() is Priority.INTERACTIVE

    def test_bulk_does_not_use_interactive_wait_budget(self) -> None:
        """A short blocking wait defers bulk immediately but not interactive."""
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after="30")

        # Interactive would wait 30s; bulk must not spend that budget.
        interactive = reserve(Priority.INTERACTIVE)
        assert interactive.wait_seconds > 0 and interactive.permit_id is None
        with pytest.raises(SpotifyGateDeferred):
            with gate.set_priority(Priority.BULK):
                reserve(gate.get_priority())


class TestAdmissionInvariant:
    """A request is admitted if and only if it holds a permit."""

    def test_permitless_zero_wait_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            gate.Admission(wait_seconds=0.0)

    def test_exact_spacing_boundary_yields_permit(self) -> None:
        now = timezone.now()
        first = reserve(Priority.INTERACTIVE, now=now)
        finish(first, status_code=200)
        at_boundary = now + timedelta(
            seconds=SpotifyGateState.MIN_START_SPACING_SECONDS
        )
        admission = reserve(Priority.INTERACTIVE, now=at_boundary)
        assert admission.admitted

    def test_one_microsecond_short_of_spacing_is_a_positive_wait(self) -> None:
        now = timezone.now()
        finish(reserve(Priority.INTERACTIVE, now=now), status_code=200)
        early = now + timedelta(
            seconds=SpotifyGateState.MIN_START_SPACING_SECONDS - 0.000001
        )
        admission = reserve(Priority.INTERACTIVE, now=early)
        assert not admission.admitted and admission.wait_seconds > 0

    def test_rolling_window_boundary_never_zero_none(self) -> None:
        SpotifyGateState.MIN_START_SPACING_SECONDS = 0
        SpotifyGateState.MAX_STARTS_PER_WINDOW = 2
        now = timezone.now()
        for _ in range(2):
            finish(reserve(Priority.INTERACTIVE, now=now), status_code=200)
        # Exactly one window later the oldest starts have aged out: admitted.
        later = now + timedelta(seconds=SpotifyGateState.ROLLING_WINDOW_SECONDS)
        assert reserve(Priority.INTERACTIVE, now=later).admitted
        # Just before the boundary: a strictly positive wait.
        SpotifyGateState.objects.all().delete()
        for _ in range(2):
            finish(reserve(Priority.INTERACTIVE, now=now), status_code=200)
        almost = now + timedelta(seconds=SpotifyGateState.ROLLING_WINDOW_SECONDS - 0.01)
        waiting = reserve(Priority.INTERACTIVE, now=almost)
        assert not waiting.admitted and waiting.wait_seconds > 0

    def test_block_expiring_exactly_now_admits_with_permit(self) -> None:
        now = timezone.now()
        row = SpotifyGateState.objects.create(blocked_until=now)
        assert row.pk
        assert reserve(Priority.INTERACTIVE, now=now).admitted


class TestNonFiniteRetryAfter:
    @pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "Infinity", "1e999"])
    def test_parse_falls_back_to_default(self, raw: str) -> None:
        assert parse_retry_after(raw, default=60) == 60

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "1e999"])
    def test_finish_still_persists_block_and_releases_permit(self, raw: str) -> None:
        admission = reserve(Priority.INTERACTIVE)
        finish(admission, status_code=429, retry_after=raw)

        row = SpotifyGateState.objects.get()
        assert row.permits == {}
        assert row.blocked_until is not None
        remaining = (row.blocked_until - timezone.now()).total_seconds()
        assert 55 <= remaining <= 60


class TestLegacyBlockHonoredAtRuntime:
    def test_active_legacy_block_defers_and_is_not_cleared(self) -> None:
        from library_manager.models import SpotifyRateLimitState

        until = timezone.now() + timedelta(seconds=21600)
        legacy = SpotifyRateLimitState.get_instance()
        legacy.rate_limited_until = until
        legacy.save()

        with pytest.raises(SpotifyGateDeferred):
            reserve(Priority.INTERACTIVE, max_wait_seconds=MAX_RATE_LIMIT_WAIT_SECONDS)
        legacy.refresh_from_db()
        assert legacy.rate_limited_until == until

    def test_longer_of_two_stores_wins(self) -> None:
        from library_manager.models import SpotifyRateLimitState

        legacy = SpotifyRateLimitState.get_instance()
        legacy.rate_limited_until = timezone.now() + timedelta(seconds=30)
        legacy.save()
        SpotifyGateState.objects.create(
            blocked_until=timezone.now() + timedelta(seconds=7200)
        )
        with pytest.raises(SpotifyGateDeferred) as exc:
            reserve(Priority.INTERACTIVE)
        assert exc.value.retry_after_seconds > 7000


class TestLegacyBlockBackfill:
    def test_migration_carries_active_legacy_block(self) -> None:
        import importlib

        from django.apps import apps

        from library_manager.models import SpotifyRateLimitState

        migration = importlib.import_module(
            "library_manager.migrations.0058_spotify_request_gate"
        )
        backfill_legacy_block = migration.backfill_legacy_block

        legacy = SpotifyRateLimitState.get_instance()
        legacy.rate_limited_until = timezone.now() + timedelta(seconds=21600)
        legacy.save()

        SpotifyGateState.objects.all().delete()
        backfill_legacy_block(apps, None)

        row = SpotifyGateState.objects.get()
        assert row.blocked_until == legacy.rate_limited_until
        assert row.block_reason == "RATE_LIMIT"

    def test_naive_http_date_does_not_crash(self) -> None:
        # "-0000" yields a naive datetime; it must parse, not raise.
        value = "Wed, 21 Oct 2099 07:28:00 -0000"
        assert parse_retry_after(value) > 0

    def test_expired_legacy_block_is_not_carried(self) -> None:
        import importlib

        from django.apps import apps

        from library_manager.models import SpotifyRateLimitState

        migration = importlib.import_module(
            "library_manager.migrations.0058_spotify_request_gate"
        )
        backfill_legacy_block = migration.backfill_legacy_block

        legacy = SpotifyRateLimitState.get_instance()
        legacy.rate_limited_until = timezone.now() - timedelta(seconds=10)
        legacy.save()

        SpotifyGateState.objects.all().delete()
        backfill_legacy_block(apps, None)

        assert SpotifyGateState.objects.count() == 0
