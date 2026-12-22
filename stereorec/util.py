"""Durable filesystem primitives and small hardware-reading helpers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Optional

# Folder on each USB drive that holds the session folders and the tools' logs.
SESSION_ROOT_NAME = "STEREOREC"

THERMAL_ZONE_PATH = "/sys/class/thermal/thermal_zone0/temp"


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _fsync_dir(dirpath: str) -> None:
    dirfd = os.open(dirpath, os.O_RDONLY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def fsync_file(path: str) -> None:
    """Flush everything written to ``path`` so far (by any process) to the drive."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write ``data`` to ``path`` durably: temp file + fsync, rename, fsync dir."""
    dirpath = os.path.dirname(path) or "."
    ensure_dir(dirpath)
    fd, tmp_path = tempfile.mkstemp(dir=dirpath, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    _fsync_dir(dirpath)


def atomic_write_json(path: str, obj: Any) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=2, sort_keys=True).encode("utf-8"))


def is_writable_dir(path: str, probe_name: str = ".stereorec_write_probe") -> bool:
    """True if a small file can be created and deleted in ``path`` right now.

    Catches what os.access() can't: a drive that was yanked, or whose filesystem
    went read-only after an error (errors=remount-ro).
    """
    probe_path = os.path.join(path, probe_name)
    try:
        with open(probe_path, "wb") as fh:
            fh.write(b"ok")
        os.unlink(probe_path)
        return True
    except OSError:
        return False


def free_space_mb(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / (1024 * 1024)


def read_cpu_temp_c() -> Optional[float]:
    """Read the SoC temperature in Celsius, or None if no thermal zone is readable."""
    try:
        with open(THERMAL_ZONE_PATH, "r", encoding="utf-8") as fh:
            millidegrees = int(fh.read().strip())
        return millidegrees / 1000.0
    except (OSError, ValueError):
        return None


def read_throttled_flags() -> Optional[str]:
    """Best-effort read of the RPi under-voltage/throttling bitmask via ``vcgencmd``.

    Returns just the hex bitmask, e.g. ``"0x50005"`` (any nonzero bit means an
    under-voltage, frequency-capping, or throttling event has occurred either
    now or since boot -- see the "Bit" table in vcgencmd's docs), or None if
    vcgencmd isn't available (e.g. off-Pi, not on PATH, or unexpected output).
    """
    try:
        result = subprocess.run(
            ["vcgencmd", "get_throttled"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = result.stdout.strip()
    _, _, value = output.partition("=")
    return value or None


def read_recent_kernel_log(max_lines: int = 20) -> Optional[str]:
    """Best-effort tail of the kernel ring buffer (``dmesg -T``), newest last.

    Meant to be called right at stall/fault detection to catch USB/xhci or
    CSI/unicam driver messages timed close to the event -- those don't show
    up anywhere else in this app's own logging. Returns None off-Pi, without
    permission, or if dmesg isn't on PATH.
    """
    try:
        result = subprocess.run(
            ["dmesg", "-T"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    return "\n".join(lines[-max_lines:])


def read_recent_journal(seconds: int = 10, unit: str = "stereorec") -> Optional[str]:
    """Best-effort tail of the last ``seconds`` of the systemd journal for ``unit``.

    Meant to be called right at stall/fault detection. This is the only place
    that ever sees libcamera's own stderr output when LIBCAMERA_LOG_LEVELS is
    set for a debugging session (see README_pi4.md's camera-stall
    troubleshooting) -- that output reaches the journal, never stereorec.log.
    Expect some overlap with this app's own just-emitted log lines, since
    StandardOutput=journal mirrors them there too. Returns None off-Pi,
    without permission, or if journalctl isn't on PATH.
    """
    try:
        result = subprocess.run(
            [
                "journalctl",
                "-u", unit,
                "--no-pager",
                "-o", "short-precise",
                "--since", f"-{seconds}s",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_git_version(repo_dir: str = REPO_DIR) -> str:
    """Best-effort ``<short hash>[+dirty]`` for the code actually running.

    /opt/stereorec is a git working tree specifically so it can be updated in
    place (see README_pi4.md's "Auto-updating over Ethernet") -- which means
    the running process's actual version is easy to lose track of across
    auto-update restarts. Meant to be logged once at startup. Returns
    "unknown" rather than raising if git isn't available or this isn't a git
    checkout (e.g. this dev machine).
    """
    try:
        hash_result = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if hash_result.returncode != 0:
        return "unknown"
    version = hash_result.stdout.strip()
    if not version:
        return "unknown"

    try:
        status_result = subprocess.run(
            ["git", "-C", repo_dir, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if status_result.returncode == 0 and status_result.stdout.strip():
            version += "+dirty"
    except (OSError, subprocess.SubprocessError):
        pass

    return version
