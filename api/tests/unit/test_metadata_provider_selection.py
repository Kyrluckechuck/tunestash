"""MetadataService provider selection via the ``metadata_provider`` setting."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.providers.deezer import DeezerMetadataProvider
from src.providers.metadata_base import ArtistResult
from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
from src.services import metadata as metadata_module
from src.services.metadata import MetadataService, build_default_provider


def _setting(value: object):
    return patch.object(metadata_module, "get_setting_with_default", return_value=value)


def test_default_is_deezer_when_unset() -> None:
    # Unknown key in the registry -> helper returns our passed default.
    assert isinstance(build_default_provider(), DeezerMetadataProvider)


@pytest.mark.parametrize("value", ["deezer", "DEEZER", "bogus", "", None])
def test_deezer_for_deezer_and_unrecognised_values(value: object) -> None:
    with _setting(value):
        assert isinstance(build_default_provider(), DeezerMetadataProvider)


@pytest.mark.parametrize("value", ["ytmusic", " YTMusic "])
def test_ytmusic_selected(value: str) -> None:
    with _setting(value):
        assert isinstance(build_default_provider(), YouTubeMusicMetadataProvider)


def test_explicit_provider_wins_over_setting() -> None:
    explicit = YouTubeMusicMetadataProvider(client=object())
    with _setting("deezer"):
        assert MetadataService(explicit)._resolved is explicit


@pytest.mark.asyncio
async def test_service_resolves_configured_provider_lazily() -> None:
    with _setting("ytmusic"):
        service = MetadataService()
        assert service._resolved is None  # nothing read at construction
        with patch.object(
            YouTubeMusicMetadataProvider,
            "search_artists",
            return_value=[ArtistResult(name="Oasis", youtube_id="UC1")],
        ):
            results = await service.search_artists("oasis")
    assert results[0].youtube_id == "UC1"
    assert isinstance(service._resolved, YouTubeMusicMetadataProvider)
