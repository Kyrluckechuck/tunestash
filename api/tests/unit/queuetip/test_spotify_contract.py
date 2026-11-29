"""Contract tests for Queuetip's Spotify resolver (2026 response shapes + gate)."""

import threading
from unittest.mock import MagicMock, patch

import pytest
import requests
import spotipy
from downloader.spotify_gate import Admission

from src.queuetip.resolution.errors import (
    EditorialPlaylistError,
    PlaylistNotFoundError,
    ResolutionError,
)
from src.queuetip.resolution.spotify import (
    ResolutionScope,
    _build_client,
    _no_retry_session,
    resolve_spotify_playlist,
)


def _track(tid: str, *, local: bool = False, kind: str = "track") -> dict:
    return {
        "name": f"Song {tid}",
        "id": tid,
        "type": kind,
        "is_local": local,
        "artists": [{"name": "Artist"}],
        "external_ids": {"isrc": f"ISRC-{tid}"},
    }


def _page(entries, next_url=None):
    return {"items": entries, "next": next_url}


@pytest.fixture
def fake_gate():
    """Patch the shared gate so no DB permit is needed in unit tests."""
    from downloader.spotify_gate import Admission

    admission = Admission(wait_seconds=0.0, permit_id="perm")
    with (
        patch(
            "src.queuetip.resolution.spotify.spotify_gate.reserve",
            return_value=admission,
        ) as reserve,
        patch("src.queuetip.resolution.spotify.spotify_gate.finish") as finish,
    ):
        yield reserve, finish


def test_resolver_uses_current_limit_50_and_item_field(fake_gate):
    sp = MagicMock()
    sp.playlist_items.return_value = _page([{"item": _track("t1")}])
    sp.next.return_value = None
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        result = resolve_spotify_playlist("https://open.spotify.com/playlist/abc")

    assert [c.source_id for c in result] == ["t1"]
    sp.playlist_items.assert_called_once_with("abc", limit=50)
    reserve, finish = fake_gate
    assert reserve.call_count >= 1
    assert finish.call_count >= 1


def test_resolver_accepts_legacy_track_field(fake_gate):
    sp = MagicMock()
    sp.playlist_items.return_value = _page([{"track": _track("legacy")}])
    sp.next.return_value = None
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        result = resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    assert [c.source_id for c in result] == ["legacy"]


def test_resolver_skips_null_local_and_episode(fake_gate):
    sp = MagicMock()
    sp.playlist_items.return_value = _page(
        [
            None,
            {"item": None},
            {"item": _track("loc", local=True)},
            {"item": _track("ep", kind="episode")},
            {"item": _track("ok")},
        ]
    )
    sp.next.return_value = None
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        result = resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    assert [c.source_id for c in result] == ["ok"]


def test_resolver_403_is_clear_error_not_empty(fake_gate):
    sp = MagicMock()
    sp.playlist_items.side_effect = spotipy.SpotifyException(403, -1, "forbidden")
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(PlaylistNotFoundError, match="own|collaborat|403"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/other")


def test_resolver_editorial_404_still_mapped(fake_gate):
    sp = MagicMock()
    sp.playlist_items.side_effect = spotipy.SpotifyException(404, -1, "not found")
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(EditorialPlaylistError):
            resolve_spotify_playlist("https://open.spotify.com/playlist/other")


def test_resolver_page_cap_raises_instead_of_partial_result(fake_gate):
    """Hitting the cap with more pages left must fail, not silently truncate."""
    sp = MagicMock()
    sp.playlist_items.return_value = _page([{"item": _track("t")}], next_url="n")
    sp.next.return_value = _page([{"item": _track("t")}], next_url="n")
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(ResolutionError, match="incomplete|truncat|too large"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    assert sp.next.call_count <= 100


def test_resolver_rejects_malformed_page(fake_gate):
    sp = MagicMock()
    sp.playlist_items.return_value = {"next": "n"}  # no items list
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(ResolutionError, match="page|shape|invalid"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc")


def _real_429_session(retry_after="9", reason="QUOTA_EXCEEDED"):
    """A real requests.Session whose transport answers 429 like Spotify does."""
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = retry_after
    response.url = "https://api.spotify.com/v1/playlists/abc/items?limit=50"
    response._content = (
        b'{"error": {"status": 429, "message": "quota", "reason": "%s"}}'
        % reason.encode()
    )
    session = _no_retry_session()
    session.request = MagicMock(return_value=response)  # type: ignore[method-assign]
    return session


def test_resolver_429_forwards_real_spotipy_reason_and_headers(fake_gate):
    """Uses the actual spotipy 2.26 SpotifyException produced by its client."""
    sp = spotipy.Spotify(auth="tok", requests_session=_real_429_session())
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(PlaylistNotFoundError) as excinfo:
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    _, finish = fake_gate
    assert finish.call_args.kwargs["status_code"] == 429
    assert finish.call_args.kwargs["reason"] == "QUOTA_EXCEEDED"
    assert finish.call_args.kwargs["retry_after"] == "9"
    # The user-facing text must not echo the request URL or query string.
    assert "limit=50" not in str(excinfo.value)
    assert "api.spotify.com" not in str(excinfo.value)


def test_resolver_session_has_no_builtin_retries():
    """Every 429/5xx/connect attempt must be its own gated call."""
    with (
        patch(
            "src.queuetip.resolution.spotify.get_setting",
            side_effect=lambda key: "x",
        ),
        patch("src.queuetip.resolution.spotify.SpotifyClientCredentials"),
    ):
        sp = _build_client()
    retry = sp._session.get_adapter("https://api.spotify.com/v1/x").max_retries
    assert retry.total == 0
    assert not retry.status_forcelist
    assert not retry.is_retry("GET", 429)
    assert not retry.is_retry("GET", 503)
    assert sp.status_forcelist == sp.default_retry_codes  # unused by our session


def test_resolver_real_503_is_one_transport_attempt(fake_gate):
    response = requests.Response()
    response.status_code = 503
    response._content = b"{}"
    session = _no_retry_session()
    session.request = MagicMock(return_value=response)  # type: ignore[method-assign]
    sp = spotipy.Spotify(auth="tok", requests_session=session)
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(PlaylistNotFoundError, match="503"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    assert session.request.call_count == 1
    reserve, finish = fake_gate
    assert reserve.call_count == 1 and finish.call_count == 1
    assert finish.call_args.kwargs["status_code"] is None  # not a 429


def test_resolver_never_sends_without_a_permit(fake_gate):
    reserve, finish = fake_gate
    reserve.return_value = Admission(wait_seconds=2.0, permit_id=None)
    sp = MagicMock()
    with (
        patch("src.queuetip.resolution.spotify._build_client", return_value=sp),
        patch("src.queuetip.spotify_admission.time.sleep"),
    ):
        with pytest.raises(ResolutionError, match="not admitted"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc")
    sp.playlist_items.assert_not_called()
    finish.assert_not_called()  # no permit was ever held


def test_resolver_cancel_before_next_page_stops_without_partial(fake_gate):
    cancel = threading.Event()
    sp = MagicMock()
    sp.playlist_items.return_value = _page([{"item": _track("t1")}], next_url="n")

    def first_page_done(*_args, **_kwargs):
        cancel.set()
        return _page([{"item": _track("t2")}])

    sp.next.side_effect = first_page_done
    scope = ResolutionScope(cancel_event=cancel)
    original = sp.playlist_items.return_value
    sp.playlist_items.side_effect = lambda *a, **k: (cancel.set(), original)[1]
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(ResolutionError, match="cancel"):
            resolve_spotify_playlist("https://open.spotify.com/playlist/abc", scope)
    sp.next.assert_not_called()


def test_resolver_cancel_during_gate_wait_never_sends(fake_gate):
    reserve, finish = fake_gate
    cancel = threading.Event()
    reserve.return_value = Admission(wait_seconds=5.0, permit_id=None)
    sp = MagicMock()
    with (
        patch("src.queuetip.resolution.spotify._build_client", return_value=sp),
        patch(
            "src.queuetip.spotify_admission.time.sleep",
            side_effect=lambda _s: cancel.set(),
        ),
    ):
        with pytest.raises(ResolutionError, match="cancel"):
            resolve_spotify_playlist(
                "https://open.spotify.com/playlist/abc",
                ResolutionScope(cancel_event=cancel),
            )
    sp.playlist_items.assert_not_called()
    assert reserve.call_count == 1


def test_resolver_claim_lost_after_permit_releases_it(fake_gate):
    reserve, finish = fake_gate
    answers = iter([True, False])  # ok before reserve, lost once permit is held
    sp = MagicMock()
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(ResolutionError, match="cancel|removed"):
            resolve_spotify_playlist(
                "https://open.spotify.com/playlist/abc",
                ResolutionScope(claim_check=lambda: next(answers)),
            )
    sp.playlist_items.assert_not_called()
    assert reserve.call_count == 1
    assert finish.call_count == 1


def test_resolver_claim_check_error_fails_closed(fake_gate):
    reserve, finish = fake_gate
    state = {"n": 0}

    def flaky() -> bool:
        state["n"] += 1
        if state["n"] == 1:
            return True
        raise RuntimeError("db down")

    sp = MagicMock()
    with patch("src.queuetip.resolution.spotify._build_client", return_value=sp):
        with pytest.raises(ResolutionError):
            resolve_spotify_playlist(
                "https://open.spotify.com/playlist/abc",
                ResolutionScope(claim_check=flaky),
            )
    sp.playlist_items.assert_not_called()
    assert finish.call_count == 1  # permit held at the failed check is released
