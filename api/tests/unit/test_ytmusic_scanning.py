"""Tracked-artist scanning against YouTube Music.

Artists are linked to a YouTube Music channel only with evidence (a shared
release title); existing albums gain a release id only when the title is
unique on both sides. Favourites are re-checked daily, other tracked artists
every few days.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.utils import timezone

import pytest

from library_manager.models import Album, Artist
from library_manager.tasks.ytmusic import (
    _fetch_albums_via_ytmusic,
    link_artist_to_ytmusic,
    ytmusic_artists_due,
)
from src.providers.metadata_base import AlbumResult, ArtistResult


def _album(name: str, yt: str, tracks: int | None = None) -> AlbumResult:
    return AlbumResult(
        name=name, artist_name="Test Artist", youtube_id=yt, total_tracks=tracks
    )


def _provider(candidates, albums_by_channel) -> MagicMock:
    provider = MagicMock()
    provider.search_artists.return_value = candidates
    provider.get_artist_albums.side_effect = lambda cid, limit=50: (
        albums_by_channel.get(cid, [])
    )
    return provider


@pytest.mark.unit
class TestLinkArtistToYouTubeMusic:
    def test_links_when_a_release_title_is_shared(self) -> None:
        artist = Artist.objects.create(name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7")
        Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        provider = _provider(
            [ArtistResult(name="Test Artist", youtube_id="UC-right")],
            {"UC-right": [_album("First Light", "MPREb_1")]},
        )

        assert link_artist_to_ytmusic(artist, provider) is True
        artist.refresh_from_db()
        assert artist.youtube_id == "UC-right"

    def test_diacritics_do_not_block_a_link(self) -> None:
        artist = Artist.objects.create(name="Zayde Wølf", gid="0aB1cD2eF3gH4iJ5kL6mN7")
        Album.objects.create(name="Gladiator", artist=artist, deezer_id=1)
        provider = _provider(
            [ArtistResult(name="Zayde Wolf", youtube_id="UC-zw")],
            {"UC-zw": [_album("Gladiator", "MPREb_g")]},
        )

        assert link_artist_to_ytmusic(artist, provider) is True

    def test_namesake_without_shared_release_is_not_linked(self) -> None:
        artist = Artist.objects.create(name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7")
        Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        provider = _provider(
            [ArtistResult(name="Test Artist", youtube_id="UC-other")],
            {"UC-other": [_album("Something Else", "MPREb_2")]},
        )

        assert link_artist_to_ytmusic(artist, provider) is False
        artist.refresh_from_db()
        assert artist.youtube_id is None

    def test_two_matching_channels_are_ambiguous(self) -> None:
        artist = Artist.objects.create(name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7")
        Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        provider = _provider(
            [
                ArtistResult(name="Test Artist", youtube_id="UC-a"),
                ArtistResult(name="Test Artist", youtube_id="UC-b"),
            ],
            {
                "UC-a": [_album("First Light", "MPREb_a")],
                "UC-b": [_album("First Light", "MPREb_b")],
            },
        )

        assert link_artist_to_ytmusic(artist, provider) is False

    def test_channel_owned_by_another_artist_is_not_reassigned(self) -> None:
        Artist.objects.create(name="Owner", youtube_id="UC-right")
        artist = Artist.objects.create(name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7")
        Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        provider = _provider(
            [ArtistResult(name="Test Artist", youtube_id="UC-right")],
            {"UC-right": [_album("First Light", "MPREb_1")]},
        )

        assert link_artist_to_ytmusic(artist, provider) is False


@pytest.mark.unit
class TestOneOffLinking:
    @patch("library_manager.tasks.ytmusic.link_tracked_artists_to_ytmusic.apply_async")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_links_artists_and_albums_then_chains(self, mock_cls, mock_chain) -> None:
        from library_manager.tasks.ytmusic import link_tracked_artists_to_ytmusic

        artist = Artist.objects.create(
            name="Test Artist", gid="0aB1cD2eF3gH4iJ5kL6mN7", tracking_tier=1
        )
        album = Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        mock_cls.return_value = _provider(
            [ArtistResult(name="Test Artist", youtube_id="UC-right")],
            {"UC-right": [_album("First Light", "MPREb_1")]},
        )

        link_tracked_artists_to_ytmusic.run(batch_size=1)

        artist.refresh_from_db()
        album.refresh_from_db()
        assert artist.youtube_id == "UC-right"
        assert album.youtube_id == "MPREb_1"
        mock_chain.assert_called_once()
        assert mock_chain.call_args.kwargs["kwargs"]["after_id"] == artist.id

    @patch("library_manager.tasks.ytmusic.link_tracked_artists_to_ytmusic.apply_async")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_stops_when_no_artists_remain(self, mock_cls, mock_chain) -> None:
        from library_manager.tasks.ytmusic import link_tracked_artists_to_ytmusic

        link_tracked_artists_to_ytmusic.run(batch_size=5)

        mock_chain.assert_not_called()


@pytest.mark.unit
class TestExistingAlbumsGainReleaseIds:
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_unique_title_links_release_id(self, mock_cls) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        album = Album.objects.create(
            name="First Light", artist=artist, deezer_id=1, total_tracks=10
        )
        mock_cls.return_value.get_artist_albums.return_value = [
            _album("First Light", "MPREb_1", tracks=10)
        ]

        _fetch_albums_via_ytmusic(artist)

        album.refresh_from_db()
        assert album.youtube_id == "MPREb_1"

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_duplicate_titles_are_left_unlinked(self, mock_cls) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        album = Album.objects.create(name="First Light", artist=artist, deezer_id=1)
        mock_cls.return_value.get_artist_albums.return_value = [
            _album("First Light", "MPREb_1"),
            _album("First Light", "MPREb_2"),
        ]

        _fetch_albums_via_ytmusic(artist)

        album.refresh_from_db()
        assert album.youtube_id is None
        assert Album.objects.filter(artist=artist).count() == 1

    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_track_count_mismatch_is_left_unlinked(self, mock_cls) -> None:
        artist = Artist.objects.create(name="Test Artist", youtube_id="UC-a")
        album = Album.objects.create(
            name="First Light", artist=artist, deezer_id=1, total_tracks=10
        )
        mock_cls.return_value.get_artist_albums.return_value = [
            _album("First Light", "MPREb_1", tracks=14)
        ]

        _fetch_albums_via_ytmusic(artist)

        album.refresh_from_db()
        assert album.youtube_id is None


def _ytmusic_setting(key, default=None):
    return "ytmusic" if key == "metadata_provider" else default


@pytest.mark.unit
class TestPeriodicScanUsesYouTubeMusic:
    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    @patch("src.providers.deezer.DeezerMetadataProvider")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_new_release_queues_fetch_without_deezer(
        self, mock_ytm_cls, mock_deezer_cls, mock_enqueue
    ) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        artist = Artist.objects.create(
            name="Test Artist", youtube_id="UC-a", tracking_tier=2
        )
        quiet = Artist.objects.create(name="Quiet", youtube_id="UC-q", tracking_tier=2)
        Album.objects.create(name="Old", artist=quiet, youtube_id="MPREb_old")
        mock_ytm_cls.return_value.get_artist_albums.side_effect = (
            lambda cid, limit=20: (
                [_album("Brand New", "MPREb_new")]
                if cid == "UC-a"
                else [_album("Old", "MPREb_old")]
            )
        )
        mock_enqueue.return_value = True

        with patch(
            "src.app_settings.registry.get_setting_with_default",
            side_effect=_ytmusic_setting,
        ):
            sync_tracked_artists_metadata.run(50, True)

        mock_deezer_cls.assert_not_called()
        mock_enqueue.assert_called_once()
        assert mock_enqueue.call_args[0][0] == artist.id
        quiet.refresh_from_db()
        assert quiet.last_synced_at is not None

    @patch("library_manager.helpers.enqueue_fetch_all_albums_for_artist")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_empty_discography_is_not_recorded_as_checked(
        self, mock_ytm_cls, mock_enqueue
    ) -> None:
        from library_manager.tasks.periodic import sync_tracked_artists_metadata

        artist = Artist.objects.create(
            name="Test Artist", youtube_id="UC-a", tracking_tier=2
        )
        mock_ytm_cls.return_value.get_artist_albums.return_value = []

        with patch(
            "src.app_settings.registry.get_setting_with_default",
            side_effect=_ytmusic_setting,
        ):
            sync_tracked_artists_metadata.run(50, True)

        artist.refresh_from_db()
        assert artist.last_synced_at is None
        mock_enqueue.assert_not_called()


@pytest.mark.unit
class TestExploreNewReleases:
    def test_provider_maps_explore_items_with_artist_channel(self) -> None:
        from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider

        client = MagicMock()
        client.get_explore.return_value = {
            "new_releases": [
                {
                    "title": "Brand New",
                    "artists": [{"id": "UC-a", "name": "Test Artist"}],
                    "browseId": "MPREb_new",
                    "type": "Album",
                }
            ]
        }
        provider = YouTubeMusicMetadataProvider(client=client)

        releases = provider.get_new_releases()

        assert [(r.youtube_id, r.artist_youtube_id) for r in releases] == [
            ("MPREb_new", "UC-a")
        ]

    @patch("library_manager.helpers.enqueue_download_single_album")
    @patch("src.providers.ytmusic_metadata.YouTubeMusicMetadataProvider")
    def test_tracked_artist_release_is_created_and_queued(
        self, mock_ytm_cls, mock_enqueue
    ) -> None:
        from library_manager.tasks.periodic import (
            scan_new_releases_for_tracked_artists,
        )

        artist = Artist.objects.create(
            name="Test Artist", youtube_id="UC-a", tracking_tier=1
        )
        release = _album("Brand New", "MPREb_new")
        release.artist_youtube_id = "UC-a"
        stranger = _album("Other", "MPREb_other")
        stranger.artist_youtube_id = "UC-untracked"
        mock_ytm_cls.return_value.get_new_releases.return_value = [release, stranger]

        with patch(
            "src.app_settings.registry.get_setting_with_default",
            side_effect=_ytmusic_setting,
        ):
            scan_new_releases_for_tracked_artists.run()

        album = Album.objects.get(youtube_id="MPREb_new")
        assert album.artist == artist and album.wanted is True
        mock_enqueue.assert_called_once_with(album.id)
        assert not Album.objects.filter(youtube_id="MPREb_other").exists()


@pytest.mark.unit
class TestScanCadence:
    def test_favourites_daily_tracked_every_few_days(self) -> None:
        now = timezone.now()

        def make(name: str, tier: int, age: timedelta | None) -> Artist:
            return Artist.objects.create(
                name=name,
                youtube_id=f"UC-{name}",
                tracking_tier=tier,
                last_synced_at=now - age if age else None,
            )

        fav_stale = make("fav-stale", 2, timedelta(hours=25))
        make("fav-fresh", 2, timedelta(hours=2))
        tracked_stale = make("tracked-stale", 1, timedelta(days=4))
        make("tracked-fresh", 1, timedelta(days=1))
        never = make("never", 1, None)

        due = set(ytmusic_artists_due(sync_all=True).values_list("id", flat=True))

        assert due == {fav_stale.id, tracked_stale.id, never.id}
        favourites = set(
            ytmusic_artists_due(sync_all=False).values_list("id", flat=True)
        )
        assert favourites == {fav_stale.id}
