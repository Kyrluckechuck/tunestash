"""Standalone helper for the cross-process gate test.

Invoked as a subprocess with a fresh Python interpreter and its own DB
connection; no state is inherited from the pytest process.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "docker_test_settings")

import django  # noqa: E402

django.setup()

from downloader import spotify_gate as gate  # noqa: E402
from downloader.spotify_gate import (  # noqa: E402
    Priority,
    SpotifyGateDeferred,
    SpotifyGateState,
    SpotifyGateUnavailable,
)


def main() -> None:
    start = datetime.fromisoformat(sys.argv[1])
    SpotifyGateState.MIN_START_SPACING_SECONDS = 0.05
    admitted = 0
    detail = ""
    try:
        admission = gate.reserve(
            Priority.INTERACTIVE,
            max_wait_seconds=0,
            now=start,
        )
        if admission.permit_id:
            admitted = 1
            gate.finish(admission, status_code=200)
        else:
            detail = f"NO_PERMIT wait={admission.wait_seconds}"
    except (SpotifyGateDeferred, SpotifyGateUnavailable) as exc:
        detail = f"{type(exc).__name__}: {exc}"
    print(admitted, detail)


if __name__ == "__main__":
    main()
