"""Commands for the camera as a device, for tools/copy_videos.py: a fixed list, never free text.

Each returns what to answer (as JSON), or raises Refused with a message for the user.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from typing import Dict, List

from stereorec import led_control, recording_pause, recording_switch
from stereorec.audio import resolve_audio_device
from stereorec.config import Config
from stereorec.usb_manager import _mountpoint_of, _proc_mounts, list_usb_drives
from stereorec.util import atomic_write_bytes, free_space_mb, is_writable_dir, read_cpu_temp_c, read_throttled_flags

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(REPO_DIR, "config.json")
UPDATE_UNIT = "stereorec-update.service"
UPDATE_LOG = "stereorec-update.log"
# As long as systemd gives the update itself.
_UPDATE_TIMEOUT_S = 1260
_RECORDER_WAIT_S = 60.0
_LOG_UNITS = (
    "stereorec", "stereorec-update", "stereorec-live-view", "stereorec-health-check", "stereorec-failure-report@*",
)
_LOG_SESSIONS = 5
_LOG_BYTES = 1024 * 1024  # of each log, the newest part
# The speed test of a drive: this much flat out, then this long at the pace of a recording.
_SPEED_MB = 128
_SPEED_S = 30.0
# What the app calls a color: (setting, name in it)
_COLORS = {
    **{name: ("led_state_colors", name) for name in ("BOOTING", "IDLE", "RECORDING", "RECORDING_BACKUP", "RECOVERING", "ERROR")},
    "UPDATING": ("led_update_color", None),
    "TEMP_WARNING": ("led_thermal_colors", "warning"),
    "TEMP_DANGER": ("led_thermal_colors", "danger"),
}


class Refused(Exception):
    pass


def _run(*command: str, timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"{command[0]} didn't work: {exc}") from None


_RECORDING = "The camera is recording. Stop the recording first."


def _refuse_while_recording() -> None:
    report = recording_switch.read_report() or {}
    if report.get("recording") or report.get("wanted"):
        raise Refused(_RECORDING)


def version() -> dict:
    words = _run("git", "-C", REPO_DIR, "log", "-1", "--format=%h %cs").stdout.split()
    return {"version": words[0], "date": words[1]} if len(words) == 2 else {"version": "unknown", "date": ""}


def _hours(free: float, config: Config) -> float:
    """How much video fits."""
    bytes_per_hour = (config.bitrate + (config.audio_bitrate if config.audio_enabled else 0)) / 8 * 3600
    return round(max(0.0, free - config.min_free_mb * 2**20) / bytes_per_hour, 1)


def info(folders: Dict[str, str]) -> dict:
    config = Config.load()
    names = {os.path.basename(drive.device): drive.label for drive in list_usb_drives(config)}
    drives = []
    for device, folder in folders.items():
        try:
            free = shutil.disk_usage(folder).free
        except OSError:
            continue
        drives.append({"name": names.get(device) or device, "free": free, "hours": _hours(free, config)})
    return {**version(), "temperature": read_cpu_temp_c(), "drives": drives}


def ready() -> dict:
    """Everything that matters before a game. The app judges it, so only facts here."""
    from tools import check_for_update

    config = Config.load()
    mounts, drives = _proc_mounts(), []
    for drive in list_usb_drives(config):
        mount = _mountpoint_of(drive.device, mounts)
        try:
            hours = _hours(shutil.disk_usage(mount).free, config) if mount else 0.0
        except OSError:
            hours = 0.0
        name = drive.label or os.path.basename(drive.device)
        drives.append({
            "name": name, "device": os.path.basename(drive.device),
            "writable": bool(mount) and is_writable_dir(mount), "hours": hours,
        })
    report = recording_switch.read_report()
    newer = None  # GitHub can't be reached
    if check_for_update.git_fetch():
        here = check_for_update.git_rev_parse("HEAD")
        newest = check_for_update.newest_release(here) if here else None
        newer = here != newest if here and newest else None
    return {
        **version(),
        "newer": newer,
        "recorder": report is not None,
        "recording": bool(report and (report["recording"] or report["wanted"])),
        "by_itself": config.auto_start and _run("systemctl", "is-enabled", "stereorec").stdout.strip() == "enabled",
        "labels": list(config.usb_labels()),
        "drives": drives,
        "microphone": resolve_audio_device(config) is not None,
        "temperature": read_cpu_temp_c(),
        "throttled": read_throttled_flags(),
        "clock": time.time(),
    }


def measure() -> dict:
    """For the app's endurance test, which asks this all the time. So nothing slow, and no drives."""
    report = recording_switch.read_report()
    if report is None:
        raise Refused("The recorder doesn't answer.")
    return {
        "wanted": report["wanted"],
        "recording": report["recording"],
        "problem": report["problem"],
        "progress": report.get("progress"),
        "camera_temperature": report.get("camera_temperature"),
        "temperature": read_cpu_temp_c(),
        "throttled": read_throttled_flags(),
    }


def speed(device: str) -> dict:
    """How fast a drive is, and how long it pauses, see hardware_test.test_drive. Takes up to a minute."""
    from tools import hardware_test

    _refuse_while_recording()
    if recording_pause.is_requested():
        raise Refused("Videos are being copied, or copying was just broken off. Try again in 5 minutes.")
    config, mounts = Config.load(), _proc_mounts()
    # Only a drive that ready shows, so no path from outside is ever used.
    known = [drive.device for drive in list_usb_drives(config) if os.path.basename(drive.device) == device]
    mount = _mountpoint_of(known[0], mounts) if known else None
    if not mount:
        raise Refused("This drive isn't in the camera any more.")
    bytes_per_s = (config.bitrate + config.audio_bitrate) / 8 * 1.05
    try:
        if free_space_mb(mount) < config.min_free_mb + _SPEED_MB + bytes_per_s * _SPEED_S / 2**20:
            return {"error": "It's full, so its speed can't be measured"}
        return hardware_test.test_drive(mount, bytes_per_s, _SPEED_S, _SPEED_MB)
    except OSError as exc:
        return {"error": f"Writing to it failed ({exc.strerror or exc})"}


def update() -> dict:
    """Install the newest version now. The same update the timer does, so with the same checks."""
    from tools import check_for_update

    if recording_switch.in_use():  # what the updater itself goes by
        raise Refused(_RECORDING)
    if recording_pause.is_requested():
        raise Refused("Videos are being copied, or copying was just broken off. Try again in 5 minutes.")
    if not check_for_update.git_fetch():
        raise Refused("The camera can't reach GitHub. Is your router connected to the internet?")
    old = check_for_update.git_rev_parse("HEAD")
    if not old:
        raise Refused("The camera can't tell which version it has.")
    newest = check_for_update.newest_release(old)
    if not newest:
        raise Refused("The newest version isn't signed with a key this camera trusts, so it wasn't installed.")
    if old == newest:
        return {"updated": False, **version()}
    _run("systemctl", "start", UPDATE_UNIT, timeout=_UPDATE_TIMEOUT_S)
    if check_for_update.git_rev_parse("HEAD") == old:
        raise Refused(f"The update didn't work, so the camera kept its old version. {_why_not()}".strip())
    deadline = time.monotonic() + _RECORDER_WAIT_S
    while recording_switch.read_report() is None:
        if time.monotonic() > deadline:
            raise Refused("The update is installed, but the recorder doesn't answer yet. Check the camera in a minute.")
        time.sleep(0.5)
    return {"updated": True, **version()}


def _why_not() -> str:
    """The last problem in the updater's log."""
    lines = _tail(os.path.join(Config.load().fallback_log_dir, UPDATE_LOG)).splitlines()
    for line in reversed(lines):
        for level in (" CRITICAL ", " ERROR ", " WARNING "):
            if level in line:
                return line.split(level, 1)[1]
    return ""


def power(action: str) -> dict:
    """action: poweroff or reboot. Two seconds later, so the answer still gets out."""
    _refuse_while_recording()
    result = _run(
        "systemd-run", "--quiet", "--on-active=2", "--timer-property=AccuracySec=100ms", "systemctl", action
    )
    if result.returncode != 0:
        raise Refused(result.stderr.strip() or "It didn't work.")
    return {}


def passwords() -> dict:
    from tools import live_view_network

    try:
        ssid, wifi_password, page_password = live_view_network.passwords()
    except (OSError, KeyError):
        raise Refused("The live view isn't set up on this camera.") from None
    return {
        "network": ssid, "wifi_password": wifi_password,
        "page": f"http://{live_view_network.ADDRESS}", "page_password": page_password,
    }


def colors() -> dict:
    """The LED colors the camera uses now, whether they come from config.json or not."""
    config = Config.load()
    values = {}
    for name, (setting, key) in _COLORS.items():
        value = getattr(config, setting)
        values[name] = list(value.get(key, (0, 0, 0)) if key else value)
    values.update(
        RECORDING_BACKUP=list(config.backup_color()),
        TEMP_WARNING=list(config.thermal_color("warning")),
        TEMP_DANGER=list(config.thermal_color("danger")),
    )
    return {"enabled": config.led_enabled, "leds": config.led_count, "colors": values}


def _color(name: str, parts: List[str]) -> List[int]:
    if name not in _COLORS:
        raise Refused(f"The camera doesn't know the LED color {name}.")
    if len(parts) != 3 or not all(part.isascii() and part.isdecimal() and int(part) <= 255 for part in parts):
        raise Refused("A color is three numbers from 0 to 255.")
    return [int(part) for part in parts]


def show_color(name: str, parts: List[str]) -> dict:
    color = _color(name, parts)
    _refuse_while_recording()
    if recording_switch.read_report() is None:
        raise Refused("The recorder doesn't answer, so it can't show colors.")
    config = Config.load()
    if not config.led_enabled or not config.led_count:
        raise Refused("The LEDs are turned off in the camera's settings.")
    led_control.show(tuple(color))
    return {}


def end_show_color() -> dict:
    led_control.end_show()
    return {}


def set_colors(items: List[str]) -> dict:
    """Change only these colors in config.json. The file as it was stays next to it, as config.json.old."""
    new = {}
    for item in items:
        name, _, value = item.partition("=")
        new[name] = _color(name, value.split(","))
    _refuse_while_recording()
    path, config = os.environ.get("STEREOREC_CONFIG") or CONFIG_FILE, Config.load()
    try:
        with open(path, "rb") as fh:
            old = fh.read()
        settings = json.loads(old)
        if not isinstance(settings, dict):
            raise ValueError
    except FileNotFoundError:
        old, settings = None, {}
    except ValueError:
        raise Refused("The camera's config.json has a mistake in it, so nothing was changed. Correct it first.") from None
    except OSError as exc:
        raise Refused(f"The camera's config.json can't be read: {exc.strerror or exc}") from None
    # A map in the file replaces the whole default one, so it has to be complete.
    maps = {setting: {k: list(v) for k, v in getattr(config, setting).items()} for setting, key in _COLORS.values() if key}
    for name, color in new.items():
        setting, key = _COLORS[name]
        if key:
            maps[setting][key] = color
        settings[setting] = maps[setting] if key else color
    text = json.dumps(settings, indent=2, ensure_ascii=False)
    # Lists of numbers on one line, as people write them. A text can't match: it has no line breaks.
    text = re.sub(r"\[\n[\d\s,]*\]", lambda found: "[" + " ".join(found.group()[1:-1].split()) + "]", text)
    try:
        if old is not None:
            _replace(path + ".old", old, path)
        _replace(path, (text + "\n").encode("utf-8"), path)
    except OSError as exc:
        raise Refused(f"The colors can't be saved: {exc.strerror or exc}") from None
    led_control.end_show()
    led_control.colors_changed()
    return {}


def _replace(path: str, content: bytes, like: str) -> None:
    """Write a file in one go, with the owner and permissions of the file ``like``."""
    try:
        was = os.stat(like)
    except FileNotFoundError:
        was = None
    atomic_write_bytes(path, content)
    os.chmod(path, was.st_mode & 0o777 if was else 0o644)
    if was and hasattr(os, "chown"):
        os.chown(path, was.st_uid, was.st_gid)


def _tail(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - _LOG_BYTES))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def logs(folders: Dict[str, str]) -> dict:
    """The system's and the kernel's log since power-up, and the recorder's own logs of the last sessions."""
    units: List[str] = [word for unit in _LOG_UNITS for word in ("-u", unit)]
    parts = [("System log since power-up", _run("journalctl", "-b", "--no-pager", "-n", "20000", *units, timeout=60).stdout)]
    # USB drives that come and go only show up here.
    parts.append(("Kernel log since power-up", _run("journalctl", "-b", "-k", "--no-pager", "-n", "5000", timeout=60).stdout))
    found = [path for folder in folders.values() for path in glob.glob(os.path.join(folder, "*", "logs", "stereorec.log"))]
    found.sort(key=lambda path: path.split(os.sep)[-3], reverse=True)
    parts += [(path, _tail(path)) for path in found[:_LOG_SESSIONS]]
    return {"text": "\n".join(f"===== {title}\n{text}" for title, text in parts)}
