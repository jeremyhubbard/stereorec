"""LED colors from outside: try one on the camera itself, or tell the recorder that they've changed.

For the app's color picker, through tools/copy_videos.py. Two files in RAM. One holds a color to show
and until when, so the LEDs always go back to normal by themselves. The other says that there are new
colors in config.json. The recorder looks at both in its main loop.
"""

from __future__ import annotations

import json
import os
import time
from typing import Optional, Tuple

from stereorec import recording_pause

SHOW_NAME = "led_show"
CHANGED_NAME = "led_changed"
# Whatever is in the file: a color is never shown longer than this without being renewed.
MAX_SHOW_S = 120.0

Color = Tuple[int, int, int]


def _path(name: str) -> str:
    return os.path.join(recording_pause.RUN_DIR, name)


def _remove(name: str) -> bool:
    try:
        os.unlink(_path(name))
        return True
    except OSError:
        return False


def show(pixel: int, color: Color, seconds: float = MAX_SHOW_S) -> None:
    """Show, or keep showing, a color on one LED for this long from now."""
    new = _path(SHOW_NAME) + ".new"
    with open(new, "w", encoding="ascii") as fh:
        json.dump([pixel, *color, time.monotonic() + seconds], fh)
    os.replace(new, _path(SHOW_NAME))


def end_show() -> None:
    _remove(SHOW_NAME)


def shown() -> Optional[Tuple[int, Color]]:
    """(pixel, color) to show now, or None. Never raises: this must not disturb the recorder."""
    try:
        with open(_path(SHOW_NAME), "r", encoding="ascii") as fh:
            *numbers, until = json.load(fh)
        pixel, red, green, blue = (int(number) for number in numbers)
        left = float(until) - time.monotonic()
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    if not 0 < left <= MAX_SHOW_S or not all(0 <= part <= 255 for part in (red, green, blue)):
        return None
    return pixel, (red, green, blue)


def colors_changed() -> None:
    with open(_path(CHANGED_NAME), "w", encoding="ascii"):
        pass


def take_change() -> bool:
    """Called by the recorder. True once after colors_changed()."""
    return _remove(CHANGED_NAME)
