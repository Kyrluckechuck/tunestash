"""Tidal reports itself unavailable once every endpoint has failed recently.

Synthetic only: no network access.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from downloader.providers.fallback import DownloadProviderChain
from downloader.providers.tidal import TidalProvider
from downloader.providers.tidal_endpoints import (
    ENDPOINT_COOLDOWN,
    TidalEndpoint,
    TidalEndpointManager,
)


def _manager(*endpoints):
    manager = TidalEndpointManager()
    manager._endpoints = list(endpoints)
    manager._last_fetch = datetime.now(timezone.utc)
    return manager


def _endpoint(name="synthetic-a"):
    return TidalEndpoint(name=name, base_url=f"https://{name}.invalid", weight=10)


@pytest.mark.asyncio
async def test_available_before_any_endpoint_has_been_tried():
    assert await TidalProvider(endpoint_manager=_manager(_endpoint())).is_available()


@pytest.mark.asyncio
async def test_unavailable_when_every_endpoint_failed_recently():
    manager = _manager(_endpoint("synthetic-a"), _endpoint("synthetic-b"))
    for endpoint in manager.endpoints:
        manager.mark_endpoint_failure(endpoint)

    assert not await TidalProvider(endpoint_manager=manager).is_available()


@pytest.mark.asyncio
async def test_available_while_one_endpoint_still_works():
    manager = _manager(_endpoint("synthetic-a"), _endpoint("synthetic-b"))
    manager.mark_endpoint_failure(manager.endpoints[0])

    assert await TidalProvider(endpoint_manager=manager).is_available()


@pytest.mark.asyncio
async def test_available_again_after_the_cooldown():
    manager = _manager(_endpoint())
    manager.mark_endpoint_failure(manager.endpoints[0])
    manager._endpoints[0].last_failure = (
        datetime.now(timezone.utc) - ENDPOINT_COOLDOWN - timedelta(seconds=1)
    )

    assert await TidalProvider(endpoint_manager=manager).is_available()


@pytest.mark.asyncio
async def test_chain_stops_using_tidal_after_its_endpoints_fail(tmp_path):
    chain = DownloadProviderChain(output_dir=tmp_path, provider_order=["tidal"])
    manager = _manager(_endpoint())
    chain._tidal_endpoint_manager = manager

    with patch.object(TidalEndpointManager, "_ensure_endpoints_loaded", AsyncMock()):
        assert await chain._ensure_provider_initialized("tidal")

        manager.mark_endpoint_failure(manager.endpoints[0])

        assert not await chain._ensure_provider_initialized("tidal")
