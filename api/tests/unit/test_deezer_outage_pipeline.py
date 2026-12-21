"""A Deezer outage must never delete albums or record a false "no tracks".

Real-DB tests with a synthetic provider: no live Deezer calls.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from celery.exceptions import Retry as CeleryRetry
from deezer.exceptions import DeezerErrorResponse
from tests.factories import TaskHistoryFactory

from library_manager.models import (
    Album,
    AlbumFailureReason,
    Artist,
    Song,
    TaskHistory,
)
from library_manager.tasks.download import (
    _download_deezer_album,
    _resolve_album_to_deezer,
    download_missing_albums_for_artist,
    download_single_album,
)
from library_manager.tasks.maintenance import (
    DownloadDeferred,
    backfill_album_tracks,
    backfill_song_album,
    backfill_song_isrc,
)
from src.providers.deezer_pacer import DeezerQuotaExceeded

QUOTA: Any = {
    "error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}
}
NO_DATA: Any = {"error": {"type": "DataException", "message": "no data", "code": 800}}
GENERIC: Any = {
    "error": {"type": "Exception", "message": "Internal error", "code": 100}
}

OUTAGES = [
    pytest.param(DeezerQuotaExceeded(QUOTA), id="rate-limit"),
    pytest.param(httpx.ConnectError("unreachable"), id="transport"),
    pytest.param(DeezerErrorResponse(GENERIC), id="api-error"),
    pytest.param(RuntimeError("boom"), id="unexpected"),
]


def _artist(name: str = "Outage Artist") -> Artist:
    return Artist.objects.create(name=name, gid=f"gid-{name}", deezer_id=777)


def _album(artist: Artist, deezer_id: int = 4001, total_tracks: int = 5) -> Album:
    return Album.objects.create(
        name=f"Album {deezer_id}",
        artist=artist,
        deezer_id=deezer_id,
        total_tracks=total_tracks,
        wanted=True,
    )


def _provider(**kwargs: Any) -> MagicMock:
    provider = MagicMock()
    for name, value in kwargs.items():
        getattr(provider, name).side_effect = (
            value if isinstance(value, BaseException) else None
        )
        if not isinstance(value, BaseException):
            getattr(provider, name).return_value = value
    return provider


def _run_backfill(provider: MagicMock) -> TaskHistory:
    with (
        patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
        patch.object(backfill_album_tracks, "apply_async"),
    ):
        backfill_album_tracks.run()
    return TaskHistory.objects.filter(type="MAINTENANCE", entity_type="SYSTEM").latest(
        "id"
    )


def _log(history: TaskHistory) -> str:
    history.refresh_from_db()
    return " ".join(entry["message"] for entry in history.log_messages or [])


@pytest.mark.django_db
class TestBackfillAlbumTracksNeverDeletesOnOutage:
    @pytest.mark.parametrize("error", OUTAGES)
    def test_error_with_zero_songs_keeps_album_untouched(self, error: Exception):
        album = _album(_artist())
        _run_backfill(_provider(get_album_tracks=error))

        album.refresh_from_db()
        assert album.unavailable is False
        assert album.failure_reason is None
        assert album.failed_count == 0

    def test_not_found_with_zero_songs_flags_instead_of_deleting(self):
        album = _album(_artist())
        history = _run_backfill(
            _provider(get_album_tracks=DeezerErrorResponse(NO_DATA))
        )

        album.refresh_from_db()  # still exists
        assert album.unavailable is True
        assert album.failure_reason == AlbumFailureReason.DEEZER_NO_TRACKS
        assert f"id={album.id}" in _log(history)

    def test_empty_tracklist_with_zero_songs_does_not_mark_unavailable(self):
        album = _album(_artist())
        _run_backfill(_provider(get_album_tracks=[]))

        album.refresh_from_db()
        assert album.unavailable is False
        assert album.failure_reason is None

    def test_empty_tracklist_with_local_songs_is_left_alone(self):
        artist = _artist()
        album = _album(artist)
        Song.objects.create(
            name="Kept", gid="kept-1", primary_artist=artist, album=album
        )
        _run_backfill(_provider(get_album_tracks=[]))

        album.refresh_from_db()
        assert album.unavailable is False
        assert album.failure_reason is None

    def test_not_found_with_local_songs_is_left_alone(self):
        artist = _artist()
        album = _album(artist)
        Song.objects.create(
            name="Kept", gid="kept-2", primary_artist=artist, album=album
        )
        _run_backfill(_provider(get_album_tracks=DeezerErrorResponse(NO_DATA)))

        album.refresh_from_db()
        assert album.unavailable is False

    def test_flagged_albums_are_not_reprocessed(self):
        album = _album(_artist())
        _run_backfill(_provider(get_album_tracks=DeezerErrorResponse(NO_DATA)))
        provider = _provider(get_album_tracks=[])
        _run_backfill(provider)

        provider.get_album_tracks.assert_not_called()
        album.refresh_from_db()
        assert album.failed_count == 1


def _isrc_provider(error: BaseException) -> MagicMock:
    provider = MagicMock()
    provider.get_track.side_effect = error
    return provider


@pytest.mark.django_db
class TestIdBackfillsTreatRateLimitAsRetryable:
    def test_isrc_backfill_raises_and_marks_nothing(self):
        artist = _artist()
        song = Song.objects.create(
            name="NoIsrc", gid="isrc-1", primary_artist=artist, deezer_id=9001
        )
        with (
            patch(
                "src.providers.deezer.DeezerMetadataProvider",
                return_value=_isrc_provider(DeezerQuotaExceeded(QUOTA)),
            ),
            patch.object(backfill_song_isrc, "apply_async") as chain,
            pytest.raises(DeezerQuotaExceeded),
        ):
            backfill_song_isrc.run()

        song.refresh_from_db()
        assert song.isrc is None
        chain.assert_not_called()  # the batch is retried, not skipped past

    def test_album_link_backfill_raises_and_marks_nothing(self):
        artist = _artist()
        song = Song.objects.create(
            name="NoAlbum", gid="alb-1", primary_artist=artist, deezer_id=9002
        )
        with (
            patch(
                "src.providers.deezer.DeezerMetadataProvider",
                return_value=_isrc_provider(DeezerQuotaExceeded(QUOTA)),
            ),
            patch.object(backfill_song_album, "apply_async") as chain,
            pytest.raises(DeezerQuotaExceeded),
        ):
            backfill_song_album.run()

        song.refresh_from_db()
        assert song.album is None
        chain.assert_not_called()


def _no_downloader() -> Any:
    return patch(
        "downloader.providers.fallback.FallbackDownloader",
        side_effect=AssertionError("must not download during an outage"),
    )


@pytest.mark.django_db
class TestDownloadAlbumTrackListOutage:
    @pytest.mark.parametrize("error", OUTAGES[:3])
    def test_outage_defers_without_any_verdict(self, error: Exception):
        album = _album(_artist())
        history = TaskHistoryFactory.create(task_id="outage-defer", log_messages=[])
        provider = _provider(get_album_tracks=error)

        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            patch("library_manager.tasks.download._resolve_album_to_deezer") as resolve,
            _no_downloader(),
            pytest.raises(DownloadDeferred),
        ):
            _download_deezer_album(album, history)

        resolve.assert_not_called()  # no re-resolution on an outage
        album.refresh_from_db()
        assert album.unavailable is False
        assert album.failed_count == 0
        assert album.failure_reason is None
        assert Song.objects.filter(album=album).count() == 0

    def test_rate_limit_carries_retry_after(self):
        album = _album(_artist())
        history = TaskHistoryFactory.create(task_id="outage-retry", log_messages=[])
        error = DeezerQuotaExceeded(QUOTA)
        error.retry_after_seconds = 77

        with (
            patch(
                "src.providers.deezer.DeezerMetadataProvider",
                return_value=_provider(get_album_tracks=error),
            ),
            pytest.raises(DownloadDeferred) as caught,
        ):
            _download_deezer_album(album, history)

        assert caught.value.retry_after_seconds == 77
        assert caught.value.source == "Deezer"

    def test_confirmed_not_found_marks_unavailable_after_failed_reresolve(self):
        album = _album(_artist())
        history = TaskHistoryFactory.create(task_id="outage-gone", log_messages=[])
        provider = _provider(get_album_tracks=DeezerErrorResponse(NO_DATA))

        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            patch(
                "library_manager.tasks.download._resolve_album_to_deezer",
                return_value=None,
            ),
            pytest.raises(ValueError, match="No tracks found on Deezer"),
        ):
            _download_deezer_album(album, history)

        album.refresh_from_db()
        assert album.unavailable is True
        assert album.failure_reason == AlbumFailureReason.DEEZER_NO_TRACKS

    def test_outage_during_reresolved_retry_records_no_verdict(self):
        album = _album(_artist())
        history = TaskHistoryFactory.create(task_id="outage-second", log_messages=[])
        provider = MagicMock()
        provider.get_album_tracks.side_effect = [
            DeezerErrorResponse(NO_DATA),
            DeezerQuotaExceeded(QUOTA),
        ]

        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            patch(
                "library_manager.tasks.download._resolve_album_to_deezer",
                return_value=4999,
            ),
            pytest.raises(DownloadDeferred),
        ):
            _download_deezer_album(album, history)

        album.refresh_from_db()
        assert album.unavailable is False
        assert album.failure_reason is None
        assert album.failed_count == 0

    def test_cover_lookup_outage_defers_before_creating_songs(self):
        album = _album(_artist())
        history = TaskHistoryFactory.create(task_id="outage-cover", log_messages=[])
        track = SimpleNamespace(
            deezer_id=100,
            name="Song",
            artist_name="Outage Artist",
            artist_deezer_id=777,
            credits=[],
            isrc="USRC10000001",
            duration_ms=180000,
            track_number=1,
            disc_number=1,
        )
        provider = MagicMock()
        provider.get_album_tracks.return_value = [track]
        provider.get_album.side_effect = DeezerQuotaExceeded(QUOTA)

        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            _no_downloader(),
            pytest.raises(DownloadDeferred),
        ):
            _download_deezer_album(album, history)

        assert Song.objects.filter(album=album).count() == 0
        album.refresh_from_db()
        assert album.failed_count == 0


@pytest.mark.django_db
class TestResolveAlbumSearchOutage:
    @pytest.mark.parametrize("error", OUTAGES[:3])
    def test_search_outage_defers_instead_of_no_match(self, error: Exception):
        album = _album(_artist())
        provider = _provider(search_albums=error)
        with (
            patch("src.providers.deezer.DeezerMetadataProvider", return_value=provider),
            pytest.raises(DownloadDeferred),
        ):
            _resolve_album_to_deezer(album)

    def test_empty_search_is_still_no_match(self):
        album = _album(_artist())
        provider = _provider(search_albums=[])
        with patch(
            "src.providers.deezer.DeezerMetadataProvider", return_value=provider
        ):
            assert _resolve_album_to_deezer(album) is None


@pytest.mark.django_db
class TestDownloadTasksDeferOnOutage:
    def test_artist_download_stops_retries_and_is_not_marked_downloaded(self):
        artist = _artist()
        first = _album(artist, 5001)
        second = _album(artist, 5002)
        Album.objects.filter(id__in=[first.id, second.id]).update(
            downloaded=False, wanted=True, album_type="album", album_group="album"
        )
        deferred = DownloadDeferred("Deezer", [], 40)

        with (
            patch(
                "library_manager.tasks.download.get_album_types_to_download",
                return_value=["album"],
            ),
            patch(
                "library_manager.tasks.download.get_album_groups_to_ignore",
                return_value=[],
            ),
            patch("library_manager.tasks.download.require_download_capability"),
            patch(
                "library_manager.tasks.download._download_deezer_album",
                side_effect=deferred,
            ) as download,
            patch.object(
                download_missing_albums_for_artist,
                "retry",
                side_effect=CeleryRetry("retry"),
            ) as retry,
            pytest.raises(CeleryRetry),
        ):
            download_missing_albums_for_artist.run(artist.id)

        assert download.call_count == 1  # the second album is not hammered
        assert retry.call_args.kwargs["countdown"] >= 40
        artist.refresh_from_db()
        assert artist.last_downloaded_at is None

    def test_single_album_download_retries_without_failing_the_row(self):
        album = _album(_artist(), 5003)

        with (
            patch("library_manager.tasks.download.require_download_capability"),
            patch(
                "library_manager.tasks.download._download_deezer_album",
                side_effect=DownloadDeferred("Deezer", [], 40),
            ),
            patch.object(
                download_single_album, "retry", side_effect=CeleryRetry("retry")
            ),
            pytest.raises(CeleryRetry),
        ):
            download_single_album.run(album.id)

        history = TaskHistory.objects.filter(entity_id=str(album.id)).latest("id")
        assert history.status not in ("FAILED", "COMPLETED")
        album.refresh_from_db()
        assert album.failed_count == 0
