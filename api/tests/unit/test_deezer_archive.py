"""Archiving Deezer metadata before its public API ends.

One tracklist request stores every track's duration and ISRC; one album
request stores UPC, release date, genres and cover. Downloads then use the
stored values without asking Deezer. Failed reads are never recorded.
"""

from unittest.mock import MagicMock, patch

import pytest

from library_manager.models import Album, Artist, Song
from library_manager.tasks.deezer_archive import (
    _archive_album,
    archive_deezer_metadata,
)
from library_manager.tasks.maintenance import _build_track_metadata
from src.providers.metadata_base import AlbumResult, TrackResult


def _setup():
    artist = Artist.objects.create(name="Daft Punk", deezer_id=27)
    album = Album.objects.create(name="Discovery", artist=artist, deezer_id=302127)
    song = Song.objects.create(
        name="One More Time", deezer_id=3135553, primary_artist=artist, album=album
    )
    return album, song


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.get_album_tracks.return_value = [
        TrackResult(
            name="One More Time",
            artist_name="Daft Punk",
            deezer_id=3135553,
            isrc="GBDUW0000053",
            duration_ms=320000,
        )
    ]
    provider.get_album.return_value = AlbumResult(
        name="Discovery",
        artist_name="Daft Punk",
        deezer_id=302127,
        release_date="2001-03-07",
        genres=["Electro"],
        image_url="https://e/cover.jpg",
        upc="724384960650",
    )
    return provider


@pytest.mark.unit
class TestArchiveDeezerMetadata:
    @patch("library_manager.tasks.deezer_archive.archive_deezer_metadata.apply_async")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_stores_track_and_album_metadata(self, mock_cls, mock_chain) -> None:
        album, song = _setup()
        mock_cls.return_value = _provider()

        archive_deezer_metadata.run(batch_size=10)

        song.refresh_from_db()
        album.refresh_from_db()
        assert song.source_duration_ms == 320000
        assert song.isrc == "GBDUW0000053"
        assert album.upc == "724384960650"
        assert album.release_date == "2001-03-07"
        assert album.genres == ["Electro"]
        assert album.cover_url == "https://e/cover.jpg"
        assert album.deezer_archived_at is not None
        mock_chain.assert_called_once()

    @patch("library_manager.tasks.deezer_archive.archive_deezer_metadata.apply_async")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_failed_read_is_not_recorded(self, mock_cls, mock_chain) -> None:
        album, song = _setup()
        mock_cls.return_value.get_album_tracks.side_effect = ConnectionError("down")

        archive_deezer_metadata.run(batch_size=10)

        album.refresh_from_db()
        song.refresh_from_db()
        assert album.deezer_archived_at is None
        assert song.source_duration_ms is None

    @patch("library_manager.tasks.deezer_archive.archive_deezer_metadata.apply_async")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_rate_limit_retries_the_same_album(self, mock_cls, mock_chain) -> None:
        from src.providers.deezer_pacer import DeezerRateLimited

        album, _ = _setup()
        mock_cls.return_value.get_album_tracks.side_effect = DeezerRateLimited("slow")

        archive_deezer_metadata.run(batch_size=10)

        assert mock_chain.call_args.kwargs["kwargs"]["after_id"] == 0
        album.refresh_from_db()
        assert album.deezer_archived_at is None

    @patch("library_manager.tasks.deezer_archive.archive_deezer_metadata.apply_async")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_archived_albums_are_skipped(self, mock_cls, mock_chain) -> None:
        from django.utils import timezone

        album, _ = _setup()
        album.deezer_archived_at = timezone.now()
        album.save(update_fields=["deezer_archived_at"])

        archive_deezer_metadata.run(batch_size=10)

        mock_cls.return_value.get_album_tracks.assert_not_called()
        mock_chain.assert_not_called()


@pytest.mark.unit
class TestStoredMetadataIsUsed:
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_stored_values_cover_an_unanswering_deezer(self, mock_cls) -> None:
        album, song = _setup()
        song.source_duration_ms = 320000
        song.isrc = "GBDUW0000053"
        song.save(update_fields=["source_duration_ms", "isrc"])
        album.genres = ["Electro"]
        album.save(update_fields=["genres"])

        mock_cls.return_value.get_track.return_value = None

        metadata = _build_track_metadata(song)

        assert metadata.duration_ms == 320000
        assert metadata.genres == ("Electro",)
        mock_cls.return_value.get_album.assert_not_called()


@pytest.mark.unit
def test_archive_calls_match_real_provider_signatures() -> None:
    from src.providers.deezer import DeezerMetadataProvider

    album, _ = _setup()
    with (
        patch.object(
            DeezerMetadataProvider, "get_album_tracks", autospec=True, return_value=[]
        ),
        patch.object(
            DeezerMetadataProvider, "get_album", autospec=True, return_value=None
        ),
        patch.object(DeezerMetadataProvider, "__init__", return_value=None),
    ):
        _archive_album(album, DeezerMetadataProvider())
