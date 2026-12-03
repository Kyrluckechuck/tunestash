"""Single-song downloads use the Spotify duration and defer on rate limits.

Synthetic fixtures only; providers are mocked and nothing touches the network.
"""

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from django.utils import timezone

import pytest
from celery.exceptions import Retry as CeleryRetry
from downloader.providers.base import TrackMetadata
from downloader.providers.fallback import DownloadChainResult
from downloader.spotify_gate import Priority, SpotifyGateDeferred

from library_manager.helpers import (
    enqueue_download_deezer_track,
    enqueue_download_track_by_spotify_gid,
)
from library_manager.models import Artist, Song, TaskHistory
from library_manager.tasks.download import (
    MAX_RETRY_COUNTDOWN_SECONDS,
    _retry_when_rate_limited,
    _spotify_priority,
    download_deezer_track,
    download_track_by_spotify_gid,
)
from library_manager.tasks.maintenance import DownloadDeferred
from src.providers.deezer_pacer import DeezerQuotaExceeded

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
GID = "synthetic0gid0000000808"
FETCH = "library_manager.tasks.maintenance._fetch_spotify_durations"
BUILD = "library_manager.tasks.maintenance._build_track_metadata"
CAPABILITY = "library_manager.tasks.download.require_download_capability"


def _metadata(duration_ms=246_500):
    return TrackMetadata(
        spotify_id="",
        title="Synthetic Track",
        artist="Test Artist",
        album="Test Album",
        album_artist="Test Artist",
        duration_ms=duration_ms,
    )


def _failed_chain():
    return DownloadChainResult(
        success=False,
        file_path=None,
        provider_used=None,
        error_message="synthetic failure",
        track_match=None,
        validation_result=None,
    )


@pytest.fixture(name="song")
def song_fixture(db):
    artist = Artist.objects.create(name="Test Artist", gid="artist-single-duration")
    return Song.objects.create(
        name="Synthetic Track", primary_artist=artist, gid=GID, deezer_id=808
    )


@pytest.mark.parametrize(
    "interactive,expected",
    [(True, Priority.INTERACTIVE), (False, Priority.BULK)],
)
def test_priority_follows_the_initiator_not_the_celery_priority(interactive, expected):
    assert _spotify_priority(interactive) is expected


def test_enqueue_helpers_pass_the_interactive_flag_only_when_set():
    for helper, arg in (
        (enqueue_download_deezer_track, 5),
        (enqueue_download_track_by_spotify_gid, GID),
    ):
        with patch("library_manager.helpers.enqueue_deduped") as deduped:
            helper(arg, interactive=True)
            assert deduped.call_args.kwargs["kwargs"] == {"interactive": True}
            helper(arg)
            assert not deduped.call_args.kwargs.get("kwargs")


class TestDownloadDeezerTrack:
    def _run(self, song, fetch_return=None, **task_kwargs):
        with (
            patch(CAPABILITY),
            patch(FETCH, return_value=fetch_return or {}) as fetch,
            patch(BUILD, return_value=_metadata()) as bld,
            patch(
                "downloader.providers.fallback.FallbackDownloader.download_track",
                new=AsyncMock(return_value=_failed_chain()),
            ),
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            download_deezer_track(song.id, **task_kwargs)
        return fetch, bld

    def test_spotify_duration_reaches_the_metadata(self, song):
        fetch, build = self._run(song, fetch_return={GID: 246_500})

        assert build.call_args.kwargs["spotify_duration_ms"] == 246_500
        assert fetch.call_args.kwargs["priority"] is Priority.BULK

    def test_user_initiated_download_looks_up_at_interactive_priority(self, song):
        fetch, _ = self._run(song, interactive=True)

        assert fetch.call_args.kwargs["priority"] is Priority.INTERACTIVE

    def test_unknown_spotify_duration_falls_back_to_none(self, song):
        _, build = self._run(song, fetch_return={})

        assert build.call_args.kwargs["spotify_duration_ms"] is None

    @pytest.mark.parametrize(
        "error",
        [SpotifyGateDeferred("synthetic", 120), DeezerQuotaExceeded(QUOTA)],
    )
    def test_rate_limit_retries_the_task_instead_of_failing_it(self, song, error):
        if isinstance(error, DeezerQuotaExceeded):
            fetch_patch = patch(FETCH, return_value={})
            build_patch = patch(BUILD, side_effect=error)
        else:
            fetch_patch = patch(FETCH, side_effect=error)
            build_patch = patch(BUILD, return_value=_metadata())
        with (
            patch(CAPABILITY),
            fetch_patch,
            build_patch,
            patch.object(
                download_deezer_track, "retry", side_effect=CeleryRetry("retry")
            ) as retry,
        ):
            with pytest.raises(CeleryRetry):
                download_deezer_track(song.id)

        assert retry.call_args.kwargs["countdown"] >= 30
        history = TaskHistory.objects.get(entity_id=str(song.id))
        assert history.status != "FAILED"
        song.refresh_from_db()
        assert song.failed_count == 0

    def test_successful_retry_completes_the_same_history_row(self, song):
        success = DownloadChainResult(
            success=True,
            file_path=Path("/tmp/synthetic-track.m4a"),
            provider_used="youtube",
            error_message=None,
            track_match=None,
            validation_result=None,
        )
        with (
            patch(CAPABILITY),
            patch(FETCH, side_effect=SpotifyGateDeferred("synthetic", 60)),
            patch.object(
                download_deezer_track, "retry", side_effect=CeleryRetry("retry")
            ),
        ):
            with pytest.raises(CeleryRetry):
                download_deezer_track(song.id)
        first = TaskHistory.objects.get(entity_id=str(song.id))
        assert first.status == "RUNNING"

        with (
            patch(CAPABILITY),
            patch(FETCH, return_value={GID: 246_500}),
            patch(BUILD, return_value=_metadata()),
            patch(
                "downloader.providers.fallback.FallbackDownloader.download_track",
                new=AsyncMock(return_value=success),
            ),
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            download_deezer_track(song.id)

        rows = TaskHistory.objects.filter(entity_id=str(song.id))
        assert rows.count() == 1
        assert rows.get().pk == first.pk and rows.get().status == "COMPLETED"
        song.refresh_from_db()
        assert song.downloaded is True


class TestRetryWait:
    def _history(self):
        history = TaskHistory.objects.create(
            task_id="retry-heartbeat",
            type="DOWNLOAD",
            entity_id="1",
            entity_type="TRACK",
            status="RUNNING",
        )
        long_ago = timezone.now() - timedelta(hours=3)
        TaskHistory.objects.filter(pk=history.pk).update(
            started_at=long_ago, last_heartbeat=long_ago
        )
        history.refresh_from_db()
        return history

    @pytest.mark.django_db
    def test_wait_is_capped_and_the_row_is_kept_alive(self):
        history = self._history()
        assert history.is_stuck()
        task = MagicMock()
        task.retry.side_effect = CeleryRetry("retry")

        with pytest.raises(CeleryRetry):
            _retry_when_rate_limited(
                task, SpotifyGateDeferred("synthetic", 7200), history
            )

        assert task.retry.call_args.kwargs["countdown"] == MAX_RETRY_COUNTDOWN_SECONDS
        history.refresh_from_db()
        assert history.status == "RUNNING" and not history.is_stuck()
        assert any(
            "rate limit" in message["message"].lower()
            for message in history.log_messages
        )

    def test_short_waits_are_kept_but_never_below_the_minimum(self):
        task = MagicMock()
        task.retry.side_effect = CeleryRetry("retry")

        with pytest.raises(CeleryRetry):
            _retry_when_rate_limited(task, SpotifyGateDeferred("synthetic", 5), None)

        assert task.retry.call_args.kwargs["countdown"] == 30


class TestDownloadTrackBySpotifyGid:
    @pytest.fixture(name="gid_song")
    def gid_song_fixture(self, db):
        artist = Artist.objects.create(name="Test Artist", gid="artist-gid-route")
        return Song.objects.create(
            name="Synthetic Track", primary_artist=artist, gid=GID
        )

    @pytest.mark.parametrize("interactive", [True, False])
    def test_routing_to_the_deezer_task_keeps_the_duration_path(
        self, song, interactive
    ):
        with (
            patch(CAPABILITY),
            patch("library_manager.helpers.enqueue_download_deezer_track") as queue,
        ):
            download_track_by_spotify_gid(GID, interactive=interactive)

        queue.assert_called_once()
        assert queue.call_args.args[0] == song.id
        assert queue.call_args.kwargs["interactive"] is interactive

    def test_direct_fallback_honours_the_interactive_flag(self, gid_song):
        with (
            patch(CAPABILITY),
            patch("library_manager.tasks.maintenance._try_resolve_to_deezer"),
            patch(FETCH, return_value={}) as fetch,
            patch(BUILD, return_value=_metadata()),
            patch(
                "downloader.providers.fallback.FallbackDownloader.download_track",
                new=AsyncMock(return_value=_failed_chain()),
            ),
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            download_track_by_spotify_gid(GID, interactive=True)

        assert fetch.call_args.kwargs["priority"] is Priority.INTERACTIVE

    def test_direct_fallback_looks_up_the_gid_duration_at_task_priority(self, gid_song):
        with (
            patch(CAPABILITY),
            patch("library_manager.tasks.maintenance._try_resolve_to_deezer"),
            patch(FETCH, return_value={GID: 246_500}) as fetch,
            patch(BUILD, return_value=_metadata()) as build,
            patch(
                "downloader.providers.fallback.FallbackDownloader.download_track",
                new=AsyncMock(return_value=_failed_chain()),
            ),
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            download_track_by_spotify_gid(GID)

        assert build.call_args.kwargs["spotify_duration_ms"] == 246_500
        assert fetch.call_args.kwargs["priority"] is Priority.BULK

    def test_rate_limit_retries_the_task(self, gid_song):
        with (
            patch(CAPABILITY),
            patch("library_manager.tasks.maintenance._try_resolve_to_deezer"),
            patch(FETCH, side_effect=SpotifyGateDeferred("synthetic", 90)),
            patch.object(
                download_track_by_spotify_gid,
                "retry",
                side_effect=CeleryRetry("retry"),
            ) as retry,
        ):
            with pytest.raises(CeleryRetry):
                download_track_by_spotify_gid(GID)

        assert retry.call_args.kwargs["countdown"] >= 90
        history = TaskHistory.objects.get(entity_id=GID)
        assert history.status != "FAILED"


def test_deferral_carries_the_provider_retry_delay():
    error = DownloadDeferred("Spotify", [1, 2], retry_after_seconds=120)

    assert error.retry_after_seconds == 120
