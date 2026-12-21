"""Deezer provider reads must not turn an outage into "no data".

A rate limit always raises. A definitive "no such object" (code 800) stays a
negative result. Any other API/transport failure raises when the caller asks
for ``raise_errors`` and keeps the legacy degrade-to-empty otherwise.

Synthetic only: no live Deezer calls.
"""

from __future__ import annotations

from typing import Any, Callable
from unittest.mock import MagicMock, patch

import httpx
import pytest

from library_manager.models import APIRateLimitState
from src.providers import deezer_pacer as pacer
from src.providers.deezer import DeezerMetadataProvider, is_not_found
from src.providers.deezer_pacer import DeezerRateLimited

QUOTA: Any = {
    "error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}
}
NO_DATA: Any = {"error": {"type": "DataException", "message": "no data", "code": 800}}
GENERIC: Any = {
    "error": {"type": "Exception", "message": "Internal error", "code": 100}
}


@pytest.fixture(autouse=True)
def clean_pacer(db):
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()
    with patch.object(pacer.time, "sleep"):
        yield
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()


def _body(payload: dict[str, Any]) -> Callable[..., MagicMock]:
    def respond(*args: Any, **kwargs: Any) -> MagicMock:
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = payload
        return response

    return respond


def _transport(*args: Any, **kwargs: Any) -> MagicMock:
    raise httpx.ConnectError("deezer unreachable")


# (name, call) — each call takes the provider and optional raise_errors.
READS: list[tuple[str, Callable[[DeezerMetadataProvider, bool], Any]]] = [
    ("search_albums", lambda p, strict: p.search_albums("q", raise_errors=strict)),
    ("search_tracks", lambda p, strict: p.search_tracks("q", raise_errors=strict)),
    ("get_artist", lambda p, strict: p.get_artist(1, raise_errors=strict)),
    ("get_playlist", lambda p, strict: p.get_playlist(1, raise_errors=strict)),
    (
        "get_artist_albums",
        lambda p, strict: p.get_artist_albums(1, raise_errors=strict),
    ),
    ("get_album", lambda p, strict: p.get_album(1, raise_errors=strict)),
    ("get_track", lambda p, strict: p.get_track(1, raise_errors=strict)),
]
IDS = [name for name, _ in READS]


@pytest.mark.parametrize("name,call", READS, ids=IDS)
class TestReadsDuringOutage:
    def test_rate_limit_always_raises(self, name: str, call: Any) -> None:
        for strict in (False, True):
            with patch("httpx.Client.request", side_effect=_body(QUOTA)):
                with pytest.raises(DeezerRateLimited):
                    call(DeezerMetadataProvider(), strict)

    def test_transport_error_raises_when_strict(self, name: str, call: Any) -> None:
        with patch("httpx.Client.request", side_effect=_transport):
            with pytest.raises(httpx.HTTPError):
                call(DeezerMetadataProvider(), True)

    def test_other_api_error_raises_when_strict(self, name: str, call: Any) -> None:
        with patch("httpx.Client.request", side_effect=_body(GENERIC)):
            with pytest.raises(Exception) as caught:
                call(DeezerMetadataProvider(), True)
        assert not is_not_found(caught.value)

    def test_legacy_default_still_degrades(self, name: str, call: Any) -> None:
        with patch("httpx.Client.request", side_effect=_transport):
            assert call(DeezerMetadataProvider(), False) in (None, [])


@pytest.mark.parametrize(
    "name,call",
    [r for r in READS if r[0] not in ("search_albums", "search_tracks")],
    ids=[n for n in IDS if n not in ("search_albums", "search_tracks")],
)
def test_not_found_is_a_definitive_negative_even_when_strict(
    name: str, call: Any
) -> None:
    with patch("httpx.Client.request", side_effect=_body(NO_DATA)):
        assert call(DeezerMetadataProvider(), True) in (None, [])


def test_is_not_found_classifies_only_code_800() -> None:
    from deezer.exceptions import DeezerErrorResponse

    assert is_not_found(DeezerErrorResponse(NO_DATA))
    assert not is_not_found(DeezerErrorResponse(GENERIC))
    assert not is_not_found(DeezerErrorResponse(QUOTA))
    assert not is_not_found(httpx.ConnectError("x"))


def test_album_tracks_not_found_is_distinguishable_from_outage() -> None:
    with patch("httpx.Client.request", side_effect=_body(NO_DATA)):
        with pytest.raises(Exception) as caught:
            DeezerMetadataProvider().get_album_tracks(1)
    assert is_not_found(caught.value)
    with patch("httpx.Client.request", side_effect=_body(QUOTA)):
        with pytest.raises(DeezerRateLimited) as limited:
            DeezerMetadataProvider().get_album_tracks(1)
    assert not is_not_found(limited.value)
