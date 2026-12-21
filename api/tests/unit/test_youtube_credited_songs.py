"""YouTube-anchored artist credits.

A metadata source that has no Deezer or Spotify ids (YouTube Music) anchors a
credit by its YouTube Music channel id, which the Artist model already stores
uniquely. Songs created from such credits keep the exact track video id.
"""

import pytest

from library_manager.artist_credits import (
    create_song_with_credits,
    resolve_credit,
)
from library_manager.models import Artist, Song
from src.providers.metadata_base import ArtistCredit, TrackResult


@pytest.mark.unit
class TestYouTubeAnchoredCredits:
    def test_creates_artist_anchored_by_youtube_id(self) -> None:
        resolution = resolve_credit(
            "Armin van Buuren", youtube_id="UCAeLFBCQS7FvI8PvBrWvSBg"
        )

        assert resolution.artist is not None
        assert resolution.artist.youtube_id == "UCAeLFBCQS7FvI8PvBrWvSBg"
        assert Artist.objects.filter(name="Armin van Buuren").count() == 1

    def test_finds_existing_artist_by_youtube_id(self) -> None:
        existing = Artist.objects.create(
            name="Armin van Buuren", youtube_id="UCAeLFBCQS7FvI8PvBrWvSBg"
        )

        resolution = resolve_credit(
            "Armin van Buuren", youtube_id="UCAeLFBCQS7FvI8PvBrWvSBg"
        )

        assert resolution.artist == existing

    def test_song_created_from_youtube_credits_keeps_video_id(self) -> None:
        track = TrackResult(
            name="Intense",
            artist_name="Armin van Buuren",
            album_name="Intense",
            youtube_id="6UoNXz0Ox-g",
            duration_ms=528000,
            credits=[
                ArtistCredit(
                    name="Armin van Buuren", youtube_id="UCAeLFBCQS7FvI8PvBrWvSBg"
                ),
            ],
        )

        song = create_song_with_credits(track)

        assert song is not None
        assert song.youtube_id == "6UoNXz0Ox-g"
        assert song.primary_artist.youtube_id == "UCAeLFBCQS7FvI8PvBrWvSBg"
        assert Song.objects.filter(youtube_id="6UoNXz0Ox-g").count() == 1
