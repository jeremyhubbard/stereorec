#!/usr/bin/env python3
"""Test the real camera, encoder, microphone and USB drives, and save one report.

    sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/hardware_test.py

Takes about 12 minutes. It stops the recorder and always starts it again at the end,
also after Ctrl-C or a lost SSH connection. Steps:

1. system    Versions, memory, drives and settings.
2. drives    Every USB drive: top speed, then writing at the recording's pace to see
             how often, and for how long, the drive pauses.
3. frames    tools/test_frame_size.py: which frame size keeps both eyes whole at 30 fps.
4. recorder  The real service records for a few minutes and is stopped: gaps,
             restarts, and whether the end of the video was saved.

Results go to STEREOREC/hardware_tests/<time>/ on the USB drive.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from typing import Dict, List, Optional

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec.config import Config  # noqa: E402
from stereorec.usb_manager import UsbManager  # noqa: E402
from stereorec.util import SESSION_ROOT_NAME, ensure_dir, free_space_mb  # noqa: E402
from tools import test_frame_size  # noqa: E402

SERVICE = "stereorec"
UPDATE_TIMER = "stereorec-update.timer"
CHUNK = 64 * 1024
BURST_MB = 256
BURST_MAX_S = 30.0  # a slow drive doesn't need the whole BURST_MB to be measured
BURST_STEP = 4 * 2**20
PAUSE_S = 0.25  # a write that takes longer counts as a pause
DRIVES_WAIT_S = 8.0

SYSTEM_COMMANDS = {
    "model": "tr -d '\\0' < /proc/device-tree/model",
    "os": "grep PRETTY_NAME /etc/os-release; uname -r",
    "memory": "free -m",
    "drives": "lsblk -o NAME,MODEL,TRAN,FSTYPE,LABEL,SIZE,MOUNTPOINT; lsusb -t",
    "cameras": "rpicam-hello --list-cameras",
    "packages": "dpkg-query -W 'python3-picamera2' 'libcamera*' ffmpeg",
    "python": f"{sys.executable} --version; {sys.executable} -m pip freeze"
    " | grep -iE 'blinka|neopixel|rpi.ws281x'",
    "version": f"git -C {REPO_DIR} log -1 --oneline",
    "throttled": "vcgencmd get_throttled",
    "writeback": "sysctl vm.dirty_ratio vm.dirty_background_ratio vm.dirty_expire_centisecs",
}


def shell(command: str, timeout: float = 30) -> str:
    try:
        result = subprocess.run(
            command, shell=True, capture_output=True, text=True, errors="replace", timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return "(timed out)"
    return (result.stdout + result.stderr).strip()


def systemctl(*args: str) -> bool:
    return subprocess.run(["systemctl", *args], timeout=150).returncode == 0


# -- 2. drives -----------------------------------------------------------------


def test_drive(folder: str, bytes_per_s: float, seconds: float, burst_mb: int = BURST_MB) -> dict:
    """Write to a drive flat out, then at the recording's pace. Removes its test file."""
    path = os.path.join(folder, ".stereorec_drive_test")
    chunk = os.urandom(CHUNK)
    pauses: List[List[float]] = []
    behind = 0.0
    try:
        with open(path, "wb", buffering=0) as fh:
            start = time.monotonic()
            burst = 0
            while burst < burst_mb * 2**20 and time.monotonic() - start < BURST_MAX_S:
                for _ in range(BURST_STEP // CHUNK):
                    fh.write(chunk)
                os.fsync(fh.fileno())  # or this would only measure RAM
                burst += BURST_STEP
            burst_s = time.monotonic() - start

            start = time.monotonic()
            for number in range(int(bytes_per_s * seconds / CHUNK)):
                due = start + number * CHUNK / bytes_per_s
                time.sleep(max(0.0, due - time.monotonic()))
                before = time.monotonic()
                fh.write(chunk)
                after = time.monotonic()
                if after - before > PAUSE_S:
                    pauses.append([round(before - start, 1), round(after - before, 2)])
                behind = max(behind, after - due)
            before = time.monotonic()
            os.fsync(fh.fileno())
            flush_s = time.monotonic() - before
    finally:
        if os.path.exists(path):
            os.unlink(path)
    return {
        "top_speed_mb_per_s": round(burst / 2**20 / max(burst_s, 1e-6), 1),
        "needed_mb_per_s": round(bytes_per_s / 2**20, 2),
        "most_behind_s": round(behind, 2),
        "pauses": pauses,  # [when, how long], in seconds
        "final_flush_s": round(flush_s, 2),
    }


def test_drives(config: Config, mounts: Dict[str, str], seconds: float) -> dict:
    bytes_per_s = (config.bitrate + config.audio_bitrate) / 8 * 1.05
    needed_mb = BURST_MB + bytes_per_s * seconds / 2**20
    results = {}
    for name, mount in mounts.items():
        print(f"  {name}: about {seconds + BURST_MAX_S:.0f} s ...")
        if free_space_mb(mount) < needed_mb + 100:
            results[name] = {"error": "not enough free space"}
            continue
        try:
            results[name] = test_drive(mount, bytes_per_s, seconds)
        except OSError as exc:
            results[name] = {"error": str(exc)}
        print(f"  {name}: {results[name]}")
    return results


# -- 4. recorder ---------------------------------------------------------------


def newest_session(mounts: Dict[str, str], since: float) -> Optional[str]:
    found = [
        path
        for mount in mounts.values()
        for path in glob.glob(os.path.join(mount, SESSION_ROOT_NAME, "*", "state.json"))
        if os.path.getmtime(path) >= since
    ]
    return os.path.dirname(max(found, key=os.path.getmtime)) if found else None


def check_session(session: str, stopped_at: float) -> dict:
    """What the recorder saved, and how much of the end is missing."""
    with open(os.path.join(session, "state.json"), encoding="utf-8") as fh:
        state = json.load(fh)
    files = {}
    for name in state["video_files"]:
        try:
            files[name] = test_frame_size.probe(os.path.join(session, name))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            files[name] = {"error": str(exc)}

    log = ""
    for path in glob.glob(os.path.join(session, "logs", "stereorec.log")):
        with open(path, encoding="utf-8", errors="replace") as fh:
            log = fh.read()
    result = {
        "session": session,
        "state": state["state"],
        "marked_as_recording": state["recording_active"],
        "files": files,
        "problems_logged": re.findall(r"^\d{4}-\S+ \S+ (?:WARNING|ERROR|CRITICAL) .*", log, re.M),
        "drive_backlog": re.findall(r"\S+: \d+ MB, at most .*", log),
    }
    starts = re.findall(r"^(\d{4}-\S+ \S+),\d+ .*Recording started: .*", log, re.M)
    last = files[state["video_files"][-1]] if state["video_files"] else {}
    if starts and last.get("duration_s"):
        started = datetime.datetime.strptime(starts[-1], "%Y-%m-%d %H:%M:%S").timestamp()
        # Whole seconds in the log, and the first frame takes a moment: +-2 s is normal.
        result["missing_at_the_end_s"] = round(stopped_at - started - last["duration_s"], 1)
    return result


def test_recorder(mounts: Dict[str, str], seconds: float) -> dict:
    began = time.time()
    if not systemctl("start", SERVICE):
        return {"error": "the service didn't start"}
    print(f"  recording for {seconds:.0f} s ...")
    time.sleep(seconds)
    stopped_at = time.time()
    clean = systemctl("stop", SERVICE)
    stop_s = round(time.time() - stopped_at, 1)
    session = newest_session(mounts, began)
    result = check_session(session, stopped_at) if session else {"error": "no session was saved"}
    return {"stopped_cleanly": clean, "stop_took_s": stop_s, **result}


# ------------------------------------------------------------------------------


def _exit_on_signal(signum, frame) -> None:
    signal.signal(signum, signal.SIG_IGN)
    sys.exit(1)  # runs the clean-up in main()


def run_steps(args: argparse.Namespace, config: Config, usb: UsbManager) -> int:
    time.sleep(DRIVES_WAIT_S)  # the first poll mounts the drives
    mounts = usb.mounts()
    if not mounts:
        print("No usable USB drive found.")
        return 1
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(next(iter(mounts.values())), SESSION_ROOT_NAME, "hardware_tests", stamp)
    ensure_dir(out_dir)
    results: dict = {"mounts": mounts, "config": dataclasses.asdict(config)}

    steps = {
        "system": lambda: {name: shell(cmd) for name, cmd in SYSTEM_COMMANDS.items()},
        "drives": lambda: test_drives(config, mounts, args.drive_seconds),
        "frames": lambda: test_frame_size.compare(out_dir, args.clip_seconds),
        "recorder": lambda: test_recorder(mounts, args.record_seconds),
    }
    for number, (name, step) in enumerate(steps.items(), 1):
        print(f"\n[{number}/{len(steps)}] {name}")
        try:
            results[name] = step()
        except Exception as exc:  # later steps are still worth running
            traceback.print_exc()
            results[name] = {"error": f"{type(exc).__name__}: {exc}"}
        # After every step, so an interrupted test still leaves something.
        with open(os.path.join(out_dir, "results.json"), "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2)
    with open(os.path.join(out_dir, "kernel.log"), "w", encoding="utf-8") as fh:
        fh.write(shell("dmesg -T"))
    log = os.path.join(results["recorder"].get("session", ""), "logs", "stereorec.log")
    if os.path.isfile(log):
        shutil.copyfile(log, os.path.join(out_dir, "stereorec.log"))
    print(json.dumps(results["recorder"], indent=2))
    print(f"\nDone. Copy this folder: {out_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Test the camera, encoder, mic and USB drives.")
    parser.add_argument("--drive-seconds", type=float, default=90, help="per drive (default 90)")
    parser.add_argument("--clip-seconds", type=float, default=15, help="per frame size (default 15)")
    parser.add_argument("--record-seconds", type=float, default=300, help="real recording (default 300)")
    args = parser.parse_args()
    if os.geteuid() != 0:
        print("Run this with sudo.")
        return 1

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _exit_on_signal)
    test_frame_size.use_recorder_config()
    config = Config.load()
    # An update partway through would restart the recorder and take the camera.
    timer_was_on = systemctl("is-active", "--quiet", UPDATE_TIMER)
    usb = UsbManager(config)
    usb_started = False
    try:
        if timer_was_on:
            systemctl("stop", UPDATE_TIMER)
        if not systemctl("stop", SERVICE):
            print("Could not stop the recorder.")
            return 1
        usb.start()
        usb_started = True
        return run_steps(args, config, usb)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 1
    finally:
        print("Starting the recorder again ...")
        try:
            systemctl("stop", SERVICE)  # if interrupted while it was recording
            if usb_started:
                usb.stop()
                usb.unmount_owned()
        finally:
            systemctl("start", SERVICE)
            if timer_was_on:
                systemctl("start", UPDATE_TIMER)


if __name__ == "__main__":
    sys.exit(main())
