"""Picamera2 wrapper: camera bring-up/enumeration plus the frame-health monitor.

Picamera2 being unavailable (e.g. off-Pi) must never crash the process -- every
method degrades to logging a warning and returning failure instead of raising.

Note on aspect ratio: on this HAT, the ArduChip packs both stereo eyes
anamorphically into a standard single-sensor-shaped frame (e.g. 2028x1520,
itself 4:3) rather than reporting a visibly wide combined frame -- so there is
no reliable width:height self-check that distinguishes "combiner active" from
"combiner inactive" here. The recorder only shrinks the frame to what the encoder
can take; unsqueezing each eye back to its correct proportions is a deliberate
offline step (see tools/correct_aspect.py), not something done live.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, List, Optional, Tuple

from stereorec.config import Config

logger = logging.getLogger(__name__)

# Above this, picam2.close() is logged at WARNING instead of DEBUG -- a slow
# close is the dominant cost in stall recovery (observed ~9s of an ~11s total
# recovery), but that's invisible at DEBUG whenever libcamera's own DEBUG
# logging is also enabled, since that's the exact condition flooding the
# journal around a stall.
SLOW_CLOSE_WARN_S = 1.0

# How often the camera sensor's own temperature is read.
SENSOR_TEMP_INTERVAL_S = 60.0

# The largest frame the Pi 4's H.264 encoder records whole. It accepts larger ones
# without an error, but drops the columns past 1920 (part of the right eye) and turns
# the rows past 1088 into garbage. Both measured with tools/test_frame_size.py.
MAX_ENCODED_SIZE = (1920, 1080)

try:
    from picamera2 import Picamera2

    PICAMERA2_AVAILABLE = True
except ImportError:
    Picamera2 = None  # type: ignore[assignment]
    PICAMERA2_AVAILABLE = False


def encoded_size(size: Tuple[int, int]) -> Tuple[int, int]:
    """The frame size to record for a camera mode of this size."""
    return min(size[0], MAX_ENCODED_SIZE[0]), min(size[1], MAX_ENCODED_SIZE[1])


def rectangle(value) -> Optional[List[int]]:
    """A crop as [x, y, width, height]. libcamera and Picamera2 use different types."""
    if value is None:
        return None
    if hasattr(value, "to_tuple"):
        value = value.to_tuple()
    return [int(v) for v in value]


class CameraManager:
    def __init__(self, config: Config):
        self.config = config
        self.picam2 = None
        # Read on the first open only: Picamera2 reconfigures the camera once per
        # mode to build this list, which would slow down every recovery.
        self._sensor_modes: Optional[list] = None
        self._frame_lock = threading.Lock()
        self._last_frame_time = 0.0
        self._stall_callback: Optional[Callable[[], None]] = None
        self._frame_tap: Optional[Callable] = None
        # The sensor's own temperature, or None while it isn't known. Not every camera
        # board passes it on.
        self.sensor_temp_c: Optional[float] = None
        self._sensor_temp_due = 0.0
        self._health_stop = threading.Event()
        self._health_thread: Optional[threading.Thread] = None
        self._stopping = threading.Event()

    def set_stall_callback(self, callback: Callable[[], None]) -> None:
        self._stall_callback = callback

    def set_frame_tap(self, tap: Callable) -> None:
        """``tap`` gets every frame, on the camera's thread. It must be quick and never raise."""
        self._frame_tap = tap

    def prepare_to_stop(self) -> None:
        """Suppress stall detection once an intentional stop has begun.

        Frames genuinely stop arriving while stop_recording() finalizes the
        output, which is expected -- without this, the frame-health monitor
        logs a stream of misleading "camera stall" warnings for the whole
        (potentially long) flush window.
        """
        self._stopping.set()

    def open(self) -> bool:
        if not PICAMERA2_AVAILABLE:
            logger.warning("Picamera2 not available -- camera subsystem degraded")
            return False
        open_start = time.monotonic()
        try:
            # Each of these breadcrumbs sits right before a call that can block
            # indefinitely instead of raising (observed after an abrupt stall
            # recovery: libcamera/picamera2 not yet done releasing the device).
            # A hang there starves the systemd watchdog silently -- the last
            # breadcrumb logged is then the only clue which call was stuck.
            logger.info("Querying camera info (global_camera_info)...")
            camera_info = Picamera2.global_camera_info()
            logger.info("Detected cameras: %s", camera_info)
            if len(camera_info) != self.config.expected_camera_count:
                logger.error(
                    "Expected %d camera(s), found %d -- refusing to start "
                    "(the single-stream stereo assumption would silently capture "
                    "one sensor otherwise)",
                    self.config.expected_camera_count,
                    len(camera_info),
                )
                return False

            tuning = None
            if self.config.tuning_file:
                try:
                    tuning = Picamera2.load_tuning_file(self.config.tuning_file)
                except OSError as exc:
                    logger.warning("Could not load tuning file %s: %s", self.config.tuning_file, exc)

            logger.info("Constructing Picamera2 instance...")
            self.picam2 = Picamera2(camera_num=self.config.camera_num, tuning=tuning)

            if self._sensor_modes is None:
                self._sensor_modes = list(self.picam2.sensor_modes)
                for i, mode in enumerate(self._sensor_modes):
                    logger.info("sensor_modes[%d]: %s", i, mode)

            if self.config.sensor_mode_index is not None:
                size = tuple(self._sensor_modes[self.config.sensor_mode_index]["size"])
            else:
                size = (self.config.frame_width, self.config.frame_height)
            video_config = self.picam2.create_video_configuration(
                main={"size": encoded_size(size)}, raw={"size": size}
            )

            logger.info("Configuring camera...")
            self.picam2.configure(video_config)
            # By default libcamera keeps the picture's shape by cutting off its sides,
            # which are the outer edges of both eyes. Squeeze the whole picture in instead.
            limits = self.picam2.camera_controls.get("ScalerCrop")  # (min, max, default)
            whole = rectangle(limits[1]) if limits else None
            if whole:
                self.picam2.set_controls({"ScalerCrop": tuple(whole)})
            else:
                logger.warning("The camera doesn't report its full picture -- the sides may be cut")
            logger.info(
                "Camera mode %s, recorded as %s, using sensor area %s",
                video_config["raw"]["size"],
                video_config["main"]["size"],
                whole,
            )

            self.picam2.pre_callback = self._pre_callback
            self._last_frame_time = time.monotonic()
            self._stopping.clear()
            logger.info("Starting camera capture...")
            self.picam2.start()

            self._health_stop.clear()
            self._health_thread = threading.Thread(
                target=self._health_loop, name="frame-health", daemon=True
            )
            self._health_thread.start()
            logger.info("Camera opened in %.2fs", time.monotonic() - open_start)
            return True
        except Exception:
            logger.exception("Camera open failed after %.2fs", time.monotonic() - open_start)
            # Release the device, or every later attempt can find the camera busy.
            self.close()
            return False

    def _pre_callback(self, request) -> None:
        with self._frame_lock:
            self._last_frame_time = now = time.monotonic()
        if now >= self._sensor_temp_due:
            self._sensor_temp_due = now + SENSOR_TEMP_INTERVAL_S
            self._read_sensor_temp(request)
        if self._frame_tap is not None:
            self._frame_tap(request)

    def _read_sensor_temp(self, request) -> None:
        try:
            value = request.get_metadata().get("SensorTemperature")
            self.sensor_temp_c = None if value is None else float(value)
        except Exception as exc:  # never let this disturb the recording
            logger.debug("Could not read the camera's temperature: %s", exc)
            self.sensor_temp_c = None

    def _health_loop(self) -> None:
        while not self._health_stop.is_set():
            if not self._stopping.is_set():
                with self._frame_lock:
                    elapsed = time.monotonic() - self._last_frame_time
                if elapsed > self.config.frame_stall_threshold_s and self._stall_callback:
                    logger.warning("No frame for %.1fs -- camera stall", elapsed)
                    self._stall_callback()
            self._health_stop.wait(self.config.frame_monitor_interval_s)

    def close(self) -> None:
        self._health_stop.set()
        if self._health_thread is not None:
            self._health_thread.join(timeout=5)
            self._health_thread = None
        if self.picam2 is not None:
            close_start = time.monotonic()
            try:
                self.picam2.close()
            except Exception:
                logger.exception("Error closing camera")
            close_elapsed = time.monotonic() - close_start
            if close_elapsed > SLOW_CLOSE_WARN_S:
                logger.warning("picam2.close() took %.2fs (slow)", close_elapsed)
            else:
                logger.debug("picam2.close() took %.2fs", close_elapsed)
            self.picam2 = None
        self.sensor_temp_c = None
        self._sensor_temp_due = 0.0
