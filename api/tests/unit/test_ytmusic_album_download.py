"""Album downloads from a YouTube Music track list.

When an album has no usable Deezer source (no id, or Deezer is unavailable),
the track list comes from YouTube Music and each track keeps its exact
``youtube_id`` on the created Song.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from downloader.providers.base import TrackMatch
from downloader.providers.fallback import DownloadChainResult

from library_manager.models import Album, Artist, Song, TaskHistory
from library_manager.tasks.download import _download_deezer_album
from library_manager.tasks.maintenance import DownloadDeferred
from src.providers.deezer_pacer import DeezerRateLimited
from src.providers.metadata_base import AlbumResult, ArtistCredit, TrackResult


def _task_history() -> TaskHistory:
    return TaskHistory.objects.create(
        task_id="test-ytm-task", type="DOWNLOAD", status="RUNNING"
    )


def _success(file_path: str) -> DownloadChainResult:
    return DownloadChainResult(
        success=True,
        file_path=Path(file_path),
        provider_used="youtube",
        error_message=None,
        track_match=TrackMatch(
            provider="youtube",
            provider_track_id="video-id",
            title="Track",
            artist="Test Artist",
            album="",
            duration_ms=200000,
            confidence=0.9,
        ),
        validation_result=None,
    )


def _track(video_id: str, number: int, name: str) -> TrackResult:
    return TrackResult(
        name=name,
        artist_name="Test Artist",
        album_name="Album",
        youtube_id=video_id,
        duration_ms=180000,
        track_number=number,
        credits=[
            ArtistCredit(name="Test Artist", youtube_id="UC-test-artist"),
        ],
    )


def _ytm_provider(tracks: list[TrackResult]) -> MagicMock:
    provider = MagicMock()
    provider.search_albums.return_value = [
        AlbumResult(name="Album", artist_name="Test Artist", youtube_id="MPREb_album")
    ]
    provider.get_album.return_value = AlbumResult(
        name="Album",
        artist_name="Test Artist",
        youtube_id="MPREb_album",
        image_url="https://example.com/cover.jpg",
        total_tracks=len(tracks),
    )
    provider.get_album_tracks.return_value = tracks
    provider.get_album_with_tracks.return_value = (
        provider.get_album.return_value,
        tracks,
    )
    return provider


@pytest.mark.unit
class TestYouTubeMusicAlbumTrackList:
    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_album_without_deezer_id_uses_ytmusic_tracklist(
        self, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(
            name="Test Artist",
            gid="0aB1cD2eF3gH4iJ5kL6mN7",
            youtube_id="UC-test-artist",
        )
        album = Album.objects.create(
            name="Album", artist=artist, youtube_id="MPREb_album", wanted=True
        )
        mock_ytm_cls.return_value = _ytm_provider(
            [_track("vid-1", 1, "First"), _track("vid-2", 2, "Second")]
        )
        downloader = mock_dl_cls.return_value
        downloader.download_track = AsyncMock(
            side_effect=[_success("/mnt/music/a.m4a"), _success("/mnt/music/b.m4a")]
        )
        downloader.close = AsyncMock()

        downloaded, failed = _download_deezer_album(album, _task_history())

        assert (downloaded, failed) == (2, 0)
        assert set(
            Song.objects.filter(album=album).values_list("youtube_id", flat=True)
        ) == {"vid-1", "vid-2"}
        album.refresh_from_db()
        assert album.downloaded is True

    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_existing_ytmusic_song_is_not_duplicated(
        self, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(
            name="Test Artist",
            gid="0aB1cD2eF3gH4iJ5kL6mN7",
            youtube_id="UC-test-artist",
        )
        album = Album.objects.create(
            name="Album", artist=artist, youtube_id="MPREb_album", wanted=True
        )
        Song.objects.create(
            name="First",
            youtube_id="vid-1",
            primary_artist=artist,
            album=album,
            downloaded=True,
        )
        mock_ytm_cls.return_value = _ytm_provider([_track("vid-1", 1, "First")])
        downloader = mock_dl_cls.return_value
        downloader.close = AsyncMock()

        downloaded, failed = _download_deezer_album(album, _task_history())

        assert (downloaded, failed) == (0, 0)
        assert Song.objects.filter(youtube_id="vid-1").count() == 1

    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_deezer_outage_falls_back_to_verified_ytmusic_album(
        self, mock_deezer_cls, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(
            name="Test Artist",
            gid="0aB1cD2eF3gH4iJ5kL6mN7",
            youtube_id="UC-test-artist",
        )
        album = Album.objects.create(
            name="Album",
            artist=artist,
            deezer_id=4001,
            youtube_id="MPREb_album",
            wanted=True,
        )
        mock_deezer_cls.return_value.get_album_tracks.side_effect = DeezerRateLimited(
            "rate limited"
        )
        mock_ytm_cls.return_value = _ytm_provider([_track("vid-1", 1, "First")])
        downloader = mock_dl_cls.return_value
        downloader.download_track = AsyncMock(return_value=_success("/mnt/music/a.m4a"))
        downloader.close = AsyncMock()

        downloaded, failed = _download_deezer_album(album, _task_history())

        assert (downloaded, failed) == (1, 0)
        assert Song.objects.filter(album=album, youtube_id="vid-1").exists()

    @patch("library_manager.tasks.download._resolve_and_assign_deezer_id")
    @patch("library_manager.tasks.download._download_deezer_album")
    def test_single_album_task_skips_deezer_for_ytmusic_release(
        self, mock_download, mock_resolve
    ) -> None:
        from library_manager.tasks.download import download_single_album

        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-test-artist")
        album = Album.objects.create(
            name="Album", artist=artist, youtube_id="MPREb_album", wanted=True
        )
        mock_download.return_value = (1, 0)

        with patch("library_manager.tasks.download.require_download_capability"):
            download_single_album.run(album.id)

        mock_resolve.assert_not_called()
        mock_download.assert_called_once()

    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_linked_release_is_downloaded_without_calling_deezer(
        self, mock_deezer_cls, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-test-artist")
        album = Album.objects.create(
            name="Album",
            artist=artist,
            deezer_id=4001,
            youtube_id="MPREb_album",
            wanted=True,
        )
        mock_ytm_cls.return_value = _ytm_provider([_track("vid-1", 1, "First")])
        downloader = mock_dl_cls.return_value
        downloader.download_track = AsyncMock(return_value=_success("/mnt/music/a.m4a"))
        downloader.close = AsyncMock()

        downloaded, _ = _download_deezer_album(album, _task_history())

        assert downloaded == 1
        mock_deezer_cls.return_value.get_album_tracks.assert_not_called()
        mock_deezer_cls.return_value.get_album.assert_not_called()

    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_track_without_any_id_is_skipped_not_fatal(
        self, mock_deezer_cls, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-test-artist")
        album = Album.objects.create(
            name="Album", artist=artist, youtube_id="MPREb_album", wanted=True
        )
        # YouTube Music lists tracks it cannot play without a video id.
        unplayable = _track("vid-x", 2, "Remix")
        unplayable.youtube_id = None
        mock_ytm_cls.return_value = _ytm_provider(
            [_track("vid-1", 1, "First"), unplayable]
        )
        downloader = mock_dl_cls.return_value
        downloader.download_track = AsyncMock(return_value=_success("/mnt/music/a.m4a"))
        downloader.close = AsyncMock()

        downloaded, _ = _download_deezer_album(album, _task_history())

        assert downloaded == 1
        assert not Song.objects.filter(name="Remix").exists()
        from library_manager.models import AlbumFailureReason, AlbumMissingTrack

        assert AlbumMissingTrack.objects.filter(album=album, name="Remix").exists()
        album.refresh_from_db()
        assert album.failure_reason == AlbumFailureReason.PARTIAL_FAILURE

    @patch("downloader.providers.fallback.FallbackDownloader")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_outage_does_not_import_album_matched_only_by_name(
        self, mock_deezer_cls, mock_ytm_cls, mock_dl_cls
    ) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-test-artist")
        album = Album.objects.create(name="Album", artist=artist, deezer_id=4001)
        mock_deezer_cls.return_value.get_album_tracks.side_effect = DeezerRateLimited(
            "rate limited"
        )
        mock_ytm_cls.return_value = _ytm_provider([_track("vid-1", 1, "First")])
        downloader = mock_dl_cls.return_value
        downloader.download_track = AsyncMock(return_value=_success("/mnt/music/a.m4a"))
        downloader.close = AsyncMock()

        with pytest.raises(DownloadDeferred):
            _download_deezer_album(album, _task_history())

        assert not Song.objects.filter(album=album).exists()
