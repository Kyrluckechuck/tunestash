# pylint: disable=protected-access
"""YouTube provider: unknown-duration title evidence and bracketed file names.

Synthetic fixtures only; no live provider calls.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from downloader.providers.base import TrackMatch
from downloader.providers.youtube import DownloadChildError, YouTubeMusicProvider


def _catalog_entry(video_id, title, artist, seconds=None):
    entry = {
        "videoId": video_id,
        "title": title,
        "artists": [{"name": artist}],
    }
    if seconds is not None:
        entry["duration_seconds"] = seconds
    return entry


def _search(entries, **kwargs):
    with patch("ytmusicapi.YTMusic") as ytmusic:
        ytmusic.return_value.search.return_value = entries
        return YouTubeMusicProvider()._search_track_sync(**kwargs)


def test_unknown_duration_rejects_similar_but_different_title():
    # Production regression: with no source duration a near-identical title
    # ("Sings" for "Sing") cleared the 0.6 threshold and was downloaded.
    match = _search(
        [_catalog_entry("near-title", "Alpha Sings A Song", "Test Artist A", 230)],
        title="Alpha Sing A Song",
        artist="Test Artist A",
    )

    assert match is None


def test_unknown_duration_accepts_exact_normalized_title():
    match = _search(
        [_catalog_entry("exact", "Test Song (Remastered 2011)", "Test Artist A", 200)],
        title="Test Song",
        artist="Test Artist A",
    )

    assert match is not None
    assert match.provider_track_id == "exact"


def test_unknown_duration_prefers_exact_title_over_better_scoring_fuzzy_one():
    match = _search(
        [
            _catalog_entry("fuzzy", "Alpha Sings A Song", "Test Artist A", 230),
            _catalog_entry("exact", "Alpha Sing A Song", "Test Artist A", 243),
        ],
        title="Alpha Sing A Song",
        artist="Test Artist A",
    )

    assert match is not None
    assert match.provider_track_id == "exact"


def test_unknown_duration_accepts_unbracketed_featuring_credit():
    match = _search(
        [_catalog_entry("feat", "Test Song feat. Guest B", "Test Artist A", 200)],
        title="Test Song (feat. Guest B)",
        artist="Test Artist A",
    )

    assert match is not None
    assert match.provider_track_id == "feat"


@pytest.mark.parametrize(
    "result_title",
    [
        "Alpha Sings A Song feat. Guest B",
        "Alpha Sing A Song (Live)",
        "Alpha Sing A Song - Radio Edit",
    ],
)
def test_unknown_duration_featuring_rule_never_selects_a_different_song(result_title):
    match = _search(
        [_catalog_entry("other", result_title, "Test Artist A", 230)],
        title="Alpha Sing A Song",
        artist="Test Artist A",
    )

    assert match is None


def test_known_duration_keeps_fuzzy_title_threshold():
    match = _search(
        [_catalog_entry("near-title", "Alpha Sings A Song", "Test Artist A", 243)],
        title="Alpha Sing A Song",
        artist="Test Artist A",
        duration_ms=243_000,
    )

    assert match is not None
    assert match.provider_track_id == "near-title"


def _fake_yt_dlp_child(*extensions, error=None):
    """Stand in for the yt-dlp child: write one file per extension, as yt-dlp does."""

    def run(*, opts, **_kwargs):
        for extension in extensions:
            Path(opts["outtmpl"].replace("%(ext)s", extension)).write_bytes(b"audio")
        if error is not None:
            raise error

    return run


def _download(output_path, child):
    match = TrackMatch(
        provider="youtube",
        provider_track_id="synthetic-id",
        title="Synthetic",
        artist="Test Artist A",
        album="Test Album",
        duration_ms=180_000,
    )
    with (
        patch("downloader.providers.youtube._get_po_token", return_value=None),
        patch("downloader.providers.youtube._run_yt_dlp_child", side_effect=child),
    ):
        return YouTubeMusicProvider()._download_track_sync(match, output_path)


def test_download_finds_file_when_title_contains_brackets(tmp_path):
    # Production regression: "[...]" was read as a glob character class, so the
    # finished file was never found.
    output = tmp_path / "Artist" / "Test Song [Edit Version].m4a"

    result = _download(output, _fake_yt_dlp_child("m4a"))

    assert result.success, result.error
    assert output.read_bytes() == b"audio"
    assert list(output.parent.iterdir()) == [output]


def test_download_removes_raw_leftovers_when_title_contains_brackets(tmp_path):
    output = tmp_path / "Artist" / "Test Song [Edit Version].m4a"

    result = _download(output, _fake_yt_dlp_child("m4a", "webm"))

    assert result.success, result.error
    assert list(output.parent.iterdir()) == [output]


def test_failed_download_cleans_temp_files_when_title_contains_brackets(tmp_path):
    output = tmp_path / "Artist" / "Test Song [Edit Version].m4a"

    result = _download(
        output,
        _fake_yt_dlp_child("m4a", error=DownloadChildError("synthetic failure")),
    )

    assert not result.success
    assert list(output.parent.iterdir()) == []
