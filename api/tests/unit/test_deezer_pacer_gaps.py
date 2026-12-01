"""Rate limits that used to look like "no result", and Deezer pacer bypasses.

Synthetic only: no live Deezer calls.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from library_manager.models import APIRateLimitState, Artist, TrackingTier
from src.providers import deezer_pacer as pacer
from src.providers.deezer import DeezerMetadataProvider, RateLimitedDeezerClient
from src.providers.deezer_pacer import (
    DeezerPacerDeferred,
    DeezerPacerUnavailable,
    DeezerQuotaExceeded,
    DeezerRateLimited,
)

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


@pytest.fixture(autouse=True)
def clean_pacer(db):
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()
    with patch.object(pacer.time, "sleep"):
        yield
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()


def _quota_http(*args: Any, **kwargs: Any) -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = QUOTA
    return response


class TestLinkingSearch:
    def test_search_artists_propagates_quota(self) -> None:
        with patch("httpx.Client.request", side_effect=_quota_http):
            with pytest.raises(DeezerRateLimited):
                DeezerMetadataProvider().search_artists("x")

    def test_linking_isrc_lookup_propagates_quota(self) -> None:
        from library_manager.tasks.periodic import _lookup_isrc

        with patch("httpx.Client.request", side_effect=_quota_http):
            with pytest.raises(DeezerRateLimited):
                _lookup_isrc(DeezerMetadataProvider(), "USX9P0000001")

    def test_linking_isrc_lookup_other_errors_are_no_evidence(self) -> None:
        from library_manager.tasks.periodic import _lookup_isrc

        provider = MagicMock()
        provider.get_track_by_isrc.side_effect = OSError("network")
        assert _lookup_isrc(provider, "USX9P0000001") is None

    def test_hourly_sync_stops_on_linking_rate_limit_without_marking(self) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        artists = Artist.objects.bulk_create(
            Artist(name=f"L{i}", gid=f"SPLINK{i}", tracking_tier=TrackingTier.TRACKED)
            for i in range(3)
        )
        with (
            patch("src.providers.deezer.DeezerMetadataProvider"),
            patch(
                "library_manager.tasks.periodic._try_link_artist_to_deezer",
                side_effect=DeezerQuotaExceeded(QUOTA),
            ) as link,
        ):
            sync_tracked_artists_metadata.run(batch_size=3, sync_all=True)
        assert link.call_count == 1
        for artist in artists:
            artist.refresh_from_db()
            assert artist.last_synced_at is None


class TestUpcLookup:
    def test_rate_limit_propagates_instead_of_no_match(self) -> None:
        from library_manager.release_ids import verified_unlinked_album

        candidate = MagicMock(deezer_id=None)
        with pytest.raises(DeezerRateLimited):
            verified_unlinked_album(
                [candidate],
                123,
                deezer_upc_fetcher=MagicMock(side_effect=DeezerQuotaExceeded(QUOTA)),
            )

    def test_other_errors_still_mean_unverified(self) -> None:
        from library_manager.release_ids import verified_unlinked_album

        candidate = MagicMock(deezer_id=None)
        assert (
            verified_unlinked_album(
                [candidate], 123, deezer_upc_fetcher=MagicMock(side_effect=OSError())
            )
            is None
        )


COMMANDS = [
    ("repair_release_ids", "_deezer"),
    ("repair_stale_artist_ids", "_deezer"),
    ("repair_album_ids", "_deezer"),
]


class TestCommandsAreGated:
    @pytest.mark.parametrize("module,method", COMMANDS)
    def test_command_client_is_paced(self, module: str, method: str) -> None:
        import importlib

        mod = importlib.import_module(f"library_manager.management.commands.{module}")
        assert isinstance(getattr(mod.Command(), method)(), RateLimitedDeezerClient)

    def test_backfill_credits_client_is_paced(self) -> None:
        from library_manager.management.commands.backfill_artist_credits import (
            Command,
        )

        cmd = Command()
        with patch.object(RateLimitedDeezerClient, "get_track", return_value=None):
            cmd._fetch_track(1)
        assert isinstance(cmd._client, RateLimitedDeezerClient)

    def test_stale_ids_backoff_still_retries_a_paced_quota_error(self) -> None:
        from library_manager.management.commands.repair_stale_artist_ids import (
            Command,
        )

        cmd = Command()
        cmd._quota_wait = 0.0
        call = MagicMock(side_effect=[DeezerQuotaExceeded(QUOTA), "ok"])
        assert cmd._wrap(call) == "ok"

    def test_stale_ids_backoff_treats_pacer_deferral_as_quota(self) -> None:
        from library_manager.management.commands.repair_stale_artist_ids import (
            Command,
        )

        cmd = Command()
        cmd._quota_wait = 0.0
        call = MagicMock(
            side_effect=[DeezerPacerDeferred("busy", retry_after_seconds=20), "ok"]
        )
        assert cmd._wrap(call) == "ok"


class TestEditorialCallsArePaced:
    def test_new_release_scan_reserves_and_stops_on_quota(self) -> None:
        from library_manager.tasks.periodic import scan_new_releases_for_tracked_artists

        Artist.objects.bulk_create(
            [Artist(name="E", deezer_id=4242, tracking_tier=TrackingTier.TRACKED)]
        )
        with (
            patch(
                "src.app_settings.registry.get_setting_with_default",
                return_value=[0, 1, 2],
            ),
            patch("requests.get", side_effect=_quota_http) as get,
            patch("time.sleep"),
        ):
            scan_new_releases_for_tracked_artists.run()
        assert get.call_count == 1
        row = APIRateLimitState.objects.get(api_name=pacer.API_NAME)
        assert row.limited_until is not None

    def test_new_release_scan_sends_nothing_when_pacer_unavailable(self) -> None:
        from library_manager.tasks.periodic import scan_new_releases_for_tracked_artists

        Artist.objects.bulk_create(
            [Artist(name="E", deezer_id=4243, tracking_tier=TrackingTier.TRACKED)]
        )
        with (
            patch(
                "src.app_settings.registry.get_setting_with_default", return_value=[0]
            ),
            patch.object(pacer, "reserve", side_effect=DeezerPacerUnavailable("db")),
            patch("requests.get") as get,
        ):
            scan_new_releases_for_tracked_artists.run()
        get.assert_not_called()

    def test_settings_genres_go_through_pacer(self) -> None:
        from asgiref.sync import async_to_sync

        from src.services import settings as settings_service

        settings_service._genre_cache = []
        with (
            patch.object(pacer, "reserve", side_effect=DeezerPacerUnavailable("db")),
            patch("requests.get") as get,
        ):
            genres = async_to_sync(
                settings_service.SettingsService().get_deezer_genres
            )()
        get.assert_not_called()
        assert genres == []
