"""Second review round: link conflicts, ingest races, link pacing, archive cost."""

from unittest.mock import MagicMock, patch

from django.utils import timezone

import pytest

from library_manager.models import Album, Artist, Song, TrackingTier
from src.providers.metadata_base import AlbumResult, ArtistResult


def _album(name: str, browse_id: str) -> AlbumResult:
    return AlbumResult(name=name, artist_name="Artist X", youtube_id=browse_id)


def _provider(channel: str = "UC-x") -> MagicMock:
    provider = MagicMock()
    provider.search_artists.return_value = [
        ArtistResult(name="Artist X", youtube_id=channel)
    ]
    provider.get_artist_albums.return_value = [_album("First", "MPREb_1")]
    return provider


@pytest.mark.unit
class TestContributedChannelDoesNotBlockLinking:
    def test_bare_untracked_holder_is_merged_into_tracked_artist(self) -> None:
        from library_manager.tasks.ytmusic import link_artist_to_ytmusic

        tracked = Artist.objects.create(
            name="Artist X", deezer_id=5, tracking_tier=TrackingTier.TRACKED
        )
        Album.objects.create(name="First", artist=tracked, deezer_id=1)
        holder = Artist.objects.create(
            name="Artist X", youtube_id="UC-x", tracking_tier=TrackingTier.UNTRACKED
        )
        song = Song.objects.create(name="S", youtube_id="v1", primary_artist=holder)

        assert link_artist_to_ytmusic(tracked, _provider()) is True

        tracked.refresh_from_db()
        song.refresh_from_db()
        assert tracked.youtube_id == "UC-x"
        assert song.primary_artist_id == tracked.id
        assert not Artist.objects.filter(id=holder.id).exists()

    def test_holder_with_other_ids_is_left_alone(self) -> None:
        from library_manager.tasks.ytmusic import link_artist_to_ytmusic

        tracked = Artist.objects.create(
            name="Artist X", deezer_id=5, tracking_tier=TrackingTier.TRACKED
        )
        Album.objects.create(name="First", artist=tracked, deezer_id=1)
        Artist.objects.create(name="Artist X", youtube_id="UC-x", deezer_id=6)

        assert link_artist_to_ytmusic(tracked, _provider()) is False


@pytest.mark.unit
class TestIngestRace:
    def test_ytmusic_song_create_takes_a_video_lock(self) -> None:
        from src.queuetip.resolution.candidate import TrackCandidate
        from src.queuetip.resolution.ingest import _create_ytmusic_song

        Artist.objects.create(name="A", youtube_id="UC-a")
        existing = Song.objects.create(
            name="S", youtube_id="v1", primary_artist=Artist.objects.get()
        )
        candidate = TrackCandidate(
            track_name="S",
            artist_name="A",
            source="ytmusic",
            source_id="v1",
            artist_youtube_id="UC-a",
        )

        # The lost race finds the winner's row instead of inserting a second.
        assert _create_ytmusic_song(candidate) == existing
        assert Song.objects.filter(youtube_id="v1").count() == 1


@pytest.mark.unit
class TestPeriodicLinkPacing:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    @patch("library_manager.tasks.ytmusic.link_artist_to_ytmusic")
    def test_recent_attempt_is_not_repeated(
        self, mock_link, mock_deezer, mock_enqueue
    ) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        Artist.objects.create(
            name="X",
            deezer_id=5,
            tracking_tier=TrackingTier.FAVOURITE,
            ytmusic_link_attempted_at=timezone.now(),
        )

        sync_tracked_artists_metadata.run(10, False)

        mock_link.assert_not_called()

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    @patch("library_manager.tasks.ytmusic.link_artist_to_ytmusic")
    def test_rate_limit_stops_link_attempts_for_the_run(
        self, mock_link, mock_deezer, mock_enqueue
    ) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata
        from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

        for i in range(3):
            Artist.objects.create(
                name=f"X{i}", deezer_id=5 + i, tracking_tier=TrackingTier.FAVOURITE
            )
        mock_link.side_effect = YouTubeMusicRateLimited(60)

        sync_tracked_artists_metadata.run(10, False)

        assert mock_link.call_count == 1
        # Unattempted artists are not stamped as attempted.
        assert (
            Artist.objects.filter(ytmusic_link_attempted_at__isnull=True).count() == 3
        )


@pytest.mark.unit
class TestArchiveSingleAlbumRequest:
    @patch("library_manager.tasks.deezer_archive.archive_deezer_metadata.apply_async")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_one_album_request_covers_tracks_and_details(
        self, mock_cls, mock_chain
    ) -> None:
        from library_manager.tasks.deezer_archive import archive_deezer_metadata

        artist = Artist.objects.create(name="A", deezer_id=1)
        Album.objects.create(name="X", artist=artist, deezer_id=9)
        provider = mock_cls.return_value
        provider.get_album_with_tracks.return_value = (
            AlbumResult(name="X", artist_name="A", deezer_id=9, upc="1"),
            [],
        )

        archive_deezer_metadata.run(batch_size=10)

        provider.get_album_with_tracks.assert_called_once_with(9)
        provider.get_album.assert_not_called()
        provider.get_album_tracks.assert_not_called()


@pytest.mark.unit
class TestEditorialSkipsLinkedArtists:
    def test_linked_artists_are_not_matched_from_deezer_editorial(self) -> None:
        from library_manager.tasks.periodic import _deezer_editorial_artist_ids

        Artist.objects.create(name="L", deezer_id=1, youtube_id="UC-l", tracking_tier=1)
        Artist.objects.create(name="U", deezer_id=2, tracking_tier=1)

        assert _deezer_editorial_artist_ids() == {2}
