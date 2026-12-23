"""Linking when several same-name channels share release titles."""

from unittest.mock import MagicMock

import pytest

from library_manager.models import Album, Artist, TrackingTier
from library_manager.tasks.ytmusic import link_artist_to_ytmusic
from src.providers.metadata_base import AlbumResult, ArtistResult


def _artist(n_titles: int) -> Artist:
    artist = Artist.objects.create(
        name="Chris Lane", deezer_id=1, tracking_tier=TrackingTier.FAVOURITE
    )
    for i in range(n_titles):
        Album.objects.create(name=f"Record Number {i}", artist=artist, deezer_id=i + 1)
    return artist


def _provider(shared: dict[str, int], extra: dict[str, list[str]] | None = None):
    provider = MagicMock()
    provider.search_artists.return_value = [
        ArtistResult(name="Chris Lane", youtube_id=c) for c in shared
    ]

    def albums(channel, limit=200):
        names = [f"Record Number {i}" for i in range(shared[channel])]
        names += (extra or {}).get(channel, [])
        return [
            AlbumResult(name=n, artist_name="Chris Lane", youtube_id=f"{channel}-{n}")
            for n in names
        ]

    provider.get_artist_albums.side_effect = albums
    return provider


@pytest.mark.unit
class TestDominance:
    def test_clear_winner_links(self) -> None:
        artist = _artist(60)
        assert link_artist_to_ytmusic(artist, _provider({"UC-a": 57, "UC-b": 2}))
        artist.refresh_from_db()
        assert artist.youtube_id == "UC-a"

    def test_close_runner_up_stays_unresolved(self) -> None:
        artist = _artist(60)
        assert not link_artist_to_ytmusic(artist, _provider({"UC-a": 29, "UC-b": 12}))
        artist.refresh_from_db()
        assert artist.youtube_id is None

    def test_low_coverage_stays_unresolved(self) -> None:
        artist = _artist(100)
        assert not link_artist_to_ytmusic(artist, _provider({"UC-a": 20, "UC-b": 1}))

    def test_too_few_shared_titles_stays_unresolved(self) -> None:
        artist = _artist(10)
        assert not link_artist_to_ytmusic(artist, _provider({"UC-a": 6, "UC-b": 1}))

    def test_generic_titles_do_not_count(self) -> None:
        artist = _artist(0)
        for i, name in enumerate(["Intro", "Live", "Greatest Hits", "Christmas"]):
            Album.objects.create(name=name, artist=artist, deezer_id=900 + i)
        provider = _provider(
            {"UC-a": 0, "UC-b": 0},
            {"UC-a": ["Intro", "Live"], "UC-b": ["Greatest Hits"]},
        )
        assert not link_artist_to_ytmusic(artist, provider)

    def test_candidates_are_recorded_for_review(self) -> None:
        artist = _artist(60)
        link_artist_to_ytmusic(artist, _provider({"UC-a": 29, "UC-b": 12}))
        artist.refresh_from_db()
        recorded = {
            c["channel_id"]: c["shared"] for c in artist.ytmusic_link_candidates
        }
        assert recorded == {"UC-a": 29, "UC-b": 12}
        assert artist.ytmusic_link_candidates[0]["sample_titles"]

    def test_search_looks_beyond_three_results(self) -> None:
        artist = _artist(10)
        provider = _provider({"UC-a": 10})
        link_artist_to_ytmusic(artist, provider)
        assert provider.search_artists.call_args.kwargs["limit"] >= 8


@pytest.mark.unit
class TestWeakEvidence:
    def test_single_channel_sharing_one_title_is_not_linked(self) -> None:
        artist = _artist(10)
        assert not link_artist_to_ytmusic(artist, _provider({"UC-a": 1}))

    def test_single_channel_sharing_two_titles_links(self) -> None:
        artist = _artist(10)
        assert link_artist_to_ytmusic(artist, _provider({"UC-a": 2}))

    def test_generic_only_artist_still_records_candidates(self) -> None:
        artist = _artist(0)
        Album.objects.create(name="Live", artist=artist, deezer_id=990)

        assert not link_artist_to_ytmusic(artist, _provider({"UC-a": 0}))
        artist.refresh_from_db()
        assert [c["channel_id"] for c in artist.ytmusic_link_candidates] == ["UC-a"]


def _artist_with_spotify(spotify_titles: int, other_titles: int) -> Artist:
    artist = Artist.objects.create(
        name="Chris Lane", deezer_id=1, tracking_tier=TrackingTier.FAVOURITE
    )
    for i in range(spotify_titles):
        Album.objects.create(
            name=f"Record Number {i}",
            artist=artist,
            spotify_gid=f"sp{i:020d}",
        )
    for i in range(spotify_titles, spotify_titles + other_titles):
        Album.objects.create(name=f"Record Number {i}", artist=artist, deezer_id=i + 1)
    return artist


def _split_provider(channels: dict[str, range]) -> MagicMock:
    provider = MagicMock()
    provider.search_artists.return_value = [
        ArtistResult(name="Chris Lane", youtube_id=c) for c in channels
    ]
    provider.get_artist_albums.side_effect = lambda channel, limit=200: [
        AlbumResult(
            name=f"Record Number {i}",
            artist_name="Chris Lane",
            youtube_id=f"{channel}{i}",
        )
        for i in channels[channel]
    ]
    return provider


@pytest.mark.unit
class TestSpotifyEvidence:
    """Albums from the followed Spotify artist identify which namesake is ours."""

    def test_channel_with_the_spotify_albums_links(self) -> None:
        # 26 Spotify albums on UC-a; UC-b holds 12 Deezer-only namesake albums.
        artist = _artist_with_spotify(26, 12)
        provider = _split_provider({"UC-a": range(0, 29), "UC-b": range(26, 38)})

        assert link_artist_to_ytmusic(artist, provider)
        artist.refresh_from_db()
        assert artist.youtube_id == "UC-a"

    def test_more_shared_titles_lose_to_spotify_evidence(self) -> None:
        artist = _artist_with_spotify(6, 22)
        provider = _split_provider({"UC-sp": range(0, 7), "UC-dz": range(6, 28)})

        assert link_artist_to_ytmusic(artist, provider)
        artist.refresh_from_db()
        assert artist.youtube_id == "UC-sp"

    def test_close_spotify_counts_stay_unresolved(self) -> None:
        artist = _artist_with_spotify(38, 0)
        provider = _split_provider({"UC-a": range(0, 22), "UC-b": range(22, 38)})

        assert not link_artist_to_ytmusic(artist, provider)

    def test_too_few_spotify_albums_stay_unresolved(self) -> None:
        artist = _artist_with_spotify(2, 10)
        provider = _split_provider({"UC-a": range(0, 2), "UC-b": range(2, 12)})

        assert not link_artist_to_ytmusic(artist, provider)

    def test_spotify_counts_are_recorded(self) -> None:
        artist = _artist_with_spotify(5, 5)
        provider = _split_provider({"UC-a": range(0, 5), "UC-b": range(5, 10)})

        link_artist_to_ytmusic(artist, provider)
        artist.refresh_from_db()
        recorded = {
            c["channel_id"]: c["spotify_shared"] for c in artist.ytmusic_link_candidates
        }
        assert recorded == {"UC-a": 5, "UC-b": 0}
