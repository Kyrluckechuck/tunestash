"""Daily check that Deezer's public API still answers.

Deezer's anonymous API is scheduled to end in January 2027. Rather than
retrying a retired API forever, three consecutive confirmed failures turn
the ``deezer_enabled`` setting off and notify the owner. Rate limits and
quota errors are inconclusive and never count. A passing check does not
turn Deezer back on: once off, only the owner re-enables it.
"""

import logging

from django.utils import timezone

import requests

logger = logging.getLogger(__name__)

# Daft Punk - Discovery: a long-standing catalog album.
KNOWN_ALBUM_ID = 302127
FAILURES_TO_DISABLE = 3
_STATE_NAME = "deezer_health"
_QUOTA_ERROR_CODE = 4


def _classify_body(body: object) -> bool | None:
    error = body.get("error") if isinstance(body, dict) else None
    if not error:
        return isinstance(body, dict) and body.get("id") == KNOWN_ALBUM_ID
    if isinstance(error, dict) and error.get("code") == _QUOTA_ERROR_CODE:
        return None
    logger.warning("[DEEZER HEALTH] error body: %s", error)
    return False


def _probe() -> bool | None:
    """True if healthy, False if failed, None if inconclusive."""
    try:
        resp = requests.get(
            f"https://api.deezer.com/album/{KNOWN_ALBUM_ID}",
            timeout=15,
            headers={"User-Agent": "TuneStash/1.0"},
        )
        if resp.status_code == 429:
            return None
        if resp.status_code >= 400:
            logger.warning("[DEEZER HEALTH] HTTP %s", resp.status_code)
            return False
        return _classify_body(resp.json())
    except requests.RequestException as exc:
        logger.warning("[DEEZER HEALTH] unreachable: %s", type(exc).__name__)
        return False
    except ValueError:
        return False


def _notify_disabled(failures: int) -> None:
    from src.services.notification import NotificationService

    NotificationService().notify_deezer_disabled(failures=failures)


def _disable() -> None:
    from library_manager.models import AppSetting

    AppSetting.objects.update_or_create(
        key="deezer_enabled", defaults={"value": False, "category": "discovery"}
    )


def run_check() -> bool | None:
    """Probe Deezer once and update the consecutive-failure count."""
    from library_manager.models import APIRateLimitState

    from .deezer import deezer_enabled

    if not deezer_enabled():
        return None
    result = _probe()
    # request_count holds consecutive failures; limited_until when it gave up.
    state, _ = APIRateLimitState.objects.get_or_create(
        api_name=_STATE_NAME, defaults={"max_requests_per_second": 0}
    )
    if result is True:
        state.request_count = 0
    elif result is False:
        state.request_count += 1
    state.window_start = timezone.now()
    if result is False and state.request_count >= FAILURES_TO_DISABLE:
        state.limited_until = timezone.now()
        _disable()
        logger.error(
            "[DEEZER HEALTH] %d consecutive failures; Deezer disabled",
            state.request_count,
        )
        _notify_disabled(state.request_count)
    state.save()
    return result
