"""Recording on command, and how it's going. Shared by the recorder and tools/copy_videos.py.

Without a network the recorder records by itself, whatever the switch says. On a network it only
records while this is on: from the start command until the stop command or a pause (recording_pause).
A file in RAM, so a crash or an update doesn't end a recording, but it's off after every power-up.

The file is empty for a normal recording. For one that goes straight to a computer and not to the
drives, it holds the name of the pipe that leads there.
"""

from __future__ import annotations

import json
import os
import time
from typing import Optional

from stereorec import recording_pause

SWITCH_NAME = "record"
REPORT_NAME = "report.json"
PIPE_PREFIX = "direct-"
# The recorder reports at least every REPORT_S, except during a slow recovery step. Those end within
# the service's WatchdogSec.
REPORT_S = 5.0
_REPORT_VALID_S = 60.0


def _path(name: str) -> str:
    return os.path.join(recording_pause.RUN_DIR, name)


def _remove(name: str) -> None:
    try:
        os.unlink(_path(name))
    except OSError:
        pass


def turn_on(pipe: str = "") -> None:
    os.makedirs(recording_pause.RUN_DIR, exist_ok=True)
    new = _path(SWITCH_NAME) + ".new"
    with open(new, "w", encoding="ascii") as fh:
        fh.write(pipe)
    os.replace(new, _path(SWITCH_NAME))


def direct_pipe() -> Optional[str]:
    """Where a recording straight to a computer goes, or None if it isn't one."""
    try:
        with open(_path(SWITCH_NAME), "r", encoding="ascii") as fh:
            name = fh.read()
    except (OSError, ValueError):
        return None
    return _path(name) if name.startswith(PIPE_PREFIX) and name == os.path.basename(name) else None


def turn_off() -> None:
    _remove(SWITCH_NAME)


def is_on() -> bool:
    return os.path.exists(_path(SWITCH_NAME))


def in_use() -> bool:
    """Is something recorded, or about to be? Then nothing may stop the recorder."""
    status = read_report() or {}
    # The switch too: it's on before the recorder reacts to it, and while that restarts after a crash.
    return bool(status.get("recording") or status.get("wanted") or is_on())


def report(status: dict) -> bool:
    """Called by the recorder. Never raises: this must not disturb a recording."""
    try:
        new = _path(REPORT_NAME) + ".new"
        with open(new, "w", encoding="ascii") as fh:
            json.dump({**status, "at": time.monotonic()}, fh)
        os.replace(new, _path(REPORT_NAME))
        return True
    except OSError:
        return False


def clear_report() -> None:
    _remove(REPORT_NAME)


def read_report() -> Optional[dict]:
    """What the recorder is doing: wanted, recording, saved, problem, ended, progress and
    camera_temperature. None if it isn't running."""
    try:
        with open(_path(REPORT_NAME), "r", encoding="ascii") as fh:
            status = json.load(fh)
        age = time.monotonic() - status.pop("at")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return status if 0 <= age <= _REPORT_VALID_S else None
