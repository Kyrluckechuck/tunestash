"""Metadata service — async wrapper around MetadataProvider implementations."""

from typing import Optional, Union

from asgiref.sync import sync_to_async

from ..app_settings.registry import get_setting_with_default
from ..providers.deezer import DeezerMetadataProvider
from ..providers.metadata_base import (
    AlbumResult,
    ArtistResult,
    MetadataProvider,
    TrackResult,
)

METADATA_PROVIDER_SETTING = "metadata_provider"


def build_default_provider() -> MetadataProvider:
    """Provider chosen by the ``metadata_provider`` app setting.

    Values are ``deezer`` (default, also used for unknown values) or
    ``ytmusic``. Sync, because it reads the database: the settings helper
    swallows async-ORM errors and would silently return the default.
    """
    choice = str(get_setting_with_default(METADATA_PROVIDER_SETTING, "deezer"))
    if choice.strip().lower() == "ytmusic":
        from ..providers.ytmusic_metadata import (  # pylint: disable=import-outside-toplevel
            YouTubeMusicMetadataProvider,
        )

        return YouTubeMusicMetadataProvider()
    return DeezerMetadataProvider()


class MetadataService:
    """Async service wrapping a synchronous MetadataProvider.

    All provider methods are sync (simple HTTP calls); this service adds
    the sync_to_async boundary needed by GraphQL resolvers and async services.
    """

    def __init__(self, provider: Optional[MetadataProvider] = None) -> None:
        # Without an explicit provider, the configured one is resolved on first
        # use from a sync thread (see build_default_provider).
        self._resolved: Optional[MetadataProvider] = provider

    async def _get_provider(self) -> MetadataProvider:
        if self._resolved is None:
            self._resolved = await sync_to_async(build_default_provider)()
        return self._resolved

    @property
    def provider_name(self) -> str:
        if self._resolved is None:
            self._resolved = build_default_provider()
        return self._resolved.name

    async def search_artists(self, query: str, limit: int = 10) -> list[ArtistResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.search_artists)(query, limit)

    async def search_albums(self, query: str, limit: int = 10) -> list[AlbumResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.search_albums)(query, limit)

    async def search_tracks(self, query: str, limit: int = 10) -> list[TrackResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.search_tracks)(query, limit)

    async def get_artist(self, provider_id: Union[int, str]) -> Optional[ArtistResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_artist)(provider_id)

    async def get_artist_albums(
        self, provider_id: Union[int, str], limit: int = 100
    ) -> list[AlbumResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_artist_albums)(provider_id, limit)

    async def get_album(self, provider_id: Union[int, str]) -> Optional[AlbumResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_album)(provider_id)

    async def get_album_tracks(self, provider_id: Union[int, str]) -> list[TrackResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_album_tracks)(provider_id)

    async def get_track(self, provider_id: Union[int, str]) -> Optional[TrackResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_track)(provider_id)

    async def get_track_by_isrc(self, isrc: str) -> Optional[TrackResult]:
        provider = await self._get_provider()
        return await sync_to_async(provider.get_track_by_isrc)(isrc)
