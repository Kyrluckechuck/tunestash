"""Edition-aware album → YouTube Music release matching by tracklist evidence."""

from unittest.mock import MagicMock

import pytest

from library_manager.models import Album, Artist, Song
from library_manager.release_matching import match_album_release
from src.providers.metadata_base import AlbumResult, TrackResult


def _album(tracks: list[tuple[str, int]], name: str = "Night Drive") -> Album:
    artist = Artist.objects.get_or_create(name="A", youtube_id="UC-a")[0]
    album = Album.objects.create(name=name, artist=artist, deezer_id=len(name))
    for i, (title, ms) in enumerate(tracks):
        Song.objects.create(
            name=title,
            primary_artist=artist,
            album=album,
            deezer_id=album.id * 100 + i,
            source_duration_ms=ms,
        )
    return album


def _release(browse_id: str, name: str = "Night Drive") -> AlbumResult:
    return AlbumResult(name=name, artist_name="A", youtube_id=browse_id)


def _remote(tracks: list[tuple[str, int]]) -> list[TrackResult]:
    return [
        TrackResult(name=t, artist_name="A", youtube_id=f"v{i}", duration_ms=ms)
        for i, (t, ms) in enumerate(tracks)
    ]


BASE = [("Intro Song", 61000), ("Lights", 200000), ("Run", 180000), ("Home", 240000)]


def _provider(pages: dict[str, list[tuple[str, int]]]) -> MagicMock:
    provider = MagicMock()
    provider.get_album_with_tracks.side_effect = lambda bid: (
        _release(bid),
        _remote(pages[bid]),
    )
    return provider


@pytest.mark.unit
class TestMatchAlbumRelease:
    def test_matching_tracklist_links(self) -> None:
        album = _album(BASE)
        provider = _provider({"MPREb_1": BASE})

        assert match_album_release(album, [_release("MPREb_1")], provider) == "MPREb_1"

    def test_deluxe_edition_is_not_the_standard_album(self) -> None:
        album = _album(BASE)
        deluxe = BASE + [("Bonus 1", 1000), ("Bonus 2", 2000), ("Bonus 3", 3000)]
        provider = _provider({"MPREb_std": BASE, "MPREb_dlx": deluxe})
        releases = [
            _release("MPREb_dlx", "Night Drive (Deluxe)"),
            _release("MPREb_std"),
        ]

        assert match_album_release(album, releases, provider) == "MPREb_std"

    def test_two_identical_candidates_stay_unresolved(self) -> None:
        album = _album(BASE)
        provider = _provider({"MPREb_1": BASE, "MPREb_2": BASE})
        releases = [_release("MPREb_1"), _release("MPREb_2")]

        assert match_album_release(album, releases, provider) is None

    def test_durations_must_agree(self) -> None:
        album = _album(BASE)
        other = [(t, ms + 30000) for t, ms in BASE]
        provider = _provider({"MPREb_1": other})

        assert match_album_release(album, [_release("MPREb_1")], provider) is None

    def test_different_tracklist_is_rejected(self) -> None:
        album = _album(BASE)
        other = [("A", 61000), ("B", 200000), ("Run", 180000), ("Home", 240000)]
        provider = _provider({"MPREb_1": other})

        assert match_album_release(album, [_release("MPREb_1")], provider) is None

    def test_unrelated_titles_are_not_fetched(self) -> None:
        album = _album(BASE)
        provider = _provider({})

        assert (
            match_album_release(album, [_release("MPREb_x", "Other")], provider) is None
        )
        provider.get_album_with_tracks.assert_not_called()

    def test_release_held_by_another_album_is_skipped(self) -> None:
        album = _album(BASE)
        Album.objects.create(name="Other", artist=album.artist, youtube_id="MPREb_1")
        provider = _provider({"MPREb_1": BASE})

        assert match_album_release(album, [_release("MPREb_1")], provider) is None

    def test_too_few_known_durations_is_not_evidence(self) -> None:
        album = _album([("Lights", 200000), ("Run", None)])
        provider = _provider({"MPREb_1": [("Lights", 200000), ("Run", 180000)]})

        assert match_album_release(album, [_release("MPREb_1")], provider) is None

    def test_failed_read_raises(self) -> None:
        album = _album(BASE)
        provider = MagicMock()
        provider.get_album_with_tracks.side_effect = ConnectionError("down")

        with pytest.raises(ConnectionError):
            match_album_release(album, [_release("MPREb_1")], provider)

    def test_lone_lookalike_with_an_uncompared_edition_is_unresolved(self) -> None:
        album = _album(BASE)
        Album.objects.create(name="Dup", artist=album.artist, youtube_id="MPREb_std")
        deluxe = BASE + [("Bonus", 1000)]
        provider = _provider({"MPREb_dlx": deluxe})
        releases = [
            _release("MPREb_std"),
            _release("MPREb_dlx", "Night Drive (Deluxe)"),
        ]

        assert match_album_release(album, releases, provider) is None

    def test_prefix_must_end_on_a_word(self) -> None:
        album = _album(BASE, name="Love")
        provider = _provider({})

        assert (
            match_album_release(album, [_release("MPREb_x", "Lovers Rock")], provider)
            is None
        )
        provider.get_album_with_tracks.assert_not_called()

    def test_repeated_titles_are_counted(self) -> None:
        from library_manager.release_matching import _evidence

        songs = [
            ("Interlude", 60000),
            ("Interlude", 61000),
            ("Run", 180000),
            ("Home", 240000),
        ]
        remote = _remote([("Interlude", 60000), ("Run", 180000), ("Home", 240000)])

        # 3 of 4 titles shared once repeats are kept apart: below 0.8.
        assert _evidence(songs, remote) is False


@pytest.mark.unit
class TestUnlinkedAlbumMatchingTask:
    def _setup(self) -> Album:
        album = _album(BASE)
        album.wanted = True
        album.save(update_fields=["wanted"])
        return album

    def test_task_links_wanted_album_and_chains(self) -> None:
        from unittest.mock import patch

        from library_manager.tasks.ytmusic import match_unlinked_albums_to_ytmusic

        album = self._setup()
        provider = _provider({"MPREb_1": BASE})
        provider.get_artist_albums.return_value = [_release("MPREb_1")]
        with (
            patch(
                "src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider",
                return_value=provider,
            ),
            patch.object(match_unlinked_albums_to_ytmusic, "apply_async") as chain,
        ):
            match_unlinked_albums_to_ytmusic.run()

        album.refresh_from_db()
        assert album.youtube_id == "MPREb_1"
        assert chain.call_args.kwargs["kwargs"]["after_id"] == album.artist_id

    def test_downloaded_albums_are_left_alone(self) -> None:
        from unittest.mock import patch

        from library_manager.tasks.ytmusic import match_unlinked_albums_to_ytmusic

        album = self._setup()
        album.downloaded = True
        album.save(update_fields=["downloaded"])
        provider = _provider({"MPREb_1": BASE})
        with (
            patch(
                "src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider",
                return_value=provider,
            ),
            patch.object(match_unlinked_albums_to_ytmusic, "apply_async") as chain,
        ):
            match_unlinked_albums_to_ytmusic.run()

        provider.get_artist_albums.assert_not_called()
        chain.assert_not_called()

    def test_regular_fetch_matches_wanted_albums(self) -> None:
        from unittest.mock import patch

        from library_manager.tasks.ytmusic import _fetch_albums_via_ytmusic

        album = self._setup()
        provider = _provider({"MPREb_1": BASE})
        provider.get_artist_albums.return_value = [
            _release("MPREb_1"),
            _release("MPREb_2", "Night Drive (Live)"),
        ]
        provider.get_album_with_tracks.side_effect = lambda bid: (
            _release(bid),
            _remote(BASE if bid == "MPREb_1" else [("Other", 1)]),
        )
        with patch(
            "src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider",
            return_value=provider,
        ):
            _fetch_albums_via_ytmusic(album.artist)

        album.refresh_from_db()
        assert album.youtube_id == "MPREb_1"
