"""Single-track metadata for songs from YouTube Music releases.

No Deezer request is made; a song known only by its YouTube Music video id
takes its duration from that exact video.
"""

from unittest.mock import patch

import pytest

from library_manager.models import Album, Artist, Song
from library_manager.tasks.maintenance import (
    _build_track_metadata,
    _try_resolve_to_deezer,
)
from src.providers.metadata_base import TrackResult


@pytest.mark.unit
class TestYouTubeMusicSingleTrack:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_metadata_uses_video_duration_and_skips_deezer(
        self, mock_deezer_cls, mock_ytm_cls
    ) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        album = Album.objects.create(
            name="First Light", artist=artist, deezer_id=7, youtube_id="MPREb_1"
        )
        song = Song.objects.create(
            name="Song",
            youtube_id="vid-1",
            deezer_id=70,
            primary_artist=artist,
            album=album,
        )
        mock_ytm_cls.return_value.get_track.return_value = TrackResult(
            name="Song",
            artist_name="Test Artist",
            youtube_id="vid-1",
            duration_ms=201000,
        )

        metadata = _build_track_metadata(song)

        assert metadata.duration_ms == 201000
        mock_deezer_cls.assert_not_called()

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_resolve_to_deezer_is_skipped_for_ytmusic_song(
        self, mock_deezer_cls
    ) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        song = Song.objects.create(
            name="Song", youtube_id="vid-1", primary_artist=artist
        )

        _try_resolve_to_deezer(song)

        mock_deezer_cls.assert_not_called()

    @patch("library_manager.tasks.maintenance._single_song_metadata")
    def test_track_task_accepts_youtube_only_song(self, mock_metadata) -> None:
        from library_manager.tasks.download import download_deezer_track

        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        song = Song.objects.create(
            name="Song", youtube_id="vid-1", primary_artist=artist
        )
        mock_metadata.side_effect = RuntimeError("reached metadata")

        with patch("library_manager.tasks.download.require_download_capability"):
            with pytest.raises(RuntimeError, match="reached metadata"):
                download_deezer_track.run(song.id)
