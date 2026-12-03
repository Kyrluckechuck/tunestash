"""Opt-in per-command Spotify budget that yields to production traffic.

The two repair commands share the app-wide Spotify rate-limit state in
``SpotifyRateLimitState``. A dry run must not consume the whole hourly budget:
each command can reserve a share for production by capping its own calls and
by pausing while the global counter is above the app's reserve threshold.

Pausing happens *before* the provider call, so a budget wait is never recorded
as a lookup failure. No files are written and no rate-limit state is mutated.
"""

from __future__ import annotations

import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Callable, Generator, Optional

from downloader.spotify_gate import Priority, SpotifyGateError, set_priority

from library_manager.models import SpotifyRateLimitState


class BulkStopped(RuntimeError):
    """The shared gate deferred bulk work; stop the command and resume later."""


WINDOW_SECONDS = 3600.0
# A small margin avoids retrying immediately at the window boundary.
WINDOW_MARGIN_SECONDS = 1.0


class SpotifyBudget:
    """Rolling-hour cap plus a production-share guard for one command."""

    def __init__(
        self,
        limit: int,
        log: Optional[Callable[[str], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.limit = max(0, int(limit))
        self._log = log or (lambda message: None)
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._calls: deque[float] = deque()
        self._paused_for = ""

    def wait_for_room(self) -> None:
        """Block until both the local cap and production's share allow a call."""
        if self.limit <= 0:
            return
        now = self._clock()
        while self._calls and now - self._calls[0] >= WINDOW_SECONDS:
            self._calls.popleft()

        wait = 0.0
        reason = ""
        if len(self._calls) >= self.limit:
            wait = max(
                wait, self._calls[0] + WINDOW_SECONDS + WINDOW_MARGIN_SECONDS - now
            )
            reason = "own call budget"
        state = self._global_state()
        if state is not None:
            threshold = SpotifyRateLimitState.HOURLY_MAX_CALLS - self.limit
            if int(state.hourly_call_count or 0) > threshold:
                remaining = self._remaining_hourly_seconds(state)
                global_wait = remaining + WINDOW_MARGIN_SECONDS
                if global_wait > wait:
                    wait = global_wait
                    reason = "production share"

        if wait <= 0:
            self._paused_for = ""
            self._calls.append(now)
            return

        if reason != self._paused_for:
            self._log(
                f"spotify budget paused for {reason} "
                f"(limit={self.limit}/hour, wait={wait:.0f}s)"
            )
            self._paused_for = reason
        self._sleep(wait)
        self._calls.clear()
        self._calls.append(self._clock())

    @contextmanager
    def bulk_spotify(self) -> Generator[None]:
        """Mark the enclosed provider request as low-priority bulk work.

        A gate deferral becomes :class:`BulkStopped` so it escapes the
        per-item ``LookupFailed`` conversion and stops the command cleanly.
        Nothing here sleeps inside a DB transaction or retries the request.
        """
        self.wait_for_room()
        with set_priority(Priority.BULK):
            try:
                yield
            except SpotifyGateError as exc:
                # Deferred *and* Unavailable: an unusable gate must stop bulk
                # work too, not be recorded as a per-item lookup miss.
                raise BulkStopped(
                    f"Spotify bulk work stopped by shared gate: {exc}"
                ) from exc

    @staticmethod
    def _global_state() -> Any:
        """Read the shared counter without creating or mutating a row."""
        return SpotifyRateLimitState.objects.filter(key="spotify_rate_limit").first()

    @staticmethod
    def _remaining_hourly_seconds(state: Any) -> float:
        from django.utils import timezone  # pylint: disable=import-outside-toplevel

        started = state.hourly_window_start
        if started is None:
            return 0.0
        elapsed = float((timezone.now() - started).total_seconds())
        return max(0.0, WINDOW_SECONDS - elapsed)
