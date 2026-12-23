"""Artist tasks for the Tunestash."""

import random
from typing import Any

from django.db.models.functions import Now

from celery_app import app as celery_app

from src.providers.deezer_pacer import DeezerRateLimited
from src.providers.ytmusic_pacer import YouTubeMusicRateLimited

from ..models import Artist, TaskHistory
from .core import (
    TaskCancelledException,
    complete_task,
    create_task_history,
    logger,
    update_task_progress,
)
from .deezer import _fetch_albums_via_deezer
from .ytmusic import _fetch_albums_via_ytmusic

_RATE_LIMIT_RETRIES = 5


@celery_app.task(bind=True, name="library_manager.tasks.fetch_all_albums_for_artist")
def fetch_all_albums_for_artist(self: Any, artist_id: int) -> None:
    task_history = None
    try:
        try:
            artist = Artist.objects.get(id=artist_id)
        except Artist.DoesNotExist:
            logger.warning(f"Artist with ID {artist_id} does not exist. Skipping task.")
            return

        task_history = create_task_history(
            task_id=self.request.id,
            task_type="FETCH",
            entity_id=str(artist.deezer_id or artist.gid or artist.id),
            entity_type="ARTIST",
            task_name="fetch_all_albums_for_artist",
        )
        update_task_progress(
            task_history, 0.0, f"Starting fetch for artist {artist.name}"
        )

        # A linked artist uses YouTube Music; others fall back to Deezer
        # while its public API lasts.
        if artist.youtube_id:
            update_task_progress(
                task_history,
                25.0,
                f"Fetching albums for {artist.name} from YouTube Music",
            )

            created_count, linked_count = _fetch_albums_via_ytmusic(
                artist, task_history
            )
        else:
            from src.providers.deezer import deezer_enabled

            if not artist.deezer_id or not deezer_enabled():
                msg = (
                    f"Artist {artist.name} (id={artist.id}) has no YouTube Music "
                    f"or Deezer id. Run 'Link Tracked Artists to YouTube Music'."
                )
                logger.warning(msg)
                complete_task(task_history, success=False, error_message=msg)
                return

            update_task_progress(
                task_history, 25.0, f"Fetching albums for {artist.name} from Deezer"
            )

            created_count, linked_count = _fetch_albums_via_deezer(artist, task_history)

        artist.last_synced_at = Now()
        artist.save()

        msg = (
            f"Fetch complete for {artist.name}: "
            f"{created_count} new, {linked_count} linked"
        )
        logger.info(msg)
        complete_task(task_history, success=True)

    except TaskCancelledException:
        # The row is already CANCELLED; leave completed items as they are.
        pass
    except (DeezerRateLimited, YouTubeMusicRateLimited) as e:
        # Quota/pacing is transient: keep the dedup claim open and retry later
        # instead of failing the artist. Jitter spreads retried artists out.
        if self.request.retries >= _RATE_LIMIT_RETRIES:
            if task_history:
                complete_task(task_history, success=False, error_message=str(e))
            raise
        countdown = max(e.retry_after_seconds, 30) + random.randint(0, 60)
        if task_history:
            task_history.add_log_message(
                f"Deezer rate limited; retrying in {countdown}s"
            )
            # Back to a PENDING claim: dedup still sees it, the retry adopts it.
            TaskHistory.objects.filter(pk=task_history.pk, status="RUNNING").update(
                status="PENDING"
            )
        raise self.retry(exc=e, countdown=countdown, max_retries=_RATE_LIMIT_RETRIES)
    except Exception as e:
        if task_history:
            complete_task(task_history, success=False, error_message=str(e))
        raise
