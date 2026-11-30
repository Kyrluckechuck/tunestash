"""Synthetic title evidence and explicit recording-version regressions."""

import pytest
from downloader.track_matcher import score_track_match


def score(source, candidate, **kwargs):
    return score_track_match(
        source, "Synthetic Artist", candidate, "Synthetic Artist", **kwargs
    )


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("Make Us Jump", "Jump Alone"),
        ("Whisper", "Hard To Keep"),
        ("Across The Night", "Life Of The Festival"),
        ("Without Us", "Speak To Me"),
    ],
)
@pytest.mark.parametrize("duration", [False, True])
def test_artist_and_duration_cannot_rescue_unrelated_title(source, candidate, duration):
    kwargs = {"search_duration_s": 180, "result_duration_s": 180} if duration else {}
    assert score(source, candidate, **kwargs) < 0.6


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("Hello, WORLD!", "hello world"),
        ("Can't Stop", "Cant Stop"),
        ("Golden Sky (feat. Guest)", "Golden Sky"),
        ("Golden Sky", "Sky Golden"),
        ("The Sound Of A Golden Sky", "Golden Sky"),
        ("Starlight", "Starlite"),
        ("Part Of Me", "Part Of Me"),
        ("Party 4", "Party 4"),
        ("VIP Room", "VIP Room"),
        ("Meet The VIP", "Meet The VIP (Remastered)"),
    ],
)
def test_ordinary_title_variations_remain_accepted(source, candidate):
    assert score(source, candidate) >= 0.6


@pytest.mark.parametrize("alternate", [False, True])
def test_candidate_isrc_can_prove_different_title_spelling(alternate):
    kwargs = {
        "search_isrc": "TEST00000001",
        "result_isrc": "TEST00000002" if alternate else "TEST00000001",
    }
    if alternate:
        kwargs["search_alternate_isrcs"] = ["TEST00000002"]
    assert score("Morning Light", "Dawn", **kwargs) >= 0.6


def test_conflicting_isrc_does_not_rescue_unrelated_title(caplog):
    with caplog.at_level("DEBUG", logger="downloader.track_matcher"):
        assert (
            score(
                "Morning Light",
                "Dawn",
                search_isrc="TEST00000001",
                result_isrc="TEST00000002",
            )
            == 0.0
        )
    assert "insufficient independent title evidence" in caplog.text


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("Golden Sky (VIP Mix)", "Golden Sky"),
        ("Golden Sky - Producer VIP", "Golden Sky"),
        ("Golden Sky", "Golden Sky, Pt. 4"),
        ("Golden Sky (Part 2)", "Golden Sky (Part 4)"),
        ("Golden Sky - Part 2", "Golden Sky"),
        ("Golden Sky (VIP Mix)", "Golden Sky (Radio Edit)"),
        ("Golden Sky", "Golden Sky, Pt. 4 (Remastered)"),
    ],
)
@pytest.mark.parametrize("same_isrc", [False, True])
def test_explicit_versions_conflict_even_with_same_isrc(source, candidate, same_isrc):
    kwargs = (
        {"search_isrc": "TEST00000001", "result_isrc": "TEST00000001"}
        if same_isrc
        else {}
    )
    assert score(source, candidate, **kwargs) < 0.6


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("Golden Sky (VIP Mix)", "Golden Sky - Producer VIP"),
        ("Golden Sky, Pt. 4", "Golden Sky (Part 4)"),
        ("Golden Sky, Pt. 04", "Golden Sky (Part 4)"),
    ],
)
def test_equivalent_explicit_versions_match(source, candidate):
    assert score(source, candidate) >= 0.6


@pytest.mark.parametrize(
    "credit",
    ["feat. Part 2", "ft. Part 2", "feat. Pt. 2", "ft. Pt. 2"],
)
@pytest.mark.parametrize("same_isrc", [False, True])
def test_numbered_feature_artist_is_not_a_recording_part(credit, same_isrc):
    kwargs = (
        {"search_isrc": "TEST00000001", "result_isrc": "TEST00000001"}
        if same_isrc
        else {}
    )
    assert score(f"Golden Sky ({credit})", "Golden Sky", **kwargs) >= 0.6


@pytest.mark.parametrize("credit", ["feat. Part 2", "ft. Pt. 2"])
@pytest.mark.parametrize("same_isrc", [False, True])
def test_actual_part_outside_feature_credit_still_conflicts(credit, same_isrc):
    kwargs = (
        {"search_isrc": "TEST00000001", "result_isrc": "TEST00000001"}
        if same_isrc
        else {}
    )
    assert score(f"Golden Sky, Part 4 ({credit})", "Golden Sky", **kwargs) < 0.6
