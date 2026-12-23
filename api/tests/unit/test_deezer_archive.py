"""Archiving Deezer metadata before its public API ends.

One tracklist request stores every track's duration and ISRC; one album
request stores UPC, release date, genres and cover. Downloads then use the
stored values without asking Deezer. Failed reads are never recorded.
"""

from unittest.mock import ANY, MagicMock, patch

import pytest

from library_manager.models import Album, Artist, Song
from library_manager.tasks.deezer_archive import (
    _archive_album,
    archive_deezer_metadata,
    backfill_deezer_song_durations,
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
    tracks = [
        TrackResult(
            name="One More Time",
            artist_name="Daft Punk",
            deezer_id=3135553,
            isrc="GBDUW0000053",
            duration_ms=320000,
        )
    ]
    info = AlbumResult(
        name="Discovery",
        artist_name="Daft Punk",
        deezer_id=302127,
        release_date="2001-03-07",
        genres=["Electro"],
        image_url="https://e/cover.jpg",
        upc="724384960650",
    )
    provider.get_album_with_tracks.return_value = (info, tracks)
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
        mock_cls.return_value.get_album_with_tracks.side_effect = ConnectionError(
            "down"
        )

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
        mock_cls.return_value.get_album_with_tracks.side_effect = DeezerRateLimited(
            "slow"
        )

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

        mock_cls.return_value.get_album_with_tracks.assert_not_called()
        mock_chain.assert_not_called()


@pytest.mark.unit
class TestBackfillDeezerSongDurations:
    @patch(
        "library_manager.tasks.deezer_archive.backfill_deezer_song_durations.apply_async"
    )
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_stores_duration_and_isrc(self, mock_cls, mock_chain) -> None:
        _, song = _setup()
        mock_cls.return_value.get_track.return_value = TrackResult(
            name="One More Time",
            artist_name="Daft Punk",
            deezer_id=3135553,
            isrc="GBDUW0000053",
            duration_ms=320000,
        )

        backfill_deezer_song_durations.run(batch_size=10)

        song.refresh_from_db()
        assert song.source_duration_ms == 320000
        assert song.isrc == "GBDUW0000053"
        mock_cls.return_value.get_track.assert_called_once_with(
            3135553, raise_errors=True
        )
        mock_chain.assert_called_once()

    @patch(
        "library_manager.tasks.deezer_archive.backfill_deezer_song_durations.apply_async"
    )
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_existing_isrc_is_not_overwritten(self, mock_cls, mock_chain) -> None:
        _, song = _setup()
        song.isrc = "OLDISRC00001"
        song.save(update_fields=["isrc"])
        mock_cls.return_value.get_track.return_value = TrackResult(
            name="One More Time",
            artist_name="Daft Punk",
            isrc="GBDUW0000053",
            duration_ms=320000,
        )

        backfill_deezer_song_durations.run(batch_size=10)

        song.refresh_from_db()
        assert song.isrc == "OLDISRC00001"
        assert song.source_duration_ms == 320000

    @patch(
        "library_manager.tasks.deezer_archive.backfill_deezer_song_durations.apply_async"
    )
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_failed_read_is_not_recorded(self, mock_cls, mock_chain) -> None:
        _, song = _setup()
        mock_cls.return_value.get_track.side_effect = ConnectionError("down")

        backfill_deezer_song_durations.run(batch_size=10)

        song.refresh_from_db()
        assert song.source_duration_ms is None
        assert song.isrc is None

    @patch(
        "library_manager.tasks.deezer_archive.backfill_deezer_song_durations.apply_async"
    )
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_rate_limit_retries_the_same_song(self, mock_cls, mock_chain) -> None:
        from src.providers.deezer_pacer import DeezerRateLimited

        album, first = _setup()
        second = Song.objects.create(
            name="Aerodynamic",
            deezer_id=3135554,
            primary_artist=first.primary_artist,
            album=album,
        )
        mock_cls.return_value.get_track.side_effect = [
            TrackResult(
                name="One More Time", artist_name="Daft Punk", duration_ms=1000
            ),
            DeezerRateLimited("slow"),
        ]

        backfill_deezer_song_durations.run(batch_size=10)

        assert mock_chain.call_args.kwargs["kwargs"]["after_id"] == first.id
        assert mock_chain.call_args.kwargs["countdown"] >= 10
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.source_duration_ms == 1000
        assert second.source_duration_ms is None

    @patch(
        "library_manager.tasks.deezer_archive.backfill_deezer_song_durations.apply_async"
    )
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_songs_with_a_duration_or_youtube_id_are_skipped(
        self, mock_cls, mock_chain
    ) -> None:
        _, song = _setup()
        song.source_duration_ms = 1000
        song.save(update_fields=["source_duration_ms"])
        Song.objects.create(
            name="YouTube copy",
            deezer_id=3135554,
            primary_artist=song.primary_artist,
            youtube_id="vid",
        )

        backfill_deezer_song_durations.run(batch_size=10)

        mock_cls.return_value.get_track.assert_not_called()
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
            DeezerMetadataProvider,
            "get_album_with_tracks",
            autospec=True,
            return_value=(None, []),
        ),
        patch.object(DeezerMetadataProvider, "__init__", return_value=None),
    ):
        _archive_album(album, DeezerMetadataProvider())


@pytest.mark.unit
def test_backfill_calls_match_real_provider_signature() -> None:
    from src.providers.deezer import DeezerMetadataProvider

    _, song = _setup()
    with (
        patch.object(
            DeezerMetadataProvider, "get_track", autospec=True, return_value=None
        ) as get_track,
        patch.object(DeezerMetadataProvider, "__init__", return_value=None),
        patch(
            "library_manager.tasks.deezer_archive."
            "backfill_deezer_song_durations.apply_async"
        ),
    ):
        backfill_deezer_song_durations.run(batch_size=10)

    get_track.assert_called_once_with(ANY, song.deezer_id, raise_errors=True)
