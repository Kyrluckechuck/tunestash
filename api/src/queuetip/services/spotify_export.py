"""Async service: push a queuetip playlist's current state to Spotify.

Lifecycle (mirrors PlaylistExportTarget's docstring):
  * One queuetip playlist → ONE Spotify playlist per (user, dest). Subsequent
    exports REPLACE the tracks of the same Spotify playlist; we never create
    a fresh playlist with a timestamped name.
  * If the user deletes the Spotify playlist, the PUT-items endpoint returns
    404 → we mark the target REMOTE_DELETED, and the user must explicitly
    re-create before pushing again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, cast

from django.utils import timezone

import httpx
from asgiref.sync import sync_to_async
from downloader import spotify_gate

from queuetip.models import (
    Account,
    ExternalServiceLink,
    Playlist,
    PlaylistExportTarget,
)

from .. import spotify_admission
from ..crypto import decrypt_token, encrypt_token
from ..errors import NotFoundError
from ..spotify_oauth import (
    SPOTIFY_API_BASE,
    SpotifyOAuthError,
    is_hard_refresh_error,
    refresh_access_token,
)

if TYPE_CHECKING:
    from queuetip.tasks import ExportGuard

logger = logging.getLogger(__name__)

TOKEN_REFRESH_LEEWAY_SECONDS = 60
TRACK_BATCH_SIZE = 100  # POST /playlists/{id}/items documents a maximum of 100.
EXPIRED_SPOTIFY_SERVICE_USER_ID = "__spotify_auth_expired__"

# Batch GET /tracks was removed in 2026 Development Mode. Validation uses
# bounded individual GET /tracks/{id} calls, cached per gid to avoid fanout.
TRACK_VALID_CACHE_MAX = 512
TRACK_VALID_CACHE_TTL_SECONDS = 3600
_track_valid_cache: dict[str, tuple[float, bool]] = {}


class SpotifyExportError(Exception):
    """Raised when the Spotify push fails (after token refresh attempts)."""


class RemotePlaylistDeletedError(SpotifyExportError):
    """Raised when Spotify returns 404 on an update — the remote playlist
    no longer exists. Per lifecycle Principle 2, automation halts and the
    user must explicitly recreate.
    """


class _AdmissionError(SpotifyExportError):
    """The shared gate refused or could not admit an export request."""


def _admit(cancel_event: Any = None, claim_check: Any = None) -> Any:
    """Return a gate admission holding a real permit, or raise sending nothing."""
    try:
        return spotify_admission.admit(cancel_event, claim_check)
    except spotify_admission.AdmissionCancelled as exc:
        raise SpotifyExportError(str(exc)) from exc
    except spotify_admission.AdmissionRefused as exc:  # fail closed
        raise _AdmissionError(str(exc)) from exc


def _finish(admission: Any, response: httpx.Response | None = None) -> None:
    """Release the permit and record any shared 429 block."""
    status_code = response.status_code if response is not None else None
    retry_after = (
        response.headers.get("Retry-After")
        if response is not None and hasattr(response, "headers")
        else None
    )
    reason = None
    if status_code == 429 and response is not None:
        try:
            reason = (response.json().get("error") or {}).get("reason")
        except (ValueError, AttributeError, TypeError):
            reason = None
    spotify_gate.finish(
        admission, status_code=status_code, retry_after=retry_after, reason=reason
    )


def _request(
    method: str,
    url: str,
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
    **kwargs: Any,
) -> httpx.Response:
    """Make one gated request; release the permit exactly once in all paths."""
    callers: dict[str, Callable[..., httpx.Response]] = {
        "GET": httpx.get,
        "POST": httpx.post,
        "PUT": httpx.put,
    }
    caller = callers.get(method)
    # _admit re-checks the claim after the permit is held, immediately before
    # the send, and releases the permit itself when it refuses.
    admission = _admit(cancel_event, claim_check)
    response: httpx.Response | None = None
    try:
        response = (
            caller(url, **kwargs)
            if caller is not None
            else httpx.request(method, url, **kwargs)
        )
    except httpx.HTTPError as exc:
        raise SpotifyExportError(
            f"Spotify request failed: {exc.__class__.__name__}"
        ) from exc
    finally:
        _finish(admission, response)
    return response


def _track_exists(
    gid: str,
    access_token: str,
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> bool | None:
    """Return True/False for a gid, or None when Spotify refuses the lookup.

    Results are cached briefly so repeated exports of the same songs do not
    fan out quota. A 404 (stale id) is not cached, so a re-added track can be
    picked up on the next export.
    """
    now = time.monotonic()
    cached = _track_valid_cache.get(gid)
    if cached and now - cached[0] < TRACK_VALID_CACHE_TTL_SECONDS:
        return cached[1]
    response = _request(
        "GET",
        f"{SPOTIFY_API_BASE}/tracks/{gid}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15.0,
        cancel_event=cancel_event,
        claim_check=claim_check,
    )
    if response.status_code == 404:
        return False
    if response.status_code != 200:
        raise SpotifyExportError(
            f"Spotify track validation failed for {gid}: HTTP {response.status_code}"
        )
    if len(_track_valid_cache) >= TRACK_VALID_CACHE_MAX:
        oldest = min(_track_valid_cache, key=lambda k: _track_valid_cache[k][0])
        _track_valid_cache.pop(oldest, None)
    _track_valid_cache[gid] = (now, True)
    return True


@dataclass
class SpotifyExportResult:
    spotify_playlist_url: str
    added_count: int
    skipped_count: int
    skipped_titles: list[str] = field(default_factory=list)
    # True when this call created a new Spotify playlist; False when we
    # updated an existing one (which is the normal case after the first export).
    created_new: bool = False


class SpotifyExportService:
    """Stateless namespace for pushing a queuetip playlist's state to Spotify."""

    @staticmethod
    async def sync_target(
        target_id: int, guard: "ExportGuard | None" = None
    ) -> "SpotifyExportResult":
        """Roll the playlist's current contributions and push them to Spotify.

        The "reshuffle & push" action for a Spotify target: runs the selection
        engine fresh over the playlist's contributions, bridges any songs
        missing a Spotify gid (ISRC → Spotify), then creates the Spotify
        playlist on the first push or replaces its tracks on subsequent ones
        (one queuetip playlist ↔ one Spotify playlist). Updates the target's
        last-sync status fields. Raises RemotePlaylistDeletedError if the user
        deleted the Spotify playlist — automation halts until they recreate.
        """
        target = await sync_to_async(
            lambda: PlaylistExportTarget.objects.select_related(
                "playlist", "spotify_link", "account"
            ).get(id=target_id, destination_type=PlaylistExportTarget.DEST_SPOTIFY)
        )()

        if target.last_sync_status == PlaylistExportTarget.STATUS_REMOTE_DELETED:
            raise RemotePlaylistDeletedError(
                "Spotify playlist was deleted. Click 'Recreate on Spotify' "
                "to start over."
            )

        link = cast(ExternalServiceLink, target.spotify_link)
        if link is None:
            raise NotFoundError(
                "Spotify is not linked. Connect Spotify in settings first."
            )

        playlist = cast(Playlist, target.playlist)
        # guard.stop is the same threading.Event the heartbeat uses; setting it
        # on asyncio cancellation lets synchronous worker threads observe the
        # cancel before they send anything to Spotify.
        cancel_event = guard.stop if guard is not None else threading.Event()

        def _claim_ok() -> bool:
            if cancel_event.is_set():
                return False
            if guard is not None:
                return bool(guard.is_active())
            return bool(PlaylistExportTarget.objects.filter(pk=target.pk).exists())

        def _remote_args() -> dict[str, Any]:
            return {"cancel_event": cancel_event, "claim_check": _claim_ok}

        access_token = await _ensure_fresh_token(link)

        # Sync steps run as futures so a cancelled export can wait for a step
        # already in a worker thread (e.g. a create that was already sent)
        # instead of losing its result and orphaning the remote.
        inflight: set["asyncio.Future[Any]"] = set()

        def _spawn(fn: Any, *args: Any, **kwargs: Any) -> "asyncio.Future[Any]":
            fut = asyncio.ensure_future(sync_to_async(fn)(*args, **kwargs))
            inflight.add(fut)
            fut.add_done_callback(inflight.discard)
            return fut

        try:
            # Roll the selection engine over the playlist's current contributions
            # — each push is a fresh random curation (queuetip's core mechanic).
            # We push the rolled subset, not every contribution.
            from .roll import roll_playlist

            roll = await sync_to_async(roll_playlist)(
                playlist,
                account=cast(Account, target.account),
                exclude_my_downvotes=target.exclude_my_downvotes,
                min_score_threshold=target.min_score_threshold,
                target_size_override=target.target_size_override,
                unique_versions_only=target.unique_versions_only,
            )

            # Enrich the rolled songs missing a gid (ISRC → Spotify bridge),
            # fenced by the same cancel/claim token as the later remote calls.
            await _enrich_songs_missing_gids(roll.song_ids, **_remote_args())

            candidates, skipped_titles = await sync_to_async(_collect_song_candidates)(
                roll.song_ids
            )
            valid_uris, stale_titles = await asyncio.shield(
                _spawn(
                    _validate_and_collect_uris,
                    access_token,
                    candidates,
                    **_remote_args(),
                )
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        skipped_titles.extend(stale_titles)

        async def _write(fields: dict[str, Any]) -> bool:
            if guard is not None:
                return bool(await asyncio.shield(_spawn(guard.write_target, **fields)))
            return bool(
                await asyncio.shield(
                    _spawn(
                        lambda: PlaylistExportTarget.objects.filter(
                            pk=target.pk
                        ).update(**fields)
                    )
                )
            )

        async def _active() -> bool:
            if guard is not None:
                return bool(await sync_to_async(guard.is_active)())
            return await sync_to_async(
                lambda: PlaylistExportTarget.objects.filter(pk=target.pk).exists()
            )()

        created_playlist_id: str | None = None
        created_new = False
        cleaned_up = False
        persisted = False

        async def _cleanup() -> None:
            nonlocal cleaned_up
            if not created_playlist_id or cleaned_up:
                return
            if guard is not None:
                safe = await sync_to_async(guard.should_cleanup_created_remote)(
                    persisted=persisted
                )
            else:
                # Legacy direct call: only a never-persisted remote is safe.
                safe = not persisted
            if not safe:
                return
            cleaned_up = True
            await sync_to_async(_best_effort_delete_remote)(
                access_token, created_playlist_id
            )

        create_fut: "asyncio.Future[Any] | None" = None

        async def _settle_after_cancel() -> None:
            """Wait out in-flight steps, then best-effort clean up a remote this
            attempt created. A remote already persisted on the target (possibly
            adopted by a newer generation) is never deleted."""
            nonlocal created_playlist_id, persisted
            pending = [f for f in inflight if not f.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if (
                created_playlist_id is None
                and create_fut is not None
                and create_fut.done()
                and not create_fut.cancelled()
                and create_fut.exception() is None
            ):
                created_playlist_id = create_fut.result()[1]
            if not created_playlist_id:
                return
            try:
                persisted = await sync_to_async(_remote_persisted)(
                    target.pk, created_playlist_id
                )
                await _cleanup()
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("[EXPORT] Cancel cleanup skipped: %s", exc)

        try:
            if not await _active():
                raise SpotifyExportError("Sync target was removed.")
            if target.remote_playlist_id:
                playlist_url = await asyncio.shield(
                    _spawn(
                        _replace_tracks,
                        access_token,
                        target.remote_playlist_id,
                        valid_uris,
                        **_remote_args(),
                    )
                )
            else:
                create_fut = _spawn(
                    _create_playlist,
                    access_token,
                    link.service_user_id,
                    playlist.name,
                    **_remote_args(),
                )
                playlist_url, created_playlist_id = await asyncio.shield(create_fut)
                # Persist before adding tracks: a later failure must retry this
                # playlist, not create a second remote.
                if not await _write({"remote_playlist_id": created_playlist_id}):
                    await _cleanup()
                    raise SpotifyExportError("Sync target was removed.")
                target.remote_playlist_id = created_playlist_id
                persisted = True
                await asyncio.shield(
                    _spawn(
                        _add_tracks_in_batches,
                        access_token,
                        created_playlist_id,
                        valid_uris,
                        **_remote_args(),
                    )
                )
                created_new = True
            # Re-fence after remote mutation before any final persistence.
            if not await _active():
                await _cleanup()
                raise SpotifyExportError("Sync target was removed.")
        except asyncio.CancelledError:
            # Stop any in-flight sync helper before it can send, then settle
            # (capture a just-created remote, clean up) before propagating.
            cancel_event.set()
            await asyncio.shield(_settle_after_cancel())
            raise
        except RemotePlaylistDeletedError:
            await sync_to_async(_mark_remote_deleted)(target, guard)
            raise
        except SpotifyExportError:
            if created_playlist_id and (
                guard is None or not await sync_to_async(guard.is_active)()
            ):
                await _cleanup()
            raise

        recorded = await sync_to_async(_record_success)(
            target,
            matched_count=len(valid_uris),
            total_count=len(valid_uris) + len(skipped_titles),
            unmatched=skipped_titles,
            guard=guard,
        )
        if recorded is False:
            await _cleanup()
            raise SpotifyExportError("Sync target was removed.")

        return SpotifyExportResult(
            spotify_playlist_url=playlist_url,
            added_count=len(valid_uris),
            skipped_count=len(skipped_titles),
            skipped_titles=skipped_titles,
            created_new=created_new,
        )


# ── Helpers (sync — wrapped by callers as needed) ────────────────────────────


def _remote_persisted(target_pk: int, remote_id: str) -> bool:
    """True when the target row currently records this remote playlist."""
    return PlaylistExportTarget.objects.filter(
        pk=target_pk, remote_playlist_id=remote_id
    ).exists()


async def _enrich_songs_missing_gids(
    song_ids: list[int],
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> None:
    """Enrich the given songs' missing gids before pushing (ISRC → Spotify).
    Operates on a rolled selection's song ids rather than a snapshot.

    The cancel/claim fence is checked before every song, outside the
    per-song error swallowing, so a lost claim stops further provider work."""
    from library_manager.models import Song as SongModel
    from src.queuetip.enrichment import enrich_song_cross_platform

    songs = await sync_to_async(
        lambda: list(SongModel.objects.filter(id__in=song_ids))
    )()
    for song in songs:
        if not (song.gid or "").strip():
            if await sync_to_async(spotify_admission.cancelled)(
                cancel_event, claim_check
            ):
                raise SpotifyExportError(
                    "Sync target was cancelled or removed during enrichment"
                )
            try:
                await sync_to_async(enrich_song_cross_platform)(song)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning(
                    "[EXPORT] Enrichment failed for song %s: %s", song.id, exc
                )


def _collect_song_candidates(
    song_ids: list[int],
) -> tuple[list[tuple[int, str, str]], list[str]]:
    """Build (song_id, gid, label) for a rolled selection's songs; songs
    without a gid (after enrichment) go to skipped. Preserves roll order."""
    from library_manager.models import Artist
    from library_manager.models import Song as SongModel

    candidates: list[tuple[int, str, str]] = []
    skipped: list[str] = []
    order = {sid: i for i, sid in enumerate(song_ids)}
    songs = sorted(
        SongModel.objects.filter(id__in=song_ids).select_related("primary_artist"),
        key=lambda s: order.get(s.id, 0),
    )
    for song in songs:
        gid = (song.gid or "").strip()
        artist = cast(Artist, song.primary_artist).name
        label = f"{artist} — {song.name}".strip(" —")
        if not gid:
            skipped.append(label)
            continue
        candidates.append((song.id, gid, label))
    return candidates, skipped


def _validate_and_collect_uris(
    access_token: str,
    candidates: list[tuple[int, str, str]],
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> tuple[list[str], list[str]]:
    """Validate gids with bounded individual lookups (batch GET /tracks is gone).

    A 404 means a stale id; any other non-200 response is an error, never a
    silent "valid" or "stale" decision that could wipe a playlist.
    """
    valid_uris: list[str] = []
    stale_titles: list[str] = []

    for _, gid, label in candidates:
        exists = _track_exists(
            gid, access_token, cancel_event=cancel_event, claim_check=claim_check
        )
        if exists is None:
            raise SpotifyExportError(f"Spotify could not validate track {gid}")
        if exists:
            valid_uris.append(f"spotify:track:{gid}")
        else:
            stale_titles.append(label)
            logger.debug("[EXPORT] Stale gid dropped: %s", gid)

    return valid_uris, stale_titles


async def _ensure_fresh_token(link: ExternalServiceLink) -> str:
    """Refresh the access token if it's near expiry. Returns the current token."""
    if not link.refresh_token:
        raise SpotifyExportError(
            "Could not refresh Spotify access. Please re-link Spotify."
        )
    if link.expires_at > timezone.now() + dt.timedelta(
        seconds=TOKEN_REFRESH_LEEWAY_SECONDS
    ):
        return decrypt_token(link.access_token)

    def _refresh_and_save() -> str:
        try:
            tokens = refresh_access_token(decrypt_token(link.refresh_token))
        except SpotifyOAuthError as exc:
            if is_hard_refresh_error(exc):
                _discard_expired_spotify_link(link, str(exc))
            raise SpotifyExportError(
                f"Could not refresh Spotify access. Please re-link Spotify. ({exc})"
            ) from exc
        access_token = str(tokens["access_token"])
        link.access_token = encrypt_token(access_token)
        if "refresh_token" in tokens:
            link.refresh_token = encrypt_token(tokens["refresh_token"])
        link.expires_at = timezone.now() + dt.timedelta(
            seconds=int(tokens["expires_in"])
        )
        link.save(update_fields=["access_token", "refresh_token", "expires_at"])
        return access_token

    return await sync_to_async(_refresh_and_save)()


def _discard_expired_spotify_link(
    link: ExternalServiceLink, error_message: str
) -> None:
    account_label = str(link.account)
    for target in PlaylistExportTarget.objects.filter(
        spotify_link=link,
        destination_type=PlaylistExportTarget.DEST_SPOTIFY,
    ):
        target.last_sync_status = PlaylistExportTarget.STATUS_FAILED
        target.last_error = (
            "Spotify authorization expired. Please re-link Spotify in settings."
        )
        target.last_synced_at = timezone.now()
        PlaylistExportTarget.objects.filter(pk=target.pk).update(
            last_sync_status=target.last_sync_status,
            last_error=target.last_error,
            last_synced_at=target.last_synced_at,
        )
    link.access_token = ""
    link.refresh_token = ""
    link.service_user_id = EXPIRED_SPOTIFY_SERVICE_USER_ID
    link.expires_at = timezone.now()
    link.save(
        update_fields=[
            "access_token",
            "refresh_token",
            "service_user_id",
            "expires_at",
        ]
    )

    from src.services.notification import NotificationService

    NotificationService().notify_queuetip_spotify_oauth_failed(
        account_label=account_label,
        error_message=error_message,
    )


def _target_write(
    target: PlaylistExportTarget, guard: "ExportGuard | None", fields: dict[str, Any]
) -> bool:
    if guard is not None:
        return bool(guard.write_target(**fields))
    return bool(PlaylistExportTarget.objects.filter(pk=target.pk).update(**fields))


def _best_effort_delete_remote(access_token: str, playlist_id: str) -> None:
    """Best-effort cleanup of a remote playlist created by this attempt."""
    try:
        response = _request(
            "DELETE",
            f"{SPOTIFY_API_BASE}/me/library",
            headers={"Authorization": f"Bearer {access_token}"},
            # Spotify reads uris only from the query string here; a JSON body is
            # rejected with 400.
            params={"uris": f"spotify:playlist:{playlist_id}"},
            timeout=15.0,
        )
        if response.status_code not in (200, 204):
            logger.warning(
                "[EXPORT] Could not remove newly created playlist %s: %s",
                playlist_id,
                response.status_code,
            )
    except Exception as exc:  # noqa: BLE001 - best effort only
        logger.warning("[EXPORT] Failed to delete remote playlist: %s", exc)


def _record_success(
    target: PlaylistExportTarget,
    *,
    matched_count: int,
    total_count: int,
    unmatched: list[str],
    guard: "ExportGuard | None" = None,
) -> bool:
    target.last_synced_at = timezone.now()
    target.last_error = ""
    target.matched_track_count = matched_count
    target.total_track_count = total_count
    target.unmatched_track_titles = unmatched
    target.last_sync_status = (
        PlaylistExportTarget.STATUS_PARTIAL
        if unmatched
        else PlaylistExportTarget.STATUS_OK
    )
    return _target_write(
        target,
        guard,
        {
            "remote_playlist_id": target.remote_playlist_id,
            "last_synced_at": target.last_synced_at,
            "last_error": target.last_error,
            "matched_track_count": target.matched_track_count,
            "total_track_count": target.total_track_count,
            "unmatched_track_titles": target.unmatched_track_titles,
            "last_sync_status": target.last_sync_status,
        },
    )


def _mark_remote_deleted(
    target: PlaylistExportTarget, guard: "ExportGuard | None" = None
) -> None:
    """User deleted the Spotify playlist out from under us. Halt automation
    and surface the state — never silently re-create (lifecycle Principle 2)."""
    target.last_sync_status = PlaylistExportTarget.STATUS_REMOTE_DELETED
    target.last_error = (
        "The Spotify playlist was deleted. Click 'Recreate on Spotify' to start over."
    )
    target.last_synced_at = timezone.now()
    _target_write(
        target,
        guard,
        {
            "last_sync_status": target.last_sync_status,
            "last_error": target.last_error,
            "last_synced_at": target.last_synced_at,
        },
    )


def _replace_tracks(
    access_token: str,
    playlist_id: str,
    uris: list[str],
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> str:
    """Replace all items on an existing Spotify playlist with the given URIs.

    PUT /playlists/{id}/items accepts up to 100 URIs atomically; larger lists
    are appended with POST /items. A 404 means the user deleted the playlist.
    """
    first_batch = uris[:TRACK_BATCH_SIZE]
    response = _request(
        "PUT",
        f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/items",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"uris": first_batch},
        timeout=15.0,
        cancel_event=cancel_event,
        claim_check=claim_check,
    )
    if response.status_code == 404:
        raise RemotePlaylistDeletedError(playlist_id)
    if response.status_code not in (200, 201):
        raise SpotifyExportError(
            f"Replacing Spotify playlist items failed: "
            f"{response.status_code} {response.text}"
        )

    # Spotify caps PUT at 100 URIs. For larger playlists, append remainder.
    if len(uris) > TRACK_BATCH_SIZE:
        _add_tracks_in_batches(
            access_token,
            playlist_id,
            uris[TRACK_BATCH_SIZE:],
            cancel_event=cancel_event,
            claim_check=claim_check,
        )

    return f"https://open.spotify.com/playlist/{playlist_id}"


def _create_playlist(
    access_token: str,
    user_id: str,
    name: str,
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> tuple[str, str]:
    """Create a playlist for the current user (POST /me/playlists).

    `user_id` is retained in the signature for callers; the removed
    POST /users/{user_id}/playlists endpoint is never used.
    """
    del user_id
    response = _request(
        "POST",
        f"{SPOTIFY_API_BASE}/me/playlists",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"name": name, "public": False, "description": "Created by Queuetip"},
        timeout=15.0,
        cancel_event=cancel_event,
        claim_check=claim_check,
    )
    if response.status_code not in (200, 201):
        raise SpotifyExportError(
            f"Creating Spotify playlist failed: {response.status_code} {response.text}"
        )
    payload = response.json()
    playlist_id = payload["id"]
    playlist_url = payload.get("external_urls", {}).get(
        "spotify", f"https://open.spotify.com/playlist/{playlist_id}"
    )
    return playlist_url, playlist_id


def _add_tracks_in_batches(
    access_token: str,
    playlist_id: str,
    uris: list[str],
    *,
    cancel_event: Any = None,
    claim_check: Any = None,
) -> None:
    if not uris:
        return
    for start in range(0, len(uris), TRACK_BATCH_SIZE):
        batch = uris[start : start + TRACK_BATCH_SIZE]
        response = _request(
            "POST",
            f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/items",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={"uris": batch},
            timeout=15.0,
            cancel_event=cancel_event,
            claim_check=claim_check,
        )
        if response.status_code not in (200, 201):
            raise SpotifyExportError(
                f"Adding items to Spotify playlist failed: "
                f"{response.status_code} {response.text}"
            )
