"""Tracks a catalog lists but cannot play are recorded and retried elsewhere."""

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from django.utils import timezone

import pytest
from downloader.providers.base import TrackMatch
from downloader.providers.fallback import DownloadChainResult

from library_manager.models import (
    Album,
    AlbumFailureReason,
    AlbumMissingTrack,
    Artist,
    Song,
)
from library_manager.tasks.missing_tracks import retry_missing_album_tracks


def _album() -> Album:
    artist = Artist.objects.create(name="Hallman", youtube_id="UC-h")
    return Album.objects.create(
        name="Young", artist=artist, youtube_id="MPREb_y", wanted=True
    )


def _missing(album: Album, **kw) -> AlbumMissingTrack:
    defaults = {
        "name": "Young (Hallman Remix)",
        "artist_youtube_id": "UC-h",
        "artist_name": "Hallman",
        "position": 2,
        "duration_ms": 201000,
    }
    defaults.update(kw)
    return AlbumMissingTrack.objects.create(album=album, **defaults)


def _success(provider: str = "tidal") -> DownloadChainResult:
    return DownloadChainResult(
        success=True,
        file_path=Path("/mnt/music/young.flac"),
        provider_used=provider,
        error_message=None,
        track_match=TrackMatch(
            provider=provider,
            provider_track_id="T-77",
            title="Young (Hallman Remix)",
            artist="Hallman",
            album="Young",
            duration_ms=201500,
        ),
        validation_result=None,
    )


def _failure() -> DownloadChainResult:
    return DownloadChainResult(
        success=False,
        file_path=None,
        provider_used=None,
        error_message="no match",
        track_match=None,
        validation_result=None,
    )


def _downloader(result: DownloadChainResult) -> MagicMock:
    downloader = MagicMock()
    downloader.download_track = AsyncMock(return_value=result)
    downloader.close = AsyncMock()
    return downloader


@pytest.mark.unit
class TestRetry:
    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_validated_download_creates_the_song(self, mock_cls) -> None:
        album = _album()
        missing = _missing(album)
        mock_cls.return_value = _downloader(_success())

        retry_missing_album_tracks.run()

        missing.refresh_from_db()
        song = missing.resolved_song
        assert song is not None
        assert song.album_id == album.id
        assert song.primary_artist.youtube_id == "UC-h"
        assert song.downloaded
        assert (song.matched_provider, song.matched_provider_track_id) == (
            "tidal",
            "T-77",
        )
        metadata = mock_cls.return_value.download_track.call_args.args[0]
        assert metadata.duration_ms == 201000

    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_failure_backs_off_without_creating_anything(self, mock_cls) -> None:
        album = _album()
        missing = _missing(album)
        mock_cls.return_value = _downloader(_failure())

        retry_missing_album_tracks.run()
        retry_missing_album_tracks.run()

        missing.refresh_from_db()
        assert missing.resolved_song is None
        assert missing.attempts == 1
        assert mock_cls.return_value.download_track.await_count == 1
        assert not Song.objects.exists()

    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_due_again_after_backoff(self, mock_cls) -> None:
        album = _album()
        _missing(album, attempts=1, last_attempt_at=timezone.now() - timedelta(days=3))
        mock_cls.return_value = _downloader(_failure())

        retry_missing_album_tracks.run()

        assert mock_cls.return_value.download_track.await_count == 1

    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_unknown_duration_is_never_attempted(self, mock_cls) -> None:
        # Without a reference length a wrong recording could pass validation.
        _missing(_album(), duration_ms=None)
        mock_cls.return_value = _downloader(_success())

        retry_missing_album_tracks.run()

        mock_cls.return_value.download_track.assert_not_called()

    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_unknown_artist_is_never_guessed(self, mock_cls) -> None:
        _missing(_album(), artist_youtube_id="UC-someone-else")
        mock_cls.return_value = _downloader(_success())

        retry_missing_album_tracks.run()

        mock_cls.return_value.download_track.assert_not_called()
        assert not Song.objects.exists()

    @patch("downloader.providers.fallback.FallbackDownloader")
    def test_last_missing_track_clears_partial_state(self, mock_cls) -> None:
        album = _album()
        album.failure_reason = AlbumFailureReason.PARTIAL_FAILURE
        album.save(update_fields=["failure_reason"])
        _missing(album)
        mock_cls.return_value = _downloader(_success())

        retry_missing_album_tracks.run()

        album.refresh_from_db()
        assert album.failure_reason is None


@pytest.mark.unit
def test_song_identified_only_by_its_download_source_is_valid() -> None:
    artist = Artist.objects.create(name="Hallman", youtube_id="UC-h")
    Song.objects.create(
        name="X",
        primary_artist=artist,
        matched_provider="tidal",
        matched_provider_track_id="T-1",
    )
