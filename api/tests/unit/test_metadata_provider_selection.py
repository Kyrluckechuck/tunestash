"""Catalog provider selection: YouTube Music, with explicit overrides."""

from unittest.mock import MagicMock

from asgiref.sync import async_to_sync

from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
from src.services.metadata import MetadataService, build_default_provider


def test_default_provider_is_youtube_music() -> None:
    assert isinstance(build_default_provider(), YouTubeMusicMetadataProvider)


def test_explicit_provider_wins() -> None:
    provider = MagicMock()
    provider.search_artists.return_value = ["hit"]

    service = MetadataService(provider=provider)

    assert async_to_sync(service.search_artists)("x") == ["hit"]
