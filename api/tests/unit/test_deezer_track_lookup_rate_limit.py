"""Track and album lookups must not turn a Deezer quota error into "no data".

Synthetic only: no live Deezer calls.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from library_manager.models import APIRateLimitState
from src.providers import deezer_pacer as pacer
from src.providers.deezer import DeezerMetadataProvider
from src.providers.deezer_pacer import DeezerRateLimited

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


@pytest.fixture(autouse=True)
def clean_pacer(db):
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()
    with patch.object(pacer.time, "sleep"):
        yield
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()


def _quota_http(*args: Any, **kwargs: Any) -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = QUOTA
    return response


def test_get_track_propagates_quota() -> None:
    with patch("httpx.Client.request", side_effect=_quota_http):
        with pytest.raises(DeezerRateLimited):
            DeezerMetadataProvider().get_track(1)


def test_get_album_propagates_quota() -> None:
    with patch("httpx.Client.request", side_effect=_quota_http):
        with pytest.raises(DeezerRateLimited):
            DeezerMetadataProvider().get_album(1)
