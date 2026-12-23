"""The Deezer archive runs on its own queue, away from download backlogs."""

from celery_app import app


def test_archive_task_routes_to_archive_queue() -> None:
    route = app.amqp.router.route({}, "library_manager.tasks.archive_deezer_metadata")
    assert route["queue"].name == "archive"


def test_downloads_keep_their_queue() -> None:
    route = app.amqp.router.route({}, "library_manager.tasks.download_single_album")
    assert route["queue"].name == "downloads"
