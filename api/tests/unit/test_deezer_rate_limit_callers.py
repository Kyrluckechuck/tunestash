"""Callers of Deezer lookups defer on a rate limit instead of failing items.

Synthetic only: providers are mocked and nothing touches the network.
"""

from unittest.mock import MagicMock, patch

import pytest

from library_manager.artist_credits import create_song_with_credits, credits_for_track
from library_manager.models import (
    Album,
    Artist,
    ExternalList,
    ExternalListTrack,
    Song,
    TaskHistory,
    TrackMappingStatus,
)
from library_manager.tasks import external_list as el
from library_manager.tasks import periodic
from src.providers.deezer_pacer import DeezerQuotaExceeded
from src.providers.metadata_base import TrackResult
from src.services.track_mapping import PROVIDER_DEEZER, MappingResult

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


def _quota_provider():
    provider = MagicMock()
    provider.get_track.side_effect = DeezerQuotaExceeded(QUOTA)
    return provider


def _listing_track(deezer_id=501):
    return TrackResult(
        name="Synthetic Track",
        artist_name="Synthetic Artist",
        deezer_id=deezer_id,
        artist_deezer_id=9001,
        isrc="ZZSYN0000001",
    )


class TestCreditsDeferral:
    def test_default_still_degrades_to_the_listing_lead(self):
        credits = credits_for_track(_listing_track(), provider=_quota_provider())

        assert [c.name for c in credits] == ["Synthetic Artist"]

    def test_defer_option_propagates_the_rate_limit(self):
        with pytest.raises(DeezerQuotaExceeded):
            credits_for_track(
                _listing_track(),
                provider=_quota_provider(),
                defer_on_rate_limit=True,
            )

    @pytest.mark.django_db
    def test_song_creation_defers_without_creating_a_degraded_song(self):
        with pytest.raises(DeezerQuotaExceeded):
            create_song_with_credits(
                _listing_track(),
                provider=_quota_provider(),
                defer_on_rate_limit=True,
            )

        assert not Song.objects.filter(deezer_id=501).exists()


@pytest.fixture(name="ext_list")
def ext_list_fixture(db):
    return ExternalList.objects.create(
        name="Synthetic list",
        source="lastfm",
        list_type="loved",
        username="synthetic-user",
    )


def _row(ext_list, track):
    return ExternalListTrack.objects.create(
        external_list=ext_list, artist_name="syn artist", track_name=track
    )


def _deezer_mapping():
    return MappingResult(
        provider=PROVIDER_DEEZER,
        provider_id="501",
        method="deezer_search",
        confidence=0.9,
    )


class TestExternalListMapping:
    def test_song_lookup_rate_limit_propagates(self, db):
        with patch(
            "src.providers.deezer.DeezerMetadataProvider",
            return_value=_quota_provider(),
        ):
            with pytest.raises(DeezerQuotaExceeded):
                el._song_for_deezer_track(501)

    def test_apply_mapping_leaves_the_row_pending_on_rate_limit(self, ext_list):
        row = _row(ext_list, "one")
        with patch.object(
            el, "_song_for_deezer_track", side_effect=DeezerQuotaExceeded(QUOTA)
        ):
            with pytest.raises(DeezerQuotaExceeded):
                el._apply_mapping(row, _deezer_mapping())

        row.refresh_from_db()
        assert row.mapping_status == TrackMappingStatus.PENDING

    def test_batch_defers_and_reschedules_instead_of_failing_rows(self, ext_list):
        rows = [_row(ext_list, "one"), _row(ext_list, "two")]
        TaskHistory.objects.create(
            task_id="claim-ratelimit",
            type="SYNC",
            entity_id=str(ext_list.pk),
            entity_type="PLAYLIST",
            status="PENDING",
        )
        service = MagicMock()
        service.map_tracks_batch.return_value = [_deezer_mapping(), _deezer_mapping()]
        with (
            patch(
                "src.services.track_mapping.TrackMappingService",
                return_value=service,
            ),
            patch.object(
                el, "_song_for_deezer_track", side_effect=DeezerQuotaExceeded(QUOTA)
            ),
            patch.object(el.map_external_list_tracks, "apply_async") as chain,
        ):
            el._map_external_list_tracks_internal(ext_list, task_id="claim-ratelimit")

        for row in rows:
            row.refresh_from_db()
            assert row.mapping_status == TrackMappingStatus.PENDING
        chain.assert_called_once()
        assert chain.call_args.kwargs["task_id"] == "claim-ratelimit"
        assert chain.call_args.kwargs["countdown"] > 0
        claim = TaskHistory.objects.get(task_id="claim-ratelimit")
        assert claim.status == "RUNNING"


class TestAlbumMetadataBackfill:
    @pytest.mark.django_db
    def test_loop_stops_at_the_first_rate_limit(self):
        artist = Artist.objects.create(
            name="Synthetic Artist", gid="artist-backfill", tracking_tier=1
        )
        for index in range(3):
            Album.objects.create(
                name=f"Album {index}",
                artist=artist,
                deezer_id=7000 + index,
                wanted=True,
                downloaded=False,
            )
        provider = MagicMock()
        provider.get_album.side_effect = DeezerQuotaExceeded(QUOTA)
        with patch(
            "src.providers.deezer.DeezerMetadataProvider", return_value=provider
        ):
            updated = periodic.backfill_album_metadata()

        assert updated == 0
        assert provider.get_album.call_count == 1
