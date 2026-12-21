"""Catalog search over the configured metadata provider (Deezer or YouTube Music)."""

from dataclasses import dataclass
from typing import List, Optional

from django.db.models import Q

from asgiref.sync import sync_to_async

from library_manager.models import Album, Artist, Song

from ..providers.metadata_base import (
    AlbumResult,
    ArtistResult,
    MetadataProvider,
    TrackResult,
)


@dataclass
class CatalogSearchArtist:
    provider_id: str
    name: str
    image_url: Optional[str]
    external_url: Optional[str]
    in_library: bool = False
    local_id: Optional[int] = None
    provider: str = "deezer"
    tracking_tier: int = 0


@dataclass
class CatalogSearchAlbum:
    provider_id: str
    name: str
    image_url: Optional[str]
    external_url: Optional[str]
    artist_name: str
    artist_provider_id: str
    release_date: Optional[str]
    album_type: str
    total_tracks: int
    in_library: bool = False
    local_id: Optional[int] = None
    provider: str = "deezer"


@dataclass
class CatalogSearchTrack:
    provider_id: str
    name: str
    external_url: Optional[str]
    artist_name: str
    artist_provider_id: str
    album_name: str
    album_provider_id: str
    duration_ms: int
    in_library: bool = False
    local_id: Optional[int] = None
    provider: str = "deezer"


@dataclass
class CatalogSearchResults:
    artists: List[CatalogSearchArtist]
    albums: List[CatalogSearchAlbum]
    tracks: List[CatalogSearchTrack]


class CatalogSearchService:
    def __init__(self, provider: Optional[MetadataProvider] = None) -> None:
        self._fixed = provider
        self._provider: MetadataProvider

    async def _select_provider(self) -> MetadataProvider:
        if self._fixed is not None:
            return self._fixed
        from .metadata import build_default_provider

        return await sync_to_async(build_default_provider)()

    async def search(
        self,
        query: str,
        types: Optional[List[str]] = None,
        limit: int = 10,
    ) -> CatalogSearchResults:
        if types is None:
            types = ["artist", "album", "track"]
        self._provider = await self._select_provider()

        artists: List[CatalogSearchArtist] = []
        albums: List[CatalogSearchAlbum] = []
        tracks: List[CatalogSearchTrack] = []

        if "artist" in types:
            raw_artists = await sync_to_async(self._provider.search_artists)(
                query, limit=limit
            )
            artists = await self._enrich_artists(raw_artists)

        if "album" in types:
            raw_albums = await sync_to_async(self._provider.search_albums)(
                query, limit=limit
            )
            albums = await self._enrich_albums(raw_albums)

        if "track" in types:
            raw_tracks = await sync_to_async(self._provider.search_tracks)(
                query, limit=limit
            )
            tracks = await self._enrich_tracks(raw_tracks)

        return CatalogSearchResults(
            artists=artists,
            albums=albums,
            tracks=tracks,
        )

    def _is_ytmusic(self) -> bool:
        return self._provider.name == "YouTube Music"

    def _source(self) -> str:
        return "ytmusic" if self._is_ytmusic() else "deezer"

    def _url(self, kind: str, provider_id: str) -> str:
        if not self._is_ytmusic():
            return f"https://www.deezer.com/{kind}/{provider_id}"
        path = {"artist": "channel/", "album": "browse/", "track": "watch?v="}[kind]
        return f"https://music.youtube.com/{path}{provider_id}"

    def _id_filter(self, provider_id: str) -> Q:
        if self._is_ytmusic():
            return Q(youtube_id=provider_id)
        return Q(deezer_id=int(provider_id))

    def _ids(self, deezer_id: Optional[int], youtube_id: Optional[str]) -> str:
        if self._is_ytmusic():
            return youtube_id or ""
        return str(deezer_id) if deezer_id is not None else ""

    async def _enrich_artists(
        self, raw: List[ArtistResult]
    ) -> List[CatalogSearchArtist]:
        results: List[CatalogSearchArtist] = []
        for a in raw:
            provider_id = self._ids(a.deezer_id, a.youtube_id)
            if not provider_id:
                continue

            match = await sync_to_async(
                lambda q=self._id_filter(provider_id), name=a.name: (
                    Artist.objects.filter(q | Q(name__iexact=name)).first()
                )
            )()

            results.append(
                CatalogSearchArtist(
                    provider_id=provider_id,
                    name=a.name,
                    image_url=a.image_url,
                    external_url=self._url("artist", provider_id),
                    in_library=match is not None,
                    local_id=match.id if match else None,
                    tracking_tier=match.tracking_tier if match else 0,
                    provider=self._source(),
                )
            )
        return results

    async def _enrich_albums(self, raw: List[AlbumResult]) -> List[CatalogSearchAlbum]:
        results: List[CatalogSearchAlbum] = []
        for a in raw:
            provider_id = self._ids(a.deezer_id, a.youtube_id)
            if not provider_id:
                continue

            match = await sync_to_async(
                lambda q=self._id_filter(
                    provider_id
                ), name=a.name, artist=a.artist_name: (
                    Album.objects.select_related("artist")
                    .filter(q | Q(name__iexact=name, artist__name__iexact=artist))
                    .first()
                )
            )()

            results.append(
                CatalogSearchAlbum(
                    provider_id=provider_id,
                    name=a.name,
                    image_url=a.image_url,
                    external_url=self._url("album", provider_id),
                    artist_name=a.artist_name,
                    artist_provider_id=self._ids(
                        a.artist_deezer_id, a.artist_youtube_id
                    ),
                    release_date=a.release_date,
                    album_type=a.album_type or "album",
                    total_tracks=a.total_tracks or 0,
                    in_library=match is not None,
                    local_id=match.id if match else None,
                    provider=self._source(),
                )
            )
        return results

    async def _enrich_tracks(self, raw: List[TrackResult]) -> List[CatalogSearchTrack]:
        results: List[CatalogSearchTrack] = []
        for t in raw:
            provider_id = self._ids(t.deezer_id, t.youtube_id)
            if not provider_id:
                continue

            match = await sync_to_async(
                lambda q=self._id_filter(
                    provider_id
                ), name=t.name, artist=t.artist_name: (
                    Song.objects.filter(
                        q | Q(name__iexact=name, primary_artist__name__iexact=artist)
                    ).first()
                )
            )()

            results.append(
                CatalogSearchTrack(
                    provider_id=provider_id,
                    name=t.name,
                    external_url=self._url("track", provider_id),
                    artist_name=t.artist_name,
                    artist_provider_id=self._ids(
                        t.artist_deezer_id,
                        next((c.youtube_id for c in t.credits if c.youtube_id), None),
                    ),
                    album_name=t.album_name or "",
                    album_provider_id=self._ids(t.album_deezer_id, t.album_youtube_id),
                    duration_ms=t.duration_ms,
                    in_library=match is not None,
                    local_id=match.id if match else None,
                    provider=self._source(),
                )
            )
        return results
