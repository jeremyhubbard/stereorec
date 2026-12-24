"""USB drive detection, mounting, and hotplug polling.

Finds the drives the recorder may write to, in priority order:

1. Drives with the configured labels (usb_label, then backup_usb_label),
   resolved via /dev/disk/by-label + /proc/mounts, or by scanning mount_roots.
2. If use_any_usb_drive is set, every other USB storage drive, ordered by
   physical USB port (usb_port_priority first, then by port number).

USB drives that nothing has mounted are mounted under auto_mount_dir (needed
on a headless Pi, where only fstab entries get mounted) and unmounted again on
shutdown. The disk the OS runs from is never touched, even when it's a USB SSD.

A write-probe on every poll also catches a stale/half-unmounted drive that still
shows up on paper. This module only reports which drives are usable; choosing
which one to record to (failover) is the orchestrator's job.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections import Counter
from typing import Dict, List, Optional, Sequence, Set, Tuple

from stereorec.config import Config
from stereorec.util import ensure_dir, is_writable_dir

logger = logging.getLogger(__name__)

_PROBE_FILENAME = ".stereorec_write_probe"

# lsblk FSTYPE -> mount -t value (None: let mount detect it).
_SUPPORTED_FS: Dict[str, Optional[str]] = {
    "vfat": None,
    "exfat": None,
    "ext2": None,
    "ext3": None,
    "ext4": None,
    "ntfs": "ntfs3",
}
_EXT_FS = {"ext2", "ext3", "ext4"}
# ext: if the kernel finds an error while recording, stop writing (the filesystem
# goes read-only) instead of carrying on into a damaged filesystem. The write
# probe then fails and the recorder fails over to the next drive.
_EXT_MOUNT_OPTIONS = "noatime,errors=remount-ro"
# A USB disk with any partition mounted here holds the OS: never use it.
_SYSTEM_MOUNTPOINTS = ("/", "/boot", "/boot/firmware")
_PORT_RE = re.compile(r"^\d+-\d+(\.\d+)*$")
_DISK_RE = re.compile(r"^/dev/sd[a-z]+\d*$")
_MOUNT_TIMEOUT_S = 30
# At shutdown, how long a running e2fsck may take to finish, and then how long to
# wait after asking it to stop. Must fit in the service's TimeoutStopSec.
_FSCK_FINISH_S = 15
_FSCK_CANCEL_S = 10
_FSCK_CANCELED = 32  # e2fsck exit code bit


@dataclasses.dataclass(frozen=True)
class UsbDrive:
    device: str  # partition (or whole disk) to mount, e.g. /dev/sda1
    disk: str  # kernel disk name, e.g. sda
    port: str  # USB port id, e.g. "2-1" or "1-1.3"; "" if unknown
    fstype: str
    label: str
    uuid: str
    size: int  # bytes
    connection: str = ""  # a new number each time a disk appears; "" if unknown

    @property
    def ident(self) -> "Ident":
        return (self.device, self.uuid, self.connection)


# (device, uuid, connection). A drive that drops out for a moment can come back between two polls
# with the same name, so only the connection tells that it's not the same broken one any more.
Ident = Tuple[str, str, str]


# -- discovery -------------------------------------------------------------


def list_usb_drives(config: Config) -> List[UsbDrive]:
    """USB storage drives with a supported filesystem, in port-priority order.

    Uses lsblk (util-linux). Returns [] off Linux or if lsblk fails. For each
    disk, the largest partition with a supported filesystem is used.
    """
    try:
        result = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,TYPE,FSTYPE,LABEL,UUID,TRAN,SIZE"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    try:
        disks = json.loads(result.stdout).get("blockdevices") or []
    except ValueError:
        return []

    system_devs = _system_dev_numbers()
    drives: List[UsbDrive] = []
    for disk in disks:
        if disk.get("type") != "disk" or disk.get("tran") != "usb":
            continue
        parts = [c for c in disk.get("children") or [] if c.get("type") == "part"]
        candidates = parts or [disk]
        if any(_dev_number("/dev/" + d["name"]) in system_devs for d in [disk] + parts):
            continue  # the OS runs from this disk
        usable = [p for p in candidates if (p.get("fstype") or "") in _SUPPORTED_FS]
        if not usable:
            continue
        best = max(usable, key=lambda p: int(p.get("size") or 0))
        drives.append(
            UsbDrive(
                device="/dev/" + best["name"],
                disk=disk["name"],
                port=_usb_port(disk["name"]),
                fstype=best["fstype"],
                label=best.get("label") or "",
                uuid=best.get("uuid") or "",
                size=int(best.get("size") or 0),
                connection=_connection(disk["name"]),
            )
        )
    priority = list(config.usb_port_priority)
    return sorted(drives, key=lambda d: (_port_sort_key(d.port, priority), d.disk))


def _system_dev_numbers() -> Set[int]:
    nums: Set[int] = set()
    for mountpoint in _SYSTEM_MOUNTPOINTS:
        try:
            nums.add(os.stat(mountpoint).st_dev)
        except OSError:
            continue
    return nums


def _dev_number(path: str) -> Optional[int]:
    try:
        return os.stat(path).st_rdev
    except OSError:
        return None


def _usb_port(disk: str) -> str:
    """USB port id of a disk from its sysfs path, e.g. .../usb2/2-1/2-1:1.0/... -> "2-1"."""
    try:
        path = os.path.realpath(f"/sys/block/{disk}")
    except OSError:
        return ""
    ports = [part for part in path.split("/") if _PORT_RE.match(part)]
    return ports[-1] if ports else ""


def _connection(disk: str) -> str:
    """The kernel's number for this appearance of a disk. It never uses one twice."""
    try:
        with open(f"/sys/block/{disk}/diskseq", "r", encoding="ascii") as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return ""


def _port_sort_key(port: str, priority: Sequence[str]) -> Tuple:
    if port in priority:
        return (0, priority.index(port), ())
    numbers = tuple(int(n) for n in re.split(r"[-.]", port) if n.isdigit()) if port else (10**6,)
    return (1, 0, numbers)


def _proc_mounts() -> List[Tuple[str, str]]:
    """(device, mountpoint) pairs from /proc/mounts, with octal escapes decoded."""
    entries: List[Tuple[str, str]] = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    entries.append((_unescape(parts[0]), _unescape(parts[1])))
    except OSError:
        pass
    return entries


def _unescape(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mountpoint_of(device: str, mounts: List[Tuple[str, str]]) -> Optional[str]:
    try:
        target = os.path.realpath(device)
    except OSError:
        return None
    for dev, mountpoint in mounts:
        if dev.startswith("/dev/") and os.path.realpath(dev) == target:
            return mountpoint
    return None


def _has_fs_errors(device: str) -> bool:
    """True if an ext2/3/4 superblock says the filesystem has errors.

    Reads only the superblock (`dumpe2fs -h`), so it takes well under a second.
    The state line reads e.g. "clean", "not clean" (normal after a yank: the
    kernel replays the journal at mount), or "clean with errors". If it can't
    be read, returns False: mount itself will then fail or succeed on its own,
    and errors=remount-ro still guards writes.
    """
    try:
        result = subprocess.run(
            ["dumpe2fs", "-h", device], capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not read the filesystem state of %s (%s)", device, exc)
        return False
    for line in result.stdout.splitlines():
        if line.startswith("Filesystem state:"):
            return "error" in line
    return False


def drive_key(drive: UsbDrive) -> str:
    """Stable, readable id for a drive without one of the configured labels.

    Includes the filesystem UUID, so a different drive later plugged into the
    same port gets its own state.json instead of inheriting the first one's.
    """
    name = drive.label or "USB"
    where = drive.port or drive.disk
    return f"{name}@{where}:{drive.uuid}" if drive.uuid else f"{name}@{where}"


# -- label resolution (also used by the standalone tools) --------------------


def resolve_mount(config: Config, label: Optional[str] = None) -> Optional[str]:
    """One-shot resolution of a recording drive's mount path, or None.

    With ``label`` given, looks for that labelled drive only. Without it,
    returns the first labelled drive in priority order (primary, then backup),
    then, if use_any_usb_drive is set, the first drive StereoRec mounted under
    auto_mount_dir. Never mounts anything itself.

    Standalone so short-lived scripts (e.g. tools/check_for_update.py) can look
    up the mount without spinning up a whole UsbManager/poller thread.
    """
    labels = (label,) if label else config.usb_labels()
    for lbl in labels:
        path = _resolve_by_label(lbl) or _scan_mount_roots(config, lbl)
        if path:
            return path
    if label or not config.use_any_usb_drive:
        return None
    prefix = config.auto_mount_dir.rstrip("/") + "/"
    auto = sorted(mp for _, mp in _proc_mounts() if mp.startswith(prefix))
    return auto[0] if auto else None


def _resolve_by_label(label: str) -> Optional[str]:
    # udev writes a space in a label as "\x20" in the link name.
    link = os.path.join("/dev/disk/by-label", label.replace(" ", "\\x20"))
    return _mountpoint_of(link, _proc_mounts())


def _scan_mount_roots(config: Config, label: str) -> Optional[str]:
    """Scan mount_roots for the labelled drive's mountpoint.

    Requires an actual mount (os.path.ismount), not just a same-named directory --
    otherwise a plain directory left on the SD card (e.g. a manually-created
    mountpoint before the real drive is mounted) would be mistaken for the USB
    drive and recording would silently land on the SD card instead.
    """
    for root in config.mount_roots:
        direct = os.path.join(root, label)
        if os.path.ismount(direct):
            return direct
        try:
            for entry in os.listdir(root):
                candidate = os.path.join(root, entry, label)
                if os.path.ismount(candidate):
                    return candidate
        except OSError:
            continue
    return None


# -- the poller ------------------------------------------------------------


class UsbManager:
    def __init__(self, config: Config):
        self.config = config
        self._lock = threading.Lock()
        # Usable drives in priority order: {drive id: mount path}. A drive id is
        # its configured label, or drive_key() for any other USB drive.
        self._mounts: Dict[str, str] = {}
        # Mounts this process owns (made, or found under auto_mount_dir):
        # mountpoint -> drive. Touched only by the poller thread, and by
        # unmount_owned() after the poller has stopped.
        self._owned: Dict[str, Ident] = {}
        # Drives that failed to mount; not retried until they're unplugged.
        self._mount_failed: Set[Ident] = set()
        # Dead mounts (device, mountpoint) that couldn't be unmounted; not tried again.
        self._stuck_mounts: Set[Tuple[str, str]] = set()
        # Background e2fsck runs (see _fsck_gate), shared with the fsck threads.
        self._fsck_lock = threading.Lock()
        self._fsck_running: Set[Ident] = set()
        self._fsck_results: Dict[Ident, bool] = {}
        self._fsck_procs: Set[subprocess.Popen] = set()
        # Log-once bookkeeping, poller thread only.
        self._dup_labels_warned: Tuple[str, ...] = ()
        self._unwritable_warned: Set[str] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="usb-poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._finish_fsck()

    def _finish_fsck(self) -> None:
        """Let running e2fsck processes end cleanly before this process exits.

        Once it has, systemd kills whatever is left in the service outright
        (KillMode=mixed), and that could cut a repair off halfway. On SIGTERM
        e2fsck stops by itself at a safe point instead.
        """
        with self._fsck_lock:
            procs = list(self._fsck_procs)
        if not procs:
            return
        logger.info("Waiting up to %ds for e2fsck to finish", _FSCK_FINISH_S)
        if self._wait_all(procs, _FSCK_FINISH_S):
            return
        logger.warning("e2fsck is still running -- asking it to stop at a safe point")
        for proc in procs:
            proc.terminate()
        if not self._wait_all(procs, _FSCK_CANCEL_S):
            logger.error("e2fsck did not stop -- it will be killed when the service exits")

    @staticmethod
    def _wait_all(procs: List[subprocess.Popen], timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while any(proc.poll() is None for proc in procs):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def mounts(self) -> Dict[str, str]:
        """Snapshot of the usable drives, in priority order: {drive id: mount path}."""
        with self._lock:
            return dict(self._mounts)

    def unmount_owned(self) -> None:
        """Unmount every drive StereoRec mounted. Call only after stop()."""
        for mountpoint in list(self._owned):
            if not self._unmount(mountpoint, lazy=False):
                self._unmount(mountpoint, lazy=True)
            self._owned.pop(mountpoint, None)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                logger.exception("USB poll iteration failed")
            self._stop.wait(self.config.usb_poll_interval_s)

    def _poll_once(self) -> None:
        labels = self.config.usb_labels()
        drives = [
            d
            for d in list_usb_drives(self.config)
            if self.config.use_any_usb_drive or d.label in labels
        ]
        present = {d.ident for d in drives}
        self._mount_failed &= present
        with self._fsck_lock:
            for ident in [i for i in self._fsck_results if i not in present]:
                del self._fsck_results[ident]  # unplugged before its result was used
        self._drop_dead_mounts(present)
        self._drop_left_over_mounts()

        label_counts = Counter(d.label for d in drives if d.label in labels)
        duplicates = tuple(sorted(lbl for lbl, n in label_counts.items() if n > 1))
        if duplicates and duplicates != self._dup_labels_warned:
            for lbl in duplicates:
                ports = ", ".join(d.port or d.disk for d in drives if d.label == lbl)
                logger.warning(
                    "%d drives are labelled %s (ports %s). Both are used: the first in port "
                    "order gets the %s slot, the other ranks after the labelled drives. "
                    "Give them different labels (e.g. STEREOBAK) to choose which is the primary",
                    label_counts[lbl],
                    lbl,
                    ports,
                    lbl,
                )
        self._dup_labels_warned = duplicates

        proc_mounts = _proc_mounts()
        labelled: Dict[str, str] = {}
        others: List[Tuple[str, str]] = []
        for drive in drives:
            is_labelled = drive.label in labels and drive.label not in labelled
            if (
                is_labelled
                and label_counts[drive.label] == 1
                and _mountpoint_of(drive.device, proc_mounts) is None
            ):
                # Not mounted yet, but an fstab x-systemd.automount point for its
                # label may exist (it only mounts the device on first access): use
                # it rather than mounting the drive a second time. Only when the
                # label is unique -- a mount found by label alone could be the other
                # drive's. (Mounted drives are matched by device in _ensure_mounted,
                # never by label: /dev/disk/by-label points at only one drive.)
                mountpoint = _scan_mount_roots(self.config, drive.label)
                if mountpoint:
                    labelled[drive.label] = mountpoint
                    continue
            mountpoint = self._ensure_mounted(drive, proc_mounts)
            if mountpoint is None:
                continue
            if is_labelled:
                labelled[drive.label] = mountpoint
            else:
                others.append((drive_key(drive), mountpoint))

        # Labelled drives that aren't USB disks or weren't found above (fstab,
        # desktop auto-mount, or a test mount under mount_roots).
        for label in labels:
            if label not in labelled:
                mountpoint = _resolve_by_label(label) or _scan_mount_roots(self.config, label)
                if mountpoint:
                    labelled[label] = mountpoint

        ordered = [(lbl, labelled[lbl]) for lbl in labels if lbl in labelled] + others
        found: Dict[str, str] = {}
        seen: Set[str] = set()
        for key, mountpoint in ordered:
            if mountpoint in seen:
                continue
            seen.add(mountpoint)
            if self._write_probe(mountpoint):
                found[key] = mountpoint
                self._unwritable_warned.discard(mountpoint)
            elif mountpoint not in self._unwritable_warned:
                # Otherwise a mounted-but-read-only drive would be skipped silently.
                logger.warning(
                    "USB drive %s is mounted at %s but not writable -- not recording to it",
                    key,
                    mountpoint,
                )
                self._unwritable_warned.add(mountpoint)

        with self._lock:
            previous = self._mounts
            self._mounts = found

        for key in list(found) + [k for k in previous if k not in found]:
            before, after = previous.get(key), found.get(key)
            if after and not before:
                logger.info("USB drive %s available at %s", key, after)
            elif before and not after:
                logger.warning("USB drive %s removed or not writable (was at %s)", key, before)
            elif before != after:
                logger.info("USB drive %s remounted at %s (was %s)", key, after, before)

    def _drop_dead_mounts(self, present: Set[Ident]) -> None:
        """Lazily unmount owned mounts whose drive was unplugged or stopped working.

        A pulled drive leaves a dead mount behind, and replugging it doesn't
        revive that mount: it has to be unmounted so it can be mounted fresh.
        """
        for mountpoint, ident in list(self._owned.items()):
            mounted = os.path.ismount(mountpoint)
            if ident in present and mounted and self._write_probe(mountpoint):
                continue
            if ident in present:
                # Still plugged in but not writable (e.g. its filesystem went
                # read-only after an error): don't remount it every poll.
                logger.warning(
                    "USB drive %s at %s stopped accepting writes -- unmounting; not "
                    "retrying until it's replugged",
                    ident[0],
                    mountpoint,
                )
                self._mount_failed.add(ident)
            else:
                logger.warning("Cleaning up dead mount %s (%s was unplugged)", mountpoint, ident[0])
            if mounted:
                self._unmount(mountpoint, lazy=True)
            else:
                self._remove_dir(mountpoint)
            self._owned.pop(mountpoint, None)

    def _drop_left_over_mounts(self) -> None:
        """The same for mounts that something else made, such as the desktop.

        The desktop doesn't always clean up after a pulled drive. Once the drive is back, its
        label would still lead to the dead mount, and it would never be used again.
        """
        roots = tuple(root.rstrip("/") + "/" for root in self.config.mount_roots)
        for device, mountpoint in _proc_mounts():
            if mountpoint in self._owned or not mountpoint.startswith(roots):
                continue
            if not _DISK_RE.match(device) or os.path.exists(device):
                continue
            if (device, mountpoint) in self._stuck_mounts:
                continue
            logger.warning("Cleaning up dead mount %s (%s was unplugged)", mountpoint, device)
            # Its folder isn't StereoRec's, so that stays.
            if not self._unmount(mountpoint, lazy=True, remove_dir=False):
                self._stuck_mounts.add((device, mountpoint))

    def _ensure_mounted(self, drive: UsbDrive, proc_mounts: List[Tuple[str, str]]) -> Optional[str]:
        ident = drive.ident
        existing = _mountpoint_of(drive.device, proc_mounts)
        if existing is not None:
            prefix = self.config.auto_mount_dir.rstrip("/") + "/"
            if existing.startswith(prefix) and existing not in self._owned:
                self._owned[existing] = ident  # left behind by an earlier run
            return existing
        if not self.config.auto_mount_usb or ident in self._mount_failed:
            return None

        if drive.fstype in _EXT_FS:
            verdict = self._fsck_gate(drive, ident)
            if verdict is None:
                return None  # still being checked
            if not verdict:
                self._mount_failed.add(ident)
                return None

        mountpoint = os.path.join(self.config.auto_mount_dir, drive.port or drive.disk)
        options = _EXT_MOUNT_OPTIONS if drive.fstype in _EXT_FS else "noatime"
        cmd = ["mount", "-o", options]
        fs_override = _SUPPORTED_FS.get(drive.fstype)
        if fs_override:
            cmd += ["-t", fs_override]
        cmd += [drive.device, mountpoint]
        try:
            ensure_dir(mountpoint)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=_MOUNT_TIMEOUT_S)
            error = result.stderr.strip() if result.returncode != 0 else None
        except (OSError, subprocess.SubprocessError) as exc:
            error = str(exc)
        if error is not None:
            logger.warning(
                "Could not mount USB drive %s (%s, label %r) at %s: %s -- not retrying "
                "until it's replugged",
                drive.device,
                drive.fstype,
                drive.label,
                mountpoint,
                error,
            )
            self._mount_failed.add(ident)
            self._remove_dir(mountpoint)
            return None

        self._owned[mountpoint] = ident
        logger.info(
            "Mounted USB drive %s (%s, label %r, port %s) at %s",
            drive.device,
            drive.fstype,
            drive.label,
            drive.port or "unknown",
            mountpoint,
        )
        return mountpoint

    def _fsck_gate(self, drive: UsbDrive, ident: Ident) -> Optional[bool]:
        """Decide whether an ext2/3/4 drive may be mounted yet.

        True = mount now, False = don't mount (errors it couldn't fix), None =
        a check is running in the background; ask again next poll.

        Most drives skip the check entirely: the kernel replays the journal by
        itself at mount, so a drive that was cleanly unmounted *or* just yanked
        mounts immediately. e2fsck runs only when the filesystem is flagged as
        having errors -- the case where mounting it as-is risks footage. The
        check runs on its own thread so other drives can mount and record
        meanwhile, and it is never killed partway through (that can leave the
        filesystem worse off).
        """
        if not self.config.fsck_before_mount:
            return True
        with self._fsck_lock:
            if ident in self._fsck_running:
                return None
            if ident in self._fsck_results:
                return self._fsck_results.pop(ident)
        if not _has_fs_errors(drive.device):
            return True

        logger.warning(
            "%s (%s) is flagged with filesystem errors -- checking it with e2fsck in the "
            "background before mounting; other drives can record meanwhile",
            drive.device,
            drive.label or "no label",
        )
        with self._fsck_lock:
            self._fsck_running.add(ident)
        threading.Thread(
            target=self._fsck_thread, args=(drive, ident), name="fsck", daemon=True
        ).start()
        return None

    def _fsck_thread(self, drive: UsbDrive, ident: Ident) -> None:
        try:
            ok = self._fsck(drive)
        except Exception:
            logger.exception("e2fsck on %s failed unexpectedly -- not mounting it", drive.device)
            ok = False
        with self._fsck_lock:
            self._fsck_running.discard(ident)
            self._fsck_results[ident] = ok

    def _fsck(self, drive: UsbDrive) -> bool:
        """Run `e2fsck -p` on a drive. False = don't mount it.

        -p ("preen") makes only the repairs that are safe without a human, the
        same ones the OS makes at boot. Its exit code is a bit mask: 1/2 =
        errors fixed, 4 = errors left unfixed, 32 = stopped early, other = couldn't run. No timeout on
        purpose: see _fsck_gate.
        """
        start = time.monotonic()
        try:
            with self._fsck_lock:
                if self._stop.is_set():
                    return False  # shutting down; it's checked again next time
                proc = subprocess.Popen(
                    ["e2fsck", "-p", drive.device],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                self._fsck_procs.add(proc)
            try:
                output = proc.communicate()[0].strip()
            finally:
                with self._fsck_lock:
                    self._fsck_procs.discard(proc)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not run e2fsck on %s (%s) -- mounting without a check", drive.device, exc)
            return True

        elapsed = time.monotonic() - start
        code = proc.returncode
        if code == 0:
            logger.info("e2fsck: %s is clean (%.1fs)", drive.device, elapsed)
            return True
        if code & _FSCK_CANCELED:
            logger.warning(
                "e2fsck on %s was stopped before it finished -- not mounting the drive; it's "
                "checked again next time",
                drive.device,
            )
            return False
        if code & 4:
            logger.error(
                "e2fsck found errors on %s that it can't fix safely -- NOT mounting it, so "
                "footage already on it isn't put at risk. Copy the footage off, then repair "
                "it by hand: sudo e2fsck -f %s\n%s",
                drive.device,
                drive.device,
                output,
            )
            return False
        if code & 3:
            logger.warning("e2fsck repaired %s (%.1fs):\n%s", drive.device, elapsed, output)
            return True
        logger.warning(
            "e2fsck could not check %s (exit %d) -- mounting anyway; errors=remount-ro "
            "still stops writes if the kernel finds a problem:\n%s",
            drive.device,
            code,
            output,
        )
        return True

    def _unmount(self, mountpoint: str, lazy: bool, remove_dir: bool = True) -> bool:
        cmd = ["umount", "-l", mountpoint] if lazy else ["umount", mountpoint]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=_MOUNT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("umount %s failed: %s", mountpoint, exc)
            return False
        if result.returncode != 0:
            logger.warning("umount %s failed: %s", mountpoint, result.stderr.strip())
            return False
        logger.info("Unmounted %s", mountpoint)
        if remove_dir:
            self._remove_dir(mountpoint)
        return True

    @staticmethod
    def _remove_dir(mountpoint: str) -> None:
        # rmdir only removes an empty directory, so it can never delete footage.
        try:
            if not os.path.ismount(mountpoint):
                os.rmdir(mountpoint)
        except OSError:
            pass

    def _write_probe(self, path: str) -> bool:
        return is_writable_dir(path, _PROBE_FILENAME)
