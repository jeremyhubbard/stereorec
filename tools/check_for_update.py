#!/usr/bin/env python3
"""check_for_update.py -- fetch a newer signed release and restart stereorec.

Run as root (same as stereorec.service) by systemd/stereorec-update.timer (every
few minutes) or on demand via `systemctl start stereorec-update.service` / the
optional GPIO button watcher (tools/update_button_watcher.py).

A recording is never interrupted: while there is one, or videos are being copied,
the update waits for a later run. See README_pi4.md's "Auto-updating over
Ethernet" section.

Flow:
  1. git fetch (short timeout) -- offline/unreachable just means nothing to do.
  2. Find the newest release signed with a key from release_signers. Anything else
     is ignored. Already in HEAD means up to date (then only
     check that the installed service files are current, see sync_units()).
  3. Stop here while something is recorded or copied. Otherwise unpack the new
     commit in RAM and check it (see prepare_update()). If anything is wrong with
     it, or a recording has started meanwhile, stop here too.
  4. Stop stereorec.service, light the LED update color, switch to the new
     commit and install any changed service files. Start the service again
     whatever happened. If it doesn't start, roll everything back.
  5. Copy this run's log onto the USB drive once it's mounted.

A commit that fails in step 4 has cost a restart of the recorder, so it's
remembered and not tried again until the next reboot (see FAILED_MARKER).
"""

from __future__ import annotations

import glob
import hashlib
import io
import json
import logging
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Dict, Optional, Set

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec import recording_pause, recording_switch, releases  # noqa: E402
from stereorec.config import Config  # noqa: E402
from stereorec.led_manager import LedManager  # noqa: E402
from stereorec.tool_logs import copy_to_usb, setup_logging  # noqa: E402
from stereorec.util import atomic_write_bytes, ensure_dir  # noqa: E402

logger = logging.getLogger("check_for_update")

LOG_FILENAME = "stereorec-update.log"
UPDATE_LOG_SUBDIR = "update_logs"
SERVICE_NAME = "stereorec"
BUTTON_SERVICE = "stereorec-update-button.service"
UNIT_DIR = "/etc/systemd/system"
# Holds the commit whose update last failed after stopping the recorder. In RAM,
# so a reboot allows one more try. Outside fallback_log_dir, which systemd may
# delete when stereorec.service stops.
FAILED_MARKER = "/run/stereorec-update-failed"
# The release tags as fetched. Apart from the device's own tags, so those can't get in the way.
RELEASE_REFS = "refs/stereorec/releases/"
FETCH_TIMEOUT_S = 15
START_ATTEMPTS = 3
START_RETRY_DELAY_S = 5
# How long to wait for the restarted recorder to mount the USB drive again.
USB_WAIT_S = 30


class _RunState:
    """Tracks which phase this run is in and whether stereorec has to be started
    again, so _handle_termination (see below) can log exactly where things
    stood and, more importantly, still bring stereorec back up.
    """

    def __init__(self, config: Config):
        self.config = config
        self.phase = "starting"
        self.restart_needed = False
        self.led: Optional[LedManager] = None
        self.previous_units: Dict[str, bytes] = {}  # to put back on rollback


_state: Optional[_RunState] = None


def _handle_termination(signum, frame) -> None:
    """Last-resort safety net for this oneshot getting killed mid-run.

    Observed cause: this script's own subprocess timeouts (pip install 180s +
    py_compile 60s, on top of git and the systemctl stop/start calls) can sum
    to well over systemd's default oneshot TimeoutStartSec (~90s) --
    see stereorec-update.service's own TimeoutStartSec for the primary fix.
    This handler is the backstop for that timeout firing anyway (or any other
    kill): without it, a kill received after asking for `systemctl stop stereorec` but
    before this script's own `systemctl start stereorec` leaves the recorder
    stopped indefinitely -- Restart=always on stereorec.service only covers
    *it* dying on its own, not "another unit stopped it and never started it
    back up." A reboot was the only way out of that before this existed.
    """
    # A second signal must not interrupt the restart below.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    logger.critical(
        "Received signal %s during phase %r -- restarting stereorec before exiting",
        signum,
        _state.phase if _state else "unknown",
    )
    if _state is not None:
        restart_recorder(attempts=1)
        flush_log_to_usb(_state.config)
    sys.exit(1)


def flush_log_to_usb(config: Config, wait_s: float = 0) -> None:
    copy_to_usb(config, LOG_FILENAME, UPDATE_LOG_SUBDIR, wait_s)


def run_git(args, timeout: float):
    return subprocess.run(
        ["git", "-C", REPO_DIR] + args, capture_output=True, text=True, timeout=timeout
    )


def git_fetch() -> bool:
    """Get the releases. Nothing fetched is trusted until newest_release() has checked it."""
    command = ["fetch", "--quiet", "--no-tags", "--prune", "origin", f"+refs/tags/v*:{RELEASE_REFS}v*"]
    try:
        result = run_git(command, timeout=FETCH_TIMEOUT_S)
        return result.returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("git fetch failed: %s", exc)
        return False


def git_rev_parse(ref: str):
    try:
        result = run_git(["rev-parse", ref], timeout=10)
    except (subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def git_output(args, timeout: float = 30) -> Optional[bytes]:
    """stdout of a git command as raw bytes, or None (logged) if it failed."""
    cmd = ["git", "-C", REPO_DIR] + args
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error("git %s failed: %s", args[0], exc)
        return None
    if result.returncode != 0:
        logger.error("git %s failed: %s", args[0], result.stderr.decode(errors="replace").strip())
        return None
    return result.stdout


def changed_files(*revs: str) -> Optional[Set[str]]:
    """Files that differ between two commits, or between one and the working tree."""
    out = git_output(["diff", "--name-only", "-z", *revs])
    return None if out is None else {name for name in out.decode().split("\0") if name}


def git_fast_forward(commit: str) -> bool:
    # Not `git pull`: that could fetch a newer commit than the one just checked.
    return git_output(["merge", "--ff-only", commit], timeout=60) is not None


def git_roll_back(commit: str) -> bool:
    # --keep leaves local edits to other files alone; --hard is the last resort.
    return (
        git_output(["reset", "--keep", commit]) is not None
        or git_output(["reset", "--hard", commit]) is not None
    )


def newest_release(local: str) -> Optional[str]:
    """The commit of the newest properly signed release, or ``local`` if that has it already.

    None (logged) if there's nothing to install but a newer release had to be refused.
    """
    listing = git_output(["for-each-ref", "--format=%(refname)", RELEASE_REFS])
    if listing is None:
        return None
    names = [ref[len(RELEASE_REFS):] for ref in listing.decode(errors="replace").split()]
    names = sorted(filter(releases.version_number, names), key=releases.version_number, reverse=True)
    # The keys this device has now, never those that come with the update.
    signers = os.path.join(REPO_DIR, releases.SIGNERS_NAME)
    refused = False
    for name in names:
        tag = git_output(["cat-file", "tag", RELEASE_REFS + name])
        try:
            if tag is None:
                raise releases.Untrusted("it isn't signed")
            commit = releases.signed_commit(name, tag, signers)
        except releases.Untrusted as exc:
            logger.error("Refusing release %s: %s", name, exc)
            refused = True
            continue
        if git_has(local, commit):
            break
        return commit
    return None if refused else local


def git_has(newer: str, older: str) -> bool:
    """Is ``older`` part of the history of ``newer``?"""
    try:
        return run_git(["merge-base", "--is-ancestor", older, newer], timeout=10).returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def unpack_commit(commit: str, dest: str) -> bool:
    archive = git_output(["archive", "--format=tar", commit])
    if archive is None:
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            if hasattr(tarfile, "data_filter"):  # not in Bookworm's Python 3.11.2
                tar.extractall(dest, filter="data")
            else:
                tar.extractall(dest)
    except (tarfile.TarError, OSError) as exc:
        logger.error("Could not unpack %s: %s", commit[:8], exc)
        return False
    return True


def _venv_bin(name: str) -> str:
    candidate = os.path.join(REPO_DIR, "venv", "bin", name)
    return candidate if os.path.exists(candidate) else name


def pip_install_requirements(source_dir: str) -> bool:
    pip_bin = _venv_bin("pip")
    requirements = os.path.join(source_dir, "requirements.txt")
    try:
        result = subprocess.run(
            [pip_bin, "install", "-r", requirements], capture_output=True, text=True, timeout=180
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error("pip install error: %s", exc)
        return False
    if result.returncode != 0:
        logger.error("pip install failed: %s", result.stderr.strip())
    return result.returncode == 0


def py_compile_check(source_dir: str) -> bool:
    python_bin = _venv_bin("python")
    targets = glob.glob(os.path.join(source_dir, "stereorec", "*.py")) + glob.glob(
        os.path.join(source_dir, "tools", "*.py")
    )
    try:
        result = subprocess.run(
            [python_bin, "-m", "py_compile"] + targets, capture_output=True, text=True, timeout=60
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error("py_compile error: %s", exc)
        return False
    if result.returncode != 0:
        logger.error("py_compile failed: %s", result.stderr.strip())
    return result.returncode == 0


def _load_json_keys(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.debug("Could not read %s for config-key check: %s", path, exc)
        return None
    return set(data.keys()) if isinstance(data, dict) else None


def check_new_config_keys() -> None:
    """Warn (never modify) if config.example.json gained fields config.json lacks."""
    example_keys = _load_json_keys(os.path.join(REPO_DIR, "config.example.json"))
    live_keys = _load_json_keys(os.path.join(REPO_DIR, "config.json"))
    if example_keys is None or live_keys is None:
        return
    new_keys = sorted(example_keys - live_keys)
    if new_keys:
        logger.warning(
            "config.example.json has new field(s) not in your config.json: %s -- "
            "review config.example.json and update config.json if you want them",
            ", ".join(new_keys),
        )


def systemctl(action: str, *units: str) -> bool:
    """Run systemctl on stereorec.service, or on ``units`` if given."""
    if action != "daemon-reload":
        units = units or (SERVICE_NAME,)
    label = " ".join(("systemctl", action) + units)
    try:
        result = subprocess.run(
            ["systemctl", action, *units], capture_output=True, text=True, timeout=120
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error("%s failed: %s", label, exc)
        return False
    if result.returncode != 0:
        logger.error("%s failed: %s", label, result.stderr.strip())
    return result.returncode == 0


# -- service files -----------------------------------------------------------


def outdated_units(commit: str) -> Optional[Dict[str, bytes]]:
    """Installed service files that ``commit`` has a newer version of: {name: new content}.

    Only files that are already installed count: which optional units to run is
    the owner's choice. An installed file that matches no version in the repo's
    history was edited by hand, so it's reported and left alone. None on error.
    """
    listing = git_output(["ls-tree", "-z", commit, "systemd/"])
    if listing is None:
        return None
    outdated: Dict[str, bytes] = {}
    for entry in listing.decode().split("\0"):
        info, _, path = entry.partition("\t")
        name = os.path.basename(path)
        installed = os.path.join(UNIT_DIR, name)
        if not name.endswith((".service", ".timer")) or os.path.islink(installed):
            continue
        try:
            with open(installed, "rb") as fh:
                current = fh.read()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Could not read %s: %s", installed, exc)
            continue
        blob = info.split()[2]
        # Git's own id for this content, to look it up in the history.
        current_blob = hashlib.sha1(b"blob %d\0" % len(current) + current).hexdigest()
        if current_blob == blob:
            continue
        history = git_output(["rev-list", "--objects", commit, "--", path])
        if history is None:
            return None
        if current_blob not in {line.split(" ")[0] for line in history.decode().splitlines()}:
            logger.warning(
                "%s was edited by hand -- not updating it. Compare it with %s. (Settings "
                "kept in a drop-in, `systemctl edit %s`, don't block updates)",
                installed,
                os.path.join(REPO_DIR, path),
                name,
            )
            continue
        content = git_output(["cat-file", "blob", blob])
        if content is None:
            return None
        outdated[name] = content
    return outdated


def verify_units(units: Dict[str, bytes]) -> bool:
    """Have systemd check service files before they're installed."""
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        for name, content in units.items():
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write(content)
            try:
                result = subprocess.run(
                    ["systemd-analyze", "verify", "--man=no", "--recursive-errors=no", path],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                logger.error("Could not check %s: %s", name, exc)
                return False
            if result.returncode != 0:
                logger.error("systemd rejects the new %s: %s", name, result.stderr.strip())
                ok = False
    return ok


def write_units(units: Dict[str, bytes]) -> bool:
    try:
        for name, content in units.items():
            path = os.path.join(UNIT_DIR, name)
            atomic_write_bytes(path, content)
            os.chmod(path, 0o644)
    except OSError as exc:
        logger.error("Could not write service files: %s", exc)
        return False
    return systemctl("daemon-reload")


def install_units(units: Dict[str, bytes]) -> bool:
    """Install service files, or on any failure put the previous ones back."""
    if not units:
        return True
    previous: Dict[str, bytes] = {}
    try:
        for name in units:
            with open(os.path.join(UNIT_DIR, name), "rb") as fh:
                previous[name] = fh.read()
    except OSError as exc:
        logger.error("Could not back up service files: %s", exc)
        return False
    if not write_units(units):
        write_units(previous)
        return False
    if _state is not None:
        _state.previous_units = previous
    logger.info("Installed updated service files: %s", ", ".join(sorted(units)))
    if BUTTON_SERVICE in units:
        systemctl("try-restart", BUTTON_SERVICE)  # long-running, so it needs a restart
    return True


def sync_units(commit: str) -> None:
    """Bring installed service files up to date without interrupting a recording.

    Covers files left behind by updates from before the updater installed them.
    """
    units = outdated_units(commit)
    if units and verify_units(units) and install_units(units):
        if SERVICE_NAME + ".service" in units:
            logger.info(
                "Some %s.service settings only apply after its next restart", SERVICE_NAME
            )


# -- the update --------------------------------------------------------------


def failed_before(commit: str) -> bool:
    try:
        with open(FAILED_MARKER, "r", encoding="utf-8") as fh:
            return fh.read().strip() == commit
    except OSError:
        return False


def mark_attempt(commit: str) -> None:
    try:
        with open(FAILED_MARKER, "w", encoding="utf-8") as fh:
            fh.write(commit)
    except OSError as exc:
        logger.warning("Could not write %s: %s", FAILED_MARKER, exc)


def clear_attempt() -> None:
    try:
        os.unlink(FAILED_MARKER)
    except OSError:
        pass


def must_wait(remote: str) -> bool:
    """Would the update get in the way right now? It restarts the recorder and unmounts the drives."""
    if recording_switch.in_use():
        why = "the camera is recording"
    elif recording_pause.is_requested():
        why = "videos are being copied"
    else:
        return False
    logger.info("Not updating to %s yet: %s", remote[:8], why)
    return True


def prepare_update(local: str, remote: str) -> Optional[Dict[str, bytes]]:
    """Check everything that can be checked while the recorder keeps running.

    Returns the service files to install, or None if this update can't go ahead.
    """
    _state.phase = "checking the new commit"
    if git_output(["merge-base", local, remote]) != local.encode() + b"\n":
        logger.error("The release doesn't build on this device's version -- can't update to %s", remote[:8])
        return None
    incoming = changed_files(local, remote)
    edited = changed_files("HEAD")
    if incoming is None or edited is None:
        return None
    if incoming & edited:
        logger.error(
            "The update changes files that were edited on this device: %s -- undo or commit "
            "those edits first",
            ", ".join(sorted(incoming & edited)),
        )
        return None

    ensure_dir(_state.config.fallback_log_dir)
    # In RAM, like the logs, to spare the SD card.
    with tempfile.TemporaryDirectory(dir=_state.config.fallback_log_dir) as staged:
        if not unpack_commit(remote, staged):
            return None
        _state.phase = "py_compile"
        if not py_compile_check(staged):
            return None
        units = outdated_units(remote)
        if units is None or not verify_units(units):
            return None
        # Last, because it changes the live venv.
        if "requirements.txt" in incoming:
            _state.phase = "pip install"
            step_start = time.monotonic()
            if not pip_install_requirements(staged):
                return None
            logger.info("pip install finished in %.1fs", time.monotonic() - step_start)
    return units


def roll_back(commit: str) -> None:
    logger.error("Rolling back to %s", commit[:8])
    _state.phase = "rolling back"
    if _state.previous_units:
        write_units(_state.previous_units)
        _state.previous_units = {}
    if not git_roll_back(commit):
        logger.critical("Rollback to %s failed", commit[:8])


def apply_update(local: str, remote: str, units: Dict[str, bytes]) -> bool:
    """Switch to the new commit; the recorder is stopped. Rolls back on failure."""
    _state.phase = "installing"
    if git_fast_forward(remote) and install_units(units):
        return True
    roll_back(local)
    return False


def restart_recorder(attempts: int = START_ATTEMPTS) -> bool:
    """Bring stereorec back up if this run stopped it. True if it's running.

    Safe to call twice: the termination handler and main()'s cleanup both do.
    """
    if _state is None or not _state.restart_needed:
        return True
    if _state.led is not None:
        _state.led.close()  # before the recorder starts driving the strip
        _state.led = None
    for attempt in range(1, attempts + 1):
        if systemctl("start"):
            _state.restart_needed = False
            logger.info("%s.service started", SERVICE_NAME)
            return True
        if attempt < attempts:
            time.sleep(START_RETRY_DELAY_S)
    logger.critical(
        "Could not start %s.service after %d attempt(s) -- the recorder may be DOWN. "
        "Try: systemctl start %s",
        SERVICE_NAME,
        attempts,
        SERVICE_NAME,
    )
    return False


def stop_and_update(local: str, remote: str, units: Dict[str, bytes]) -> bool:
    """The part that stops the recorder. True if the new version is running."""
    _state.phase = "stopping service"
    # Both set before the stop, not after: a stop that times out, or this script
    # being killed while waiting for it, still ends with the recorder stopped.
    mark_attempt(remote)
    _state.restart_needed = True
    applied = False
    try:
        stop_start = time.monotonic()
        if systemctl("stop"):
            logger.info("Service stopped in %.1fs", time.monotonic() - stop_start)
            # Only now: until it stops, the recorder is driving the strip itself,
            # and it blanks it on the way out.
            _state.led = LedManager(_state.config)
            if _state.led.open():
                _state.led.set_updating()
            applied = apply_update(local, remote, units)
        else:
            logger.error("Failed to stop %s.service -- aborting update", SERVICE_NAME)
    finally:
        _state.phase = "restarting service"
        started = restart_recorder()

    if applied and not started:
        logger.error("The new version doesn't start")
        systemctl("stop")  # end systemd's own restart attempts while files change
        roll_back(local)
        _state.phase = "restarting service"
        restart_recorder()
        applied = False
    if applied:
        clear_attempt()
        logger.info("Update applied successfully: now at %s", remote[:8])
        check_new_config_keys()
    return applied


def main() -> int:
    global _state
    config = Config.load()
    setup_logging(config, LOG_FILENAME)
    _state = _RunState(config)
    signal.signal(signal.SIGTERM, _handle_termination)
    signal.signal(signal.SIGINT, _handle_termination)

    _state.phase = "fetch"
    if not git_fetch():
        # INFO, not DEBUG: this and the "already up to date" branch below are
        # the *only* two outcomes on an otherwise uneventful run, and the log
        # file only captures INFO+ by default -- without a line here, an
        # empty stereorec-update.log is ambiguous between "timer never ran"
        # and "ran every 5 minutes and had nothing to do every time."
        logger.info("Offline or fetch failed -- nothing to do")
        flush_log_to_usb(config)
        return 0

    local = git_rev_parse("HEAD")
    if not local:
        logger.warning("Could not determine the installed version -- skipping")
        flush_log_to_usb(config)
        return 1
    remote = newest_release(local)
    if not remote:
        logger.error("No release to install that's signed with a trusted key -- keeping %s", local[:8])
        flush_log_to_usb(config)
        return 1

    if local == remote:
        logger.info("Already up to date (%s)", local[:8])
        sync_units(local)
        flush_log_to_usb(config)
        return 0

    if failed_before(remote):
        logger.warning(
            "Not updating to %s: it failed earlier and was rolled back. Release a fix, or "
            "delete %s to try it again",
            remote[:8],
            FAILED_MARKER,
        )
        flush_log_to_usb(config)
        return 1

    if must_wait(remote):
        flush_log_to_usb(config)
        return 0

    logger.info("Update available: %s -> %s", local[:8], remote[:8])
    units = prepare_update(local, remote)
    if units is None:
        logger.error("Not updating to %s -- the recorder was not stopped", remote[:8])
        flush_log_to_usb(config)
        return 1

    if must_wait(remote):  # preparing can take minutes, so somebody may have started a recording
        flush_log_to_usb(config)
        return 0

    ok = stop_and_update(local, remote, units)
    # The recorder unmounted the drive when it stopped; give it time to come back.
    flush_log_to_usb(config, wait_s=USB_WAIT_S)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
