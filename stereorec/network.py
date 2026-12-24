"""Is the camera on a network? Then it only records on command, see recording_switch.

The internet doesn't matter. The live view's own Wi-Fi doesn't count, or the camera wouldn't record
at the field. When in doubt the answer is "no network": an unwanted recording costs some space on
the drive, a missing one can't be made again.
"""

from __future__ import annotations

import os
import time
from typing import Optional

SYS_NET = "/sys/class/net"
ROUTES = "/proc/net/route"
# After power-up a cable needs a moment to show. Until then, don't conclude that there's none.
BOOT_S = 30.0
# The network counts as gone after this long, so a router that restarts doesn't start a recording.
GONE_S = 60.0
# A network stops a recording that started by itself. Not before this, so a flicker can't.
STEADY_S = 5.0


def _read(*path: str) -> str:
    try:
        with open(os.path.join(*path), "r", encoding="ascii") as fh:
            return fh.read()
    except (OSError, ValueError):  # also what a network port that's switched off answers
        return ""


def _cable_connected() -> bool:
    try:
        names = os.listdir(SYS_NET)
    except OSError:
        return False
    for name in names:
        folder = os.path.join(SYS_NET, name)
        real = os.path.exists(os.path.join(folder, "device"))  # not lo, bridges and the like
        wireless = any(os.path.exists(os.path.join(folder, sign)) for sign in ("wireless", "phy80211"))
        if real and not wireless and _read(folder, "carrier").strip() == "1":
            return True
    return False


def _has_default_route() -> bool:
    """True on somebody else's Wi-Fi. The live view's Wi-Fi leads nowhere, so it has none."""
    for line in _read(ROUTES).splitlines()[1:]:
        fields = line.split()
        if len(fields) > 7 and fields[1] == fields[7] == "00000000":
            return True
    return False


def connected() -> bool:
    return _cable_connected() or _has_default_route()


class NetworkWatch:
    """Call update() regularly. Short changes in either direction don't count."""

    def __init__(self) -> None:
        self.connected = False  # at this moment
        self.seen = False  # was there ever a network since the recorder started?
        self.absent = False  # it's certain that there's no network
        self._changed = 0.0

    def update(self) -> None:
        now = time.monotonic()  # on Linux: since power-up
        here = connected()
        if here != self.connected:
            self.connected, self._changed = here, now
        self.seen = self.seen or here
        if here:
            if self.absent and now - self._changed >= STEADY_S:
                self.absent = False
        elif now >= BOOT_S and (not self.seen or now - self._changed >= GONE_S):
            self.absent = True
