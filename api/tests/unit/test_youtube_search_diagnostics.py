# pylint: disable=protected-access
import logging
from unittest.mock import patch

import pytest
from downloader.providers.youtube import YouTubeMusicProvider


def candidate(video_id="good", duration=180, artist="Private Artist"):
    return {
        "videoId": video_id,
        "title": "Private Title",
        "artists": [{"name": artist}],
        "album": {"name": "Album"},
        "duration_seconds": duration,
    }


@pytest.mark.parametrize(
    "entries,excluded,reason,counts",
    [
        ([], [], "empty_catalog", (0, 0, 0, 0, 0)),
        ([candidate(None)], [], "no_usable_ids", (1, 0, 0, 0, 0)),
        ([candidate()], ["youtube:good"], "all_excluded", (1, 1, 1, 0, 0)),
        ([candidate(duration=600)], [], "duration_filtered", (1, 1, 0, 1, 0)),
        (
            [candidate(artist="Unrelated Performer")],
            [],
            "below_threshold",
            (1, 1, 0, 0, 1),
        ),
    ],
)
def test_search_summary_distinguishes_no_match_causes(
    caplog, entries, excluded, reason, counts
):
    caplog.set_level(logging.DEBUG, logger="downloader.providers.youtube")
    with patch("ytmusicapi.YTMusic") as music:
        music.return_value.search.return_value = entries
        result = YouTubeMusicProvider()._search_track_sync(
            "Private Title",
            "Private Artist",
            duration_ms=180_000,
            excluded_track_ids=excluded,
        )
    assert result is None
    summaries = [r for r in caplog.records if hasattr(r, "search_reason")]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.levelno == logging.INFO
    assert summary.search_reason == reason
    assert summary.source_duration_known is True
    assert tuple(summary.search_counts.values()) == counts
    assert reason in summary.getMessage()
    assert "Private Title" not in caplog.text
    assert "Private Artist" not in caplog.text


def test_search_provider_error_does_not_log_exception_payload(caplog):
    caplog.set_level(logging.DEBUG, logger="downloader.providers.youtube")
    with patch("ytmusicapi.YTMusic") as music:
        music.return_value.search.side_effect = RuntimeError(
            "Private Title https://private.example/?token=SECRET"
        )
        result = YouTubeMusicProvider()._search_track_sync(
            "Private Title", "Private Artist"
        )
    assert result is None
    summary = next(r for r in caplog.records if hasattr(r, "search_reason"))
    assert summary.search_reason == "provider_error"
    assert summary.source_duration_known is False
    assert summary.exc_info is None
    assert "SECRET" not in caplog.text
    assert "https://" not in caplog.text
    assert "Private" not in caplog.text


def test_search_mixed_candidates_reports_counts_and_preserves_selected_metadata(caplog):
    caplog.set_level(logging.DEBUG, logger="downloader.providers.youtube")
    with patch("ytmusicapi.YTMusic") as music:
        music.return_value.search.return_value = [
            candidate(None),
            candidate("excluded"),
            candidate("long", 600),
            candidate("wrong", artist="Unrelated Performer"),
            candidate(),
        ]
        result = YouTubeMusicProvider()._search_track_sync(
            "Private Title",
            "Private Artist",
            duration_ms=180_000,
            excluded_track_ids=["youtube:excluded"],
        )
    assert result is not None
    assert (result.provider_track_id, result.title, result.artist) == (
        "good",
        "Private Title",
        "Private Artist",
    )
    assert result.duration_ms == 180_000
    assert result.album == "Album"
    assert result.confidence == 1.0
    summaries = [r for r in caplog.records if hasattr(r, "search_reason")]
    assert len(summaries) == 1
    assert summaries[0].search_reason == "matched"
    assert tuple(summaries[0].search_counts.values()) == (5, 4, 1, 1, 2)
    assert "Private" not in caplog.text
