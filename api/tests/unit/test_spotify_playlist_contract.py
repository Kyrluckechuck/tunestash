"""Contract tests for the core playlist parser (2026 items/item + legacy tracks/track).

These use synthetic page fixtures only; no provider calls are made.
"""

from unittest.mock import MagicMock

import pytest
from downloader.downloader import (
    SpotifyPlaylistClient,
    SpotifyPlaylistItemsUnavailable,
)


def _track(tid: str, *, local: bool = False, kind: str = "track") -> dict:
    return {
        "id": tid,
        "name": f"Track {tid}",
        "type": kind,
        "uri": f"spotify:track:{tid}",
        "is_local": local,
        "artists": [{"id": "a1", "name": "Artist"}],
        "external_ids": {"isrc": f"ISRC-{tid}"},
    }


def _current_page(entries: list[dict | None], next_url=None) -> dict:
    return {"items": entries, "next": next_url, "total": len(entries)}


def _legacy_page(entries: list[dict | None], next_url=None) -> dict:
    return {"items": entries, "next": next_url, "total": len(entries)}


def test_get_playlist_reads_current_items_item_shape():
    client = MagicMock()
    client.playlist.return_value = {
        "id": "pl",
        "snapshot_id": "s1",
        "items": _current_page([{"item": _track("t1")}]),
    }
    client.next.return_value = None

    result = SpotifyPlaylistClient(client).get_playlist("pl")

    tracks = result["tracks"]["items"]
    assert [e["track"]["id"] for e in tracks] == ["t1"]
    # Both current and legacy views are exposed for downstream consumers.
    assert [e["item"]["id"] for e in result["items"]["items"]] == ["t1"]


def test_get_playlist_reads_legacy_tracks_track_shape():
    client = MagicMock()
    client.playlist.return_value = {
        "id": "pl",
        "tracks": _legacy_page([{"track": _track("old")}]),
    }
    client.next.return_value = None

    result = SpotifyPlaylistClient(client).get_playlist("pl")

    assert [e["track"]["id"] for e in result["tracks"]["items"]] == ["old"]
    assert [e["item"]["id"] for e in result["items"]["items"]] == ["old"]


def test_get_playlist_paginates_current_shape_without_mutation_of_source():
    client = MagicMock()
    first = _current_page([{"item": _track("t1")}], next_url="n2")
    client.playlist.return_value = {"id": "pl", "items": first}
    client.next.side_effect = [
        _current_page([{"item": _track("t2")}]),
        None,
    ]

    result = SpotifyPlaylistClient(client).get_playlist("pl")

    assert [e["track"]["id"] for e in result["tracks"]["items"]] == ["t1", "t2"]
    assert first["items"][0]["item"]["id"] == "t1"  # original page not duplicated


def test_get_playlist_skips_null_local_and_episode_items():
    client = MagicMock()
    client.playlist.return_value = {
        "id": "pl",
        "items": _current_page(
            [
                None,
                {"item": None},
                {"item": _track("loc", local=True)},
                {"item": _track("ep", kind="episode")},
                {"item": _track("good")},
            ]
        ),
    }
    client.next.return_value = None

    result = SpotifyPlaylistClient(client).get_playlist("pl")

    assert [e["track"]["id"] for e in result["tracks"]["items"]] == ["good"]


def test_get_playlist_absent_items_raises_clear_error():
    """Other-user playlists omit items; never report them as an empty library."""
    client = MagicMock()
    client.playlist.return_value = {"id": "pl", "name": "Someone else's"}
    client.next.return_value = None

    with pytest.raises(SpotifyPlaylistItemsUnavailable, match="own|cannot"):
        SpotifyPlaylistClient(client).get_playlist("pl")


def test_get_playlist_both_clients_omit_items_raises_clear_error():
    oauth = MagicMock()
    public = MagicMock()
    oauth.playlist.return_value = {"id": "pl", "name": "no items"}
    public.playlist.return_value = {"id": "pl", "name": "no items"}
    oauth.next.return_value = None
    public.next.return_value = None

    with pytest.raises(SpotifyPlaylistItemsUnavailable):
        SpotifyPlaylistClient(oauth, public_client=public).get_playlist("pl")
