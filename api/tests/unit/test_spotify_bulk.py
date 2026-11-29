"""Focused tests for low-priority bulk Spotify wiring."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from downloader import spotify_gate as gate
from downloader.spotify_gate import (
    Priority,
    SpotifyGateDeferred,
    SpotifyGateState,
    SpotifyGateUnavailable,
)

from library_manager.spotify_budget import BulkStopped, SpotifyBudget


@pytest.fixture(autouse=True)
def clean_gate_state():
    SpotifyGateState.objects.all().delete()
    yield
    SpotifyGateState.objects.all().delete()


def test_bulk_scope_sets_priority_and_restores():
    budget = SpotifyBudget(0)
    assert gate.get_priority() is Priority.INTERACTIVE
    with budget.bulk_spotify():
        assert gate.get_priority() is Priority.BULK
    assert gate.get_priority() is Priority.INTERACTIVE


def test_bulk_deferral_becomes_bulk_stopped():
    """A shared-block deferral must stop bulk work, not become a lookup miss."""
    budget = SpotifyBudget(0)
    admission = gate.reserve(Priority.INTERACTIVE)
    gate.finish(admission, status_code=429, retry_after="120")

    with pytest.raises(BulkStopped):
        with budget.bulk_spotify():
            gate.reserve(gate.get_priority())
    assert gate.get_priority() is Priority.INTERACTIVE


def test_unavailable_gate_also_stops_bulk():
    """A broken gate must stop bulk work, not become a per-item lookup miss."""
    budget = SpotifyBudget(0)
    with pytest.raises(BulkStopped):
        with budget.bulk_spotify():
            raise SpotifyGateUnavailable("db down")


def test_bulk_stopped_is_not_a_lookup_failure():
    """The repair commands' LookupFailed handler must not swallow BulkStopped."""
    from library_manager.management.commands import repair_album_ids

    assert not issubclass(BulkStopped, repair_album_ids.LookupFailed)
    from library_manager.management.commands import repair_release_ids

    assert not issubclass(BulkStopped, repair_release_ids.LookupFailed)


def test_spotify_fetch_rethrows_bulk_stopped():
    """The repair command's broad except must re-raise BulkStopped."""
    from library_manager.management.commands.repair_album_ids import (
        Command,
        LookupFailed,
    )

    command = Command()
    command._spotify = MagicMock()
    command._spotify.album.side_effect = SpotifyGateDeferred("blocked")
    with patch.object(command._budget, "bulk_spotify", side_effect=BulkStopped("stop")):
        with pytest.raises(BulkStopped):
            command._fetch_spotify_album("gid")
    assert not isinstance(BulkStopped("stop"), LookupFailed)
