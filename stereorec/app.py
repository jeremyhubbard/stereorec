"""The orchestrator: state machine, watchdog, and recovery.

There is exactly one thread that mutates the recording pipeline and state --
this orchestrator's own main-loop thread. Every worker (USB poller, frame
health monitor, recorder monitor, thermal monitor) only sets thread-safe flags
or logs; the orchestrator drains those flags and drives state each tick. The
one deliberate exception is the thermal status LED, which the thermal thread
updates directly -- it's a status light, not part of the recording pipeline.
"""

from __future__ import annotations

import datetime
import logging
import os
import signal
import threading
import time
from typing import Dict, Optional

from stereorec import led_control, logging_setup, recording_pause, recording_switch, sd_notify
from stereorec.camera_manager import CameraManager
from stereorec.config import Config
from stereorec.led_manager import LedManager
from stereorec.network import NetworkWatch
from stereorec.preview import PreviewTap
from stereorec.recorder import CLOCK_CORRECTED, Recorder
from stereorec.state_manager import StateManager, read_previous
from stereorec.states import State, transition_allowed
from stereorec.thermal_manager import ZONE_DANGER, ZONE_NORMAL, ThermalManager
from stereorec.usb_manager import UsbManager
from stereorec.util import (
    SESSION_ROOT_NAME,
    ensure_dir,
    free_space_mb,
    read_cpu_temp_c,
    read_git_version,
    read_recent_journal,
    read_recent_kernel_log,
    read_throttled_flags,
)

logger = logging.getLogger(__name__)

JOURNAL_TAIL_SECONDS = 10
# At most one capture per this long. Each capture is itself in the journal, so with
# a fault every few seconds each one would contain all the earlier ones.
JOURNAL_CAPTURE_INTERVAL_S = 60.0
# Recording must run this long before earlier failures are forgotten. Otherwise
# a camera that starts fine but stalls every few seconds would never reach ERROR.
HEALTHY_RECORDING_S = 60.0
# On shutdown, how long a slow drive gets to take the footage still in RAM, and then
# state.json. Together with the other steps, must fit in the service's TimeoutStopSec.
SHUTDOWN_WRITE_S = 30.0
SHUTDOWN_STATE_S = 5.0


class RecorderApp:
    def __init__(self, config: Config):
        self.config = config
        self._network = NetworkWatch()
        self._want_record = False  # see _wants_recording()
        self._problem: Optional[str] = None  # why it isn't recording although it should
        # The pipe to the computer while recording straight to it, see recording_switch.
        self._direct: Optional[str] = None
        self._direct_ended: Optional[str] = None  # why the last one ended, if not by command
        # If the network drops during one, it just stops: no recording to the drives by itself
        # until there has been a network again, or the Pi restarts.
        self._after_direct = False
        self._reported: Optional[dict] = None
        self._reported_at = 0.0
        self._paused = False  # while videos are copied, see recording_pause
        self._running = False
        self._shutdown_done = False

        self._state = State.BOOTING
        self.session_id: Optional[str] = None
        # The drive the session is currently using (primary or backup). session_dir
        # and state_manager are set exactly when a drive is active.
        self.session_dir: Optional[str] = None
        self.state_manager: Optional[StateManager] = None
        self._active_label: Optional[str] = None
        self._active_mount: Optional[str] = None
        # One StateManager per drive used this session, kept across removals so a
        # reinserted drive's state.json keeps listing the files already on it.
        self._drive_state_managers: Dict[str, StateManager] = {}
        # Drives whose session dir couldn't be created: label -> mount path. Skipped
        # until that drive is removed or remounted, instead of retrying every tick.
        self._unusable_drives: Dict[str, str] = {}
        # The drive this session first recorded to. Recording anywhere else shows
        # the RECORDING_BACKUP LED color, so a failover is visible at a glance.
        self._primary_drive: Optional[str] = None

        self._low_space_warned = False
        self._no_room_warned = False
        # Failed starts, plus recordings that broke, since recording last ran well.
        self._restart_attempts = 0
        self._recording_since = 0.0
        self._last_recovery_attempt = 0.0
        self._last_tick_failed = False
        self._last_journal_capture: Optional[float] = None

        self._pending_lock = threading.Lock()
        self._stall_pending = False
        self._fault_pending = False
        self._fault_reason: Optional[str] = None
        self._thermal_zone = ZONE_NORMAL

        self.usb_manager = UsbManager(config)
        self.camera_manager = CameraManager(config)
        self.camera_manager.set_stall_callback(self._on_stall)
        self.recorder = Recorder(self.camera_manager, config, on_fault=self._on_fault)
        self.thermal_manager = ThermalManager(
            config,
            on_zone_change=self._on_thermal_zone_change,
            read_camera_temp=lambda: self.camera_manager.sensor_temp_c,
        )
        self.led_manager = LedManager(config)
        self.preview: Optional[PreviewTap] = None
        if config.live_view_enabled:
            self.preview = PreviewTap()
            self.camera_manager.set_frame_tap(self.preview.on_frame)

    # -- entry point ---------------------------------------------------

    def run(self) -> int:
        self.session_id = datetime.datetime.now().strftime(self.config.session_dirname_format)
        logger.info("StereoRec starting, session_id=%s", self.session_id)
        logger.info("Running version %s", read_git_version())

        self.led_manager.open()
        self._set_state(State.BOOTING)
        self.usb_manager.start()
        self.thermal_manager.start()
        if self.preview is not None:
            self.preview.start()

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        self._running = True

        exit_code = 0
        try:
            while self._running:
                start = time.monotonic()
                try:
                    self._tick()
                    self._last_tick_failed = False
                except Exception:
                    self._last_tick_failed = True
                    logger.exception("Tick failed -- continuing")
                elapsed = time.monotonic() - start
                time.sleep(max(0.0, self.config.main_loop_interval_s - elapsed))
        except Exception:
            logger.exception("Fatal orchestrator error -- exiting for systemd to restart")
            self._set_state(State.ERROR)
            exit_code = 1
        finally:
            self._shutdown()
        return exit_code

    def _handle_signal(self, signum, frame) -> None:
        logger.info("Received signal %s -- shutting down gracefully", signum)
        self._running = False

    # -- the tick --------------------------------------------------------

    def _tick(self) -> None:
        self._handle_faults()
        self._drive_state()
        self._report()
        self._update_leds()
        self._pet_watchdog()

    def _update_leds(self) -> None:
        """What the app's color picker asks for. Never while recording: the LED has to be right then."""
        if led_control.take_change():
            logger.info("Using the new LED colors")
            self.led_manager.use_colors(Config.load())
        self.led_manager.try_color(None if self.recorder.is_recording else led_control.shown())

    def _handle_faults(self) -> None:
        with self._pending_lock:
            stall = self._stall_pending
            self._stall_pending = False
            fault = self._fault_pending
            fault_reason = self._fault_reason
            self._fault_pending = False
            self._fault_reason = None
        thermal_danger = self.thermal_manager.pop_danger_pending()

        if not (stall or fault or thermal_danger):
            return

        if self._direct is not None:
            # Only a test, so no recovery: the computer keeps what it has.
            self._end_direct("too_hot" if thermal_danger else "stall" if stall else fault_reason)
            return

        if thermal_danger:
            logger.warning("Thermal danger zone reached -- safely stopping recording")
        elif stall:
            # Silence the frame-health thread *before* the slow dmesg capture below --
            # otherwise it can fire one more stray warning against the dying camera
            # while dmesg is still running, which gets processed on the next tick
            # against the newly-reopened camera and kills a fresh recording for a
            # fault that belonged to the previous one.
            self.camera_manager.prepare_to_stop()
            logger.warning("Camera stall detected -- recovering (%s)", self._diagnostics_snapshot())
            self._log_kernel_log_tail()
            self._schedule_followup_journal_capture()
        elif fault_reason == CLOCK_CORRECTED:
            logger.info("Continuing in a new file because the system clock was corrected")
        elif fault:
            logger.warning(
                "Recording fault (%s) -- recovering (%s)", fault_reason, self._diagnostics_snapshot()
            )
            self._log_kernel_log_tail()
            self._schedule_followup_journal_capture()

        next_state = State.RECOVERING
        # Running hot isn't a failure, and neither is a corrected clock.
        if not thermal_danger and (stall or fault_reason != CLOCK_CORRECTED):
            if self.recorder.is_recording:  # a failed start was already counted
                self._count_failure()
            next_state = self._recovery_state()
        self._recovery_step_done()
        # The stop can take many seconds; don't show the recording color meanwhile.
        self.led_manager.set_state(next_state)
        self._ensure_stopped()
        self._set_state(next_state)

    def _log_kernel_log_tail(self) -> None:
        """Best-effort dmesg tail, logged alongside a stall/fault.

        Catches USB/xhci or CSI/unicam driver messages that would otherwise
        never surface in this app's own log -- the two most likely causes of
        a frame-capture stall that temp/throttle/free-space can't rule in or
        out on their own.
        """
        tail = read_recent_kernel_log()
        if tail:
            logger.warning("Recent kernel log (dmesg -T, newest last):\n%s", tail)

    def _schedule_followup_journal_capture(self) -> None:
        """Capture the journal a few seconds after a stall/fault.

        Reading the journal immediately, inline in the fault-handling path,
        turned out to reliably come back empty: at DEBUG-level libcamera
        logging volumes, journald's rate limiter has usually suppressed
        everything from the moment that actually matters by the time this
        runs. Waiting a few seconds lets that backlog surface (with a
        "Suppressed N messages" marker) instead of racing it. Waiting inline
        here would delay recovery (the opposite of what prepare_to_stop()
        above is for), so this runs on its own daemon thread instead, off the
        main tick loop.
        """
        now = time.monotonic()
        last = self._last_journal_capture
        if last is not None and now - last < JOURNAL_CAPTURE_INTERVAL_S:
            return
        self._last_journal_capture = now

        def _capture() -> None:
            time.sleep(JOURNAL_TAIL_SECONDS)
            tail = read_recent_journal(seconds=JOURNAL_TAIL_SECONDS)
            if tail:
                logger.warning(
                    "Recent journal, follow-up +%ds, last %ds (unit=stereorec):\n%s",
                    JOURNAL_TAIL_SECONDS,
                    JOURNAL_TAIL_SECONDS,
                    tail,
                )

        threading.Thread(target=_capture, name="journal-followup", daemon=True).start()

    def _diagnostics_snapshot(self) -> str:
        """Best-effort system snapshot to log alongside stall/fault events.

        Cheap, non-fatal reads only -- this runs on the hot fault path, and
        the whole point is narrowing down *why* a stall happened (storage
        hiccup vs. under-voltage vs. thermal) from the next log we get.
        """
        temp = read_cpu_temp_c()
        throttled = read_throttled_flags()
        try:
            free_mb = free_space_mb(self.session_dir) if self.session_dir else None
        except OSError:  # the drive may be the thing that just failed
            free_mb = None
        return "cpu_temp={} throttled={} free_mb={} unsaved_mb={}".format(
            f"{temp:.1f}C" if temp is not None else "unknown",
            throttled if throttled else "unknown",
            f"{free_mb:.0f}" if free_mb is not None else "unknown",
            self.recorder.unsaved_mb,
        )

    def _drive_state(self) -> None:
        self._problem = None
        paused = self._pause_requested()
        want = self._wants_recording() and not paused
        mounts = self.usb_manager.mounts()
        direct = recording_switch.direct_pipe() if want else None
        if self._direct is not None and direct != self._direct:
            self._ensure_stopped()
            self._set_state(State.IDLE)
            self._direct, self._want_record = None, False
        if direct is not None:
            self._drive_direct(direct, mounts)
            return
        if want != self._want_record:
            why = "paused" if paused else "no network" if self._network.absent else "on a network, so by command only"
            logger.info("Recording turned %s (%s)", "on" if want else "off", why)
        if want and not self._want_record and self._state == State.IDLE:
            self._new_session()
        self._want_record = want
        has_room = self._update_active_drive(mounts)

        if not want:
            # The drives stay mounted, so their videos can be copied.
            self._ensure_stopped()
            # Right after power-up it isn't known yet whether there's a network: still BOOTING.
            if self._state != State.BOOTING or self._network.seen or not self.config.auto_start:
                self._set_state(State.IDLE)
            if paused and self.recorder.saved:
                recording_pause.confirm(True)
            return

        if self.session_dir is None:
            # No drive present (or none whose session dir could be created).
            self._problem = "no_drive"
            self._ensure_stopped()
            self._set_state(State.RECOVERING)
            return

        if not has_room:
            # Every present drive is below min_free_mb.
            self._problem = "drives_full"
            self._ensure_stopped()
            self._set_state(State.IDLE)
            return

        with self._pending_lock:
            thermal_zone = self._thermal_zone
        if thermal_zone == ZONE_DANGER:
            self._problem = "too_hot"
            self._ensure_stopped()
            self._set_state(State.RECOVERING)
            return

        self._ensure_recording()
        if not self.recorder.is_recording:
            self._problem = "camera"

    def _wants_recording(self) -> bool:
        """Without a network recording starts by itself, on a network only by command."""
        self._network.update()
        if self._after_direct:
            if self._direct is None:
                self._after_direct = self._network.absent or not self._network.connected
            elif self._network.absent:
                self._end_direct("no_network")
            return recording_switch.is_on()
        if not (self._network.absent and self.config.auto_start):
            return recording_switch.is_on()
        if not self._network.connected:
            # A command ends with the network it came from. This recording goes on by itself, and
            # stops when the camera is connected again.
            recording_switch.turn_off()
        return True

    # -- straight to a computer --------------------------------------------

    def _drive_direct(self, pipe: str, mounts: Dict[str, str]) -> None:
        """One recording that goes to a computer. The drives aren't used, or even needed."""
        if self._active_label is not None and mounts.get(self._active_label) != self._active_mount:
            self._release_active_drive()
        if self._direct is not None:
            return  # it's running
        logger.info("Recording straight to a computer")
        self._ensure_stopped()
        self._direct, self._direct_ended, self._want_record = pipe, None, True
        self._after_direct = True
        with self._pending_lock:
            hot = self._thermal_zone == ZONE_DANGER
        if hot:
            self._end_direct("too_hot")
            return
        self.recorder.new_session()
        opened = self.camera_manager.open()
        self._recovery_step_done()
        if opened and self.recorder.start_direct(pipe):
            self._set_state(State.RECORDING)
        else:
            self._end_direct("camera")

    def _end_direct(self, why: Optional[str]) -> None:
        """Something went wrong. The next _drive_state() stops it."""
        logger.warning("Recording straight to a computer ends: %s", why)
        self._direct_ended = why
        recording_switch.turn_off()

    def _new_session(self) -> None:
        """Give a recording that starts after a break its own folder, named after its start."""
        if self.session_dir is not None:
            self._release_active_drive()
        self._drive_state_managers = {}
        self._primary_drive = None
        self.session_id = datetime.datetime.now().strftime(self.config.session_dirname_format)
        self.recorder.new_session()
        logger.info("New session, session_id=%s", self.session_id)

    def _report(self) -> None:
        """Tell tools/copy_videos.py how it's going."""
        status = {
            "wanted": self._want_record,
            "recording": self.recorder.is_recording,
            "saved": not self.recorder.is_recording and self.recorder.saved,
            "problem": self._problem,
            "ended": self._direct_ended,
        }
        now = time.monotonic()
        if status != self._reported or now - self._reported_at >= recording_switch.REPORT_S:
            measured = {"progress": self.recorder.progress, "camera_temperature": self.camera_manager.sensor_temp_c}
            if recording_switch.report({**status, **measured}):
                self._reported, self._reported_at = status, now

    def _pause_requested(self) -> bool:
        paused = recording_pause.is_requested()
        if paused != self._paused:
            self._paused = paused
            logger.info("Recording %s", "pauses: videos are being copied" if paused else "is no longer paused")
            if paused:
                # Copying ends the recording for good. On a network the next one needs a command.
                recording_switch.turn_off()
        if not paused:
            recording_pause.confirm(False)
        return paused

    def _pet_watchdog(self) -> None:
        if sd_notify.watchdog_enabled():
            sd_notify.watchdog_ping()

    def _recovery_step_done(self) -> None:
        """Ping the watchdog between the slow steps of a stop/restart.

        Each step (closing the camera, opening it, finalizing a file) can take
        many seconds. Added up they can exceed WatchdogSec, and systemd would
        kill a recovery that was going fine. A step that truly hangs still
        stops the pings. So does a tick that keeps failing: only a completed
        tick pings again.
        """
        if not self._last_tick_failed:
            self._pet_watchdog()

    # -- pipeline control --------------------------------------------------

    def _ensure_recording(self) -> None:
        now = time.monotonic()
        if self._state == State.RECORDING and self.recorder.is_recording:
            if self._restart_attempts and now - self._recording_since >= HEALTHY_RECORDING_S:
                logger.info("Recording has been stable for %.0fs", now - self._recording_since)
                self._restart_attempts = 0
            return

        if now - self._last_recovery_attempt < self.config.recovery_retry_interval_s:
            return
        self._last_recovery_attempt = now

        if self.camera_manager.picam2 is None:
            opened = self.camera_manager.open()
            self._recovery_step_done()
            if not opened:
                self._register_restart_failure()
                return

        if self.recorder.start(self.session_dir, self.state_manager):
            self._recording_since = time.monotonic()
            if self._primary_drive is None:
                self._primary_drive = self._active_label
            elif self._active_label != self._primary_drive:
                logger.warning(
                    "Recording on backup drive %s (primary %s unavailable)",
                    self._active_label,
                    self._primary_drive,
                )
            self._set_state(State.RECORDING)
        else:
            self._register_restart_failure()

    def _register_restart_failure(self) -> None:
        self._count_failure()
        self._set_state(self._recovery_state())

    def _count_failure(self) -> None:
        self._restart_attempts += 1
        if self._restart_attempts == self.config.max_camera_restart_attempts:
            logger.error("Max restart attempts reached -- entering ERROR (still self-healing)")

    def _recovery_state(self) -> State:
        """RECOVERING at first, then ERROR until recording has run well again."""
        if self._restart_attempts >= self.config.max_camera_restart_attempts:
            return State.ERROR
        return State.RECOVERING

    def _ensure_stopped(self) -> None:
        if not self.recorder.is_recording and self.camera_manager.picam2 is None:
            return
        if self.recorder.is_recording:
            self.camera_manager.prepare_to_stop()
            self.recorder.stop(self.state_manager)
            self._recovery_step_done()
        if self.camera_manager.picam2 is not None:
            self.camera_manager.close()
            self._recovery_step_done()
        # The monitor threads have stopped. Anything they flagged during the
        # teardown was about the pipeline that's now gone; left pending, it
        # would stop the next recording on the next tick.
        with self._pending_lock:
            self._stall_pending = False
            self._fault_pending = False
            self._fault_reason = None

    # -- USB drives: primary/backup failover -------------------------------

    def _update_active_drive(self, mounts: Dict[str, str]) -> bool:
        """Keep the session on a usable drive, failing over between primary and backup.

        ``mounts`` maps drive id -> mount path in priority order: drives with the
        configured labels first, then (if use_any_usb_drive) other USB drives by
        port. A drive id is its label, or e.g. "USB@2-1:<uuid>" for other drives.

        Policy:
        * Prefer drives in priority order. A drive is usable when it's mounted,
          writable, and has at least min_free_mb free.
        * Never interrupt a healthy recording just to change drives: if the
          primary comes back while recording on the backup, recording stays on
          the backup until it stops for some other reason.
        * If the active drive disappears or drops below min_free_mb, finalize
          the current file and continue on the next usable drive, in a new file.

        Returns False when drives are present but every one is below min_free_mb
        (the caller then stops recording), True otherwise.
        """
        # A drive whose session dir couldn't be created is retried once it's
        # been removed or remounted.
        for label, mount in list(self._unusable_drives.items()):
            if mounts.get(label) != mount:
                del self._unusable_drives[label]

        free: Dict[str, float] = {}
        for label, mount in mounts.items():
            if label in self._unusable_drives:
                continue
            try:
                free[label] = free_space_mb(mount)
            except OSError:
                pass  # vanished since the last poll; the next poll will drop it

        active = self._active_label
        if active is not None and (active not in free or mounts[active] != self._active_mount):
            logger.warning("Active drive %s is gone or remounted -- stopping recording on it", active)
            self._ensure_stopped()
            self._release_active_drive()
            active = None

        if active is not None:
            spare = sum(
                1 for lbl, mb in free.items() if lbl != active and mb >= self.config.min_free_mb
            )
            self._warn_low_space(active, free[active], spare)

        min_free = self.config.min_free_mb
        if active is not None and self.recorder.is_recording and free[active] >= min_free:
            return True

        labels = list(mounts)  # the poller lists drives in priority order
        target = next((lbl for lbl in labels if free.get(lbl, -1.0) >= min_free), None)
        has_room = target is not None
        if has_room:
            self._no_room_warned = False
        elif free and not self._no_room_warned:
            logger.warning(
                "LOW_SPACE: no drive has min_free_mb (%d MB) free -- recording stopped, "
                "nothing to fail over to (%s)",
                min_free,
                ", ".join(f"{lbl}: {mb:.0f} MB free" for lbl, mb in free.items()),
            )
            self._no_room_warned = True
        if target is None:
            if active is not None:
                return False  # stay on it for state.json + logs; the caller stops recording
            # Nothing has room, but still open a session dir for state.json + logs.
            target = next((lbl for lbl in labels if lbl in free), None)
            if target is None:
                return True  # no drive at all; the caller sees session_dir is None

        if target != active:
            if active is not None:
                if free[active] < min_free:
                    logger.warning(
                        "LOW_SPACE on drive %s (%.0f MB free, min_free_mb %d) -- "
                        "failing over to drive %s",
                        active,
                        free[active],
                        min_free,
                        target,
                    )
                else:
                    logger.info("Drive %s is available again -- switching back from %s", target, active)
                self._ensure_stopped()
                # The drive is still attached: leave its state.json saying it's no
                # longer being recorded to, rather than frozen at RECORDING.
                self.state_manager.transition(State.IDLE)
                self._release_active_drive()
            self._activate_drive(target, mounts[target])
        return has_room

    def _warn_low_space(self, label: str, free_mb: float, other_drives: int) -> None:
        if free_mb < self.config.low_space_warn_mb:
            if not self._low_space_warned:
                logger.warning(
                    "LOW_SPACE on drive %s: %.0f MB free (warn threshold %d MB); "
                    "recording stops below %d MB. %s",
                    label,
                    free_mb,
                    self.config.low_space_warn_mb,
                    self.config.min_free_mb,
                    f"{other_drives} other drive(s) with room to fail over to."
                    if other_drives
                    else "NO other drive with room to fail over to.",
                )
                self._low_space_warned = True
        else:
            self._low_space_warned = False

    def _activate_drive(self, label: str, mount: str) -> bool:
        root = os.path.join(mount, SESSION_ROOT_NAME)
        session_dir = os.path.join(root, self.session_id)
        try:
            ensure_dir(session_dir)
        except OSError:
            logger.exception("Failed to set up session directory on drive %s (%s)", label, mount)
            self._unusable_drives[label] = mount
            return False

        state_manager = self._drive_state_managers.get(label)
        if state_manager is None:
            self._check_previous_sessions(root, session_dir)
            state_manager = StateManager(session_dir, self.session_id, os.getpid(), label)
            self._drive_state_managers[label] = state_manager
        else:
            # Same drive as earlier in this session, possibly at a new mount path.
            state_manager.session_dir = session_dir
        state_manager.transition(self._state)

        self._active_label = label
        self._active_mount = mount
        self.session_dir = session_dir
        self.state_manager = state_manager
        self._low_space_warned = False
        logger.info("Recording drive is now %s at %s", label, mount)
        logging_setup.attach_usb_log(session_dir)
        return True

    def _release_active_drive(self) -> None:
        logging_setup.detach_usb_log()
        self._active_label = None
        self._active_mount = None
        self.session_dir = None
        self.state_manager = None

    def _check_previous_sessions(self, root: str, current_session_dir: str) -> None:
        try:
            entries = os.listdir(root)
        except OSError:
            return
        for entry in entries:
            path = os.path.join(root, entry)
            if path == current_session_dir or not os.path.isdir(path):
                continue
            prev = read_previous(path)
            if prev and prev.get("recording_active"):
                logger.warning(
                    "Previous session %s ended while recording_active=true (unclean "
                    "shutdown); its files are left untouched",
                    entry,
                )

    # -- callbacks from worker threads (flags only, no pipeline mutation) --

    def _on_stall(self) -> None:
        with self._pending_lock:
            self._stall_pending = True

    def _on_fault(self, reason: str) -> None:
        with self._pending_lock:
            self._fault_pending = True
            self._fault_reason = reason

    def _on_thermal_zone_change(self, zone: str) -> None:
        with self._pending_lock:
            self._thermal_zone = zone
        self.led_manager.set_thermal_zone(zone)

    # -- state + shutdown ---------------------------------------------------

    def _set_state(self, new_state: State) -> None:
        if not transition_allowed(self._state, new_state):
            logger.warning("Rejected invalid transition %s -> %s", self._state, new_state)
            return
        self._state = new_state
        if self.state_manager is not None:
            self.state_manager.transition(new_state)
        on_backup = self._primary_drive is not None and self._active_label != self._primary_drive
        on_backup = on_backup and self._direct is None
        if new_state != State.SHUTDOWN:  # _shutdown() turns the LEDs off, at the very end
            self.led_manager.set_state(new_state, on_backup_drive=on_backup)

    def _shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        logger.info("Shutting down")
        recording_switch.clear_report()
        self._ensure_stopped()
        self.thermal_manager.stop()
        if self.preview is not None:
            self.preview.stop()
        self.recorder.finish_writing(SHUTDOWN_WRITE_S)
        self._recovery_step_done()
        self._set_state(State.SHUTDOWN)
        # The last state.json write has to land before the drive is unmounted.
        if self.state_manager is not None:
            self.state_manager.flush(SHUTDOWN_STATE_S)
        self.usb_manager.stop()
        if self.state_manager is not None:
            self._release_active_drive()  # closes the USB log so the drive can unmount
        self.usb_manager.unmount_owned()
        # Last, so that "LEDs off" means everything is saved, and an LED problem can't
        # cost footage.
        self.led_manager.close()
        logging.shutdown()
