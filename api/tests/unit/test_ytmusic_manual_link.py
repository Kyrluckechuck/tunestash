"""Owner review of artists the evidence could not link to YouTube Music."""

from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync

from library_manager.models import Artist, TrackingTier
from src.services.artist import ArtistService

CANDIDATES = [
    {
        "channel_id": "UC-a",
        "name": "Chris Lane",
        "shared": 29,
        "coverage": 0.48,
        "sample_titles": ["Fix"],
        "held_by_artist_id": None,
    },
    {
        "channel_id": "UC-b",
        "name": "Chris Lane",
        "shared": 12,
        "coverage": 0.2,
        "sample_titles": ["Laps Around The Sun"],
        "held_by_artist_id": None,
    },
]


def _artist(**kw) -> Artist:
    defaults = {
        "name": "Chris Lane",
        "deezer_id": 1,
        "tracking_tier": TrackingTier.FAVOURITE,
        "ytmusic_link_candidates": CANDIDATES,
    }
    defaults.update(kw)
    return Artist.objects.create(**defaults)


@pytest.mark.unit
class TestManualLink:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_links_recorded_candidate_and_syncs(self, mock_enqueue) -> None:
        artist = _artist()

        result = async_to_sync(ArtistService().link_to_youtube_music)(artist.id, "UC-b")

        assert result.success
        artist.refresh_from_db()
        assert artist.youtube_id == "UC-b"
        mock_enqueue.assert_called_once_with(artist.id)

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_unrecorded_channel_is_refused(self, mock_enqueue) -> None:
        artist = _artist()

        result = async_to_sync(ArtistService().link_to_youtube_music)(artist.id, "UC-z")

        assert not result.success
        artist.refresh_from_db()
        assert artist.youtube_id is None
        mock_enqueue.assert_not_called()

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_channel_held_by_real_artist_is_refused(self, mock_enqueue) -> None:
        Artist.objects.create(name="Chris Lane", youtube_id="UC-a", deezer_id=2)
        artist = _artist()

        result = async_to_sync(ArtistService().link_to_youtube_music)(artist.id, "UC-a")

        assert not result.success
        assert "already belongs" in result.message


@pytest.mark.unit
class TestUnlinkedList:
    def test_lists_unlinked_tracked_artists_with_candidates(self) -> None:
        favourite = _artist()
        _artist(name="Linked", youtube_id="UC-l", deezer_id=3)
        _artist(name="Untracked", tracking_tier=TrackingTier.UNTRACKED, deezer_id=4)

        page = async_to_sync(ArtistService().get_unlinked_page)()

        assert [a.id for a in page.items] == [favourite.id]


@pytest.mark.unit
class TestManualLinkNeverMergesWithoutEvidence:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_zero_shared_candidate_held_by_bare_row_is_refused(self, _enqueue) -> None:
        candidates = [dict(CANDIDATES[0], channel_id="UC-n", shared=0, coverage=0.0)]
        artist = _artist(ytmusic_link_candidates=candidates)
        bare = Artist.objects.create(
            name="Chris Lane", youtube_id="UC-n", tracking_tier=TrackingTier.UNTRACKED
        )

        result = async_to_sync(ArtistService().link_to_youtube_music)(artist.id, "UC-n")

        assert not result.success
        assert Artist.objects.filter(id=bare.id).exists()

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_zero_shared_free_channel_can_be_linked(self, _enqueue) -> None:
        candidates = [dict(CANDIDATES[0], channel_id="UC-n", shared=0, coverage=0.0)]
        artist = _artist(ytmusic_link_candidates=candidates)

        result = async_to_sync(ArtistService().link_to_youtube_music)(artist.id, "UC-n")

        assert result.success
