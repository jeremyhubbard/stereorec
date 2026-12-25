#!/usr/bin/env python3
"""What a computer can ask the camera: record, copy and delete videos, update. Run as root.

  start                             start recording, wait until it runs
  stop                              stop recording, wait until everything is on the drives
  status                            whether it's recording, as JSON
  direct SECONDS                    record straight to the computer, not to the drives, until the time
                                    is over (0: no limit) or the stop command; the video on stdout
  pause                             stop recording and don't start while videos are copied
  resume                            end the pause; recording stays off until the start command
  list                              the recordings on all drives, as JSON
  send DRIVE SESSION FILE OFFSET    one video file from OFFSET on, then its SHA-256 on stderr
  delete SESSION DRIVE FILE SHA-256 [DRIVE FILE SHA-256 ...]
                                    delete videos, if the computer's copies are the same
  info                              version, temperature and free space, as JSON
  ready                             everything that matters before a game, as JSON
  measure                           how the recording is doing right now, as JSON
  speed DRIVE                       write test data to a drive and delete it again; how fast it was, as JSON
  colors                            the LED colors, as JSON
  show-color NAME RED GREEN BLUE    try a color on the LED itself, for two minutes at most
  show-color off                    end that
  set-colors NAME=RED,GREEN,BLUE [...]
                                    save LED colors in config.json and use them right away
  update                            install the newest version from GitHub now
  restart | off                     restart the Pi, or switch it off
  passwords                         the live view's network and passwords, as JSON
  logs                              what the camera logged, as JSON
update, restart, off, show-color and set-colors do nothing while it's recording.

On a network the start command is the only way to start a recording. Without one the camera records
by itself, see stereorec/recording_switch.py.

Used by the SoccerVideoApp over SSH. Its key may run only this, as "--ssh COMMAND LINE" (see
authorized_keys on the Pi). Only delete changes a recording on the drives. It first compares every video
with the checksum of the computer's copy, and then still waits for the computer to say "delete".

The pause ends by itself PAUSE_S after the last sign of life, so a computer that disappears
halfway can't keep the camera from recording the next game.
"""

from __future__ import annotations

import functools
import glob
import hashlib
import json
import os
import select
import shlex
import sys
import time
from typing import Callable, Dict, Iterator, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stereorec import recording_pause, recording_switch  # noqa: E402
from stereorec.config import Config  # noqa: E402
from stereorec.usb_manager import _mountpoint_of, _proc_mounts, list_usb_drives  # noqa: E402
from stereorec.util import SESSION_ROOT_NAME, _fsync_dir  # noqa: E402
from tools import device_commands  # noqa: E402

PAUSE_S = 300.0
_RENEW_S = 30.0
_PAUSE_WAIT_S = 90.0
_START_WAIT_S = 45.0
_STOP_WAIT_S = 90.0
_SETTLE_S = 5.0
# While recording straight to a computer: gone if it accepts nothing for this long. The app itself
# gives up after 20 to 30 seconds without a sign of life.
_COMPUTER_GONE_S = 20.0
_CHUNK = 1024 * 1024
_PROGRESS_BYTES = 32 * _CHUNK
_VIDEO_TYPES = (".ts", ".mp4")


def drive_folders() -> Dict[str, str]:
    """{device name: STEREOREC folder} of every mounted USB drive."""
    mounts = _proc_mounts()
    folders = {}
    for drive in list_usb_drives(Config.load()):
        mount = _mountpoint_of(drive.device, mounts)
        root = os.path.join(mount, SESSION_ROOT_NAME) if mount else ""
        if root and os.path.isdir(root):
            folders[os.path.basename(drive.device)] = root
    return folders


def recordings(folders: Dict[str, str]) -> List[dict]:
    found = []
    for drive, root in folders.items():
        for session in sorted(os.listdir(root)):
            folder = os.path.join(root, session)
            if not os.path.isfile(os.path.join(folder, "state.json")):
                continue  # for example the folders with the tools' logs
            files = [
                {"name": entry.name, "size": entry.stat().st_size}
                for entry in os.scandir(folder)
                if entry.is_file(follow_symlinks=False) and entry.name.endswith(_VIDEO_TYPES)
            ]
            found.append({"drive": drive, "session": session, "files": [f for f in files if f["size"]]})
    return found


# Why it can't record. Except for the camera, which often works at the next try, waiting won't help.
_PROBLEMS = {
    "no_drive": "There's no USB drive in the camera that it can record to.",
    "drives_full": "The camera's USB drives are full.",
    "too_hot": "The camera is too hot to record. Let it cool down first.",
    "camera": "The recorder gets no picture from the lenses. Switch the camera off and on, then try again.",
}
_NOT_RUNNING = "The recorder doesn't answer. If the camera was just switched on, wait a minute."


def _wait_for(done: Callable[[dict], bool], seconds: float) -> Tuple[bool, dict]:
    """Wait for a report from the recorder that's done(). Returns whether it came, and the last one."""
    deadline = time.monotonic() + seconds
    while True:
        report = recording_switch.read_report()
        if report is not None and done(report):
            return True, report
        if time.monotonic() > deadline:
            return False, report or {}
        time.sleep(0.2)


def start() -> int:
    if recording_switch.direct_pipe():
        print("The camera is recording straight to a computer. Stop that first.", file=sys.stderr)
        return 1
    was_on = recording_switch.is_on()
    recording_pause.cancel()
    recording_switch.turn_on()
    _, report = _wait_for(
        lambda r: r["wanted"] and (r["recording"] or r["problem"] not in (None, "camera")), _START_WAIT_S
    )
    if report.get("recording"):
        return status()
    if not was_on:
        recording_switch.turn_off()  # or it would start unexpectedly, once the problem is gone
        _wait_for(lambda r: not r["wanted"], _SETTLE_S)  # so the next start doesn't see an old report
    print(_PROBLEMS.get(report.get("problem"), _NOT_RUNNING), file=sys.stderr)
    return 1


# Why a recording straight to the computer ended by itself.
_ENDED = {
    "too_hot": _PROBLEMS["too_hot"],
    "camera": _PROBLEMS["camera"],
    "start_failed": _PROBLEMS["camera"],
    "stall": "The lenses stopped delivering a picture.",
    "ffmpeg_exited": "The microphone or the video program stopped working.",
    "clock_corrected": "The camera's clock was just corrected. Please start again.",
    "drive_stuck": "The connection was too slow.",
    "no_network": "The network connection dropped.",
    "no_growth": "No more video came from the camera.",
}


def direct(seconds: int) -> int:
    report = recording_switch.read_report()
    if report is None or report["wanted"]:
        print("The camera is already recording. Stop that first." if report else _NOT_RUNNING, file=sys.stderr)
        return 1
    if recording_pause.is_requested():
        print("Videos are being copied, or copying was just broken off. Try again in 5 minutes.", file=sys.stderr)
        return 1
    for left_over in glob.glob(os.path.join(recording_pause.RUN_DIR, recording_switch.PIPE_PREFIX + "*")):
        os.unlink(left_over)
    name = f"{recording_switch.PIPE_PREFIX}{os.getpid()}"
    path = os.path.join(recording_pause.RUN_DIR, name)
    os.mkfifo(path, 0o600)
    pipe = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # before the recorder opens its end
    try:
        recording_switch.turn_on(name)
        received = _pass_on(pipe, path, seconds)
    except BrokenPipeError:  # the computer is gone
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # or Python complains when it exits
        return 1
    finally:
        if recording_switch.direct_pipe() == path:
            recording_switch.turn_off()
        os.close(pipe)
        os.unlink(path)
    _, report = _wait_for(lambda r: not r["wanted"], _SETTLE_S)
    why = report.get("ended")
    if received and why is None:
        return 0
    print(_ENDED.get(why, "The recording didn't start." if not received else "The recording broke off."), file=sys.stderr)
    return 1


def _pass_on(pipe: int, path: str, seconds: int) -> int:
    """Send what the recorder writes into the pipe to the computer, until the end of the recording."""
    out, received, ends = sys.stdout.fileno(), 0, float("inf")
    os.set_blocking(out, False)  # or a write would wait for a computer that's gone, for up to 20 minutes
    deadline = time.monotonic() + _START_WAIT_S
    poller = select.poll()
    poller.register(pipe, select.POLLIN)
    while True:
        events = poller.poll(200)
        if events:
            data = os.read(pipe, _CHUNK)
            if not data:
                return received  # the recorder closed its end
            if not received and seconds:
                ends = time.monotonic() + seconds
            received += len(data)
            _write(out, data)
        elif not received and (recording_switch.direct_pipe() != path or time.monotonic() > deadline):
            return 0
        if time.monotonic() > ends:
            ends = float("inf")
            recording_switch.turn_off()  # and then the last seconds still come


def _write(out: int, data: bytes) -> None:
    """BrokenPipeError if the computer is gone: at once if it said so, or because it accepts nothing."""
    poller = select.poll()
    poller.register(out, select.POLLOUT)
    left = memoryview(data)
    while left:
        if not poller.poll(_COMPUTER_GONE_S * 1000):
            raise BrokenPipeError("the computer doesn't accept anything any more")
        try:
            left = left[os.write(out, left) :]
        except BlockingIOError:
            pass


def stop() -> int:
    recording_switch.turn_off()
    stopped, report = _wait_for(lambda r: not r["wanted"] and r["saved"], _STOP_WAIT_S)
    if stopped:
        return status()
    print("The camera didn't finish saving in time." if report else _NOT_RUNNING, file=sys.stderr)
    return 1


def status() -> int:
    report = recording_switch.read_report()
    if report is None:
        print(_NOT_RUNNING, file=sys.stderr)
        return 1
    problem = _PROBLEMS.get(report["problem"])
    print(json.dumps({"recording": report["recording"], "problem": problem}))
    return 0


def pause() -> int:
    recording_pause.request(PAUSE_S)
    deadline = time.monotonic() + _PAUSE_WAIT_S
    while not recording_pause.is_confirmed():
        if time.monotonic() > deadline:
            recording_pause.cancel()
            print("The recorder didn't stop recording in time. Is it running?", file=sys.stderr)
            return 1
        time.sleep(0.2)
    print("{}")
    return 0


def resume() -> int:
    recording_pause.cancel()
    print("{}")
    return 0


def _read(path: str) -> Iterator[bytes]:
    """The content of a video. Keeps the pause going meanwhile."""
    renewed = float("-inf")
    with open(path, "rb", buffering=0) as fh:
        while chunk := fh.read(_CHUNK):
            if time.monotonic() - renewed > _RENEW_S:
                renewed = time.monotonic()
                recording_pause.request(PAUSE_S)
            yield chunk


def send(drive: str, session: str, name: str, offset: int, folders: Dict[str, str]) -> int:
    # Only what list shows can be sent, so no path from outside is ever used.
    known = any(
        r["drive"] == drive and r["session"] == session and name in [f["name"] for f in r["files"]]
        for r in recordings(folders)
    )
    if not known or offset < 0:
        print("This video isn't on the drives.", file=sys.stderr)
        return 1
    digest, place = hashlib.sha256(), 0
    out = sys.stdout.buffer
    for chunk in _read(os.path.join(folders[drive], session, name)):
        digest.update(chunk)
        if place + len(chunk) > offset:
            out.write(chunk[max(0, offset - place) :])
        place += len(chunk)
    out.flush()
    print(f"sha256 {digest.hexdigest()}", file=sys.stderr)
    return 0


def delete(session: str, videos: List[Tuple[str, str, str]], folders: Dict[str, str]) -> int:
    """Delete these (drive, file, checksum) of one session: all of them, or none if anything is off."""

    def refuse(why: str) -> int:
        print(f"{why} Nothing was deleted.", file=sys.stderr)
        return 1

    # As in send: only what list shows, so no path from outside is ever used.
    known = {(r["drive"], f["name"]) for r in recordings(folders) if r["session"] == session for f in r["files"]}
    if not known.issuperset((drive, name) for drive, name, _ in videos):
        return refuse("This video isn't on the drives.")
    if not recording_pause.is_confirmed():
        return refuse("The camera may still be recording.")
    paths, done = [], 0
    for drive, name, checksum in videos:
        path, digest = os.path.join(folders[drive], session, name), hashlib.sha256()
        for chunk in _read(path):
            digest.update(chunk)
            done += len(chunk)
            if done % _PROGRESS_BYTES < len(chunk):
                print(f"checked {done}", flush=True)  # also ends this if the computer is gone
        if digest.hexdigest() != checksum:
            return refuse(f"{name} on the camera isn't the same as the copy on the computer.")
        paths.append(path)
    print("ready", flush=True)
    if sys.stdin.readline().strip() != "delete":  # the computer is gone, or the user pressed Stop
        return refuse("Stopped.")
    if not recording_pause.is_confirmed():
        return refuse("The camera may be recording again.")
    # The session's folder stays, with its small logs. Without videos it isn't listed any more.
    for path in paths:
        try:
            os.unlink(path)
        except OSError as exc:
            print(f"Could not delete {os.path.basename(path)}: {exc.strerror}", file=sys.stderr)
            return 1
    for folder in {os.path.dirname(path) for path in paths}:
        _fsync_dir(folder)
    print("deleted", flush=True)
    return 0


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "--ssh":
        try:
            argv = shlex.split(argv[1])
        except ValueError:
            argv = []
    simple = {"start": start, "stop": stop, "status": status, "pause": pause, "resume": resume}
    if len(argv) == 1 and argv[0] in simple:
        return simple[argv[0]]()
    device = {
        "info": lambda: device_commands.info(drive_folders()),
        "ready": device_commands.ready,
        "measure": device_commands.measure,
        "update": device_commands.update,
        "restart": lambda: device_commands.power("reboot"),
        "off": lambda: device_commands.power("poweroff"),
        "passwords": device_commands.passwords,
        "logs": lambda: device_commands.logs(drive_folders()),
        "colors": device_commands.colors,
    }
    answer = device.get(argv[0]) if len(argv) == 1 else None
    if len(argv) == 2 and argv[0] == "speed":
        answer = functools.partial(device_commands.speed, argv[1])
    if argv == ["show-color", "off"]:
        answer = device_commands.end_show_color
    elif len(argv) == 5 and argv[0] == "show-color":
        answer = functools.partial(device_commands.show_color, argv[1], argv[2:])
    elif len(argv) >= 2 and argv[0] == "set-colors":
        answer = functools.partial(device_commands.set_colors, argv[1:])
    if answer:
        try:
            print(json.dumps(answer()))
            return 0
        except device_commands.Refused as exc:
            print(exc, file=sys.stderr)
            return 1
    if argv == ["list"]:
        print(json.dumps({"recordings": recordings(drive_folders())}))
        return 0
    if len(argv) == 2 and argv[0] == "direct" and argv[1].isdecimal():
        return direct(int(argv[1]))
    if len(argv) == 5 and argv[0] == "send" and argv[4].isdecimal():
        return send(argv[1], argv[2], argv[3], int(argv[4]), drive_folders())
    if len(argv) >= 5 and argv[0] == "delete" and len(argv) % 3 == 2:
        return delete(argv[1], list(zip(argv[2::3], argv[3::3], argv[4::3])), drive_folders())
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    # sudo passes on nothing. Without this, everything here would use the default settings.
    os.environ.setdefault("STEREOREC_CONFIG", device_commands.CONFIG_FILE)
    sys.exit(main(sys.argv[1:]))
