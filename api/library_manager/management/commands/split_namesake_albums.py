"""Move albums proven to be a same-name artist's out of merged artists.

Dry run by default: prints every planned move. ``--apply`` performs them.
"""

from typing import Any

from django.core.management.base import BaseCommand

from library_manager.models import Artist
from library_manager.namesake_split import apply_split, plan_splits


class Command(BaseCommand):
    help = "Split namesake albums out of linked artists (dry run by default)"

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--artist", type=int, action="append")

    def handle(self, *args: Any, **options: Any) -> None:
        from src.providers.ytmusic_metadata import YouTubeMusicMetadataProvider

        provider = YouTubeMusicMetadataProvider(raise_errors=True)
        artists = Artist.objects.filter(youtube_id__isnull=False).exclude(
            ytmusic_link_candidates=[]
        )
        if options["artist"]:
            artists = artists.filter(id__in=options["artist"])
        total = 0
        for artist in artists.order_by("id"):
            if len(artist.ytmusic_link_candidates or []) < 2:
                continue
            try:
                plans = plan_splits(artist, provider)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self.stdout.write(f"SKIP {artist.name} ({artist.id}): {exc!r}")
                continue
            for plan in plans:
                total += 1
                self.stdout.write(
                    f"{artist.name} ({artist.id}): '{plan.album.name}' "
                    f"(album {plan.album.id}, downloaded={plan.album.downloaded}) "
                    f"-> {plan.channel_id}"
                )
                if options["apply"]:
                    try:
                        apply_split(plan)
                    except Exception as exc:  # pylint: disable=broad-exception-caught
                        # Each move is atomic; one failure leaves the rest valid.
                        self.stdout.write(f"FAILED album {plan.album.id}: {exc!r}")
        verb = "Moved" if options["apply"] else "Would move"
        self.stdout.write(f"{verb} {total} albums")
