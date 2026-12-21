"""YouTube Music provider: response-shape regression tests.

No live calls. ``FakeYTMusic`` replays recorded ytmusicapi response shapes from
``tests/fixtures/ytmusic_responses.json`` and records every call, so drift in
the unofficial API's shapes (or in our use of it) fails here first.
"""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.utils import timezone

import pytest

from src.providers import ytmusic_metadata as ytm
from src.providers import ytmusic_pacer as pacer
from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider
from src.providers.ytmusic_pacer import (
    YouTubeMusicPacerDeferred,
    YouTubeMusicPacerUnavailable,
    YouTubeMusicRateLimited,
    YouTubeMusicRateLimitExceeded,
)

FIXTURES = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "ytmusic_responses.json").read_text()
)


def fx(key: str) -> Any:
    return copy.deepcopy(FIXTURES[key])


class FakeYTMusic:
    """Replays fixtures; mirrors the ytmusicapi call signatures we rely on."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]

    def search(self, query: str, filter: str | None = None, limit: int = 20) -> Any:
        self._record("search", query, filter=filter, limit=limit)
        return fx(
            {"artists": "search_artists", "albums": "search_albums"}.get(
                filter or "", "search_songs"
            )
        )

    def get_artist(self, channelId: str) -> Any:
        self._record("get_artist", channelId)
        return fx("artist_page")

    def get_artist_albums(self, channelId: str, params: str, limit: int = 100) -> Any:
        self._record("get_artist_albums", channelId, params, limit=limit)
        return fx(
            "artist_albums_full" if params == "ALBUMSPARAMS" else "artist_singles_full"
        )

    def get_album(self, browseId: str) -> Any:
        self._record("get_album", browseId)
        if not browseId.startswith("MPRE"):
            raise ValueError("Invalid album browseId")
        return fx("album")

    def get_watch_playlist(self, videoId: str, limit: int = 25) -> Any:
        self._record("get_watch_playlist", videoId=videoId, limit=limit)
        return fx("watch_playlist")

    def get_song_credits(self, browseId: str) -> Any:
        self._record("get_song_credits", browseId)
        if not browseId.startswith("MPTC"):
            raise ValueError("must start with MPTC")
        return fx("song_credits")

    def get_playlist(self, playlistId: str, limit: int | None = 100) -> Any:
        self._record("get_playlist", playlistId, limit=limit)
        return fx("playlist")

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def unpaced():
    """Provider tests don't touch the database; the pacer has its own tests."""
    with patch.object(ytm, "paced_request", side_effect=lambda send: send()):
        yield


@pytest.fixture
def fake() -> FakeYTMusic:
    return FakeYTMusic()


@pytest.fixture
def provider(fake: FakeYTMusic) -> YouTubeMusicMetadataProvider:
    return YouTubeMusicMetadataProvider(client=fake)


class TestSearch:
    def test_search_artists_reads_artist_key_not_name(self, provider, fake) -> None:
        results = provider.search_artists("oasis", limit=5)
        assert fake.calls[0] == (
            "search",
            ("oasis",),
            {"filter": "artists", "limit": 5},
        )
        assert [r.name for r in results] == ["Oasis", "The Verve"]
        assert results[0].youtube_id == "UCmMUZbaYdNH0bEd1PAlAqsA"
        assert results[0].deezer_id is None
        assert results[0].image_url == "https://lh3.example/large=w544"
        assert results[1].image_url is None

    def test_artist_name_falls_back_to_name_key_if_api_changes(
        self, provider, fake
    ) -> None:
        renamed = [{"browseId": "UC1", "name": "Renamed"}]
        with patch.object(fake, "search", return_value=renamed):
            assert provider.search_artists("x")[0].name == "Renamed"

    def test_search_albums_handles_artists_list_and_artist_string(
        self, provider
    ) -> None:
        album, ep = provider.search_albums("oasis")
        assert album.name == "(What's The Story) Morning Glory?"
        assert album.artist_name == "Oasis"
        assert album.youtube_id == "MPREb_IInSY5QXXrW"
        assert album.release_date == "1995"
        assert album.album_type == "album"
        assert ep.artist_name == "Oasis"  # from the plain "artist" string
        assert ep.album_type == "single"  # EP folds into single like Deezer

    def test_search_tracks_maps_seconds_to_ms(self, provider, fake) -> None:
        wonderwall, no_album = provider.search_tracks("wonderwall")
        assert fake.calls[0][2]["filter"] == "songs"
        assert wonderwall.name == "Wonderwall"
        assert wonderwall.artist_name == "Oasis"
        assert wonderwall.album_name == "(What's The Story) Morning Glory? (Remastered)"
        assert wonderwall.youtube_id == "ZrOKjDZOtkA"
        assert wonderwall.duration_ms == 259_000
        assert wonderwall.isrc is None
        assert no_album.album_name is None
        assert no_album.artist_name == "Oasis"  # lead artist only

    def test_search_failure_returns_empty(self, provider, fake) -> None:
        fake.errors["search"] = RuntimeError("shape drift")
        assert provider.search_artists("x") == []
        assert provider.search_albums("x") == []
        assert provider.search_tracks("x") == []

    def test_search_rate_limit_raises_instead_of_looking_empty(
        self, provider, fake
    ) -> None:
        fake.errors["search"] = YouTubeMusicPacerDeferred("slow", 5)
        with pytest.raises(YouTubeMusicRateLimited):
            provider.search_artists("x")


class TestArtist:
    def test_get_artist(self, provider, fake) -> None:
        artist = provider.get_artist("UCmMUZbaYdNH0bEd1PAlAqsA")
        assert artist is not None
        assert artist.name == "Oasis"  # get_artist uses "name"
        assert artist.youtube_id == "UCmMUZbaYdNH0bEd1PAlAqsA"
        assert artist.image_url == "https://lh3.example/large=w544"

    def test_get_artist_failure_is_none(self, provider, fake) -> None:
        fake.errors["get_artist"] = KeyError("musicCarouselShelfRenderer")
        assert provider.get_artist("UC1") is None


class TestArtistAlbums:
    def test_uses_section_browse_id_and_params_not_channel_id(
        self, provider, fake
    ) -> None:
        provider.get_artist_albums("UCmMUZbaYdNH0bEd1PAlAqsA")
        paged = [c for c in fake.calls if c[0] == "get_artist_albums"]
        assert [(c[1][0], c[1][1]) for c in paged] == [
            ("UCmMUZbaYdNH0bEd1PAlAqsA", "ALBUMSPARAMS"),
            ("UCmMUZbaYdNH0bEd1PAlAqsA", "SINGLESPARAMS"),
        ]
        # The page's own "channelId" is a different id and must never be used.
        assert all(c[1][0] != "UCOTHERchannelid" for c in paged)

    def test_merges_albums_and_singles_newest_first(self, provider) -> None:
        results = provider.get_artist_albums("UC1")
        assert [r.name for r in results] == [
            "Newest Album",
            "Some EP",
            "Familiar To Millions",
            "Stand By Me (Mustique Demo)",
        ]
        assert [r.album_type for r in results] == ["album", "single", "album", "single"]
        assert all(r.artist_name == "Oasis" for r in results)
        assert [r.release_date for r in results] == ["2026", "2024", "2018", "2016"]

    def test_limit(self, provider) -> None:
        assert len(provider.get_artist_albums("UC1", limit=2)) == 2

    def test_pagination_failure_falls_back_to_artist_page_results(
        self, provider, fake
    ) -> None:
        fake.errors["get_artist_albums"] = KeyError("musicCarouselShelfRenderer")
        results = provider.get_artist_albums("UC1")
        assert {r.name for r in results} == {
            "Familiar To Millions",
            "Stand By Me (Mustique Demo)",
        }
        assert {r.album_type for r in results} == {"album", "single"}

    def test_section_without_params_uses_embedded_results_only(
        self, provider, fake
    ) -> None:
        page = fx("artist_page")
        del page["albums"]["params"]
        del page["singles"]["params"]
        with patch.object(fake, "get_artist", return_value=page):
            results = provider.get_artist_albums("UC1")
        assert "get_artist_albums" not in fake.names()
        assert len(results) == 2

    def test_unknown_artist_returns_empty(self, provider, fake) -> None:
        fake.errors["get_artist"] = RuntimeError("boom")
        assert provider.get_artist_albums("UC1") == []

    def test_rate_limit_propagates(self, provider, fake) -> None:
        fake.errors["get_artist_albums"] = YouTubeMusicRateLimitExceeded("429")
        with pytest.raises(YouTubeMusicRateLimited):
            provider.get_artist_albums("UC1")


class TestAlbum:
    def test_get_album(self, provider) -> None:
        album = provider.get_album("MPREb_x")
        assert album is not None
        assert album.name == "Revival"
        assert album.artist_name == "Eminem"
        assert album.youtube_id == "MPREb_x"
        assert album.total_tracks == 3
        assert album.release_date == "2017"
        assert album.album_type == "album"
        assert album.image_url == "https://lh3.example/rev=w544"

    def test_invalid_browse_id_is_none(self, provider) -> None:
        assert provider.get_album("UCnotanalbum") is None

    def test_album_tracks_are_in_track_number_order(self, provider) -> None:
        tracks = provider.get_album_tracks("MPREb_x")
        # The fixture lists them 3,1,2; the provider must order by trackNumber.
        assert [t.name for t in tracks] == ["First", "Second", "Third"]
        assert [t.track_number for t in tracks] == [1, 2, 3]
        assert [t.youtube_id for t in tracks] == ["vid1", "vid2", "vid3"]
        assert [t.duration_ms for t in tracks] == [303_000, 240_000, 180_000]
        assert all(t.album_name == "Revival" for t in tracks)
        assert tracks[1].artist_name == "Eminem"  # empty artists -> album artist
        assert tracks[2].artist_name == "Eminem"

    def test_missing_track_numbers_fall_back_to_position(self, provider, fake) -> None:
        album = fx("album")
        for t in album["tracks"]:
            t["trackNumber"] = None
        with patch.object(fake, "get_album", return_value=album):
            tracks = provider.get_album_tracks("MPREb_x")
        assert [t.name for t in tracks] == ["Third", "First", "Second"]
        assert [t.track_number for t in tracks] == [1, 2, 3]


class TestTrack:
    def test_get_track(self, provider, fake) -> None:
        track = provider.get_track("9mWr4c_ig54")
        assert fake.calls[0] == (
            "get_watch_playlist",
            (),
            {"videoId": "9mWr4c_ig54", "limit": 1},
        )
        assert track is not None
        assert track.name == "Foolish Of Me (feat. Jonathan Mendelsohn)"
        assert track.artist_name == "Seven Lions"
        assert track.album_name == "Foolish Of Me"
        assert track.youtube_id == "9mWr4c_ig54"
        assert track.duration_ms == 187_000  # "3:07"
        assert [c.name for c in track.credits] == ["Seven Lions", "Jason Ross"]

    def test_track_for_other_video_is_none(self, provider) -> None:
        assert provider.get_track("someOtherId") is None

    def test_credits_use_mptc_prefix(self, provider, fake) -> None:
        credits = provider.get_track_credits("vid1")
        assert fake.calls[0] == ("get_song_credits", ("MPTCvid1",), {})
        assert credits == {
            "performed_by": ["Eminem", "Beyonce"],
            "written_by": ["Marshall Mathers"],
            "produced_by": ["Rick Rubin"],
        }

    def test_credits_prefix_not_doubled(self, provider, fake) -> None:
        provider.get_track_credits("MPTCvid1")
        assert fake.calls[0][1] == ("MPTCvid1",)

    def test_credits_failure_is_empty(self, provider, fake) -> None:
        fake.errors["get_song_credits"] = RuntimeError("x")
        assert provider.get_track_credits("vid1") == {}

    def test_isrc_lookup_is_always_none_and_makes_no_call(self, provider, fake) -> None:
        assert provider.get_track_by_isrc("USUM71703861") is None
        assert fake.calls == []


class TestPlaylist:
    def test_get_playlist(self, provider) -> None:
        playlist = provider.get_playlist("PLabc")
        assert playlist is not None
        assert (playlist.name, playlist.creator_name, playlist.track_count) == (
            "Mix",
            "Someone",
            2,
        )

    def test_playlist_tracks_skip_unavailable(self, provider) -> None:
        tracks = provider.get_playlist_tracks("PLabc")
        assert [t.youtube_id for t in tracks] == ["p1"]
        assert tracks[0].duration_ms == 100_000


def test_provider_identity(provider) -> None:
    assert provider.name == "YouTube Music"


@pytest.mark.django_db
class TestPacer:
    def test_reservations_are_spaced(self) -> None:
        now = timezone.now()
        slots = [pacer.reserve(now=now) for _ in range(10)]
        assert slots[0] == 0.0
        assert slots[-1] == pytest.approx(9 * pacer.MIN_INTERVAL_SECONDS)

    def test_far_slot_defers_without_reserving(self) -> None:
        now = timezone.now()
        row = pacer.get_state()
        row.window_start = now + timedelta(seconds=pacer.MAX_WAIT_SECONDS + 5)
        row.save()
        with pytest.raises(YouTubeMusicPacerDeferred):
            pacer.reserve(now=now)
        row.refresh_from_db()
        assert row.window_start == now + timedelta(seconds=pacer.MAX_WAIT_SECONDS + 5)

    def test_database_failure_fails_closed(self) -> None:
        with patch.object(pacer, "_row", side_effect=RuntimeError("db down")):
            with pytest.raises(YouTubeMusicPacerUnavailable):
                pacer.reserve()

    def test_429_blocks_everyone_and_raises(self) -> None:
        def send() -> Any:
            raise RuntimeError("HTTP 429: Too Many Requests")

        with patch.object(pacer, "reserve", return_value=0.0):
            with pytest.raises(YouTubeMusicRateLimitExceeded):
                pacer.paced_request(send)
        now = timezone.now()
        with pytest.raises(YouTubeMusicPacerDeferred):
            pacer.reserve(now=now, max_wait_seconds=1)

    def test_other_errors_pass_through_without_blocking(self) -> None:
        def send() -> Any:
            raise KeyError("musicCarouselShelfRenderer")

        with patch.object(pacer, "reserve", return_value=0.0):
            with pytest.raises(KeyError):
                pacer.paced_request(send)
        assert pacer.reserve(now=timezone.now()) == 0.0

    def test_waits_for_slot_then_sends(self) -> None:
        with (
            patch.object(pacer, "reserve", return_value=0.3),
            patch.object(pacer.time, "sleep") as sleep,
        ):
            assert pacer.paced_request(lambda: "ok") == "ok"
        sleep.assert_called_once_with(0.3)

    def test_unavailable_pacer_sends_nothing(self) -> None:
        sent: list[int] = []
        with patch.object(
            pacer, "reserve", side_effect=YouTubeMusicPacerUnavailable("down")
        ):
            with pytest.raises(YouTubeMusicPacerUnavailable):
                pacer.paced_request(lambda: sent.append(1))
        assert sent == []
