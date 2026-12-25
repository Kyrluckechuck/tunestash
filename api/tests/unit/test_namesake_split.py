"""Albums proven to be a same-name artist's move to that artist; nothing else."""

from types import SimpleNamespace

import pytest

from library_manager.models import Album, Artist, ContributingArtist, Song
from library_manager.namesake_split import apply_split, plan_splits

OURS, THEIRS = "UC-ours", "UC-theirs"
TRACKS = [("One", 200000), ("Two", 180000), ("Three", 240000)]


def _release(browse_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(youtube_id=browse_id, name=name)


class FakeProvider:
    def __init__(self, discographies, tracklists):
        self.discographies = discographies
        self.tracklists = tracklists

    def get_artist_albums(self, channel, limit=200):
        return self.discographies.get(channel, [])

    def get_album_with_tracks(self, browse_id):
        tracks = [
            SimpleNamespace(name=n, duration_ms=ms)
            for n, ms in self.tracklists[browse_id]
        ]
        return None, tracks


def _artist() -> Artist:
    return Artist.objects.create(
        name="Brian Davis",
        youtube_id=OURS,
        ytmusic_link_candidates=[
            {"channel_id": OURS, "name": "Brian Davis", "shared": 5},
            {"channel_id": THEIRS, "name": "Brian Davis", "shared": 3},
        ],
    )


def _album(artist: Artist, name="Their Record", **kw) -> Album:
    kw.setdefault("deezer_id", 900 + Album.objects.count())
    album = Album.objects.create(name=name, artist=artist, wanted=True, **kw)
    for title, ms in TRACKS:
        song = Song.objects.create(
            name=title,
            primary_artist=artist,
            album=album,
            deezer_id=abs(hash((name, title))) % 10**9,
            source_duration_ms=ms,
        )
        ContributingArtist.objects.create(song=song, artist=artist)
    return album


def _provider(theirs_tracks=TRACKS, ours=()):
    return FakeProvider(
        {
            OURS: [_release(b, n) for b, n in ours],
            THEIRS: [_release("MPREb_t", "Their Record")],
        },
        {"MPREb_t": theirs_tracks, **{b: TRACKS for b, _ in ours}},
    )


@pytest.mark.unit
class TestPlan:
    def test_tracklist_on_namesake_channel_only_is_planned(self) -> None:
        artist = _artist()
        album = _album(artist)

        plans = plan_splits(artist, _provider())

        assert [(p.album.id, p.channel_id) for p in plans] == [(album.id, THEIRS)]

    def test_title_match_without_tracklist_agreement_is_not(self) -> None:
        artist = _artist()
        _album(artist)
        other = [("Alpha", 1000), ("Beta", 2000), ("Gamma", 3000)]

        assert plan_splits(artist, _provider(theirs_tracks=other)) == []

    def test_album_also_titled_on_our_channel_is_not(self) -> None:
        artist = _artist()
        _album(artist)

        provider = _provider(ours=[("MPREb_o", "Their Record (Deluxe)")])

        assert plan_splits(artist, provider) == []

    def test_spotify_album_is_ours(self) -> None:
        artist = _artist()
        _album(artist, spotify_gid="sp1")

        assert plan_splits(artist, _provider()) == []

    def test_album_with_release_id_is_ours(self) -> None:
        artist = _artist()
        _album(artist, youtube_id="MPREb_x")

        assert plan_splits(artist, _provider()) == []

    def test_matching_two_namesakes_is_not_certain(self) -> None:
        artist = _artist()
        artist.ytmusic_link_candidates.append(
            {"channel_id": "UC-third", "name": "Brian Davis", "shared": 1}
        )
        artist.save()
        _album(artist)
        provider = _provider()
        provider.discographies["UC-third"] = [_release("MPREb_3", "Their Record")]
        provider.tracklists["MPREb_3"] = TRACKS

        assert plan_splits(artist, provider) == []

    def test_unlinked_artist_is_skipped(self) -> None:
        artist = _artist()
        artist.youtube_id = None
        artist.deezer_id = 77
        artist.save()
        _album(artist)

        assert plan_splits(artist, _provider()) == []


@pytest.mark.unit
class TestApply:
    def test_moves_album_songs_and_credits_to_new_untracked_artist(self) -> None:
        artist = _artist()
        album = _album(artist)
        (plan,) = plan_splits(artist, _provider())

        apply_split(plan)

        album.refresh_from_db()
        namesake = album.artist
        assert namesake.id != artist.id
        assert namesake.youtube_id == THEIRS
        assert namesake.name == "Brian Davis"
        assert album.youtube_id == "MPREb_t"
        assert not album.wanted
        assert not Song.objects.filter(album=album, primary_artist=artist).exists()
        assert not ContributingArtist.objects.filter(
            song__album=album, artist=artist
        ).exists()
        assert (
            ContributingArtist.objects.filter(
                song__album=album, artist=namesake
            ).count()
            == 3
        )

    def test_duplicate_local_copy_moves_without_the_taken_release_id(self) -> None:
        artist = _artist()
        first = _album(artist)
        second = _album(artist)
        plans = plan_splits(artist, _provider())

        for plan in plans:
            apply_split(plan)

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.artist_id == second.artist_id != artist.id
        assert {first.youtube_id, second.youtube_id} == {"MPREb_t", None}

    def test_reuses_existing_holder_of_the_channel(self) -> None:
        artist = _artist()
        album = _album(artist)
        holder = Artist.objects.create(name="Brian Davis", youtube_id=THEIRS)
        (plan,) = plan_splits(artist, _provider())

        apply_split(plan)

        album.refresh_from_db()
        assert album.artist_id == holder.id
