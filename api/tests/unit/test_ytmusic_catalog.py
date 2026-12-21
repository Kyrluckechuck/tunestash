"""Catalog search and imports when YouTube Music is the catalog."""

from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from library_manager.models import Album, Artist, TrackingTier
from library_manager.tasks.ytmusic import import_ytmusic_album, import_ytmusic_artist
from src.providers.metadata_base import (
    AlbumResult,
    ArtistCredit,
    ArtistResult,
    TrackResult,
)
from src.services.catalog_search import CatalogSearchService


def _ytm_provider() -> MagicMock:
    provider = MagicMock()
    provider.name = "YouTube Music"
    provider.search_artists.return_value = [
        ArtistResult(name="Test Artist", youtube_id="UC-a")
    ]
    provider.search_albums.return_value = [
        AlbumResult(
            name="First Light",
            artist_name="Test Artist",
            youtube_id="MPREb_1",
            artist_youtube_id="UC-a",
        )
    ]
    provider.search_tracks.return_value = [
        TrackResult(
            name="Song",
            artist_name="Test Artist",
            youtube_id="vid-1",
            duration_ms=1,
            album_youtube_id="MPREb_1",
            credits=[ArtistCredit(name="Test Artist", youtube_id="UC-a")],
        )
    ]
    return provider


@pytest.mark.unit
class TestYouTubeMusicCatalogSearch:
    def test_results_carry_youtube_ids_and_library_state(self) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        Album.objects.create(name="First Light", artist=artist, youtube_id="MPREb_1")
        service = CatalogSearchService(provider=_ytm_provider())

        results = async_to_sync(service.search)("test")

        assert [(a.provider_id, a.provider, a.in_library) for a in results.artists] == [
            ("UC-a", "ytmusic", True)
        ]
        assert results.albums[0].provider_id == "MPREb_1"
        assert results.albums[0].artist_provider_id == "UC-a"
        assert results.albums[0].in_library is True
        assert results.albums[0].external_url == (
            "https://music.youtube.com/browse/MPREb_1"
        )
        assert results.tracks[0].provider_id == "vid-1"
        assert results.tracks[0].artist_provider_id == "UC-a"
        assert results.tracks[0].album_provider_id == "MPREb_1"

    def test_track_mapper_keeps_album_browse_id(self) -> None:
        from src.providers.ytmusic_metadata import _to_track_result

        track = _to_track_result(
            {
                "title": "Song",
                "videoId": "vid-1",
                "artists": [{"name": "Test Artist", "id": "UC-a"}],
                "album": {"name": "First Light", "id": "MPREb_1"},
            }
        )

        assert track.album_youtube_id == "MPREb_1"


@pytest.mark.unit
class TestYouTubeMusicImports:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_import_artist_creates_tracked_artist(self, mock_enqueue) -> None:
        artist, message = import_ytmusic_artist("UC-a", "Test Artist")

        assert artist is not None and artist.youtube_id == "UC-a"
        assert artist.tracking_tier == TrackingTier.TRACKED
        mock_enqueue.assert_called_once_with(artist.id)
        assert "Test Artist" in message

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_import_existing_channel_tracks_it(self, mock_enqueue) -> None:
        existing = Artist.objects.create(name="Test Artist", youtube_id="UC-a")

        artist, _ = import_ytmusic_artist("UC-a", "Test Artist")

        assert artist == existing
        assert Artist.objects.filter(name="Test Artist").count() == 1
        existing.refresh_from_db()
        assert existing.tracking_tier == TrackingTier.TRACKED

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_import_album_creates_wanted_release(self, mock_cls) -> None:
        mock_cls.return_value.get_album.return_value = AlbumResult(
            name="First Light",
            artist_name="Test Artist",
            youtube_id="MPREb_1",
            artist_youtube_id="UC-a",
            total_tracks=9,
        )

        album, _ = import_ytmusic_album("MPREb_1")

        assert album is not None
        assert album.youtube_id == "MPREb_1" and album.wanted is True
        assert album.artist.youtube_id == "UC-a"

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_import_album_never_duplicates_a_same_titled_album(self, mock_cls) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        Album.objects.create(name="First Light", artist=artist, deezer_id=5)
        Album.objects.create(name="First Light", artist=artist, deezer_id=6)
        mock_cls.return_value.get_album.return_value = AlbumResult(
            name="First Light",
            artist_name="Test Artist",
            youtube_id="MPREb_1",
            artist_youtube_id="UC-a",
        )

        album, message = import_ytmusic_album("MPREb_1")

        assert album is None
        assert "Not imported" in message
        assert Album.objects.filter(artist=artist).count() == 2
