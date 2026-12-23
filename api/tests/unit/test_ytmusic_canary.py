"""YouTube Music breakage canary."""

from unittest.mock import MagicMock, patch

import pytest

from src.providers import ytmusic_canary
from src.providers.metadata_base import AlbumResult, TrackResult


def _provider(release_counts: dict[str, int], tracks: int = 14) -> MagicMock:
    provider = MagicMock()
    provider.get_artist_albums.side_effect = lambda cid, limit=200: [
        AlbumResult(name=str(i), artist_name="x", youtube_id=f"{cid}{i}")
        for i in range(release_counts.get(cid, 0))
    ]
    provider.get_album_with_tracks.return_value = (
        None,
        [
            TrackResult(name=str(i), artist_name="x", duration_ms=1000)
            for i in range(tracks)
        ],
    )
    return provider


FULL = {cid: n for cid, _, n in ytmusic_canary.REFERENCE_ARTISTS}


@pytest.mark.unit
class TestCanary:
    @patch("src.services.notification.NotificationService")
    def test_healthy_reads_do_not_alert(self, mock_notify) -> None:
        assert ytmusic_canary.run_canary(_provider(FULL)).ok
        mock_notify.return_value.notify_ytmusic_canary_failed.assert_not_called()

    @patch("src.services.notification.NotificationService")
    def test_collapsed_discography_alerts(self, mock_notify) -> None:
        counts = dict(FULL)
        counts["UCPC0L1d253x-KuMNwa05TpA"] = 3

        result = ytmusic_canary.run_canary(_provider(counts))

        assert not result.ok
        assert "Taylor Swift" in result.problems[0]
        mock_notify.return_value.notify_ytmusic_canary_failed.assert_called_once()

    @patch("src.services.notification.NotificationService")
    def test_failed_read_alerts(self, mock_notify) -> None:
        provider = _provider(FULL)
        provider.get_artist_albums.side_effect = KeyError("contents")

        assert not ytmusic_canary.run_canary(provider).ok

    @patch("src.services.notification.NotificationService")
    def test_rate_limit_is_not_breakage(self, mock_notify) -> None:
        from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

        provider = _provider(FULL)
        provider.get_artist_albums.side_effect = YouTubeMusicRateLimited(60)

        assert ytmusic_canary.run_canary(provider).ok
        mock_notify.return_value.notify_ytmusic_canary_failed.assert_not_called()

    @patch("src.services.notification.NotificationService")
    def test_tracks_without_durations_alert(self, mock_notify) -> None:
        provider = _provider(FULL)
        provider.get_album_with_tracks.return_value = (
            None,
            [TrackResult(name=str(i), artist_name="x") for i in range(14)],
        )

        assert not ytmusic_canary.run_canary(provider).ok
