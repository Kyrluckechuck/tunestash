"""Queuetip GraphQL Query type."""

import datetime

import strawberry
from asgiref.sync import sync_to_async
from strawberry.types import Info

from queuetip.models import Account, PlaylistExportTarget, SubsonicConnection
from queuetip.permissions import require_member
from src.queuetip.resolution.catalog import catalog_search as _catalog_search

from ..context import QueuetipContext
from ..duplicates import classify_playlist_duplicates
from ..errors import AuthRequiredError
from ..graphql_types import (
    AccountType,
    BulkImportJobType,
    CatalogSearchResultType,
    ContributionType,
    PlaylistExportTargetType,
    PlaylistPreviewType,
    PlaylistType,
    PublicSettingsType,
    SubsonicConnectionType,
)
from ..services.bulk_import import BulkImportService
from ..services.contribution import ContributionService
from ..services.playlist import PlaylistService


def _require_account(info: Info[QueuetipContext, None]) -> Account:
    ctx = info.context
    if ctx.account is None:
        raise AuthRequiredError("Sign in to perform this action.")
    return ctx.account


@strawberry.type
class InviteeType:
    """A row in the Queuetip signup allowlist invited by the current admin."""

    email: str
    added_at: datetime.datetime
    has_signed_up: bool
    has_verified: bool
    last_signed_in_at: datetime.datetime | None
    note: str


@strawberry.type
class Query:
    """Root query for the Queuetip public API."""

    @strawberry.field
    async def me(self, info: Info[QueuetipContext, None]) -> AccountType | None:
        """Return the currently signed-in account, or null if anonymous."""
        ctx = info.context
        if ctx.account is None:
            return None
        account = ctx.account
        from queuetip.permissions import is_queuetip_admin

        links, admin = await sync_to_async(
            lambda: (
                list(account.external_service_links.all()),
                is_queuetip_admin(account),
            )
        )()
        return AccountType.from_model(account, links=links, is_admin=admin)

    @strawberry.field
    async def my_invitees(self, info: Info[QueuetipContext, None]) -> list[InviteeType]:
        """Admin-only: emails the current admin has allowlisted.

        Empty list for non-admins (so the public client can ask unconditionally
        without a separate auth error). Includes a `hasSignedUp` flag so the UI
        can distinguish pending invites from completed signups.
        """
        from queuetip.models import AuthIdentity, QueuetipSignupAllowlist
        from queuetip.permissions import is_queuetip_admin

        account = _require_account(info)

        def _fetch() -> list[InviteeType]:
            if not is_queuetip_admin(account):
                return []
            entries = list(
                QueuetipSignupAllowlist.objects.filter(invited_by=account).order_by(
                    "-added_at"
                )
            )
            emails = [e.email for e in entries]
            # Pull both signup state (AuthIdentity exists) and verify state
            # (Account.last_signed_in_at is non-null) in a single query so
            # the resolver stays O(1) regardless of invitee count.
            identity_rows = AuthIdentity.objects.filter(
                provider=AuthIdentity.PROVIDER_MAGIC_LINK, identifier__in=emails
            ).values_list("identifier", "account__last_signed_in_at")
            last_signed_in: dict[str, datetime.datetime | None] = {}
            for ident, last in identity_rows:
                last_signed_in[ident] = last
            return [
                InviteeType(
                    email=e.email,
                    added_at=e.added_at,
                    has_signed_up=e.email in last_signed_in,
                    has_verified=last_signed_in.get(e.email) is not None,
                    last_signed_in_at=last_signed_in.get(e.email),
                    note=e.note,
                )
                for e in entries
            ]

        return await sync_to_async(_fetch)()

    @strawberry.field
    def public_settings(self) -> PublicSettingsType:
        """Frontend-visible runtime config. No auth required."""
        from src.queuetip.schema.mutation import _signup_allowlist_required

        return PublicSettingsType(
            signup_allowlist_enforced=_signup_allowlist_required(),
        )

    @strawberry.field
    async def my_playlists(
        self, info: Info[QueuetipContext, None]
    ) -> list[PlaylistType]:
        """Playlists the current account is a member of."""
        ctx = info.context
        if ctx.account is None:
            raise AuthRequiredError("Sign in to see your playlists.")
        playlists = await PlaylistService.list_for_account(ctx.account)
        result: list[PlaylistType] = []
        for p in playlists:
            members = await PlaylistService.list_memberships(p)
            result.append(PlaylistType.from_model(p, members))
        return result

    @strawberry.field
    async def playlist(
        self,
        info: Info[QueuetipContext, None],
        id: strawberry.ID,
    ) -> PlaylistType:
        """Look up a playlist by id. Caller must be a member."""
        ctx = info.context
        if ctx.account is None:
            raise AuthRequiredError("Sign in to look up a playlist by id.")
        playlist = await PlaylistService.get_by_id(int(id))
        await sync_to_async(require_member)(ctx.account, playlist)
        members = await PlaylistService.list_memberships(playlist)
        return PlaylistType.from_model(playlist, members)

    @strawberry.field
    async def playlist_by_invite_token(
        self,
        invite_token: str,
    ) -> PlaylistPreviewType:
        """Look up a playlist preview by invite token. Anonymous-OK.

        Returns only public metadata and members — no engine_settings.
        This is the "preview before joining" experience for invite links.
        """
        playlist = await PlaylistService.get_by_invite_token(invite_token)
        members = await PlaylistService.list_memberships(playlist)
        return PlaylistPreviewType.from_model(playlist, members)

    @strawberry.field
    async def catalog_search(
        self, query: str, limit: int = 10
    ) -> list[CatalogSearchResultType]:
        """Catalog track search, with in-library flagging. No auth required."""
        if not query.strip():
            return []
        limit = max(1, min(50, limit))
        hits = await _catalog_search(query, limit=limit)
        return [
            CatalogSearchResultType(
                deezer_id=hit.provider_id if hit.provider == "deezer" else "",
                track_id=hit.provider_id,
                source=hit.provider,
                title=hit.name,
                artist=hit.artist_name,
                isrc=getattr(hit, "isrc", None),
                in_library=hit.in_library,
            )
            for hit in hits
        ]

    @strawberry.field
    async def bulk_import_job(
        self, info: Info[QueuetipContext, None], id: strawberry.ID
    ) -> BulkImportJobType:
        """Look up a bulk-import job by id. Caller must be a playlist member."""
        account = _require_account(info)
        job = await BulkImportService.get(account, int(id))
        return BulkImportJobType.from_model(job)

    @strawberry.field
    async def playlist_contributions(
        self, info: Info[QueuetipContext, None], playlist_id: strawberry.ID
    ) -> list[ContributionType]:
        """Contributions for a playlist, ordered newest-first. Caller must be a member."""
        account = _require_account(info)
        contributions = await ContributionService.list_for_playlist(
            account, int(playlist_id)
        )
        duplicate_info = classify_playlist_duplicates(contributions)
        result = [
            ContributionType.from_model(c, list(c.votes.all())) for c in contributions
        ]
        for row in result:
            duplicate_row = duplicate_info.get(int(row.id))
            if duplicate_row is None:
                continue
            row.duplicate_kind = duplicate_row.kind
            row.duplicate_with_titles = duplicate_row.related_titles
        return result

    @strawberry.field
    async def my_subsonic_connection(
        self, info: Info[QueuetipContext, None]
    ) -> SubsonicConnectionType | None:
        """Return the current user's Subsonic connection if they've added one.
        MVP: one connection per user, so this returns at most a single row."""
        account = _require_account(info)
        conn = await sync_to_async(
            lambda: SubsonicConnection.objects.filter(account=account).first()
        )()
        return SubsonicConnectionType.from_model(conn) if conn else None

    @strawberry.field
    async def my_playlist_sync_targets(
        self, info: Info[QueuetipContext, None], playlist_id: strawberry.ID
    ) -> list[PlaylistExportTargetType]:
        """Return the caller's export targets for this playlist (Spotify,
        Subsonic, future). One row per destination type at most."""
        account = _require_account(info)

        def _load() -> list[PlaylistExportTargetType]:
            from library_manager.models import TaskHistory

            from ..export_queue import export_sync_task_id

            targets = list(
                PlaylistExportTarget.objects.filter(
                    account=account, playlist_id=int(playlist_id)
                ).select_related("spotify_link", "subsonic_connection")
            )
            task_ids = {export_sync_task_id(target.id): target.id for target in targets}
            active_task_ids = set(
                TaskHistory.objects.filter(
                    task_id__in=task_ids,
                    status__in=TaskHistory.ACTIVE_STATUSES,
                ).values_list("task_id", flat=True)
            )
            active_target_ids = {
                task_ids[task_id] for task_id in active_task_ids if task_id in task_ids
            }
            return [
                PlaylistExportTargetType.from_model(
                    target, sync_queued=target.id in active_target_ids
                )
                for target in targets
            ]

        return await sync_to_async(_load)()
