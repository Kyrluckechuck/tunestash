"""Shared Deezer pacer, quota handling and per-artist call volume.

Synthetic only: no live Deezer calls. HTTP is replaced by a fake that records
request paths, and the pacer's clock and sleep are patched.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from django.utils import timezone

import deezer
import deezer.exceptions
import pytest
from celery.exceptions import Retry

from library_manager.models import Album, APIRateLimitState, Artist
from src.providers import deezer_pacer as pacer
from src.providers.deezer import DeezerMetadataProvider, RateLimitedDeezerClient
from src.providers.deezer_pacer import (
    DeezerPacerDeferred,
    DeezerPacerUnavailable,
    DeezerQuotaExceeded,
    DeezerRateLimited,
)

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}


def _album(i: int) -> dict[str, Any]:
    return {
        "id": 9000 + i,
        "title": f"A{i}",
        "record_type": "album",
        "cover_xl": "x",
        "type": "album",
    }


class FakeDeezerHttp:
    """Answers Deezer paths from a synthetic catalog and records each call."""

    def __init__(self, n_albums: int, quota_on_call: int | None = None) -> None:
        self.albums = [_album(i) for i in range(n_albums)]
        self.calls: list[str] = []
        self.quota_on_call = quota_on_call

    def __call__(self, method: str, path: str, **kwargs: Any) -> MagicMock:
        self.calls.append(path)
        response = MagicMock()
        response.raise_for_status.return_value = None
        if self.quota_on_call is not None and len(self.calls) == self.quota_on_call:
            response.json.return_value = QUOTA
            return response
        if path.startswith("artist/") and path.endswith("/albums"):
            params = kwargs.get("params") or {}
            limit = int(_first(params.get("limit", 25)))
            index = int(_first(params.get("index", 0)))
            page = self.albums[index : index + limit]
            body: dict[str, Any] = {"data": page, "total": len(self.albums)}
            if index + limit < len(self.albums):
                body["next"] = (
                    f"https://api.deezer.com/{path}?limit={limit}&index={index + limit}"
                )
            response.json.return_value = body
        elif path.startswith("artist/"):
            response.json.return_value = {"id": 1, "name": "X", "type": "artist"}
        else:
            response.json.return_value = {"id": 1, "type": "album", "title": "t"}
        return response


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) else value


@pytest.fixture(autouse=True)
def clean_pacer(db):
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()
    with patch.object(pacer.time, "sleep") as sleep:
        yield sleep
    APIRateLimitState.objects.filter(api_name=pacer.API_NAME).delete()


def _provider(http: FakeDeezerHttp) -> DeezerMetadataProvider:
    provider = DeezerMetadataProvider()
    patcher = patch("httpx.Client.request", side_effect=http)
    patcher.start()
    return provider


@pytest.fixture
def stop_patches():
    yield
    patch.stopall()


class TestPacer:
    def test_reservations_are_spaced_so_a_burst_stays_under_quota(self) -> None:
        now = timezone.now()
        slots = [pacer.reserve(now=now) for _ in range(40)]
        assert slots[0] == 0.0
        # 40 back-to-back reservations span at least 40 * interval seconds,
        # i.e. at most 40 starts in any 5s window (Deezer allows 50).
        assert slots[-1] == pytest.approx(39 * pacer.MIN_INTERVAL_SECONDS)
        assert pacer.MIN_INTERVAL_SECONDS * 50 >= 5.0

    def test_wait_beyond_budget_defers_without_reserving(self) -> None:
        now = timezone.now()
        row = pacer.get_state()
        row.window_start = now + timedelta(seconds=pacer.MAX_WAIT_SECONDS + 5)
        row.save()
        with pytest.raises(DeezerPacerDeferred) as exc:
            pacer.reserve(now=now)
        assert exc.value.retry_after_seconds >= pacer.MAX_WAIT_SECONDS
        row.refresh_from_db()
        assert row.window_start == now + timedelta(seconds=pacer.MAX_WAIT_SECONDS + 5)

    def test_active_quota_block_defers_all_callers(self) -> None:
        now = timezone.now()
        pacer.record_quota_block(now=now)
        with pytest.raises(DeezerPacerDeferred):
            pacer.reserve(now=now + timedelta(seconds=1), max_wait_seconds=1)
        # After the block a reservation succeeds again.
        later = now + timedelta(seconds=pacer.QUOTA_BLOCK_SECONDS + 1)
        assert pacer.reserve(now=later) == 0.0

    def test_quota_block_never_shortens_a_longer_one(self) -> None:
        now = timezone.now()
        row = pacer.get_state()
        row.limited_until = now + timedelta(seconds=600)
        row.save()
        pacer.record_quota_block(now=now)
        row.refresh_from_db()
        assert row.limited_until == now + timedelta(seconds=600)

    def test_database_failure_fails_closed(self) -> None:
        with patch.object(pacer, "_row", side_effect=RuntimeError("db down")):
            with pytest.raises(DeezerPacerUnavailable):
                pacer.reserve()

    def test_client_waits_for_its_reserved_slot_then_sends(self, clean_pacer) -> None:
        http = FakeDeezerHttp(1)
        client = RateLimitedDeezerClient()
        with (
            patch.object(pacer, "reserve", return_value=0.3) as reserve,
            patch("httpx.Client.request", side_effect=http),
        ):
            client.get_artist(1)
        reserve.assert_called_once()
        clean_pacer.assert_called_once_with(0.3)
        assert http.calls == ["artist/1"]

    def test_unavailable_pacer_sends_nothing(self) -> None:
        http = FakeDeezerHttp(1)
        client = RateLimitedDeezerClient()
        with (
            patch.object(pacer, "_row", side_effect=RuntimeError("db down")),
            patch("httpx.Client.request", side_effect=http),
        ):
            with pytest.raises(DeezerPacerUnavailable):
                client.get_artist(1)
        assert http.calls == []

    def test_quota_response_records_shared_block_and_raises(self) -> None:
        http = FakeDeezerHttp(1, quota_on_call=1)
        client = RateLimitedDeezerClient()
        with patch("httpx.Client.request", side_effect=http):
            with pytest.raises(DeezerQuotaExceeded) as exc:
                client.get_artist(1)
        assert isinstance(exc.value, deezer.exceptions.DeezerErrorResponse)
        row = APIRateLimitState.objects.get(api_name=pacer.API_NAME)
        assert row.limited_until is not None and row.limited_until > timezone.now()


@pytest.mark.usefixtures("stop_patches")
class TestArtistAlbumCallVolume:
    @pytest.mark.parametrize("n_albums", [0, 7, 25, 60, 100])
    def test_full_listing_is_one_call_up_to_100_albums(self, n_albums: int) -> None:
        http = FakeDeezerHttp(n_albums)
        albums = _provider(http).get_artist_albums(123)
        assert len(albums) == n_albums
        assert http.calls == ["artist/123/albums"]
        assert all(a.artist_deezer_id == 123 for a in albums)

    def test_recent_check_is_one_call_even_when_more_albums_exist(self) -> None:
        http = FakeDeezerHttp(60)
        albums = _provider(http).get_artist_albums(123, limit=20)
        assert len(albums) == 20
        assert http.calls == ["artist/123/albums"]

    def test_quota_error_propagates_instead_of_looking_empty(self) -> None:
        http = FakeDeezerHttp(5, quota_on_call=1)
        with pytest.raises(DeezerRateLimited):
            _provider(http).get_artist_albums(123)

    def test_other_errors_still_return_empty(self) -> None:
        provider = DeezerMetadataProvider()
        with patch(
            "httpx.Client.request",
            side_effect=deezer.exceptions.DeezerAPIException("boom"),
        ):
            assert provider.get_artist_albums(123) == []


@pytest.mark.django_db
class TestFetchTaskReschedules:
    def _run(self, artist: Artist, exc: Exception) -> MagicMock:
        from library_manager.tasks import fetch_all_albums_for_artist

        task = fetch_all_albums_for_artist
        with (
            patch(
                "library_manager.tasks.artist._fetch_albums_via_deezer",
                side_effect=exc,
            ),
            patch.object(task, "retry", side_effect=Retry()) as retry,
        ):
            with pytest.raises(Retry):
                task.run(artist.id)
        return retry

    def test_quota_reschedules_without_failing(self) -> None:
        artist = Artist.objects.create(name="Q", deezer_id=777)
        retry = self._run(artist, DeezerQuotaExceeded(QUOTA))
        countdown = retry.call_args.kwargs["countdown"]
        assert countdown >= pacer.QUOTA_BLOCK_SECONDS
        artist.refresh_from_db()
        assert artist.last_synced_at is None
        from library_manager.models import TaskHistory

        assert not TaskHistory.objects.filter(status="FAILED").exists()

    def test_deferral_reschedules(self) -> None:
        artist = Artist.objects.create(name="D", deezer_id=778)
        retry = self._run(artist, DeezerPacerDeferred("busy", retry_after_seconds=40))
        assert retry.call_args.kwargs["countdown"] >= 40


@pytest.mark.django_db
class TestMetadataSyncFanOut:
    def _artists(self, n: int) -> list[Artist]:
        from library_manager.models import TrackingTier

        # bulk_create skips post_save, so no album fetch is queued for these.
        return Artist.objects.bulk_create(
            Artist(name=f"S{i}", deezer_id=5000 + i, tracking_tier=TrackingTier.TRACKED)
            for i in range(n)
        )

    def test_queued_fetches_are_staggered(self) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        self._artists(3)
        provider = MagicMock()
        provider.get_artist_albums.side_effect = lambda did, limit: [
            SimpleNamespace(deezer_id=did * 10, name="new")
        ]
        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            patch(
                "library_manager.helpers.enqueue_fetch_all_albums_for_artist",
                return_value=True,
            ) as enqueue,
        ):
            sync_tracked_artists_metadata.run(batch_size=3, sync_all=True)
        countdowns = [c.kwargs.get("countdown", 0) for c in enqueue.call_args_list]
        assert len(countdowns) == 3
        assert len(set(countdowns)) == 3  # no simultaneous fan-out

    def test_quota_stops_the_run_and_leaves_artists_unsynced(self) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        artists = self._artists(3)
        provider = MagicMock()
        provider.get_artist_albums.side_effect = DeezerQuotaExceeded(QUOTA)
        with patch(
            "src.providers.deezer.DeezerMetadataProvider", return_value=provider
        ):
            sync_tracked_artists_metadata.run(batch_size=3, sync_all=True)
        assert provider.get_artist_albums.call_count == 1
        for artist in artists:
            artist.refresh_from_db()
            assert artist.last_synced_at is None
        assert not Album.objects.exists()
