"""Retired provider artist ids that still resolve to a surviving Artist row.

Merging a duplicate artist frees its provider id. Without a record of it, the
next credit carrying that id would create the duplicate again. Every path that
resolves or writes an artist's provider id goes through this module, so a
retired id always maps to the survivor and is never attached to another row.

Check-then-create is closed with a PostgreSQL transaction advisory lock: writers
hold it shared across their alias check and write, and the merge takes it
exclusively (never waiting) around its alias insert. A resolver therefore either
sees the committed alias or finishes before the merge starts.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from django.db import IntegrityError, connection

from .models import Artist, ArtistIdAlias

DEEZER = "deezer"
SPOTIFY = "spotify"
YOUTUBE = "youtube"
PROVIDER_BY_FIELD = {"deezer_id": DEEZER, "gid": SPOTIFY, "youtube_id": YOUTUBE}

# Arbitrary constant naming the advisory lock; nothing else may use it.
_LOCK_KEY = 7_426_001


class RetiredArtistIdError(IntegrityError):
    """A provider id retired onto another artist was written to this one."""


def lock_aliases_shared() -> None:
    """Block (inside a transaction) while a merge holds the alias lock."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", [_LOCK_KEY])


def try_lock_aliases_exclusive() -> bool:
    """Take the alias lock for a merge without waiting; False when busy."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [_LOCK_KEY])
        row = cursor.fetchone()
    return bool(row and row[0])


def alias_owner_id(provider: str, value: Any) -> Optional[int]:
    """Pk of the artist a retired id resolves to, or None."""
    if value is None or value == "":
        return None
    owner: Optional[int] = (
        ArtistIdAlias.objects.filter(provider=provider, value=str(value))
        .values_list("artist_id", flat=True)
        .first()
    )
    return owner


def find_artist(provider: str, value: Any) -> Optional[Artist]:
    """The artist holding ``value`` for ``provider``, directly or as an alias."""
    if value is None or value == "":
        return None
    field = next(f for f, p in PROVIDER_BY_FIELD.items() if p == provider)
    direct = Artist.objects.filter(**{field: value}).first()
    if direct is not None:
        return direct
    owner = alias_owner_id(provider, value)
    return Artist.objects.filter(pk=owner).first() if owner is not None else None


def ensure_not_retired(artist: Artist, fields: Iterable[str]) -> None:
    """Raise unless none of ``fields`` carries an id retired onto another row.

    Must run inside the transaction that performs the write: the shared lock it
    takes lasts until that transaction ends.
    """
    values = {
        field: getattr(artist, field)
        for field in fields
        if getattr(artist, field) not in (None, "")
    }
    if not values:
        return
    lock_aliases_shared()
    for field, value in values.items():
        owner = alias_owner_id(PROVIDER_BY_FIELD[field], value)
        if owner is not None and owner != artist.pk:
            raise RetiredArtistIdError(
                f"{field}={value} was retired onto artist {owner}"
            )
