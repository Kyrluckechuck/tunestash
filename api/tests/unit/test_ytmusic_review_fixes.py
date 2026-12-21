"""Regressions from the YouTube Music migration review."""

from unittest.mock import MagicMock, patch

import pytest

from library_manager.models import Album, Artist, Song
from library_manager.tasks.download import _download_deezer_album
from library_manager.tasks.maintenance import DownloadDeferred
from library_manager.tasks.ytmusic import import_ytmusic_album
from src.providers.metadata_base import AlbumResult
from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider


def _history():
    from library_manager.models import TaskHistory

    return TaskHistory.objects.create(task_id="t", type="DOWNLOAD", status="RUNNING")


@pytest.mark.unit
class TestStrictProviderRaisesOnFailure:
    def test_strict_artist_albums_raise_instead_of_empty(self) -> None:
        client = MagicMock()
        client.get_artist.side_effect = ConnectionError("down")
        provider = YouTubeMusicMetadataProvider(client=client, raise_errors=True)

        with pytest.raises(ConnectionError):
            provider.get_artist_albums("UC-a")

    def test_strict_section_failure_is_not_truncated_silently(self) -> None:
        client = MagicMock()
        client.get_artist.return_value = {
            "name": "A",
            "albums": {"browseId": "b", "params": "p", "results": []},
        }
        client.get_artist_albums.side_effect = KeyError("musicCarouselShelfRenderer")
        provider = YouTubeMusicMetadataProvider(client=client, raise_errors=True)

        with pytest.raises(KeyError):
            provider.get_artist_albums("UC-a")

    def test_strict_search_raises(self) -> None:
        client = MagicMock()
        client.search.side_effect = ConnectionError("down")
        provider = YouTubeMusicMetadataProvider(client=client, raise_errors=True)

        with pytest.raises(ConnectionError):
            provider.search_artists("x")


@pytest.mark.unit
class TestSameVideoOnTwoEditions:
    def test_two_albums_may_hold_the_same_video(self) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        standard = Album.objects.create(name="X", artist=artist, youtube_id="MPREb_s")
        deluxe = Album.objects.create(
            name="X (Deluxe)", artist=artist, youtube_id="MPREb_d"
        )
        Song.objects.create(
            name="T", youtube_id="v1", primary_artist=artist, album=standard
        )

        Song.objects.create(
            name="T", youtube_id="v1", primary_artist=artist, album=deluxe
        )

        assert Song.objects.filter(youtube_id="v1").count() == 2


@pytest.mark.unit
class TestImportAlbumEditionSafety:
    def _data(self, tracks: int | None) -> AlbumResult:
        return AlbumResult(
            name="X",
            artist_name="A",
            youtube_id="MPREb_new",
            artist_youtube_id="UC-a",
            total_tracks=tracks,
        )

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_track_count_mismatch_is_not_linked(self, mock_cls) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        local = Album.objects.create(
            name="X", artist=artist, deezer_id=1, total_tracks=12
        )
        mock_cls.return_value.get_album.return_value = self._data(20)

        album, message = import_ytmusic_album("MPREb_new")

        local.refresh_from_db()
        assert local.youtube_id is None
        assert album is None and "Not imported" in message

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_same_title_with_other_release_id_is_a_new_album(self, mock_cls) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        Album.objects.create(name="X", artist=artist, youtube_id="MPREb_old")
        mock_cls.return_value.get_album.return_value = self._data(None)

        album, _ = import_ytmusic_album("MPREb_new")

        assert album is not None and album.youtube_id == "MPREb_new"
        assert Album.objects.filter(artist=artist).count() == 2


@pytest.mark.unit
class TestSourceIsChosenPerAlbum:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_linked_album_never_calls_deezer(
        self, mock_deezer_cls, mock_ytm_cls
    ) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        album = Album.objects.create(
            name="X", artist=artist, deezer_id=9, youtube_id="MPREb_1"
        )
        mock_ytm_cls.return_value.get_album_with_tracks.return_value = (None, [])

        with pytest.raises(ValueError):
            _download_deezer_album(album, _history())

        mock_deezer_cls.return_value.get_album_tracks.assert_not_called()
        album.refresh_from_db()
        assert album.unavailable is False

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_unlinked_album_falls_back_to_deezer(self, mock_deezer_cls) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        album = Album.objects.create(name="X", artist=artist, deezer_id=9)
        mock_deezer_cls.return_value.get_album_tracks.return_value = []

        with pytest.raises(ValueError):
            _download_deezer_album(album, _history())

        mock_deezer_cls.return_value.get_album_tracks.assert_called()


@pytest.mark.unit
class TestYouTubeMusicTrackListFailureDefers:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_transport_error_defers(self, mock_cls) -> None:
        artist = Artist.objects.create(name="A", youtube_id="UC-a")
        album = Album.objects.create(name="X", artist=artist, youtube_id="MPREb_1")
        mock_cls.return_value.get_album_with_tracks.side_effect = ConnectionError(
            "down"
        )

        with pytest.raises(DownloadDeferred):
            _download_deezer_album(album, _history())
