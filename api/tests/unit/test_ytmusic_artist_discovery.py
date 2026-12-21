"""Artist album discovery from YouTube Music.

A YouTube Music browse id is an exact album identity. A same-titled row of
the same artist counts as known because the source carries no UPC to prove
whether it is the same edition.
"""

from unittest.mock import patch

import pytest

from library_manager.models import Album, Artist
from library_manager.tasks.artist import fetch_all_albums_for_artist
from library_manager.tasks.ytmusic import _fetch_albums_via_ytmusic
from src.providers.metadata_base import AlbumResult


def _artist(youtube_id: str | None = "UC-artist") -> Artist:
    return Artist.objects.create(
        name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7", youtube_id=youtube_id
    )


def _albums() -> list[AlbumResult]:
    return [
        AlbumResult(
            name="New Release", artist_name="Test Artist", youtube_id="MPREb_new"
        ),
        AlbumResult(
            name="Known By Id", artist_name="Test Artist", youtube_id="MPREb_known"
        ),
        AlbumResult(
            name="Known By Name", artist_name="Test Artist", youtube_id="MPREb_name"
        ),
    ]


@pytest.mark.unit
class TestFetchAlbumsViaYouTubeMusic:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_creates_only_unseen_albums(self, mock_provider_cls) -> None:
        artist = _artist()
        Album.objects.create(
            name="Known By Id", artist=artist, youtube_id="MPREb_known", wanted=True
        )
        Album.objects.create(
            name="Known By Name",
            artist=artist,
            deezer_id=555,
            wanted=True,
        )
        mock_provider_cls.return_value.get_artist_albums.return_value = _albums()

        created, linked = _fetch_albums_via_ytmusic(artist)

        assert (created, linked) == (1, 1)
        album = Album.objects.get(youtube_id="MPREb_new")
        assert album.artist == artist
        assert album.wanted is True
        assert Album.objects.filter(artist=artist, name="Known By Name").count() == 1

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_artist_without_youtube_id_does_nothing(self, mock_provider_cls) -> None:
        artist = _artist(youtube_id=None)

        assert _fetch_albums_via_ytmusic(artist) == (0, 0)
        mock_provider_cls.assert_not_called()


@pytest.mark.unit
class TestArtistFetchTaskProviderSelection:
    @patch("library_manager.tasks.artist._fetch_albums_via_ytmusic")
    @patch("src.app_settings.registry.get_setting_with_default")
    def test_ytmusic_setting_uses_youtube_music_path(
        self, mock_setting, mock_fetch_ytm
    ) -> None:
        artist = _artist()
        mock_setting.return_value = "ytmusic"
        mock_fetch_ytm.return_value = (2, 0)

        fetch_all_albums_for_artist(artist.id)

        mock_fetch_ytm.assert_called_once()
        assert mock_fetch_ytm.call_args[0][0].id == artist.id

    @patch("library_manager.tasks.artist._fetch_albums_via_ytmusic")
    @patch("library_manager.tasks.artist._fetch_albums_via_deezer")
    @patch("src.app_settings.registry.get_setting_with_default")
    def test_deezer_setting_keeps_deezer_path(
        self, mock_setting, mock_fetch_deezer, mock_fetch_ytm
    ) -> None:
        artist = _artist()
        artist.deezer_id = 99
        artist.save(update_fields=["deezer_id"])
        mock_setting.return_value = "deezer"
        mock_fetch_deezer.return_value = (1, 0)

        fetch_all_albums_for_artist(artist.id)

        mock_fetch_deezer.assert_called_once()
        mock_fetch_ytm.assert_not_called()
