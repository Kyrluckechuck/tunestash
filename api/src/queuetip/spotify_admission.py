"""One admission path for QueueTip's direct Spotify Web API requests.

The gate returns an `Admission` that may carry only a wait (no permit). A request
may be sent only while holding a real permit, so a wait-only or permit-less
admission is never treated as success: callers wait outside the gate transaction,
re-reserve a bounded number of times, and fail closed otherwise.

Cancellation is cooperative. `cancel_event` (a threading.Event) and
`claim_check` (a sync callable) let a worker thread stop after an asyncio
cancel or a lost export claim; a claim check that raises counts as a lost claim.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from downloader import spotify_gate
from downloader.spotify_gate import Admission, get_priority

logger = logging.getLogger(__name__)

MAX_ADMISSION_ATTEMPTS = 3
MAX_TOTAL_WAIT_SECONDS = 120.0
_SLEEP_SLICE_SECONDS = 1.0
_MIN_WAIT_SECONDS = 0.05


class AdmissionRefused(Exception):
    """The gate did not admit the request; nothing may be sent."""


class AdmissionCancelled(AdmissionRefused):
    """The caller was cancelled or lost its claim; nothing may be sent."""


def cancelled(cancel_event: Any | None, claim_check: Callable[[], bool] | None) -> bool:
    """True when cancelled or when the claim is lost or cannot be verified."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    if claim_check is None:
        return False
    try:
        return not claim_check()
    except Exception as exc:  # pylint: disable=broad-except
        # Never pass optimistically while the claim store is unreachable.
        logger.warning("Could not verify export claim (%s); treating as lost", exc)
        return True


def admit(
    cancel_event: Any | None = None,
    claim_check: Callable[[], bool] | None = None,
) -> Admission:
    """Return an admission that holds a permit, or raise without one held."""
    priority = get_priority()
    waited = 0.0
    for _ in range(MAX_ADMISSION_ATTEMPTS):
        if cancelled(cancel_event, claim_check):
            raise AdmissionCancelled("Sync target was cancelled or removed")
        try:
            admission = spotify_gate.reserve(priority)
        except spotify_gate.SpotifyGateError as exc:
            raise AdmissionRefused(str(exc)) from exc

        if admission.admitted:
            try:
                lost = cancelled(cancel_event, claim_check)
            except BaseException:
                spotify_gate.finish(admission)
                raise
            if lost:
                spotify_gate.finish(admission)
                raise AdmissionCancelled(
                    "Sync target was cancelled or removed before the Spotify request"
                )
            return admission

        wait = max(float(admission.wait_seconds), _MIN_WAIT_SECONDS)
        if waited + wait > MAX_TOTAL_WAIT_SECONDS:
            raise AdmissionRefused(
                "Spotify request was not admitted by the shared gate; retry later"
            )
        remaining = wait
        while remaining > 0:
            if cancelled(cancel_event, claim_check):
                raise AdmissionCancelled(
                    "Sync target was cancelled or removed during the gate wait"
                )
            step = min(_SLEEP_SLICE_SECONDS, remaining)
            time.sleep(step)
            remaining -= step
        waited += wait
    raise AdmissionRefused(
        "Spotify request was not admitted by the shared gate; retry later"
    )
