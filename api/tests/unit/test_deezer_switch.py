"""The Deezer switch: an app setting, guarded by a daily health check."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from library_manager.models import Album, AppSetting, Artist, Song
from src.providers import deezer_health
from src.providers.deezer import deezer_enabled


def _set_enabled(value: bool) -> None:
    AppSetting.objects.update_or_create(
        key="deezer_enabled", defaults={"value": value, "category": "discovery"}
    )


def _response(status: int, body: dict) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = body
    resp.raise_for_status.side_effect = (
        requests.HTTPError(str(status)) if status >= 400 else None
    )
    return resp


OK = _response(200, {"id": deezer_health.KNOWN_ALBUM_ID, "title": "Discovery"})
GONE = _response(410, {})


@pytest.mark.unit
class TestSwitch:
    def test_enabled_by_default(self) -> None:
        assert deezer_enabled() is True

    def test_disabled_pacer_refuses_without_sending(self) -> None:
        from src.providers.deezer_pacer import DeezerDisabled, paced_request

        _set_enabled(False)
        send = MagicMock()

        with pytest.raises(DeezerDisabled):
            paced_request(send)
        send.assert_not_called()

    def test_disabled_is_not_a_rate_limit(self) -> None:
        from src.providers.deezer_pacer import DeezerDisabled, DeezerRateLimited

        # A rate limit is retried later; a retired API must not be.
        assert not issubclass(DeezerDisabled, DeezerRateLimited)


@pytest.mark.unit
class TestHealthCheck:
    @patch("src.providers.deezer_health.requests.get", return_value=GONE)
    def test_three_failures_disable_and_notify(self, _get) -> None:
        with patch("src.providers.deezer_health._notify_disabled") as notify:
            for _ in range(3):
                deezer_health.run_check()

        assert deezer_enabled() is False
        notify.assert_called_once()

    @patch(
        "src.providers.deezer_health._probe",
        side_effect=[False, False, True, False, False],
    )
    def test_success_resets_the_count(self, _probe) -> None:
        with patch("src.providers.deezer_health._notify_disabled"):
            for _ in range(5):
                deezer_health.run_check()

        assert deezer_enabled() is True

    @patch(
        "src.providers.deezer_health.requests.get",
        return_value=_response(200, {"error": {"code": 4, "message": "Quota"}}),
    )
    def test_quota_is_inconclusive(self, _get) -> None:
        with patch("src.providers.deezer_health._notify_disabled"):
            for _ in range(4):
                deezer_health.run_check()

        assert deezer_enabled() is True

    @patch(
        "src.providers.deezer_health.requests.get",
        side_effect=requests.ConnectionError("dns"),
    )
    def test_unreachable_counts_as_failure(self, _get) -> None:
        with (
            patch("src.providers.deezer_health._notify_disabled"),
            patch("src.providers.deezer_health._control_reachable", return_value=True),
        ):
            for _ in range(3):
                deezer_health.run_check()

        assert deezer_enabled() is False

    @patch("src.providers.deezer_health.requests.get", return_value=OK)
    def test_owner_choice_is_not_overridden_by_a_pass(self, _get) -> None:
        _set_enabled(False)

        deezer_health.run_check()

        assert deezer_enabled() is False


@pytest.mark.unit
class TestChoicePointsRespectTheSwitch:
    @patch("library_manager.tasks.artist._fetch_albums_via_deezer")
    def test_unlinked_artist_is_not_fetched_from_deezer(self, mock_fetch) -> None:
        from library_manager.tasks.artist import fetch_all_albums_for_artist

        _set_enabled(False)
        artist = Artist.objects.create(name="A", deezer_id=1)

        fetch_all_albums_for_artist(artist.id)

        mock_fetch.assert_not_called()

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_download_metadata_skips_deezer(self, mock_cls) -> None:
        from library_manager.tasks.maintenance import _build_track_metadata

        _set_enabled(False)
        artist = Artist.objects.create(name="A", deezer_id=1)
        album = Album.objects.create(name="X", artist=artist, deezer_id=2)
        song = Song.objects.create(
            name="S", deezer_id=3, primary_artist=artist, album=album
        )

        _build_track_metadata(song)

        mock_cls.assert_not_called()


@pytest.mark.unit
class TestPeriodicJobsRespectTheSwitch:
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_album_metadata_backfill_skips(self, mock_cls) -> None:
        from library_manager.tasks.periodic import backfill_album_metadata

        _set_enabled(False)

        assert backfill_album_metadata() == 0
        mock_cls.return_value.get_album.assert_not_called()

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    @patch(
        "library_manager.tasks.ytmusic.try_link_artist_to_ytmusic", return_value=False
    )
    def test_unlinked_artist_sync_makes_no_deezer_reads(
        self, _link, mock_enqueue
    ) -> None:
        from library_manager.models import TrackingTier
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        _set_enabled(False)
        Artist.objects.create(
            name="A", deezer_id=1, tracking_tier=TrackingTier.FAVOURITE
        )
        with patch("src.providers.deezer.DeezerMetadataProvider") as mock_cls:
            sync_tracked_artists_metadata.run(10, False)

        mock_cls.return_value.get_artist_albums.assert_not_called()
        mock_enqueue.assert_not_called()


@pytest.mark.unit
class TestHealthCheckIsConservative:
    @patch(
        "src.providers.deezer_health.requests.get",
        side_effect=requests.ConnectionError("no network"),
    )
    def test_our_own_outage_never_disables(self, _get) -> None:
        with patch("src.providers.deezer_health._notify_disabled"):
            for _ in range(5):
                deezer_health.run_check()

        assert deezer_enabled() is True

    @patch("src.providers.deezer_health.requests.get")
    def test_one_removed_album_does_not_disable(self, mock_get) -> None:
        other = _response(200, {"id": deezer_health.KNOWN_ALBUM_IDS[1]})
        mock_get.side_effect = [GONE, other] * 4
        with patch("src.providers.deezer_health._notify_disabled"):
            for _ in range(4):
                deezer_health.run_check()

        assert deezer_enabled() is True


@pytest.mark.unit
class TestDisabledIsNeverSwallowed:
    def test_search_raises_instead_of_returning_nothing(self) -> None:
        from src.providers.deezer import DeezerMetadataProvider
        from src.providers.deezer_pacer import DeezerDisabled

        _set_enabled(False)

        with pytest.raises(DeezerDisabled):
            DeezerMetadataProvider().search_artists("Daft Punk")

    def test_download_does_not_defer_when_disabled(self) -> None:
        from library_manager.tasks.download import _deezer_outage_deferral
        from src.providers.deezer_pacer import DeezerDisabled

        assert _deezer_outage_deferral(DeezerDisabled("off")) is None


@pytest.mark.unit
class TestUnlinkedRotationWithoutDeezer:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    def test_recently_attempted_artists_move_to_the_back(self, _enqueue) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from library_manager.models import TrackingTier
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        _set_enabled(False)
        stale = timezone.now() - timedelta(days=30)
        recent = Artist.objects.create(
            name="Recent",
            deezer_id=1,
            tracking_tier=TrackingTier.FAVOURITE,
            ytmusic_link_attempted_at=stale,
        )
        fresh = Artist.objects.create(
            name="Never", deezer_id=2, tracking_tier=TrackingTier.FAVOURITE
        )
        attempted = []
        with patch(
            "library_manager.tasks.ytmusic.try_link_artist_to_ytmusic",
            side_effect=lambda a: attempted.append(a.id) or False,
        ):
            sync_tracked_artists_metadata.run(1, False)

        assert attempted == [fresh.id]
        assert recent.id not in attempted
