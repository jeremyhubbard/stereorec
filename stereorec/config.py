"""All tunables for the recorder, with JSON/env override support."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
from typing import Any, ClassVar, Dict, List, Optional, Tuple, get_type_hints

logger = logging.getLogger(__name__)

_TRUE_STRINGS = {"1", "true", "yes", "on"}


# Limits a value must meet beyond having the right type.
_POSITIVE_FIELDS = {
    "frame_width",
    "frame_height",
    "framerate",
    "bitrate",
    "keyframe_interval_frames",
    "audio_samplerate",
    "audio_channels",
    "audio_bitrate",
    "usb_poll_interval_s",
    "frame_stall_threshold_s",
    "frame_monitor_interval_s",
    "max_camera_restart_attempts",
    "temp_poll_interval_s",
    "main_loop_interval_s",
    "log_max_bytes",
    "write_buffer_s",
    "live_view_idle_minutes",
}
_NOT_NEGATIVE_FIELDS = {"min_free_mb", "low_space_warn_mb", "sensor_mode_index", "led_count"}
_CHOICES = {"video_container": ("ts", "mp4")}

_COLOR = Tuple[int, int, int]
_AMBER = (60, 40, 0)


def _env_bool(value: str) -> bool:
    return value.strip().lower() in _TRUE_STRINGS


def _checked(name: str, value: Any, expected: Any) -> Any:
    """``value`` from JSON as the type field ``name`` expects, or ValueError saying what it needs."""
    value = _converted(value, expected)
    if name in _POSITIVE_FIELDS and value <= 0:
        raise ValueError("must be greater than 0")
    if name in _NOT_NEGATIVE_FIELDS and value is not None and value < 0:
        raise ValueError("must not be negative")
    if name in _CHOICES and value not in _CHOICES[name]:
        raise ValueError("must be one of: " + ", ".join(_CHOICES[name]))
    return value


def _converted(value: Any, expected: Any) -> Any:
    # Explicit about bool: in Python, True is also an int.
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(value, float) and not math.isfinite(value):
        is_number = False  # Python's JSON parser accepts Infinity, NaN and 1e999
    if expected is bool:
        if isinstance(value, bool):
            return value
        raise ValueError("must be true or false, without quotes")
    if expected is int:
        if is_number and value == int(value):
            return int(value)
        raise ValueError("must be a whole number, without quotes")
    if expected is float:
        if is_number:
            return float(value)
        raise ValueError("must be a number, without quotes")
    if expected is str:
        if isinstance(value, str):
            return value
        raise ValueError("must be text in quotes")
    if expected in (Optional[str], Optional[int]):
        return None if value is None else _converted(value, str if expected == Optional[str] else int)
    if expected == Tuple[str, ...]:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return tuple(value)
        raise ValueError('must be a list of texts, like ["a", "b"]')
    if expected == _COLOR:
        if isinstance(value, list) and len(value) == 3:
            color = tuple(_converted(part, int) for part in value)
            if all(0 <= part <= 255 for part in color):
                return color
        raise ValueError("must be a color, like [60, 0, 0], with values from 0 to 255")
    if expected == Dict[str, _COLOR]:
        if isinstance(value, dict):
            return {key: _converted(color, _COLOR) for key, color in value.items()}
        raise ValueError('must map names to colors, like {"IDLE": [0, 60, 0]}')
    raise TypeError(f"no check for config type {expected}")


@dataclasses.dataclass
class Config:
    # What load() found wrong, as readable messages. Not a setting: ClassVar keeps
    # it out of the dataclass fields.
    problems: ClassVar[List[str]] = []

    # Storage / USB
    usb_label: str = "STEREOREC"
    # Optional second drive, by label; None means no labelled backup. Recording
    # moves to the next drive in priority order when the current one is missing,
    # unwritable, or below min_free_mb.
    backup_usb_label: Optional[str] = None
    # Unlabelled drives: when true, any USB storage drive can be recorded to.
    # Drives with the labels above always come first; other drives follow in
    # USB-port order (usb_port_priority first, then the rest by port number).
    use_any_usb_drive: bool = True
    # Mount USB drives that nothing else has mounted (needed on a headless Pi,
    # where only fstab entries get mounted). Mounts go under auto_mount_dir and
    # are unmounted on shutdown. Never under /run/stereorec: systemd manages
    # that folder and may delete it when the service stops.
    auto_mount_usb: bool = True
    auto_mount_dir: str = "/media/stereorec"
    # Before auto-mounting an ext2/3/4 drive flagged with filesystem errors, run
    # `e2fsck -p` (safe automatic repairs only) in the background. Unflagged
    # drives mount immediately. A drive with errors e2fsck can't fix safely is
    # not mounted, so footage already on it isn't put at risk.
    fsck_before_mount: bool = True
    # USB port ids (as tools/list_usb_drives.py prints them, e.g. "2-1") in
    # priority order. The first one present is the primary.
    usb_port_priority: Tuple[str, ...] = ()
    mount_roots: Tuple[str, ...] = ("/media", "/mnt", "/run/media")
    min_free_mb: int = 1024
    low_space_warn_mb: int = 2048
    usb_poll_interval_s: float = 2.0

    # Camera / encoder
    # A real mode of the IMX477 stereo HAT that is known to record on the Pi 4, so a
    # missing or broken config file still gives usable footage. This is the camera's
    # side: the picture is recorded at 1920x1080 at most (camera_manager.encoded_size).
    frame_width: int = 2028
    frame_height: int = 1080
    framerate: int = 30
    bitrate: int = 12_000_000
    keyframe_interval_frames: int = 30
    camera_num: int = 0
    expected_camera_count: int = 1
    tuning_file: Optional[str] = None
    sensor_mode_index: Optional[int] = None

    # Video output
    video_container: str = "ts"
    video_filename_prefix: str = "video"
    # Seconds of footage to hold in RAM while the USB drive isn't accepting data
    # (about 1.7 MB per second at the default bitrate). Only used when it's needed.
    write_buffer_s: float = 90.0

    # Audio (USB microphone, muxed into the video file)
    audio_enabled: bool = True
    audio_device: Optional[str] = None
    audio_samplerate: int = 48000
    audio_channels: int = 1
    audio_codec: str = "aac"
    audio_bitrate: int = 128_000
    audio_sync_s: float = 0.0

    # Health / recovery
    frame_stall_threshold_s: float = 4.0
    frame_monitor_interval_s: float = 1.0
    max_camera_restart_attempts: int = 5
    recovery_retry_interval_s: float = 3.0

    # Thermal
    temp_warning_c: float = 70.0
    temp_danger_c: float = 80.0
    temp_recovery_hysteresis_c: float = 5.0
    temp_poll_interval_s: float = 5.0

    # Status LEDs
    led_enabled: bool = False
    led_gpio_pin: int = 21  # not 12, 13, 18 or 19: the fans use that PWM hardware
    led_count: int = 3
    led_brightness: float = 0.2
    led_pixel_order: str = "GRB"
    led_state_colors: Dict[str, Tuple[int, int, int]] = dataclasses.field(
        default_factory=lambda: {
            "BOOTING": (0, 0, 60),
            "IDLE": (0, 60, 0),
            "RECORDING": (60, 0, 0),
            # Recording, but on a backup drive (not the drive this session
            # started recording on). Raspberry: redder than ERROR's purple.
            "RECORDING_BACKUP": (60, 0, 5),
            "RECOVERING": (60, 60, 0),
            "ERROR": (60, 0, 60),
            "SHUTDOWN": (0, 0, 0),
        }
    )
    led_thermal_colors: Dict[str, Tuple[int, int, int]] = dataclasses.field(
        default_factory=lambda: {
            "warning": _AMBER,  # only the second LED
            "danger": _AMBER,  # all of them, and the second one blinks
        }
    )
    led_update_color: Tuple[int, int, int] = (0, 60, 60)

    # Live view over Wi-Fi (stereorec/live_view.py). Also needs its own service.
    live_view_enabled: bool = False
    # Turned off, until the Pi restarts, once nobody has been connected for this long.
    live_view_idle_minutes: float = 10.0

    # Loop / logging / misc
    main_loop_interval_s: float = 0.5
    log_filename: str = "stereorec.log"
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 5
    log_level: str = "INFO"
    fallback_log_dir: str = "/run/stereorec"
    disable_fallback_log: bool = False
    detach_fallback_when_usb_present: bool = True
    session_dirname_format: str = "%Y%m%d_%H%M%S"
    auto_start: bool = True

    @classmethod
    def load(cls) -> "Config":
        """Defaults, then the JSON file, then environment variables.

        Never raises. Anything wrong goes to ``problems``: logging is set up from
        this config, so nothing logged from here would reach the log file.
        """
        config = cls()
        config.problems = []
        config._apply_json_overrides()
        config._apply_env_overrides()
        if config.backup_usb_label and config.backup_usb_label == config.usb_label:
            config.problems.append(
                f"backup_usb_label is the same as usb_label ({config.usb_label!r}) -- "
                "ignoring it; give the backup drive a different label"
            )
        return config

    def log_problems(self) -> None:
        """Log what load() found wrong. Call once logging is set up."""
        for problem in self.problems:
            logger.error("Config: %s", problem)

    def usb_labels(self) -> Tuple[str, ...]:
        """Drive labels in priority order: the primary, then the backup if one is set."""
        if self.backup_usb_label and self.backup_usb_label != self.usb_label:
            return (self.usb_label, self.backup_usb_label)
        return (self.usb_label,)

    def backup_color(self) -> Tuple[int, int, int]:
        """The LED color while recording on a backup drive.

        A config.json from before this color existed doesn't have it. It must not look like a normal
        recording then: as bright as that one, with the least blue the LED can show. The strip
        multiplies by the brightness and rounds down, so 1 could end up as nothing.
        """
        bright = max(self.led_state_colors.get("RECORDING", (0, 0, 0)))
        blue = min(255, math.ceil(1 / self.led_brightness)) if self.led_brightness > 0 else 0
        return self.led_state_colors.get("RECORDING_BACKUP", (bright, 0, blue))

    def thermal_color(self, zone: str) -> Tuple[int, int, int]:
        """The LED color for "warning" or "danger". Never off just because config.json leaves it out."""
        return self.led_thermal_colors.get(zone, _AMBER)

    def _apply_json_overrides(self) -> None:
        path = os.environ.get("STEREOREC_CONFIG")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except OSError as exc:
            self.problems.append(f"could not read {path} ({exc}) -- using defaults for everything")
            return
        except ValueError as exc:
            self.problems.append(
                f"{path} is not valid JSON ({exc}) -- ignoring the whole file and using "
                "defaults for everything"
            )
            return
        if not isinstance(data, dict):
            self.problems.append(
                f"{path} must contain a JSON object, {{...}} -- using defaults for everything"
            )
            return
        types = get_type_hints(type(self))
        fields = {f.name for f in dataclasses.fields(self)}
        for key, value in data.items():
            if key not in fields:
                self.problems.append(f"ignoring unknown setting {key!r} in {path}")
                continue
            try:
                setattr(self, key, _checked(key, value, types[key]))
            except ValueError as exc:
                self.problems.append(
                    f"ignoring {key} = {json.dumps(value)}: it {exc} -- using the default, "
                    f"{json.dumps(getattr(self, key))}"
                )

    def _apply_env_overrides(self) -> None:
        if "STEREOREC_USB_LABEL" in os.environ:
            self.usb_label = os.environ["STEREOREC_USB_LABEL"]
        if "STEREOREC_BACKUP_USB_LABEL" in os.environ:
            # An empty value turns failover off.
            self.backup_usb_label = os.environ["STEREOREC_BACKUP_USB_LABEL"] or None
        if "STEREOREC_ANY_USB_DRIVE" in os.environ:
            self.use_any_usb_drive = _env_bool(os.environ["STEREOREC_ANY_USB_DRIVE"])
        if "STEREOREC_LOG_LEVEL" in os.environ:
            self.log_level = os.environ["STEREOREC_LOG_LEVEL"]
        if "STEREOREC_AUTOSTART" in os.environ:
            self.auto_start = _env_bool(os.environ["STEREOREC_AUTOSTART"])
        if "STEREOREC_AUDIO" in os.environ:
            self.audio_enabled = _env_bool(os.environ["STEREOREC_AUDIO"])
