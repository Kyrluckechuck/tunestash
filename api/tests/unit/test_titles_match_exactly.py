"""Exact-title evidence used when no duration is known (synthetic titles)."""

import pytest
from downloader.track_matcher import titles_match_exactly


@pytest.mark.parametrize(
    "source,result",
    [
        ("Test Song", "Test Song (feat. Guest B)"),
        ("Test Song (feat. Guest B)", "Test Song feat. Guest B"),
        ("Test Song", "Test Song feat. Guest B"),
        ("Test Song", "Test Song ft. Guest B"),
        ("Test Song", "Test Song featuring Guest B"),
        ("Test Song - Remastered 2011", "Test Song"),
    ],
)
def test_featuring_clause_does_not_change_the_title(source, result):
    assert titles_match_exactly(source, result)


@pytest.mark.parametrize(
    "source,result",
    [
        ("Alpha Sing A Song", "Alpha Sings A Song feat. Guest B"),
        ("Test Song feat. Guest B", "Other Song feat. Guest B"),
        # "feat" as an ordinary word is not a featuring clause.
        ("A Feat Of Strength", "A"),
        ("Feat Of Clay", "Of Clay"),
        # A title that is only a featuring clause is left intact.
        ("Feat. Guest B", "Guest B"),
    ],
)
def test_different_songs_still_never_match(source, result):
    assert not titles_match_exactly(source, result)
