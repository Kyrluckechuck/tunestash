# mypy: disable-error-code=attr-defined
# mypy: disable-error-code=arg-type
"""Repair Artist.deezer_id values whose Deezer page is empty or gone.

An artist row can carry a stale Deezer id (a deleted or duplicate page) while the
artist's real page lives under another id. A candidate is a stored id whose page
has no albums and no top tracks, or that Deezer reports as unknown.

A replacement is accepted only on evidence, never on a name match or on album
membership. Songs linked to the artist (as primary artist or contributor) are
grouped into *recording components*: rows that share any ISRC or alternate ISRC
(transitively), Deezer track id, Spotify gid, YouTube id or file are one
recording. The candidate must credit its own Deezer artist id (primary artist or
a main/featured contributor) on tracks whose ISRCs fall in at least two distinct
components, and those tracks must carry at least two distinct ISRCs. An album
listed on the candidate's page vouches for nothing by itself; a matching track
without that explicit credit is recorded but not counted. Missing credit data
fails closed as ``no_evidence``.

If another Artist row already holds the replacement id the result is a *merge
candidate*, reported and never merged here. Ambiguous or missing evidence is
reported only.

Dry-run by default. ``--apply`` requires a new ``--audit-file`` (mode 0600). Each
artist's full plan (artist identity pre-image, evidence song pre-images and the
checked candidate tracks) is fsynced before its write. Under the row locks the
apply step re-reads and compares that pre-image and re-evaluates the evidence
from the snapshot, with no provider call inside a transaction; a change skips the
artist and never guesses. The write is ``UPDATE ... WHERE deezer_id = <stale>``
and only ``deezer_id`` changes. A ``plan`` without a ``complete`` record is
outcome-unknown and is simply re-planned on the next run (the stale id no longer
matches if it was applied). Deezer is the only provider called.
"""

from __future__ import annotations

import itertools
import json
import os
import stat
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Exists, OuterRef, Q

from library_manager.artist_credits import normalize_artist_name
from library_manager.models import Artist, ContributingArtist, Song

PAGE_OK = "ok"
PAGE_EMPTY = "empty"
PAGE_MISSING = "missing"

FIX = "fix"
APPLIED = "applied"
MERGE_CANDIDATE = "merge_candidate"
NO_EVIDENCE = "no_evidence"
AMBIGUOUS = "ambiguous_replacements"
NO_REPLACEMENT = "no_replacement_found"
LOOKUP_FAILED = "skip_lookup_failed"
SKIP_CHANGED = "skip_changed_concurrently"
SKIP_EVIDENCE_CHANGED = "skip_evidence_changed"
SKIP_HELD = "skip_id_taken"
STOPPED_QUOTA = "stopped_quota_exhausted"
STOPPED_FORBIDDEN = "stopped_forbidden"
STOPPED_BREAKER = "stopped_circuit_breaker"
SKIP_LOCKED = "skip_lock_unavailable"
GRAPH_TOO_LARGE = "graph_too_large"
# Outcomes that need a re-plan: the cursor never passes them and --retry-failed
# selects them.
RETRYABLE_OUTCOMES = frozenset({SKIP_LOCKED, SKIP_CHANGED, SKIP_EVIDENCE_CHANGED})
# Apply locks every song linked to the artist; beyond this the lock set is not
# a safe, bounded snapshot, so the artist is reported and never applied.
MAX_GRAPH_SONGS = 2000
LOCK_NOT_AVAILABLE = "55P03"

REQUIRED_EVIDENCE = 2
NO_DATA_CODE = 800
QUOTA_CODE = 4
FORBIDDEN_CODE = 403
QUOTA_ATTEMPTS = 4
STATUS_FLAGGED_AUDIT = ("skip_same_name_different_id", "skip_ambiguous_artist")
TOP_TRACK_LIMIT = 50
# Top-track lists may omit ISRCs; each unknown one costs a track call.
TOP_TRACK_ISRC_LOOKUPS = 10
VALID_CREDIT_ROLES = frozenset({"main", "featured"})


class ArtistMissing(Exception):
    """Deezer has no such object (404 / error 800), a definitive negative."""


class LookupFailed(Exception):
    """A transient provider error; the artist is retried on a later run."""


class QuotaExhausted(LookupFailed):
    """Deezer kept answering "quota exceeded"; the run stops cleanly."""


class ForbiddenStop(LookupFailed):
    """Deezer answered 403; keep no traffic going, stop the run cleanly."""


@dataclass
class Component:
    """Songs that are one recording, however many rows or ISRC aliases."""

    song_ids: list[int]
    isrcs: frozenset[str]


@dataclass
class ArtistPlan:
    artist_id: int
    name: str
    tier: int
    stale_deezer_id: int
    page_state: str
    flagged: bool = False
    status: str = ""
    new_deezer_id: Optional[int] = None
    evidence_song_ids: list[int] = field(default_factory=list)
    artist_preimage: dict[str, Any] = field(default_factory=dict)
    # Every song linked to the artist (primary or contributor): the complete
    # component graph, frozen and compared again at apply time.
    graph_songs: list[dict[str, Any]] = field(default_factory=list)
    evidence_tracks: list[dict[str, Any]] = field(default_factory=list)
    holder_artist_id: Optional[int] = None
    holder: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    rerun_song_ids: list[int] = field(default_factory=list)
    detail: str = ""


@dataclass
class CreditsFlags:
    """What the credits audit recorded about artists, read once."""

    incoming_by_artist: dict[int, set[int]] = field(default_factory=dict)
    incoming_by_name: dict[str, set[int]] = field(default_factory=dict)
    skipped_by_artist: dict[int, set[int]] = field(default_factory=dict)
    skipped_by_name: dict[str, set[int]] = field(default_factory=dict)


def _error_code(exc: BaseException) -> Optional[int]:
    payload = exc.args[0] if exc.args else None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), int):
            return int(error["code"])
    return None


def _is_quota(exc: BaseException) -> bool:
    return _error_code(exc) == QUOTA_CODE


def _is_forbidden(exc: BaseException) -> bool:
    return (
        type(exc).__name__ == "DeezerForbiddenError"
        or _error_code(exc) == FORBIDDEN_CODE
    )


def _is_no_data(exc: BaseException) -> bool:
    return _error_code(exc) == NO_DATA_CODE or (
        type(exc).__name__ == "DeezerNotFoundError"
    )


def read_credits_flags(path: str) -> CreditsFlags:
    """Stream the (large, JSONL) credits audit for same-name/ambiguous skips."""
    incoming_by_artist: dict[int, set[int]] = defaultdict(set)
    incoming_by_name: dict[str, set[int]] = defaultdict(set)
    skipped_by_artist: dict[int, set[int]] = defaultdict(set)
    skipped_by_name: dict[str, set[int]] = defaultdict(set)
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if not any(f'"{status}"' in line for status in STATUS_FLAGGED_AUDIT):
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            status = record.get("status")
            song_id = record.get("song_id")
            if status == "skip_same_name_different_id":
                artist_id = record.get("old_primary_id")
                lead = record.get("lead_deezer_id")
                if artist_id and lead:
                    incoming_by_artist[int(artist_id)].add(int(lead))
                if artist_id and song_id:
                    skipped_by_artist[int(artist_id)].add(int(song_id))
            elif status == "skip_ambiguous_artist":
                names = {
                    normalize_artist_name(n)
                    for n in record.get("ambiguous_credits", [])
                }
                for credit in record.get("credits", []):
                    key = normalize_artist_name(credit.get("name") or "")
                    if key in names and credit.get("deezer_id"):
                        incoming_by_name[key].add(int(credit["deezer_id"]))
                if song_id:
                    for key in names:
                        skipped_by_name[key].add(int(song_id))
    return CreditsFlags(
        incoming_by_artist=dict(incoming_by_artist),
        incoming_by_name=dict(incoming_by_name),
        skipped_by_artist=dict(skipped_by_artist),
        skipped_by_name=dict(skipped_by_name),
    )


def build_components(rows: Iterable[dict[str, Any]]) -> list[Component]:
    """Union songs into recordings by ISRC aliases, provider ids and file.

    Only components carrying at least one ISRC can match a candidate track, so
    others are dropped after the union (they still bridge rows through shared
    provider ids or files).
    """
    parent: dict[int, int] = {}

    def find(item: int) -> int:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    owners: dict[tuple[str, Any], int] = {}
    isrcs_of: dict[int, set[str]] = {}
    for row in rows:
        song_id = int(row["id"])
        parent[song_id] = song_id
        isrcs = {
            i.strip().upper()
            for i in [row.get("isrc"), *(row.get("alternate_isrcs") or [])]
            if i and i.strip()
        }
        isrcs_of[song_id] = isrcs
        tokens: list[tuple[str, Any]] = [("isrc", i) for i in isrcs]
        for key in ("deezer_id", "gid", "youtube_id", "file_path_ref_id"):
            if row.get(key):
                tokens.append((key, row[key]))
        for token in tokens:
            other = owners.setdefault(token, song_id)
            if other != song_id:
                parent[find(song_id)] = find(other)
    groups: dict[int, list[int]] = defaultdict(list)
    for song_id in parent:
        groups[find(song_id)].append(song_id)
    out = []
    for members in groups.values():
        isrcs = set().union(*(isrcs_of[m] for m in members))
        if isrcs:
            out.append(Component(sorted(members), frozenset(isrcs)))
    return sorted(out, key=lambda c: c.song_ids[0])


def evaluate_evidence(
    components: list[Component], tracks: list[dict[str, Any]], candidate_id: int
) -> tuple[list[int], list[str]]:
    """(component indexes, candidate ISRCs) vouched for by explicit credits.

    Pure and provider-free so apply can re-run it under lock from the plan's
    checked-track snapshot. A track counts only when it credits the exact
    candidate artist id as primary or main/featured contributor.
    """
    isrc_component = {i: n for n, c in enumerate(components) for i in c.isrcs}
    matched: set[int] = set()
    isrcs: set[str] = set()
    for track in tracks:
        isrc = (track.get("isrc") or "").upper()
        if isrc not in isrc_component:
            continue
        credited = any(
            int(cid) == candidate_id
            and isinstance(role, str)
            and role.strip().lower() in VALID_CREDIT_ROLES
            for cid, role in track.get("credits", [])
        )
        if credited:
            matched.add(isrc_component[isrc])
            isrcs.add(isrc)
    return sorted(matched), sorted(isrcs)


def evidence_holds(
    components: list[Component], tracks: list[dict[str, Any]], candidate_id: int
) -> bool:
    matched, isrcs = evaluate_evidence(components, tracks, candidate_id)
    return len(matched) >= REQUIRED_EVIDENCE and len(isrcs) >= REQUIRED_EVIDENCE


class Command(BaseCommand):
    help = (
        "Find artists whose stored Deezer page is empty or gone and swap in the "
        "evidenced replacement id. Dry-run by default; --apply requires a new "
        "--audit-file."
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client: Any = None
        self._sleep = 0.0
        self._calls: Counter[str] = Counter()
        self._cache: dict[str, Any] = {}
        self._flags = CreditsFlags()
        self._max_albums = 40
        self._max_credit_lookups = 40
        self._quota_wait = 15.0

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--audit-file")
        parser.add_argument(
            "--scope",
            choices=("tracked", "rest", "all"),
            default="tracked",
            help="tracked: tier>0; rest: untracked with downloaded songs or "
            "flagged by the credits audit; all: both",
        )
        parser.add_argument(
            "--artist", type=int, action="append", default=[], help="Artist pk"
        )
        parser.add_argument("--limit", type=int, default=0, help="Max artists (0=all)")
        parser.add_argument("--after-id", type=int, default=0, help="Resume point")
        parser.add_argument("--sleep", type=float, default=0.3)
        parser.add_argument("--cache-file", help="JSON cache of Deezer lookups")
        parser.add_argument(
            "--credits-audit",
            help="backfill_artist_credits audit JSONL: flags artists and "
            "supplies incoming ids and skipped songs",
        )
        parser.add_argument("--max-albums", type=int, default=40)
        parser.add_argument(
            "--max-credit-lookups",
            type=int,
            default=40,
            help="Track calls per candidate used to verify credits",
        )
        parser.add_argument(
            "--quota-wait",
            type=float,
            default=15.0,
            help="Base seconds to back off when Deezer reports quota exceeded",
        )
        parser.add_argument(
            "--max-consecutive-failures",
            type=int,
            default=5,
            help="Stop after this many transient lookup failures in a row",
        )
        parser.add_argument(
            "--max-minutes",
            type=float,
            default=0,
            help="Stop cleanly (journal and cache written) after this long",
        )
        parser.add_argument(
            "--retry-failed",
            help="Journal (audit or report JSONL) from an earlier run: re-plan only "
            "its failed artists and those planned with no recorded outcome",
        )
        parser.add_argument("--show", type=int, default=15)
        parser.add_argument("--report-file", help="Write every candidate as JSONL")
        parser.add_argument(
            "--print-song-ids",
            action="store_true",
            help="Print --song flags for songs the credits backfill skipped, "
            "for artists that were (or would be) fixed",
        )

    # -- provider access (patched in tests) ------------------------------

    def _deezer(self) -> Any:
        import deezer  # pylint: disable=import-outside-toplevel

        if self._client is None:
            self._client = deezer.Client()
        return self._client

    def _wrap(self, call: Any, *args: Any) -> Any:
        """Run one provider call, classifying failures into distinct outcomes."""
        for attempt in range(1, QUOTA_ATTEMPTS + 1):
            try:
                return call(*args)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                if _is_no_data(exc):
                    raise ArtistMissing(str(args)) from exc
                if _is_forbidden(exc):
                    raise ForbiddenStop(str(exc)) from exc
                if not _is_quota(exc):
                    raise LookupFailed(str(exc)) from exc
                if attempt == QUOTA_ATTEMPTS:
                    raise QuotaExhausted(str(exc)) from exc
                # Deezer's quota window is short; back off rather than fail.
                time.sleep(self._quota_wait * attempt)
        raise LookupFailed("unreachable")

    def _fetch_artist(self, deezer_id: int) -> int:
        """The page's album count; raises ArtistMissing for an unknown id."""
        artist = self._wrap(self._deezer().get_artist, deezer_id)
        return int(getattr(artist, "nb_album", 0) or 0)

    def _resource(self, kind: str, resource_id: int) -> Any:
        """A bare resource handle: relation calls need no parent fetch."""
        import deezer  # pylint: disable=import-outside-toplevel

        cls = {"artist": deezer.Artist, "album": deezer.Album}[kind]
        return cls(self._deezer(), {"id": resource_id, "type": kind})

    def _fetch_has_content(self, deezer_id: int) -> bool:
        def probe() -> bool:
            artist = self._resource("artist", deezer_id)
            return bool(
                list(itertools.islice(artist.get_albums(params={"limit": 1}), 1))
                or list(itertools.islice(artist.get_top(params={"limit": 1}), 1))
            )

        return bool(self._wrap(probe))

    def _search_artists(self, name: str) -> list[tuple[int, str]]:
        def search() -> list[tuple[int, str]]:
            found = itertools.islice(self._deezer().search_artists(name), 10)
            return [(int(a.id), str(a.name)) for a in found]

        return list(self._wrap(search))

    def _fetch_top(self, deezer_id: int) -> list[list[Any]]:
        """[track id, isrc or None] pairs; list payloads often omit the ISRC."""

        def top() -> list[list[Any]]:
            artist = self._resource("artist", deezer_id)
            tracks = itertools.islice(
                artist.get_top(params={"limit": TOP_TRACK_LIMIT}), TOP_TRACK_LIMIT
            )
            return [[int(t.id), t.as_dict().get("isrc")] for t in tracks]

        return list(self._wrap(top))

    def _fetch_album_ids(self, deezer_id: int) -> list[int]:
        def albums() -> list[int]:
            artist = self._resource("artist", deezer_id)
            return [
                int(a.id)
                for a in itertools.islice(
                    artist.get_albums(params={"limit": self._max_albums}),
                    self._max_albums,
                )
            ]

        return list(self._wrap(albums))

    def _fetch_album_tracks(self, album_id: int) -> list[list[Any]]:
        """[track id, isrc or None] pairs for one album's track list."""

        def tracks() -> list[list[Any]]:
            album = self._resource("album", album_id)
            return [
                [int(t.id), t.as_dict().get("isrc")]
                for t in album.get_tracks(params={"limit": 200})
            ]

        return list(self._wrap(tracks))

    def _fetch_track(self, track_id: int) -> dict[str, Any]:
        """One full track: ISRC plus its raw [artist id, role] credits.

        Roles are read from the raw Deezer payload and kept verbatim (``None``
        when absent). The shared adapter folds every non-"featured" role, such
        as composer or writer, into "main", which would let a non-performing
        credit pass the role allowlist, so it is deliberately not used here.
        """

        def fetch() -> dict[str, Any]:
            track = self._deezer().get_track(track_id)
            fields = track._fields  # avoids lazy loads for absent fields
            credits: list[list[Any]] = []
            if "artist" in fields and track.artist and track.artist.id is not None:
                credits.append([int(track.artist.id), "main"])
            if "contributors" in fields and track.contributors:
                for contributor in track.contributors:
                    role = (
                        getattr(contributor, "role", None)
                        if "role" in contributor._fields
                        else None
                    )
                    credits.append([int(contributor.id), role])
            return {
                "isrc": track.isrc if "isrc" in fields else None,
                "credits": credits,
            }

        return dict(self._wrap(fetch))

    # -- cache -----------------------------------------------------------

    def _cached(self, key: str, fetch: Any, *args: Any) -> Any:
        if key not in self._cache:
            if self._calls and self._sleep:
                time.sleep(self._sleep)
            self._calls[key.split(":", 1)[0]] += 1
            self._cache[key] = fetch(*args)
        return self._cache[key]

    def _cached_soft(self, key: str, fetch: Any, default: Any, *args: Any) -> Any:
        """Like ``_cached``, but a "no data" answer is cached as ``default``."""
        try:
            return self._cached(key, fetch, *args)
        except ArtistMissing:
            self._cache[key] = default
            return default

    def _save_cache(self, path: Optional[str]) -> None:
        if not path:
            return
        tmp = f"{path}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self._cache, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    # -- page state ------------------------------------------------------

    def _page_state(self, deezer_id: int) -> str:
        """ok / empty / missing for one artist page (LookupFailed on errors)."""
        try:
            nb_album = self._cached(
                f"artist:{deezer_id}", self._fetch_artist, deezer_id
            )
        except ArtistMissing:
            self._cache[f"artist:{deezer_id}"] = -1
            return PAGE_MISSING
        if nb_album == -1:
            return PAGE_MISSING
        if nb_album > 0:
            return PAGE_OK
        has = self._cached_soft(
            f"content:{deezer_id}", self._fetch_has_content, False, deezer_id
        )
        return PAGE_OK if has else PAGE_EMPTY

    # -- selection -------------------------------------------------------

    def _flagged_artist_ids(self) -> dict[int, set[int]]:
        """Artist pk -> incoming ids the credits audit saw for it."""
        flagged = {k: set(v) for k, v in self._flags.incoming_by_artist.items()}
        wanted = self._flags.incoming_by_name
        if wanted:
            rows = Artist.objects.filter(deezer_id__isnull=False).values_list(
                "id", "name"
            )
            for pk, name in rows.iterator():
                key = normalize_artist_name(name)
                if key in wanted:
                    flagged.setdefault(pk, set()).update(wanted[key])
        return flagged

    def _artists(self, options: dict[str, Any], flagged: dict[int, set[int]]) -> Any:
        qs = Artist.objects.filter(deezer_id__isnull=False)
        if options["artist"]:
            qs = qs.filter(pk__in=options["artist"])
        else:
            tracked = Q(tracking_tier__gt=0)
            downloaded = Exists(
                Song.objects.filter(downloaded=True, primary_artist=OuterRef("pk"))
            ) | Exists(
                ContributingArtist.objects.filter(
                    artist=OuterRef("pk"), song__downloaded=True
                )
            )
            rest = Q(tracking_tier=0) & (Q(pk__in=list(flagged)) | downloaded)
            scope = options["scope"]
            qs = qs.filter(
                tracked
                if scope == "tracked"
                else rest if scope == "rest" else tracked | rest
            )
        return qs.filter(pk__gt=options["after_id"]).order_by("pk")

    # -- local identity --------------------------------------------------

    @staticmethod
    def _song_rows(artist_pk: int) -> list[Any]:
        """Songs linked to the artist: primary or contributor."""
        query = Q(primary_artist_id=artist_pk) | Q(
            contributingartist__artist_id=artist_pk
        )
        return list(Song.objects.filter(query).distinct().order_by("pk"))

    @staticmethod
    def _contributor_song_ids(artist_pk: int) -> set[int]:
        return set(
            ContributingArtist.objects.filter(artist_id=artist_pk).values_list(
                "song_id", flat=True
            )
        )

    @staticmethod
    def _snapshot(song: Any, contributor: bool) -> dict[str, Any]:
        return {
            "id": song.pk,
            "isrc": song.isrc,
            "alternate_isrcs": sorted(song.alternate_isrcs or []),
            "gid": song.gid,
            "deezer_id": song.deezer_id,
            "youtube_id": song.youtube_id,
            "file_path_ref_id": song.file_path_ref_id,
            "primary_artist_id": song.primary_artist_id,
            "contributor": contributor,
        }

    @staticmethod
    def _rows_for_components(songs: list[Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": s.pk,
                "isrc": s.isrc,
                "alternate_isrcs": s.alternate_isrcs,
                "gid": s.gid,
                "deezer_id": s.deezer_id,
                "youtube_id": s.youtube_id,
                "file_path_ref_id": s.file_path_ref_id,
            }
            for s in songs
        ]

    def _components(self, artist_pk: int) -> list[Component]:
        return build_components(self._rows_for_components(self._song_rows(artist_pk)))

    @staticmethod
    def _artist_preimage(artist: Artist) -> dict[str, Any]:
        return {
            "name": artist.name,
            "tracking_tier": artist.tracking_tier,
            "gid": artist.gid,
            "youtube_id": artist.youtube_id,
            "deezer_id": artist.deezer_id,
            "deezer_migration_status": artist.deezer_migration_status,
        }

    # -- evidence --------------------------------------------------------

    def _gather_evidence(
        self, cand_id: int, components: list[Component]
    ) -> list[dict[str, Any]]:
        """Checked candidate tracks: ISRC in a local component, credits fetched.

        Only tracks whose ISRC matches a local recording are fetched in full, so
        credit verification stays bounded; each is recorded whether or not it
        credits the candidate (appearances are kept in the audit, not counted).
        """
        wanted = {i for c in components for i in c.isrcs}
        checked: list[dict[str, Any]] = []
        seen: set[int] = set()
        budget = {"credit": 0, "unknown": 0}

        def consider(track_id: int, isrc: Optional[str]) -> None:
            if track_id in seen:
                return
            seen.add(track_id)
            if isrc is None:
                if budget["unknown"] >= TOP_TRACK_ISRC_LOOKUPS:
                    return
                budget["unknown"] += 1
            elif isrc.upper() not in wanted:
                return
            if budget["credit"] >= self._max_credit_lookups:
                return
            budget["credit"] += 1
            track = self._cached_soft(
                f"trk2:{track_id}", self._fetch_track, None, track_id
            )
            if not track or not track.get("isrc"):
                return
            if track["isrc"].upper() in wanted:
                checked.append(
                    {
                        "track_id": track_id,
                        "isrc": track["isrc"].upper(),
                        "credits": track["credits"],
                    }
                )

        top = self._cached_soft(f"top2:{cand_id}", self._fetch_top, [], cand_id)
        for track_id, isrc in top:
            consider(track_id, isrc)
        if not evidence_holds(components, checked, cand_id):
            album_ids = self._cached_soft(
                f"albums:{cand_id}", self._fetch_album_ids, [], cand_id
            )
            for album_id in album_ids[: self._max_albums]:
                listing = self._cached_soft(
                    f"albt2:{album_id}", self._fetch_album_tracks, [], album_id
                )
                for track_id, isrc in listing:
                    consider(track_id, isrc)
                if evidence_holds(components, checked, cand_id):
                    break
        return checked

    # -- planning --------------------------------------------------------

    def _candidate_ids(
        self, artist: Artist, incoming: set[int]
    ) -> list[tuple[int, str, str]]:
        """(id, name, source): same-name search hits plus audit-seen ids."""
        pool: dict[int, tuple[str, set[str]]] = {
            i: ("", {"audit_incoming"}) for i in sorted(incoming)
        }
        key = normalize_artist_name(artist.name)
        hits = self._cached(f"search:{key}", self._search_artists, artist.name)
        for hit_id, hit_name in hits:
            if normalize_artist_name(hit_name) == key:
                sources = pool.get(int(hit_id), ("", set()))[1] | {"search"}
                pool[int(hit_id)] = (hit_name, sources)
        pool.pop(int(artist.deezer_id), None)
        return [(i, n, "+".join(sorted(s))) for i, (n, s) in pool.items()]

    def _plan_artist(self, artist: Artist, incoming: set[int], flagged: bool) -> Any:
        state = self._page_state(int(artist.deezer_id))
        if state == PAGE_OK:
            return None
        plan = ArtistPlan(
            artist_id=artist.pk,
            name=artist.name,
            tier=artist.tracking_tier,
            stale_deezer_id=int(artist.deezer_id),
            page_state=state,
            flagged=flagged,
            artist_preimage=self._artist_preimage(artist),
        )
        components = self._components(artist.pk)
        accepted: list[tuple[int, list[dict[str, Any]]]] = []
        for cand_id, cand_name, source in self._candidate_ids(artist, incoming):
            entry: dict[str, Any] = {
                "deezer_id": cand_id,
                "name": cand_name,
                "source": source,
            }
            plan.candidates.append(entry)
            entry["page_state"] = self._page_state(cand_id)
            if entry["page_state"] != PAGE_OK:
                continue
            checked = self._gather_evidence(cand_id, components)
            matched, isrcs = evaluate_evidence(components, checked, cand_id)
            entry["credited_components"] = len(matched)
            entry["credited_isrcs"] = len(isrcs)
            entry["uncredited_matches"] = sum(
                1
                for t in checked
                if evaluate_evidence(components, [t], cand_id)[0] == []
            )
            if evidence_holds(components, checked, cand_id):
                accepted.append((cand_id, checked))
        return self._decide(plan, accepted, components)

    def _decide(
        self,
        plan: ArtistPlan,
        accepted: list[tuple[int, list[dict[str, Any]]]],
        components: list[Component],
    ) -> ArtistPlan:
        if not plan.candidates:
            plan.status = NO_REPLACEMENT
        elif not accepted:
            plan.status = NO_EVIDENCE
            plan.detail = (
                f"no candidate credits itself on {REQUIRED_EVIDENCE}+ independent "
                "recordings of this artist"
            )
        elif len(accepted) > 1:
            plan.status = AMBIGUOUS
            plan.detail = f"evidence for several ids: {[a[0] for a in accepted]}"
        else:
            plan.new_deezer_id, plan.evidence_tracks = accepted[0]
            self._attach_evidence(plan, components)
            if len(plan.graph_songs) > MAX_GRAPH_SONGS:
                plan.status = GRAPH_TOO_LARGE
                plan.detail = (
                    f"{len(plan.graph_songs)} linked songs exceed the "
                    f"{MAX_GRAPH_SONGS}-row lock snapshot; report only"
                )
                return plan
            holder = (
                Artist.objects.filter(deezer_id=plan.new_deezer_id)
                .exclude(pk=plan.artist_id)
                .first()
            )
            if holder is not None:
                plan.holder_artist_id = holder.pk
                plan.holder = {"id": holder.pk, **self._artist_preimage(holder)}
                plan.status = MERGE_CANDIDATE
                plan.detail = (
                    f"artist row {holder.pk} already holds {plan.new_deezer_id}"
                )
            else:
                plan.status = FIX
        return plan

    def _attach_evidence(self, plan: ArtistPlan, components: list[Component]) -> None:
        matched, _ = evaluate_evidence(
            components, plan.evidence_tracks, int(plan.new_deezer_id)
        )
        song_ids = sorted({s for n in matched for s in components[n].song_ids})
        plan.evidence_song_ids = song_ids
        contributors = self._contributor_song_ids(plan.artist_id)
        plan.graph_songs = [
            self._snapshot(s, s.pk in contributors)
            for s in self._song_rows(plan.artist_id)
        ]

    # -- applying --------------------------------------------------------

    def _apply_plan(self, plan: ArtistPlan) -> str:
        """Revalidate the audited pre-image under lock, then swap the id.

        No provider call happens here: evidence is re-evaluated from the plan's
        checked-track snapshot against the *current* local rows. Anything that
        changed since planning skips the artist rather than guessing.

        Locks are taken song -> contributor rows -> artist, all NOWAIT. Song
        first matches ``artist_credits`` (song, then the artist its foreign keys
        reference), so that path cannot invert against this one; NOWAIT also
        means this command never waits while holding a lock, so it cannot be
        one side of a deadlock with ``resolve_artist_identity`` (artist then
        songs) either. A busy row just skips the artist for a later re-plan.
        ``FOR UPDATE`` on a song row blocks a concurrent contributor insert for
        it (the foreign-key check needs a key-share lock), the locked contributor
        rows freeze their removal, and the locked artist row blocks new links to
        the artist, so the graph compared below cannot change before commit.
        """
        try:
            with transaction.atomic():
                return self._swap_locked(plan)
        except IntegrityError:
            return SKIP_HELD
        except OperationalError as exc:
            cause = exc.__cause__
            code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
            if code != LOCK_NOT_AVAILABLE:
                raise
            return SKIP_LOCKED

    def _swap_locked(self, plan: ArtistPlan) -> str:
        """Inside the transaction: lock, revalidate, then the CAS update."""
        locked = self._lock_graph(plan)
        if locked is None:
            return SKIP_CHANGED
        row, songs, contributors = locked
        if self._artist_preimage(row) != plan.artist_preimage:
            return SKIP_CHANGED
        if not self._graph_unchanged(plan, songs, contributors):
            return SKIP_EVIDENCE_CHANGED
        holder = Artist.objects.filter(deezer_id=plan.new_deezer_id).exclude(
            pk=plan.artist_id
        )
        if holder.exists():
            return SKIP_HELD
        updated = Artist.objects.filter(
            pk=plan.artist_id, deezer_id=plan.stale_deezer_id
        ).update(deezer_id=plan.new_deezer_id)
        return APPLIED if updated == 1 else SKIP_CHANGED

    @staticmethod
    def _lock_graph(plan: ArtistPlan) -> Optional[tuple[Artist, list[Any], set[int]]]:
        """Lock (NOWAIT) the plan's songs, the artist's contributor rows, the artist."""
        ids = sorted(s["id"] for s in plan.graph_songs)
        songs = list(
            Song.objects.select_for_update(nowait=True)
            .filter(pk__in=ids)
            .order_by("pk")
        )
        # First pass: locking the existing rows freezes their update/deletion.
        list(
            ContributingArtist.objects.select_for_update(nowait=True)
            .filter(artist_id=plan.artist_id)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        row = (
            Artist.objects.select_for_update(nowait=True)
            .filter(pk=plan.artist_id)
            .first()
        )
        if row is None:
            return None
        # A link can commit between the pass above and the artist lock. The
        # artist FOR UPDATE now blocks new links (their foreign-key check needs
        # a key-share lock on it), so this fresh read is stable until commit and
        # is the only membership set the graph check may use.
        contributors = set(
            ContributingArtist.objects.filter(artist_id=plan.artist_id).values_list(
                "song_id", flat=True
            )
        )
        return row, songs, contributors

    def _graph_unchanged(
        self, plan: ArtistPlan, songs: list[Any], contributors: set[int]
    ) -> bool:
        """Complete graph equality, then the evidence from the locked rows."""
        current = [self._snapshot(s, s.pk in contributors) for s in songs]
        if current != sorted(plan.graph_songs, key=lambda s: s["id"]):
            return False
        # Membership recheck: nothing new may be linked, nothing may be gone.
        linked_now = contributors | set(
            Song.objects.filter(primary_artist_id=plan.artist_id).values_list(
                "pk", flat=True
            )
        )
        if linked_now != {s["id"] for s in plan.graph_songs}:
            return False
        components = build_components(self._rows_for_components(songs))
        return evidence_holds(components, plan.evidence_tracks, int(plan.new_deezer_id))

    @staticmethod
    def _write_and_sync(handle: Any, record: dict[str, Any]) -> None:
        handle.write(json.dumps(record, cls=DjangoJSONEncoder) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    @staticmethod
    def _open_private(path: str, header: Optional[dict[str, Any]] = None) -> Any:
        target = Path(path)
        if target.exists():
            raise CommandError(f"file already exists: {target}")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
        if header is not None:
            Command._write_and_sync(handle, header)
        return handle

    # -- entry point -----------------------------------------------------

    def _rerun_songs(self, plan: ArtistPlan, flags: CreditsFlags) -> list[int]:
        if flags.skipped_by_artist or flags.skipped_by_name:
            ids = set(flags.skipped_by_artist.get(plan.artist_id, ()))
            ids |= flags.skipped_by_name.get(normalize_artist_name(plan.name), set())
            return sorted(ids)
        return sorted(
            Song.objects.filter(
                primary_artist_id=plan.artist_id, deezer_id__isnull=False
            ).values_list("pk", flat=True)
        )

    def _journal(self, handles: Iterable[Any], record: dict[str, Any]) -> None:
        """Write one record to every journal, even if an earlier one fails."""
        first_error: Optional[Exception] = None
        for handle in handles:
            if handle is None:
                continue
            try:
                self._write_and_sync(handle, record)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                first_error = first_error or exc
        if first_error is not None:
            raise first_error

    def _save_cache_logged(self, path: Optional[str]) -> Optional[str]:
        """Persist the cache; a failure is logged and returned, never raised."""
        try:
            self._save_cache(path)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.stderr.write(f"cache save failed: {exc!r}")
            return repr(exc)
        return None

    def _finish(
        self,
        options: dict[str, Any],
        journals: Iterable[Any],
        stop_reason: str,
        last_id: int,
        examined: int,
        counts: Counter[str],
    ) -> None:
        """Always journal the end record, whatever happened to the cache.

        Runs from ``finally``: a failure here is logged when an exception is
        already propagating (so the original one is never replaced) and raised
        otherwise.
        """
        propagating = sys.exc_info()[1]
        cache_error = self._save_cache_logged(options["cache_file"])
        try:
            self._journal(
                journals,
                {
                    "record": "end",
                    "reason": stop_reason,
                    "resume_after_id": last_id,
                    "examined": examined,
                    "counts": dict(counts),
                    "cache_error": cache_error,
                },
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.stderr.write(f"end journal failed: {exc!r}")
            if propagating is None:
                raise
        finally:
            for handle in journals:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError as exc:
                        self.stderr.write(f"journal close failed: {exc!r}")
            self.stdout.write(f"resume with --after-id {last_id} ({stop_reason})")

    @staticmethod
    def _retry_ids(path: str) -> set[int]:
        """Artists a journal left unresolved: failed, or planned with no outcome."""
        failed: set[int] = set()
        planned: set[int] = set()
        completed: set[int] = set()
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind, artist_id = record.get("record"), record.get("artist_id")
            if not isinstance(artist_id, int):
                continue
            if kind == "failed":
                failed.add(artist_id)
            elif kind == "plan":
                planned.add(artist_id)
            elif kind == "complete" and record.get("outcome") not in RETRYABLE_OUTCOMES:
                completed.add(artist_id)
        return failed | (planned - completed)

    def handle(  # pylint: disable=too-many-statements
        self, *args: Any, **options: Any
    ) -> None:
        apply = options["apply"]
        audit_file = options["audit_file"]
        if apply and not audit_file:
            raise CommandError("--apply requires --audit-file")
        if not apply and audit_file:
            raise CommandError("--audit-file only applies with --apply")

        self._sleep = options["sleep"]
        self._max_albums = options["max_albums"]
        self._max_credit_lookups = options["max_credit_lookups"]
        self._quota_wait = options["quota_wait"]
        deadline = (
            time.monotonic() + options["max_minutes"] * 60
            if options["max_minutes"]
            else None
        )
        self._calls = Counter()
        self._cache = {}
        if options["cache_file"] and Path(options["cache_file"]).exists():
            self._cache = json.loads(Path(options["cache_file"]).read_text("utf-8"))
        self._flags = (
            read_credits_flags(options["credits_audit"])
            if options["credits_audit"]
            else CreditsFlags()
        )
        flagged = self._flagged_artist_ids()

        audit = (
            self._open_private(
                audit_file,
                {"record": "header", "command": "repair_stale_artist_ids"},
            )
            if apply
            else None
        )
        report = (
            self._open_private(options["report_file"])
            if options["report_file"]
            else None
        )
        journals = (audit, report)
        self.stdout.write(
            "APPLY" if apply else "DRY RUN — no changes made, no audit file written"
        )
        counts: Counter[str] = Counter()
        examples: dict[str, list[ArtistPlan]] = defaultdict(list)
        fixed: list[ArtistPlan] = []
        examined = 0
        last_id = options["after_id"]
        # Only a terminal, persisted outcome moves the cursor; an exception
        # leaves it (and this reason) exactly as they were.
        stop_reason = "exception"
        try:
            if options["retry_failed"]:
                queryset = Artist.objects.filter(
                    deezer_id__isnull=False,
                    pk__in=self._retry_ids(options["retry_failed"]),
                ).order_by("pk")
            else:
                queryset = self._artists(options, flagged)
            if options["limit"]:
                queryset = queryset[: options["limit"]]
            blocked = False
            consecutive_failures = 0
            for artist in queryset.iterator():
                if deadline is not None and time.monotonic() > deadline:
                    stop_reason = "deadline"
                    break
                examined += 1
                try:
                    plan = self._plan_artist(
                        artist, flagged.get(artist.pk, set()), artist.pk in flagged
                    )
                except (QuotaExhausted, ForbiddenStop) as exc:
                    outcome = (
                        STOPPED_QUOTA
                        if isinstance(exc, QuotaExhausted)
                        else STOPPED_FORBIDDEN
                    )
                    counts[outcome] += 1
                    stop_reason = outcome
                    self._journal(
                        journals,
                        {
                            "record": "failed",
                            "artist_id": artist.pk,
                            "outcome": outcome,
                        },
                    )
                    self.stdout.write(f"stopping: {outcome} ({exc})")
                    break
                except LookupFailed as exc:
                    counts[LOOKUP_FAILED] += 1
                    blocked = True
                    consecutive_failures += 1
                    self._journal(
                        journals,
                        {
                            "record": "failed",
                            "artist_id": artist.pk,
                            "outcome": LOOKUP_FAILED,
                            "detail": str(exc)[:200],
                        },
                    )
                    self.stdout.write(f"  artist {artist.pk}: lookup failed: {exc}")
                    if consecutive_failures >= options["max_consecutive_failures"]:
                        counts[STOPPED_BREAKER] += 1
                        stop_reason = STOPPED_BREAKER
                        self.stdout.write(f"stopping: {STOPPED_BREAKER}")
                        break
                    continue
                consecutive_failures = 0
                if plan is None:
                    counts["page_ok"] += 1
                    if not blocked:
                        last_id = artist.pk
                    continue
                counts[f"page_{plan.page_state}"] += 1
                outcome = plan.status
                if plan.status == FIX:
                    plan.rerun_song_ids = self._rerun_songs(plan, self._flags)
                    if apply:
                        self._write_and_sync(audit, {"record": "plan", **asdict(plan)})
                        outcome = self._apply_plan(plan)
                        self._write_and_sync(
                            audit,
                            {
                                "record": "complete",
                                "artist_id": plan.artist_id,
                                "stale_deezer_id": plan.stale_deezer_id,
                                "new_deezer_id": plan.new_deezer_id,
                                "outcome": outcome,
                            },
                        )
                    if outcome in (FIX, APPLIED):
                        fixed.append(plan)
                counts[outcome] += 1
                if len(examples[outcome]) < options["show"]:
                    examples[outcome].append(plan)
                if report is not None:
                    report.write(
                        json.dumps({**asdict(plan), "outcome": outcome}) + "\n"
                    )
                    report.flush()
                if outcome in RETRYABLE_OUTCOMES:
                    # Needs a re-plan: hold the cursor and journal it for
                    # --retry-failed.
                    blocked = True
                    self._journal(
                        journals,
                        {
                            "record": "failed",
                            "artist_id": artist.pk,
                            "outcome": outcome,
                        },
                    )
                elif not blocked:
                    last_id = artist.pk
                if examined % 25 == 0:
                    self._save_cache_logged(options["cache_file"])
            else:
                stop_reason = "finished"
        finally:
            self._finish(options, journals, stop_reason, last_id, examined, counts)

        self._summary(counts, examples, examined, last_id)
        if options["print_song_ids"]:
            self._print_song_ids(fixed)

    # -- output ----------------------------------------------------------

    def _describe(self, plan: ArtistPlan) -> str:
        parts = [
            f"artist {plan.artist_id} {plan.name!r} tier={plan.tier}",
            f"stale {plan.stale_deezer_id} ({plan.page_state})",
        ]
        if plan.flagged:
            parts.append("flagged-by-credits-audit")
        if plan.new_deezer_id:
            parts.append(
                f"-> {plan.new_deezer_id} evidence_songs={plan.evidence_song_ids}"
            )
        if plan.holder_artist_id:
            parts.append(f"held by artist row {plan.holder_artist_id}")
        if not plan.new_deezer_id and plan.candidates:
            parts.append(
                "candidates="
                + ", ".join(
                    f"{c['deezer_id']}[{c['page_state']},{c['source']},"
                    f"comp={c.get('credited_components', 0)},"
                    f"uncredited={c.get('uncredited_matches', 0)}]"
                    for c in plan.candidates
                )
            )
        if plan.detail:
            parts.append(plan.detail)
        return "; ".join(parts)

    def _summary(
        self,
        counts: Counter[str],
        examples: dict[str, list[ArtistPlan]],
        examined: int,
        last_id: int,
    ) -> None:
        self.stdout.write(f"artists examined: {examined}")
        self.stdout.write(
            "provider calls: "
            + ", ".join(f"{k}={v}" for k, v in sorted(self._calls.items()))
        )
        for key in sorted(counts):
            self.stdout.write(f"  {key}: {counts[key]}")
        for status in sorted(examples):
            self.stdout.write(f"examples [{status}]:")
            for plan in examples[status]:
                self.stdout.write(f"  {self._describe(plan)}")

    def _print_song_ids(self, fixed: Iterable[ArtistPlan]) -> None:
        for plan in fixed:
            if plan.rerun_song_ids:
                flags = " ".join(f"--song {i}" for i in plan.rerun_song_ids)
                self.stdout.write(
                    f"SONGS artist {plan.artist_id} {plan.name!r}: {flags}"
                )
