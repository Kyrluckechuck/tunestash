"""The QueueTip OAuth /me Web API call must use the shared gate."""

from unittest.mock import MagicMock, patch

import pytest
from downloader.spotify_gate import (
    Admission,
    SpotifyGateDeferred,
)

from src.queuetip.spotify_oauth import (
    SpotifyOAuthError,
    get_spotify_user_id,
)


@pytest.fixture
def fake_gate():
    admission = Admission(wait_seconds=0.0, permit_id="me")
    with (
        patch(
            "src.queuetip.spotify_oauth.spotify_gate.reserve",
            return_value=admission,
        ) as reserve,
        patch("src.queuetip.spotify_oauth.spotify_gate.finish") as finish,
    ):
        yield reserve, finish


def test_me_is_gated_and_finishes(fake_gate):
    response = MagicMock(status_code=200, json=lambda: {"id": "u1"}, text="")
    with patch("src.queuetip.spotify_oauth.httpx.get", return_value=response) as get:
        assert get_spotify_user_id("tok") == "u1"
    reserve, finish = fake_gate
    assert reserve.call_count >= 1
    assert finish.call_count >= 1
    assert get.call_args.args[0].endswith("/me")


def test_me_no_send_when_gate_defers(fake_gate):
    reserve, finish = fake_gate
    reserve.side_effect = SpotifyGateDeferred("blocked", retry_after_seconds=10)
    with patch("src.queuetip.spotify_oauth.httpx.get") as get:
        with pytest.raises(SpotifyOAuthError, match="gate|admitted"):
            get_spotify_user_id("tok")
    get.assert_not_called()
    finish.assert_not_called()


def test_me_429_forwards_quota_reason(fake_gate):
    body = {"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}}
    response = MagicMock(status_code=429, json=lambda: body, text="")
    response.headers = {"Retry-After": "5"}
    with patch("src.queuetip.spotify_oauth.httpx.get", return_value=response):
        with pytest.raises(SpotifyOAuthError, match="429"):
            get_spotify_user_id("tok")
    _, finish = fake_gate
    assert finish.call_args.kwargs["reason"] == "QUOTA_EXCEEDED"
    assert finish.call_args.kwargs["retry_after"] == "5"


def test_me_never_sends_with_wait_only_admission(fake_gate):
    """A wait-only admission (no permit) must never be treated as admitted."""
    reserve, finish = fake_gate
    reserve.return_value = Admission(wait_seconds=3.0, permit_id=None)
    with (
        patch("src.queuetip.spotify_admission.time.sleep"),
        patch("src.queuetip.spotify_oauth.httpx.get") as get,
    ):
        with pytest.raises(SpotifyOAuthError, match="gate"):
            get_spotify_user_id("tok")
    get.assert_not_called()
    assert reserve.call_count == 3  # bounded re-reserve, then fail closed
    finish.assert_not_called()


def test_me_waits_then_sends_once_with_a_real_permit(fake_gate):
    reserve, finish = fake_gate
    reserve.side_effect = [
        Admission(wait_seconds=2.0, permit_id=None),
        Admission(wait_seconds=0.0, permit_id="granted"),
    ]
    response = MagicMock(status_code=200, json=lambda: {"id": "u9"}, text="")
    response.headers = {}
    with (
        patch("src.queuetip.spotify_admission.time.sleep") as sleep,
        patch("src.queuetip.spotify_oauth.httpx.get", return_value=response) as get,
    ):
        assert get_spotify_user_id("tok") == "u9"
    assert sleep.called
    assert get.call_count == 1
    assert finish.call_count == 1
    assert finish.call_args.args[0].permit_id == "granted"


def test_me_does_not_retry_after_a_401(fake_gate):
    reserve, finish = fake_gate
    response = MagicMock(status_code=401, json=lambda: {}, text="expired")
    response.headers = {}
    with patch("src.queuetip.spotify_oauth.httpx.get", return_value=response) as get:
        with pytest.raises(SpotifyOAuthError, match="401"):
            get_spotify_user_id("tok")
    assert get.call_count == 1
    assert reserve.call_count == 1 and finish.call_count == 1
