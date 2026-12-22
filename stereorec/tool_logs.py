"""Logging shared by the short-lived scripts in tools/.

Each writes its own log to fallback_log_dir (RAM, never the SD card) and copies
it to the USB drive, next to the session folders, when one is mounted.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import time

from stereorec.config import Config
from stereorec.usb_manager import resolve_mount
from stereorec.util import SESSION_ROOT_NAME, ensure_dir

logger = logging.getLogger(__name__)


def setup_logging(config: Config, filename: str) -> None:
    """Log to the console (the journal, under systemd) and to a file in RAM."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, config.log_level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)

    try:
        ensure_dir(config.fallback_log_dir)
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(config.fallback_log_dir, filename),
            maxBytes=config.log_max_bytes,
            backupCount=config.log_backup_count,
        )
        handler.setFormatter(fmt)
        root.addHandler(handler)
    except OSError as exc:
        logger.warning("Could not attach RAM log handler: %s", exc)


def copy_to_usb(config: Config, filename: str, subdir: str, wait_s: float = 0) -> None:
    """Copy a file from fallback_log_dir to <drive>/STEREOREC/<subdir>/.

    Waits up to wait_s for a drive to be mounted. Does nothing without one.
    """
    deadline = time.monotonic() + wait_s
    mount = resolve_mount(config)
    while not mount and time.monotonic() < deadline:
        time.sleep(1)
        mount = resolve_mount(config)
    src = os.path.join(config.fallback_log_dir, filename)
    if not mount or not os.path.isfile(src):
        return
    dest_dir = os.path.join(mount, SESSION_ROOT_NAME, subdir)
    try:
        ensure_dir(dest_dir)
        shutil.copyfile(src, os.path.join(dest_dir, filename))
    except OSError as exc:
        logger.warning("Could not copy %s to USB: %s", filename, exc)
