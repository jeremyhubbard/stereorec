"""Pausing the recorder from outside, while its videos are copied (tools/copy_videos.py).

Two files in RAM. One holds the time until which to pause, so a pause always ends by itself
and never survives a restart. With the other the recorder confirms that it has stopped and
everything is written. Times come from the clock that all programs share and nothing corrects.
"""

from __future__ import annotations

import os
import time

RUN_DIR = "/run/stereorec"
REQUEST_NAME = "pause_until"
CONFIRMED_NAME = "paused"
# Whatever is in the file: a pause never lasts longer than this without being renewed.
MAX_PAUSE_S = 600.0


def _request_path() -> str:
    return os.path.join(RUN_DIR, REQUEST_NAME)


def _confirmed_path() -> str:
    return os.path.join(RUN_DIR, CONFIRMED_NAME)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def request(seconds: float) -> None:
    """Pause, or keep pausing, for this long from now."""
    new = _request_path() + ".new"
    with open(new, "w", encoding="ascii") as fh:
        fh.write(repr(time.monotonic() + seconds))
    os.replace(new, _request_path())


def cancel() -> None:
    _remove(_request_path())


def is_requested() -> bool:
    try:
        with open(_request_path(), "r", encoding="ascii") as fh:
            left = float(fh.read()) - time.monotonic()
    except (OSError, ValueError):
        return False
    return 0 < left <= MAX_PAUSE_S


def confirm(paused: bool) -> None:
    """Called by the recorder. Never raises: this must not disturb a recording."""
    if not paused:
        _remove(_confirmed_path())
        return
    try:
        with open(_confirmed_path(), "w", encoding="ascii"):
            pass
    except OSError:
        pass


def is_confirmed() -> bool:
    return is_requested() and os.path.exists(_confirmed_path())
