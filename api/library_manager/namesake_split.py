"""Move albums that provably belong to a same-name artist out of a merged row.

Deezer often merged namesakes into one artist, so a tracked artist can hold
another artist's releases. An album moves only when all of these hold:

- the artist is linked to its own YouTube Music channel;
- the album has no Spotify id (those came from the followed artist) and no
  release id (those were matched on the artist's own channel);
- no release on the artist's own channel shares or extends its title;
- its tracklist and track lengths match a release on exactly one other
  recorded same-name channel.

Anything less is left where it is.
"""

from dataclasses import dataclass
from typing import Any

from django.db import transaction

from .models import Album, Artist, ContributingArtist, Song, TrackingTier
from .release_matching import _related, match_album_release
from .tasks.core import normalize_name

_DISCOGRAPHY_LIMIT = 200


@dataclass
class SplitPlan:
    album: Album
    artist: Artist
    channel_id: str
    channel_name: str
    release_id: str


def plan_splits(artist: Artist, provider: Any) -> list[SplitPlan]:
    """Albums of ``artist`` proven to be a namesake's. ``provider`` must raise
    on failed reads, so a missing discography never looks like an absence."""
    if not artist.youtube_id:
        return []
    others = [
        c
        for c in artist.ytmusic_link_candidates or []
        if c.get("channel_id") and c["channel_id"] != artist.youtube_id
    ]
    if not others:
        return []
    albums = list(
        Album.objects.filter(artist=artist, youtube_id__isnull=True)
        .exclude(spotify_gid__isnull=False, spotify_gid__gt="")
        .order_by("id")
    )
    if not albums:
        return []
    own_titles = [
        normalize_name(r.name)
        for r in provider.get_artist_albums(artist.youtube_id, limit=_DISCOGRAPHY_LIMIT)
    ]
    albums = [
        a
        for a in albums
        if not any(_related(normalize_name(a.name), t) for t in own_titles)
    ]
    if not albums:
        return []
    discographies = {
        c["channel_id"]: provider.get_artist_albums(
            c["channel_id"], limit=_DISCOGRAPHY_LIMIT
        )
        for c in others
    }
    plans = []
    for album in albums:
        hits = []
        for candidate in others:
            release = match_album_release(
                album, discographies[candidate["channel_id"]], provider
            )
            if release:
                hits.append((candidate, release))
        if len(hits) == 1:
            candidate, release = hits[0]
            plans.append(
                SplitPlan(
                    album=album,
                    artist=artist,
                    channel_id=candidate["channel_id"],
                    channel_name=candidate.get("name") or artist.name,
                    release_id=release,
                )
            )
    return plans


@transaction.atomic
def apply_split(plan: SplitPlan) -> Artist:
    """Move the album, its songs and their credits to the channel's artist."""
    namesake = Artist.objects.filter(youtube_id=plan.channel_id).first()
    if namesake is None:
        namesake = Artist.objects.create(
            name=plan.channel_name, youtube_id=plan.channel_id
        )
    album = Album.objects.select_for_update().get(pk=plan.album.pk)
    if album.artist_id != plan.artist.id or album.youtube_id:
        return namesake
    album.artist = namesake
    # A duplicate local copy of the same release still moves, without the id.
    if not Album.objects.filter(youtube_id=plan.release_id).exists():
        album.youtube_id = plan.release_id
    if namesake.tracking_tier == TrackingTier.UNTRACKED:
        album.wanted = False
    album.save(update_fields=["artist", "youtube_id", "wanted"])
    song_ids = list(Song.objects.filter(album=album).values_list("id", flat=True))
    Song.objects.filter(id__in=song_ids, primary_artist=plan.artist).update(
        primary_artist=namesake
    )
    for credit in ContributingArtist.objects.filter(
        song_id__in=song_ids, artist=plan.artist
    ):
        if ContributingArtist.objects.filter(
            song_id=credit.song_id, artist=namesake
        ).exists():
            credit.delete()
        else:
            credit.artist = namesake
            credit.save(update_fields=["artist"])
    return namesake
