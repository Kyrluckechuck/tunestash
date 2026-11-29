"""Cancellation/claim checks must prevent any send after a lost claim."""

import asyncio
import datetime as dt
import threading
from unittest.mock import MagicMock, patch

from django.utils import timezone

import httpx
import pytest
from asgiref.sync import sync_to_async
from downloader.spotify_gate import Admission, SpotifyGateError
from tests.factories import ArtistFactory, SongFactory

from queuetip.models import (
    Account,
    Contribution,
    ExternalServiceLink,
    Playlist,
    PlaylistExportTarget,
    PlaylistMembership,
)
from src.queuetip.services.spotify_export import (
    SpotifyExportError,
    SpotifyExportService,
    _admit,
    _create_playlist,
    _enrich_songs_missing_gids,
    _request,
)

URL = "https://api.spotify.com/v1/tracks/x"


@pytest.fixture
def gate():
    admission = Admission(wait_seconds=0.0, permit_id="p")
    with (
        patch(
            "src.queuetip.services.spotify_export.spotify_gate.reserve",
            return_value=admission,
        ) as reserve,
        patch("src.queuetip.services.spotify_export.spotify_gate.finish") as finish,
    ):
        yield reserve, finish


def test_claim_lost_after_permit_prevents_request_and_releases_once(gate):
    reserve, finish = gate
    answers = iter([True, False])  # fine before reserve, lost once permit is held
    with patch("src.queuetip.services.spotify_export.httpx.get") as get:
        with pytest.raises(SpotifyExportError, match="removed|cancel"):
            _request("GET", URL, claim_check=lambda: next(answers))
    get.assert_not_called()
    assert reserve.call_count == 1
    assert finish.call_count == 1  # permit released exactly once


def test_claim_check_error_fails_closed_and_releases_permit(gate):
    """A DB error while verifying the claim must not pass optimistically."""
    reserve, finish = gate
    calls = {"n": 0}

    def flaky() -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return True
        raise RuntimeError("db unavailable")

    with patch("src.queuetip.services.spotify_export.httpx.get") as get:
        with pytest.raises(SpotifyExportError):
            _request("GET", URL, claim_check=flaky)
    get.assert_not_called()
    assert finish.call_count == 1


def test_cancel_event_during_wait_prevents_request(gate):
    reserve, finish = gate
    reserve.return_value = Admission(wait_seconds=5.0, permit_id=None)
    cancel = threading.Event()

    with (
        patch(
            "src.queuetip.spotify_admission.time.sleep",
            side_effect=lambda _s: cancel.set(),
        ),
        patch("src.queuetip.services.spotify_export.httpx.get") as get,
    ):
        with pytest.raises(SpotifyExportError, match="cancel"):
            _request("GET", URL, cancel_event=cancel)
    get.assert_not_called()
    assert reserve.call_count == 1  # no re-reserve after cancel
    finish.assert_not_called()  # a wait-only admission holds no permit


def test_wait_only_admission_never_sends(gate):
    reserve, finish = gate
    reserve.return_value = Admission(wait_seconds=1.0, permit_id=None)
    with (
        patch("src.queuetip.spotify_admission.time.sleep"),
        patch("src.queuetip.services.spotify_export.httpx.get") as get,
    ):
        with pytest.raises(SpotifyExportError, match="not admitted"):
            _request("GET", URL)
    get.assert_not_called()
    finish.assert_not_called()


def test_transport_error_releases_permit_once(gate):
    _, finish = gate
    with patch(
        "src.queuetip.services.spotify_export.httpx.get",
        side_effect=httpx.ConnectError("boom"),
    ):
        with pytest.raises(SpotifyExportError, match="ConnectError"):
            _request("GET", URL)
    assert finish.call_count == 1


def test_mutating_create_playlist_checks_claim_before_post(gate):
    with patch("src.queuetip.services.spotify_export.httpx.post") as post:
        with pytest.raises(SpotifyExportError, match="removed|cancel"):
            _create_playlist("tok", "u", "Playlist", claim_check=lambda: False)
    post.assert_not_called()


def test_admit_gate_error_fails_closed(gate):
    reserve, _ = gate
    reserve.side_effect = SpotifyGateError("unavailable")
    with pytest.raises(SpotifyExportError, match="unavailable"):
        _admit()


def _make_target(*, remote_playlist_id: str = ""):
    owner = Account.objects.create(display_name="O")
    playlist = Playlist.objects.create(name="Mix", created_by=owner)
    PlaylistMembership.objects.create(playlist=playlist, account=owner, role="owner")
    link = ExternalServiceLink.objects.create(
        account=owner,
        service="spotify",
        access_token="AT",
        refresh_token="RT",
        expires_at=timezone.now() + dt.timedelta(seconds=3600),
        scope="x",
        service_user_id="spuser",
    )
    song = SongFactory(primary_artist=ArtistFactory())
    song.gid = "G1"
    song.save()
    Contribution.objects.create(playlist=playlist, song=song, contributed_by=owner)
    target = PlaylistExportTarget.objects.create(
        account=owner,
        playlist=playlist,
        destination_type=PlaylistExportTarget.DEST_SPOTIFY,
        spotify_link=link,
        remote_playlist_id=remote_playlist_id,
    )
    return target, song


class _Roll:
    def __init__(self, ids):
        self.song_ids = ids
        self.warning_message = ""
        self.seed = 1
        self.detail = {}


async def _cancel_during_create(*, persisted: bool):
    target, song = await sync_to_async(_make_target)()
    entered = threading.Event()
    release = threading.Event()

    def slow_create(_token, _user, _name, **_kwargs):
        entered.set()
        release.wait(10)
        return "https://open.spotify.com/playlist/PL_NEW", "PL_NEW"

    with (
        patch("src.queuetip.services.spotify_export._create_playlist", slow_create),
        patch(
            "src.queuetip.services.spotify_export._validate_and_collect_uris",
            return_value=(["spotify:track:G1"], []),
        ),
        patch("src.queuetip.services.spotify_export._enrich_songs_missing_gids"),
        patch(
            "src.queuetip.services.spotify_export._remote_persisted",
            return_value=persisted,
        ),
        patch("src.queuetip.services.spotify_export._best_effort_delete_remote") as rm,
        patch(
            "src.queuetip.services.roll.roll_playlist",
            return_value=_Roll([song.id]),
        ),
    ):
        task = asyncio.ensure_future(SpotifyExportService.sync_target(target.id))
        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(None, entered.wait, 10)
        task.cancel()
        # The create request is already in flight; let it finish after the cancel.
        loop.call_later(0.1, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
    return rm


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_cancel_during_create_captures_remote_id_and_cleans_up():
    rm = await _cancel_during_create(persisted=False)
    rm.assert_called_once()
    assert rm.call_args.args[1] == "PL_NEW"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_cancel_never_deletes_a_persisted_remote():
    rm = await _cancel_during_create(persisted=True)
    rm.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_enrichment_stops_when_claim_is_lost():
    artist = await sync_to_async(ArtistFactory)()
    song = await sync_to_async(SongFactory)(primary_artist=artist)
    song.gid = ""
    await sync_to_async(song.save)()
    claim = MagicMock(return_value=False)
    with patch("src.queuetip.enrichment.enrich_song_cross_platform") as enrich:
        with pytest.raises(SpotifyExportError, match="enrichment"):
            await _enrich_songs_missing_gids([song.id], claim_check=claim)
    enrich.assert_not_called()
