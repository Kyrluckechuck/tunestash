"""Which duration a retry treats as the song's own, and what happens on errors.

Same-ISRC Deezer tracks can be a different edit than the song's Spotify
release, so the Spotify duration (by gid) is preferred and the Deezer one is
the fallback. Synthetic fixtures only; no live provider calls.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from downloader.spotify_gate import Priority, SpotifyGateDeferred, get_priority

from library_manager.models import Artist, Song
from library_manager.tasks import maintenance
from library_manager.tasks.maintenance import (
    DownloadDeferred,
    _build_track_metadata,
    _fetch_spotify_durations,
)
from src.providers.deezer_pacer import DeezerQuotaExceeded

QUOTA = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
GID = "synthetic0gid0000000001"


def _deezer_track(duration_ms):
    track = MagicMock()
    track.album_name = "Test Album"
    track.duration_ms = duration_ms
    track.isrc = "USRC12345678"
    track.artist_name = "Test Artist"
    return track


@pytest.mark.django_db
class TestSourceDuration:
    def _song(self, **overrides):
        artist = Artist.objects.create(name="Test Artist", gid="artist-gid-duration")
        fields = {"name": "Test Song", "isrc": "USRC12345678", "deezer_id": 12345}
        fields.update(overrides)
        song = Song.objects.create(primary_artist=artist, **fields)
        return Song.objects.select_related("primary_artist", "album").get(id=song.id)

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_spotify_duration_beats_a_materially_different_deezer_edit(self, provider):
        # Same ISRC: Deezer lists the 180s edit, Spotify the 246.5s release.
        provider.return_value.get_track.return_value = _deezer_track(180_000)

        with patch.object(maintenance.logger, "warning") as warning:
            metadata = _build_track_metadata(
                self._song(gid=GID), spotify_duration_ms=246_500
            )

        assert metadata.duration_ms == 246_500
        assert "disagree" in warning.call_args.args[0]

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_agreeing_sources_do_not_warn(self, provider):
        provider.return_value.get_track.return_value = _deezer_track(247_000)

        with patch.object(maintenance.logger, "warning") as warning:
            metadata = _build_track_metadata(
                self._song(gid=GID), spotify_duration_ms=246_500
            )

        assert metadata.duration_ms == 246_500
        warning.assert_not_called()

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_deezer_duration_is_the_fallback_without_spotify(self, provider):
        provider.return_value.get_track.return_value = _deezer_track(180_000)

        assert _build_track_metadata(self._song()).duration_ms == 180_000

    def test_spotify_duration_alone_is_used_without_deezer_id(self):
        metadata = _build_track_metadata(
            self._song(deezer_id=None, gid=GID), spotify_duration_ms=246_500
        )

        assert metadata.duration_ms == 246_500

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_deezer_rate_limit_propagates(self, provider):
        provider.return_value.get_track.side_effect = DeezerQuotaExceeded(QUOTA)

        with pytest.raises(DeezerQuotaExceeded):
            _build_track_metadata(self._song())

    @patch("src.providers.deezer.DeezerMetadataProvider")
    def test_other_deezer_failures_are_logged_and_keep_spotify_duration(self, provider):
        provider.return_value.get_track.side_effect = RuntimeError("synthetic")

        with patch.object(maintenance.logger, "warning") as warning:
            metadata = _build_track_metadata(
                self._song(gid=GID), spotify_duration_ms=246_500
            )

        assert metadata.duration_ms == 246_500
        assert "Deezer" in warning.call_args.args[0]


def _spotify_client(tracks_side_effect):
    client = MagicMock()
    client.sp.tracks.side_effect = tracks_side_effect
    return client


class TestFetchSpotifyDurations:
    def _songs(self, count):
        return [SimpleNamespace(id=i, gid=f"gid{i:04d}") for i in range(count)]

    def _patched(self, client):
        return patch(
            "downloader.spotipy_tasks.PublicSpotifyClient", return_value=client
        )

    def test_batches_ids_in_fifties_and_maps_durations(self):
        def tracks(ids):
            return {
                "tracks": [
                    {"id": track_id, "duration_ms": 1000 + int(track_id[3:])}
                    for track_id in ids
                ]
            }

        client = _spotify_client(tracks)
        with self._patched(client):
            result = _fetch_spotify_durations(self._songs(120))

        assert client.sp.tracks.call_count == 3
        assert len(client.sp.tracks.call_args_list[0].args[0]) == 50
        assert result["gid0007"] == 1007
        assert len(result) == 120

    def test_skips_songs_without_gid_and_missing_tracks(self):
        songs = [SimpleNamespace(id=1, gid=None), *self._songs(2)]
        client = _spotify_client(
            lambda ids: {"tracks": [None, {"id": ids[1], "duration_ms": 5000}]}
        )
        with self._patched(client):
            assert _fetch_spotify_durations(songs) == {"gid0001": 5000}

    def test_unconfigured_client_yields_nothing(self):
        client = MagicMock(sp=None)
        with self._patched(client):
            assert _fetch_spotify_durations(self._songs(2)) == {}

    def test_non_rate_limit_error_is_logged_and_falls_back(self):
        client = _spotify_client(RuntimeError("synthetic"))
        with (
            self._patched(client),
            patch.object(maintenance.logger, "warning") as warning,
        ):
            assert _fetch_spotify_durations(self._songs(2)) == {}

        assert "Spotify" in warning.call_args.args[0]

    def test_gate_deferral_propagates(self):
        client = _spotify_client(SpotifyGateDeferred("synthetic", 30))
        with self._patched(client), pytest.raises(SpotifyGateDeferred):
            _fetch_spotify_durations(self._songs(2))

    def test_lookup_runs_as_bulk_priority_and_restores_it(self):
        seen = []

        def tracks(ids):
            seen.append(get_priority())
            return {"tracks": []}

        client = _spotify_client(tracks)
        with self._patched(client):
            _fetch_spotify_durations(self._songs(120))
        assert seen == [Priority.BULK] * 3
        assert get_priority() is Priority.INTERACTIVE

    def test_forbidden_batch_endpoint_warns_once_naming_the_fallback(self):
        error = RuntimeError("forbidden")
        error.http_status = 403  # type: ignore[attr-defined]
        client = _spotify_client(error)
        with (
            self._patched(client),
            patch.object(maintenance.logger, "warning") as warning,
        ):
            assert _fetch_spotify_durations(self._songs(120)) == {}

        # No point retrying the remaining batches against a forbidden endpoint.
        assert client.sp.tracks.call_count == 1
        assert warning.call_count == 1
        message = warning.call_args.args[0]
        assert "403" in message and "Deezer" in message

    def test_http_429_propagates(self):
        error = RuntimeError("rate limited")
        error.http_status = 429  # type: ignore[attr-defined]
        client = _spotify_client(error)
        with self._patched(client), pytest.raises(RuntimeError):
            _fetch_spotify_durations(self._songs(2))


@pytest.mark.django_db
class TestFallbackUsesSpotifyDuration:
    def _song(self):
        artist = Artist.objects.create(name="Test Artist", gid="artist-gid-fallback")
        return Song.objects.create(
            name="Test Song", primary_artist=artist, gid=GID, deezer_id=77
        )

    def test_prefetched_duration_reaches_metadata(self):
        song = self._song()
        with (
            patch(
                "library_manager.tasks.maintenance._fetch_spotify_durations",
                return_value={GID: 246_500},
            ),
            patch("library_manager.tasks.maintenance._try_resolve_to_deezer"),
            patch(
                "library_manager.tasks.maintenance._build_track_metadata",
                side_effect=RuntimeError("stop after capture"),
            ) as build,
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            with pytest.raises(RuntimeError):
                maintenance._download_deezer_songs_via_fallback([song])

        assert build.call_args.kwargs["spotify_duration_ms"] == 246_500

    def test_rate_limit_defers_and_reports_unprocessed_songs(self):
        first = self._song()
        second = Song.objects.create(
            name="Other Song", primary_artist=first.primary_artist, deezer_id=78
        )
        with (
            patch(
                "library_manager.tasks.maintenance._fetch_spotify_durations",
                return_value={},
            ),
            patch("library_manager.tasks.maintenance._try_resolve_to_deezer"),
            patch(
                "library_manager.tasks.maintenance._build_track_metadata",
                side_effect=DeezerQuotaExceeded(QUOTA),
            ),
            patch("downloader.providers.fallback.FallbackDownloader.close"),
        ):
            with pytest.raises(DownloadDeferred) as deferred:
                maintenance._download_deezer_songs_via_fallback([first, second])

        assert deferred.value.unprocessed_song_ids == [first.id, second.id]
        first.refresh_from_db()
        assert first.failed_count == 0
