"""Hands single small pictures from the recorder to the live view page.

The page (stereorec/live_view.py) is a separate program. It asks for a picture by
creating a file, and this writes one picture to RAM in return. Without a request
nothing is copied, so the live view costs the recorder nothing while nobody watches.

Recording comes first: the camera's own thread only makes one reduced copy, and if that
ever takes too long, the live view is switched off until the recorder restarts.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# In RAM. Created by stereorec-live-view.service, and gone again once that stops.
LIVE_DIR = "/run/stereorec-live"
WANTED_NAME = "wanted"
PICTURE_NAME = "picture.ppm"

# Every second pixel of every second row: 960x540 from a 1920x1080 recording.
_STEP = 2
_POLL_S = 0.25
_MIN_INTERVAL_S = 1.0
_FRAME_WAIT_S = 2.0
# At 30 fps a frame arrives every 33 ms, and the camera has a few buffers to spare.
_SLOW_COPY_S = 0.05
_MAX_SLOW_COPIES = 3

# Where red, green and blue are within a pixel. Picamera2 names formats back to front.
_CHANNELS = {"XBGR8888": slice(0, 3), "XRGB8888": slice(2, None, -1)}


def _copy_small(request):
    from picamera2 import MappedArray

    channels = _CHANNELS[request.config["main"]["format"]]
    with MappedArray(request, "main") as mapped:
        return mapped.array[::_STEP, ::_STEP, channels].copy()


class PreviewTap:
    def __init__(self, directory: str = LIVE_DIR):
        self._dir = directory
        self._wanted = threading.Event()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._frame = None
        self._slow_copies = 0
        self._slowest_s = 0.0
        self._pictures = 0
        self._given_up = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="preview", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._log_summary()

    def on_frame(self, request) -> None:
        """Runs on the camera's thread for every frame, so it has to be quick."""
        if not self._wanted.is_set():
            return
        self._wanted.clear()
        start = time.monotonic()
        try:
            self._frame = _copy_small(request)
        except Exception:  # never let this disturb the recording
            logger.exception("Live view off until the recorder restarts: can't copy a picture")
            self._given_up = True
            return
        elapsed = time.monotonic() - start
        self._slowest_s = max(self._slowest_s, elapsed)
        self._slow_copies = self._slow_copies + 1 if elapsed > _SLOW_COPY_S else 0
        if self._slow_copies >= _MAX_SLOW_COPIES:
            logger.warning(
                "Live view off until the recorder restarts: copying a picture takes %.0f ms",
                elapsed * 1000,
            )
            self._given_up = True
        self._ready.set()

    def _run(self) -> None:
        available = False
        while not self._given_up and not self._stop.wait(_POLL_S):
            if os.path.isdir(self._dir) != available:
                available = not available
                logger.info("Live view page is %s", "running" if available else "no longer running")
                if not available:
                    self._log_summary()
            try:
                os.unlink(os.path.join(self._dir, WANTED_NAME))
            except OSError:
                continue  # nobody is watching
            self._ready.clear()
            self._wanted.set()
            if not self._ready.wait(_FRAME_WAIT_S):
                self._wanted.clear()  # the camera isn't running
                continue
            frame, self._frame = self._frame, None
            try:
                self._write(frame)
                self._pictures += 1
            except Exception as exc:
                logger.debug("Could not hand over a live view picture: %s", exc)
            self._stop.wait(_MIN_INTERVAL_S)

    def _write(self, frame) -> None:
        height, width = frame.shape[:2]
        # A new file every time, then a rename: the page never sees half a picture.
        fd, tmp_path = tempfile.mkstemp(dir=self._dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(b"P6 %d %d 255\n" % (width, height))
                fh.write(frame.tobytes())
            os.chmod(tmp_path, 0o644)  # the page doesn't run as root
            os.replace(tmp_path, os.path.join(self._dir, PICTURE_NAME))
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _log_summary(self) -> None:
        if self._pictures:
            logger.info(
                "Live view: %d pictures so far, slowest copy %.0f ms",
                self._pictures,
                self._slowest_s * 1000,
            )
