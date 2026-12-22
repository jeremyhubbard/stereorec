#!/usr/bin/env python3
"""list_usb_drives.py -- show the USB drives StereoRec can see, in priority order.

Use it to find a USB port's id for usb_port_priority: plug a drive into the
port you want as the primary, run this, and read the PORT column. Read-only:
it never mounts, unmounts, or writes anything.

Usage:
    sudo STEREOREC_CONFIG=/opt/stereorec/config.json python3 tools/list_usb_drives.py
"""

from __future__ import annotations

import os
import sys

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec.config import Config  # noqa: E402
from stereorec.usb_manager import (  # noqa: E402
    _mountpoint_of,
    _proc_mounts,
    drive_key,
    list_usb_drives,
)


def main() -> int:
    config = Config.load()
    for problem in config.problems:
        print(f"WARNING: config: {problem}", file=sys.stderr)
    labels = config.usb_labels()
    drives = list_usb_drives(config)
    if not drives:
        print("No USB storage drives with a supported filesystem found.")
        print("(Supported: vfat/FAT32, exFAT, ext2/3/4, NTFS. Check with: lsblk -f)")
        return 1

    # Same order the recorder uses: configured labels first, then by port.
    labelled = [d for d in (next((x for x in drives if x.label == lbl), None) for lbl in labels) if d]
    ordered = labelled + [d for d in drives if d not in labelled]
    mounts = _proc_mounts()

    print(f"{'#':<3}{'PORT':<10}{'DEVICE':<12}{'FS':<7}{'SIZE':>9}  {'LABEL':<14}{'USED AS':<34}MOUNTED AT")
    for i, d in enumerate(ordered, 1):
        if d in labelled:
            used_as = d.label
        elif config.use_any_usb_drive:
            used_as = drive_key(d)
        else:
            used_as = "(ignored: use_any_usb_drive off)"
        size = f"{d.size / 1e9:.1f}G"
        mounted = _mountpoint_of(d.device, mounts) or "-"
        print(
            f"{i:<3}{d.port or '?':<10}{d.device:<12}{d.fstype:<7}{size:>9}  "
            f"{d.label or '-':<14}{used_as:<34}{mounted}"
        )
    print()
    for lbl in labels:
        same = [d for d in drives if d.label == lbl]
        if len(same) > 1:
            print(
                f"WARNING: {len(same)} drives are labelled {lbl}. Both are used, but which one "
                f"is the primary depends on the port. Relabel one (e.g. "
                f"sudo exfatlabel {same[1].device} STEREOBAK) to choose."
            )
    print("Drive #1 is the primary; the recorder fails over down the list.")
    print(f"usb_port_priority is currently: {list(config.usb_port_priority) or 'not set (port number order)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
