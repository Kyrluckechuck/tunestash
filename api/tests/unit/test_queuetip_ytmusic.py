"""QueueTip search and contributions backed by YouTube Music.

A YouTube Music track has no ISRC, so identity is its video id and its
artist's channel id; nothing is matched by name.
"""

from unittest.mock import MagicMock, patch

import pytest

from library_manager.models import Artist, Song
from src.providers.metadata_base import ArtistCredit, TrackResult
from src.queuetip.resolution.candidate import TrackCandidate
from src.queuetip.resolution.ingest import ingest_track
from src.queuetip.resolution.links import resolve_link


def _track() -> TrackResult:
    return TrackResult(
        name="Intense",
        artist_name="Armin van Buuren",
        youtube_id="6UoNXz0Ox-g",
        duration_ms=528000,
        credits=[ArtistCredit(name="Armin van Buuren", youtube_id="UC-armin")],
    )


@pytest.mark.unit
class TestYouTubeMusicLinks:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_watch_link_resolves_to_ytmusic_candidate(self, mock_cls) -> None:
        mock_cls.return_value.get_track.return_value = _track()

        candidate = resolve_link("https://music.youtube.com/watch?v=6UoNXz0Ox-g&si=x")

        assert candidate.source == "ytmusic"
        assert candidate.source_id == "6UoNXz0Ox-g"
        assert candidate.artist_youtube_id == "UC-armin"
        mock_cls.return_value.get_track.assert_called_once_with("6UoNXz0Ox-g")


@pytest.mark.unit
class TestYouTubeMusicIngest:
    @patch("src.queuetip.resolution.ingest.download_deezer_track")
    def test_creates_song_anchored_by_video_and_channel(self, mock_task) -> None:
        candidate = TrackCandidate(
            track_name="Intense",
            artist_name="Armin van Buuren",
            source="ytmusic",
            source_id="6UoNXz0Ox-g",
            artist_youtube_id="UC-armin",
        )

        song = ingest_track(candidate)

        assert song.youtube_id == "6UoNXz0Ox-g"
        assert song.primary_artist.youtube_id == "UC-armin"
        mock_task.apply_async.assert_called_once()

    @patch("src.queuetip.resolution.ingest.download_deezer_track")
    def test_reuses_existing_song_by_video(self, mock_task) -> None:
        artist = Artist.objects.create(name="Armin van Buuren", youtube_id="UC-armin")
        existing = Song.objects.create(
            name="Intense", youtube_id="6UoNXz0Ox-g", primary_artist=artist
        )
        candidate = TrackCandidate(
            track_name="Intense",
            artist_name="Armin van Buuren",
            source="ytmusic",
            source_id="6UoNXz0Ox-g",
            artist_youtube_id="UC-armin",
        )

        assert ingest_track(candidate) == existing

    def test_candidate_without_channel_is_rejected(self) -> None:
        from src.queuetip.resolution.errors import TrackNotFoundError

        candidate = TrackCandidate(
            track_name="X", artist_name="Y", source="ytmusic", source_id="v"
        )

        with pytest.raises(TrackNotFoundError):
            ingest_track(candidate)


@pytest.mark.unit
class TestQueueTipSearch:
    def test_search_hits_carry_source_and_track_id(self) -> None:
        from asgiref.sync import async_to_sync

        from src.queuetip.resolution.catalog import catalog_search

        provider = MagicMock()
        provider.name = "YouTube Music"
        provider.search_tracks.return_value = [_track()]
        with patch(
            "src.services.metadata.build_default_provider", return_value=provider
        ):
            hits = async_to_sync(catalog_search)("intense")

        assert [(h.provider, h.provider_id) for h in hits] == [
            ("ytmusic", "6UoNXz0Ox-g")
        ]
