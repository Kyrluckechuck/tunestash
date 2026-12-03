"""Contract tests for Queuetip export HTTP endpoints (2026 Development Mode).

Synthetic fixtures only: no provider calls, no live credentials.
"""

from unittest.mock import MagicMock, patch

import pytest

from src.queuetip.services.spotify_export import (
    SpotifyExportError,
    _add_tracks_in_batches,
    _best_effort_delete_remote,
    _create_playlist,
    _replace_tracks,
    _validate_and_collect_uris,
)

SPOTIFY_API_BASE = "https://api.spotify.com/v1"


@pytest.fixture(autouse=True)
def fake_gate():
    from downloader.spotify_gate import Admission

    admission = Admission(wait_seconds=0.0, permit_id="p")
    with (
        patch(
            "src.queuetip.services.spotify_export.spotify_gate.reserve",
            return_value=admission,
        ) as reserve,
        patch("src.queuetip.services.spotify_export.spotify_gate.finish") as finish,
    ):
        yield reserve, finish


def _response(status_code: int, payload=None):
    return MagicMock(
        status_code=status_code,
        json=lambda: payload or {},
        text="",
        headers={},
    )


def test_create_playlist_uses_me_playlists():
    with patch(
        "src.queuetip.services.spotify_export.httpx.post",
        return_value=_response(201, {"id": "p1"}),
    ) as post:
        url, pid = _create_playlist("tok", "legacy-user-id", "My Mix")
    assert pid == "p1"
    assert url.endswith("p1")
    assert post.call_args.args[0] == f"{SPOTIFY_API_BASE}/me/playlists"
    assert post.call_args.kwargs["json"] == {
        "name": "My Mix",
        "public": False,
        "description": "Created by Queuetip",
    }


def test_create_playlist_403_raises_clear_error():
    with patch(
        "src.queuetip.services.spotify_export.httpx.post",
        return_value=_response(403),
    ):
        with pytest.raises(SpotifyExportError, match="403|own|permission"):
            _create_playlist("tok", "u", "P")


def test_replace_tracks_uses_items_endpoint_and_appends_remainder():
    with (
        patch(
            "src.queuetip.services.spotify_export.httpx.put",
            return_value=_response(200),
        ) as put,
        patch(
            "src.queuetip.services.spotify_export.httpx.post",
            return_value=_response(201),
        ) as post,
    ):
        _replace_tracks("tok", "p1", [f"spotify:track:t{i}" for i in range(105)])
    assert put.call_args.args[0] == f"{SPOTIFY_API_BASE}/playlists/p1/items"
    assert post.call_args.args[0] == f"{SPOTIFY_API_BASE}/playlists/p1/items"
    assert put.call_args.kwargs["json"] == {
        "uris": [f"spotify:track:t{i}" for i in range(100)]
    }
    assert post.call_args.kwargs["json"] == {
        "uris": [f"spotify:track:t{i}" for i in range(100, 105)]
    }
    assert "params" not in put.call_args.kwargs
    assert "params" not in post.call_args.kwargs


def test_add_tracks_in_batches_uses_items_endpoint():
    with patch(
        "src.queuetip.services.spotify_export.httpx.post",
        return_value=_response(201),
    ) as post:
        _add_tracks_in_batches("tok", "p1", ["spotify:track:t1"])
    assert post.call_args.args[0] == f"{SPOTIFY_API_BASE}/playlists/p1/items"
    assert post.call_args.kwargs["json"] == {"uris": ["spotify:track:t1"]}
    assert "params" not in post.call_args.kwargs


def test_cleanup_uses_me_library_with_uri():
    with patch(
        "src.queuetip.services.spotify_export.httpx.request",
        return_value=_response(200),
    ) as request:
        _best_effort_delete_remote("tok", "p1")
    assert request.call_args.args[0] == "DELETE"
    assert request.call_args.args[1] == f"{SPOTIFY_API_BASE}/me/library"
    # DELETE /me/library documents uris as a query parameter; a JSON body gets 400.
    assert request.call_args.kwargs["params"] == {"uris": "spotify:playlist:p1"}
    assert "json" not in request.call_args.kwargs
    assert "content" not in request.call_args.kwargs
    assert "data" not in request.call_args.kwargs


def test_validation_uses_bounded_individual_lookups_and_cache():
    candidates = [
        (1, "g1", "A — One"),
        (2, "g1", "B — One duplicate"),
        (3, "g2", "C — Two"),
    ]
    with patch(
        "src.queuetip.services.spotify_export.httpx.get",
        return_value=_response(200, {"id": "x"}),
    ) as get:
        valid, stale = _validate_and_collect_uris("tok", candidates)
    assert valid == ["spotify:track:g1", "spotify:track:g1", "spotify:track:g2"]
    assert stale == []
    urls = [c.args[0] for c in get.call_args_list]
    assert urls == [
        f"{SPOTIFY_API_BASE}/tracks/g1",
        f"{SPOTIFY_API_BASE}/tracks/g2",
    ]
    assert all("ids=" not in u for u in urls)


def test_validation_404_is_stale_not_error():
    with patch(
        "src.queuetip.services.spotify_export.httpx.get",
        return_value=_response(404),
    ):
        valid, stale = _validate_and_collect_uris("tok", [(1, "gone", "A — Gone")])
    assert valid == []
    assert stale == ["A — Gone"]


def test_validation_403_raises_clear_error():
    with patch(
        "src.queuetip.services.spotify_export.httpx.get",
        return_value=_response(403),
    ):
        with pytest.raises(SpotifyExportError, match="403|permission"):
            _validate_and_collect_uris("tok", [(1, "g", "A — T")])


def test_validation_500_does_not_silently_pass_stale_check():
    with patch(
        "src.queuetip.services.spotify_export.httpx.get",
        return_value=_response(500),
    ):
        with pytest.raises(SpotifyExportError, match="500|validation"):
            _validate_and_collect_uris("tok", [(1, "g", "A — T")])


def test_validation_429_reports_quota_reason_to_gate(fake_gate):
    body = {"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}}
    response = _response(429, body)
    response.headers = {"Retry-After": "7"}
    with patch("src.queuetip.services.spotify_export.httpx.get", return_value=response):
        with pytest.raises(SpotifyExportError, match="429"):
            _validate_and_collect_uris("tok", [(1, "g", "A — T")])
    _, finish = fake_gate
    assert finish.call_args.kwargs["reason"] == "QUOTA_EXCEEDED"
    assert finish.call_args.kwargs["retry_after"] == "7"
