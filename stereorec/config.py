"""All tunables for the recorder, with JSON/env override support."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_TRUE_STRINGS = {"1", "true", "yes", "on"}


def _env_bool(value: str) -> bool:
    return value.strip().lower() in _TRUE_STRINGS


@dataclasses.dataclass
class Config:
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
    safe_mode_stop_on_usb_loss: bool = True

    # Camera / encoder
    frame_width: int = 2560
    frame_height: int = 720
    framerate: int = 30
    bitrate: int = 12_000_000
    keyframe_interval_frames: int = 30
    prefer_hardware_encoder: bool = True
    camera_num: int = 0
    expected_camera_count: int = 1
    tuning_file: Optional[str] = None
    sensor_mode_index: Optional[int] = None

    # Video output
    video_container: str = "ts"
    video_filename_prefix: str = "video"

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
    led_gpio_pin: int = 18
    led_count: int = 2
    led_brightness: float = 0.2
    led_pixel_order: str = "GRB"
    led_state_colors: Dict[str, Tuple[int, int, int]] = dataclasses.field(
        default_factory=lambda: {
            "BOOTING": (0, 0, 60),
            "IDLE": (0, 60, 0),
            "RECORDING": (60, 0, 0),
            # Recording, but on a backup drive (not the drive this session
            # started recording on). Kept clearly redder than ERROR's purple.
            "RECORDING_BACKUP": (60, 0, 20),
            "RECOVERING": (60, 60, 0),
            "ERROR": (60, 0, 60),
            "SHUTDOWN": (0, 0, 0),
        }
    )
    led_thermal_colors: Dict[str, Tuple[int, int, int]] = dataclasses.field(
        default_factory=lambda: {
            "normal": (0, 0, 0),
            "warning": (60, 40, 0),
            "danger": (60, 0, 0),
        }
    )
    led_update_color: Tuple[int, int, int] = (0, 60, 60)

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
        config = cls()
        config._apply_json_overrides()
        config._apply_env_overrides()
        if config.backup_usb_label and config.backup_usb_label == config.usb_label:
            logger.warning(
                "backup_usb_label is the same as usb_label (%r) -- ignoring it; "
                "give the backup drive a different label",
                config.usb_label,
            )
        return config

    def usb_labels(self) -> Tuple[str, ...]:
        """Drive labels in priority order: the primary, then the backup if one is set."""
        if self.backup_usb_label and self.backup_usb_label != self.usb_label:
            return (self.usb_label, self.backup_usb_label)
        return (self.usb_label,)

    def _apply_json_overrides(self) -> None:
        path = os.environ.get("STEREOREC_CONFIG")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except OSError as exc:
            logger.warning("Could not read config file %s: %s -- using defaults", path, exc)
            return
        except ValueError as exc:
            logger.error(
                "Config file %s is not valid JSON (%s) -- ignoring it entirely and using "
                "defaults for every field, not just the invalid part",
                path,
                exc,
            )
            return
        if not isinstance(data, dict):
            logger.error("Config file %s must contain a JSON object -- using defaults", path)
            return
        valid_fields = {f.name for f in dataclasses.fields(self)}
        for key, value in data.items():
            if key in valid_fields:
                setattr(self, key, value)
            else:
                logger.warning("Ignoring unknown config field %r in %s", key, path)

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
