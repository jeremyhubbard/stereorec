"""The orchestrator's recovery and failover, plus camera and drive lookup."""

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  (must come before stereorec imports)
from stereorec import app as app_module
from stereorec import (
    camera_manager,
    led_manager,
    logging_setup,
    network,
    recording_pause,
    state_manager,
    thermal_manager,
    usb_manager,
    util,
)
from stereorec.config import Config
from stereorec.states import State


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class FakeCamera:
    def __init__(self):
        self.picam2 = None
        self.works = True
        self.sensor_temp_c = None

    def open(self):
        self.picam2 = object() if self.works else None
        return self.works

    def close(self):
        self.picam2 = None

    def prepare_to_stop(self):
        pass


class FakeRecorder:
    def __init__(self):
        self.is_recording = False
        self.started_in = []
        self.stops = 0
        self.during_stop = lambda: None
        self.unsaved_mb = 0
        self.saved = True
        self.progress = None
        self.sessions = 1

    def new_session(self):
        self.sessions += 1

    def start(self, session_dir, state_manager):
        self.is_recording = True
        self.started_in.append(session_dir)
        return True

    def start_direct(self, pipe):
        self.is_recording = True
        self.started_in.append(pipe)
        return True

    def stop(self, state_manager=None):
        self.is_recording = False
        self.stops += 1
        self.during_stop()


class RecorderCase(unittest.TestCase):
    """A recorder with two drives, a fake camera and no network."""

    def setUp(self):
        self.drives = {}
        for name in ("A", "B"):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.drives[name] = tmp.name
        self.free = {path: 9999.0 for path in self.drives.values()}
        self.mounts = dict(self.drives)
        self.pings = mock.Mock()
        self.app = app_module.RecorderApp(Config(recovery_retry_interval_s=0))
        self.app.session_id = "session"
        self.app.usb_manager = mock.Mock()
        self.app.usb_manager.mounts = lambda: dict(self.mounts)
        self.camera = self.app.camera_manager = FakeCamera()
        self.recorder = self.app.recorder = FakeRecorder()
        run = tempfile.TemporaryDirectory()
        self.addCleanup(run.cleanup)
        self.run_dir = run.name
        # At the field: no network, and the camera has been on for a while.
        self.network, self.now = False, 1000.0
        for patcher in (
            mock.patch.object(recording_pause, "RUN_DIR", self.run_dir),
            mock.patch.object(network, "connected", lambda: self.network),
            mock.patch.object(network, "time", mock.Mock(monotonic=lambda: self.now)),
            mock.patch.object(util, "_fsync_dir"),
            mock.patch.object(app_module, "free_space_mb", lambda path: self.free[path]),
            mock.patch.object(app_module.sd_notify, "watchdog_enabled", return_value=True),
            mock.patch.object(app_module.sd_notify, "watchdog_ping", self.pings),
            mock.patch.object(self.app, "_log_kernel_log_tail"),
            mock.patch.object(self.app, "_schedule_followup_journal_capture"),
            mock.patch.object(self.app, "_diagnostics_snapshot", return_value=""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.finish_state_writes)
        self.addCleanup(logging_setup.detach_usb_log)

    def finish_state_writes(self):
        for manager in self.app._drive_state_managers.values():
            manager.flush(5)

    def active(self):
        return self.app._active_label


class RecoveryTest(RecorderCase):
    def test_one_stall_costs_one_restart(self):
        self.app._tick()
        # Both monitors flag the dying pipeline while it's being torn down.
        self.recorder.during_stop = lambda: (self.app._on_fault("no_growth"), self.app._on_stall())
        self.app._on_stall()
        for _ in range(4):
            self.app._tick()
        self.assertEqual(self.recorder.stops, 1)
        self.assertEqual(len(self.recorder.started_in), 2)
        self.assertTrue(self.recorder.is_recording)

    def test_fault_during_failover_does_not_stop_the_new_drive(self):
        self.app._tick()
        self.recorder.during_stop = lambda: self.app._on_fault("output_missing")
        del self.mounts["A"]
        for _ in range(3):
            self.app._tick()
        self.assertEqual(self.active(), "B")
        self.assertEqual(self.recorder.stops, 1)

    def test_fault_on_a_healthy_recording_is_still_handled(self):
        self.app._tick()
        self.app._on_fault("no_growth")
        self.app._tick()
        self.assertEqual(self.recorder.stops, 1)
        self.assertTrue(self.recorder.is_recording)

    def test_shutdown_saves_everything_before_unmounting(self):
        self.app._tick()
        steps = mock.Mock()
        self.app.thermal_manager = mock.Mock()
        self.app.led_manager = steps.led
        self.recorder.finish_writing = steps.finish_writing
        self.app.usb_manager.unmount_owned = steps.unmount
        session = os.path.join(self.drives["A"], "STEREOREC", "session", "state.json")

        def unmount():
            with open(session, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["state"], "SHUTDOWN")

        steps.unmount.side_effect = unmount
        with mock.patch.object(app_module.logging, "shutdown"):
            self.app._shutdown()
        # The recording color stays on until everything is safely stored.
        self.assertEqual(
            [call[0] for call in steps.mock_calls], ["finish_writing", "unmount", "led.close"]
        )

    def test_corrected_clock_continues_in_a_new_file_and_is_not_a_failure(self):
        self.app._tick()
        for _ in range(6):
            self.app._on_fault(app_module.CLOCK_CORRECTED)
            self.app._tick()
            self.assertEqual(self.app._state, State.RECORDING)
        self.assertEqual(self.recorder.stops, 6)
        self.assertEqual(self.app._restart_attempts, 0)
        self.app._log_kernel_log_tail.assert_not_called()

    def test_returning_primary_does_not_interrupt_backup(self):
        self.app._tick()
        primary = self.mounts.pop("A")
        self.app._tick()
        self.mounts = {"A": primary, "B": self.drives["B"]}
        self.app._tick()
        self.assertEqual(self.active(), "B")
        self.assertEqual(self.recorder.stops, 1)

    def test_full_drive_fails_over_then_stops_when_all_are_full(self):
        self.app._tick()
        self.free[self.drives["A"]] = 10.0
        self.app._tick()
        self.assertEqual(self.active(), "B")
        self.assertTrue(self.recorder.is_recording)
        self.free[self.drives["B"]] = 10.0
        self.app._tick()
        self.assertFalse(self.recorder.is_recording)
        self.assertEqual(self.app._state, State.IDLE)

    # -- when to show ERROR

    def ticks(self, count):
        states = []
        for _ in range(count):
            self.app._tick()
            states.append(self.app._state)
        return states

    def test_dead_camera_shows_error_steadily_until_it_works(self):
        self.camera.works = False
        self.assertEqual(self.ticks(12), [State.RECOVERING] * 4 + [State.ERROR] * 8)
        self.camera.works = True
        self.assertEqual(self.ticks(1), [State.RECORDING])

    def test_repeated_stalls_show_error_between_attempts(self):
        self.app.led_manager = mock.Mock()
        self.app._tick()
        shown = []
        for _ in range(6):
            self.app.led_manager.reset_mock()
            self.app._on_stall()
            self.app._tick()
            shown.append(self.app.led_manager.set_state.call_args_list[0][0][0])
            self.assertTrue(self.recorder.is_recording)  # still retries every time
        self.assertEqual(shown, [State.RECOVERING] * 4 + [State.ERROR] * 2)

    def test_stable_recording_clears_earlier_failures(self):
        self.app._tick()
        for _ in range(4):
            self.app._on_stall()
            self.app._tick()
        self.app._recording_since -= app_module.HEALTHY_RECORDING_S
        self.app._tick()
        self.assertEqual(self.app._restart_attempts, 0)

    def test_missing_drive_is_not_an_error(self):
        self.mounts.clear()
        self.assertEqual(set(self.ticks(10)), {State.RECOVERING})

    def test_failed_start_counts_once(self):
        def fail(session_dir, state_manager):
            self.app._on_fault("start_failed")
            return False

        self.recorder.start = fail
        self.assertEqual(self.ticks(5), [State.RECOVERING] * 4 + [State.ERROR])

    def test_thermal_stop_is_not_a_failure(self):
        self.app._tick()
        self.app.thermal_manager._danger_pending = True
        self.app._thermal_zone = app_module.ZONE_DANGER
        self.assertEqual(self.ticks(1), [State.RECOVERING])
        self.assertEqual(self.app._restart_attempts, 0)

    def test_journal_is_captured_once_for_a_burst_of_faults(self):
        app = app_module.RecorderApp(Config())
        with mock.patch.object(app_module.threading, "Thread") as thread:
            for _ in range(5):
                app._schedule_followup_journal_capture()
        self.assertEqual(thread.call_count, 1)

    def test_two_programs_can_probe_one_drive(self):
        with mock.patch.object(util.os, "unlink", side_effect=FileNotFoundError):
            self.assertTrue(util.is_writable_dir(self.drives["A"]))

    def test_watchdog_is_pinged_between_recovery_steps(self):
        self.app._tick()
        self.pings.reset_mock()
        self.app._on_stall()
        self.app._tick()
        # diagnostics, recorder stop, camera close, camera open, end of tick
        self.assertEqual(self.pings.call_count, 5)

    def test_tick_that_keeps_failing_never_pings(self):
        self.app._last_tick_failed = True  # as run() sets it after an exception
        self.camera.works = False
        self.app._ensure_recording()
        self.pings.assert_not_called()


class StuckDriveTest(unittest.TestCase):
    """Neither state.json nor the log may block their callers."""

    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def test_state_writes_do_not_block_and_the_newest_wins(self):
        written = []

        def slow_write(path, data):
            self.release.wait(10)
            written.append(data["state"])

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            state_manager, "atomic_write_json", slow_write
        ):
            manager = state_manager.StateManager(tmp, "s", 1)
            for state in (State.RECOVERING, State.RECORDING, State.SHUTDOWN):
                manager.transition(state)
            self.assertFalse(manager.flush(0.05))
            self.release.set()
            self.assertTrue(manager.flush(5))
        self.assertEqual(written[-1], "SHUTDOWN")
        self.assertLessEqual(len(written), 2)

    def test_state_is_not_written_to_a_drive_that_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            gone = os.path.join(tmp, "unmounted")
            self.assertTrue(state_manager.StateManager(gone, "s", 1).flush(5))
            self.assertFalse(os.path.exists(gone))

    def test_logging_does_not_block(self):
        seen = []

        class Slow(logging.Handler):
            def emit(handler, record):
                self.release.wait(10)
                seen.append(record.getMessage())

        handler = logging_setup.BackgroundHandler(Slow())
        for i in range(3):
            handler.handle(logging.makeLogRecord({"msg": "line %d", "args": (i,)}))
        self.assertEqual(seen, [])
        self.release.set()
        handler.close()
        self.assertEqual(seen, ["line 0", "line 1", "line 2"])


class CameraOpenTest(unittest.TestCase):
    def test_failed_open_releases_the_camera(self):
        picam2 = mock.Mock(sensor_modes=[])
        picam2.configure.side_effect = RuntimeError("rejected")
        cls = mock.Mock(return_value=picam2)
        cls.global_camera_info.return_value = [{}]
        manager = camera_manager.CameraManager(Config())
        with mock.patch.object(camera_manager, "Picamera2", cls), mock.patch.object(
            camera_manager, "PICAMERA2_AVAILABLE", True
        ):
            self.assertFalse(manager.open())
        picam2.close.assert_called_once()
        self.assertIsNone(manager.picam2)

    def test_both_eyes_are_recorded_whole(self):
        whole = (0, 440, 4056, 2160)
        for size, recorded in (
            ((2028, 1080), (1920, 1080)),
            ((1920, 1080), (1920, 1080)),
            ((1332, 990), (1332, 990)),
        ):
            for area in (whole, mock.Mock(to_tuple=lambda: whole)):  # Picamera2's or libcamera's
                picam2 = mock.MagicMock(sensor_modes=[])
                picam2.camera_controls = {"ScalerCrop": ((0, 0, 64, 64), area, None)}
                cls = mock.Mock(return_value=picam2)
                cls.global_camera_info.return_value = [{}]
                config = Config(frame_width=size[0], frame_height=size[1])
                manager = camera_manager.CameraManager(config)
                with mock.patch.object(camera_manager, "Picamera2", cls), mock.patch.object(
                    camera_manager, "PICAMERA2_AVAILABLE", True
                ):
                    self.assertTrue(manager.open())
                    manager.close()
                picam2.create_video_configuration.assert_called_once_with(
                    main={"size": recorded}, raw={"size": size}
                )
                picam2.set_controls.assert_called_once_with({"ScalerCrop": whole})
                calls = [call[0] for call in picam2.method_calls]
                self.assertLess(calls.index("configure"), calls.index("set_controls"))
                self.assertLess(calls.index("set_controls"), calls.index("start"))

    def test_sensor_modes_are_read_on_the_first_open_only(self):
        modes = [{"size": (1332, 990)}, {"size": (2028, 1520)}]
        reads = mock.PropertyMock(return_value=modes)

        class FakePicamera2(mock.MagicMock):
            sensor_modes = reads

        cls = mock.Mock(side_effect=lambda **kwargs: FakePicamera2())
        cls.global_camera_info.return_value = [{}]
        manager = camera_manager.CameraManager(Config(sensor_mode_index=1))
        with mock.patch.object(camera_manager, "Picamera2", cls), mock.patch.object(
            camera_manager, "PICAMERA2_AVAILABLE", True
        ):
            for _ in range(3):
                self.assertTrue(manager.open())
                requested = manager.picam2.create_video_configuration.call_args[1]
                self.assertEqual(requested["raw"], {"size": (2028, 1520)})
                self.assertEqual(requested["main"], {"size": (1920, 1080)})
                manager.close()
        self.assertEqual(reads.call_count, 1)


    def test_sensor_temperature_is_read_once_a_minute_and_never_raises(self):
        manager = camera_manager.CameraManager(Config())
        request = mock.Mock()
        request.get_metadata.return_value = {"SensorTemperature": 41.0}
        for _ in range(5):
            manager._pre_callback(request)
        self.assertEqual(manager.sensor_temp_c, 41.0)
        request.get_metadata.assert_called_once()

        for answer in ({"return_value": {}}, {"side_effect": RuntimeError("no metadata")}):
            manager._sensor_temp_due = 0.0
            manager.sensor_temp_c = 41.0
            request.get_metadata.configure_mock(**answer)
            manager._pre_callback(request)
            self.assertIsNone(manager.sensor_temp_c)


class TemperatureLogTest(unittest.TestCase):
    def log(self, readings, minutes_apart):
        """What's logged for these (CPU, camera) readings."""
        lines = []
        camera = iter([reading[1] for reading in readings])
        manager = thermal_manager.ThermalManager(Config(), read_camera_temp=lambda: next(camera))
        manager._thread = mock.Mock()
        with mock.patch.object(thermal_manager, "time") as clock, mock.patch.object(
            thermal_manager, "read_throttled_flags", return_value="0x0"
        ), mock.patch.object(
            thermal_manager.logger, "info", lambda text, *args: lines.append(text % args)
        ):
            for i, (cpu, _) in enumerate(readings):
                clock.monotonic.return_value = 1000.0 + i * minutes_apart * 60
                manager._log_temperatures(cpu)
            manager.stop()
        return lines

    def test_every_ten_minutes_and_the_highest_at_the_end(self):
        lines = self.log([(50.0, None), (74.2, 45.0), (71.0, 44.0), (70.0, 43.0)], minutes_apart=5)
        self.assertEqual(
            lines,
            [
                "Temperatures: CPU 50.0C (highest so far: CPU 50.0C), throttled=0x0",
                "Temperatures: CPU 71.0C, camera 44C (highest so far: CPU 74.2C, camera 45C), "
                "throttled=0x0",
                "Highest temperatures: CPU 74.2C, camera 45C",
            ],
        )

    def test_nothing_without_a_reading(self):
        self.assertEqual(self.log([], minutes_apart=5), [])


class LedTest(unittest.TestCase):
    """Two processes that share the LED hardware, with the driver's real behavior."""

    def setUp(self):
        self.user = None  # the process whose setup the hardware is running with
        self.shown = None

    def process(self, name):
        """(LedManager, what the driver does when that process exits)"""
        case = self
        in_use = []

        def cleanup():
            if in_use:
                in_use.clear()
                case.user = None  # off for everyone, whoever uses it now

        class Strip(list):
            def fill(self, color):
                self[:] = [color] * len(self)

            def show(self):
                if not in_use:
                    in_use.append(True)
                    case.user = name
                case.assertEqual(case.user, name, "the real driver would hang here")
                case.shown = list(self)

        module = "adafruit_blinka.microcontroller.bcm283x.neopixel"
        names = [module.rsplit(".", i)[0] for i in range(1, 4)]
        modules = {n: types.ModuleType(n) for n in names}
        modules[module] = mock.Mock(neopixel_cleanup=cleanup)
        manager = led_manager.LedManager(Config())
        manager._strip = Strip([(0, 0, 0)] * 3)
        return manager, cleanup, mock.patch.dict(sys.modules, modules)

    def test_updater_exit_does_not_switch_off_the_recorders_leds(self):
        updater, updater_exit, updater_modules = self.process("updater")
        recorder, _, recorder_modules = self.process("recorder")
        updater.set_updating()
        with updater_modules:
            updater.close()
        self.assertEqual(self.shown, [(0, 0, 0)] * 3)
        recorder.set_state(State.RECORDING)
        updater_exit()
        recorder.set_thermal_zone("warning")
        self.assertEqual(self.shown[0], Config().led_state_colors["RECORDING"])
        with recorder_modules:
            recorder.close()
            recorder.close()
        self.assertEqual(self.shown, [(0, 0, 0)] * 3)
        self.assertIsNone(self.user)

    def test_recording_on_the_backup_never_looks_like_a_normal_recording(self):
        manager, _, _ = self.process("recorder")
        manager.set_state(State.RECORDING, on_backup_drive=True)
        self.assertEqual(self.shown[0], (60, 0, 5))
        # As in a config.json from before that color existed.
        manager.config.led_state_colors = {"IDLE": (0, 255, 0), "RECORDING": (255, 0, 0)}
        for brightness, blue in ((1.0, 1), (0.2, 5), (0.3, 4)):
            manager.config.led_brightness = brightness
            manager.set_state(State.RECORDING, on_backup_drive=True)
            self.assertEqual(self.shown[0], (255, 0, blue))
            self.assertEqual(int(blue * brightness), 1)  # what the strip makes of it
        manager.set_state(State.RECORDING)
        self.assertEqual(self.shown[0], (255, 0, 0))
        manager.set_state(State.IDLE, on_backup_drive=True)
        self.assertEqual(self.shown[0], (0, 255, 0))

    def test_trying_and_changing_colors(self):
        manager, _, modules = self.process("recorder")
        manager.set_state(State.RECORDING, on_backup_drive=True)
        manager.try_color((1, 2, 3))
        self.assertEqual(self.shown, [(1, 2, 3)] * 3)
        manager.set_state(State.IDLE)
        self.assertEqual(self.shown, [(1, 2, 3)] * 3)  # still that color
        manager.try_color(None)
        self.assertEqual(self.shown, [(0, 60, 0)] * 3)
        new = Config(led_state_colors={"IDLE": (0, 9, 0)}, led_thermal_colors={"danger": (9, 0, 0)}, led_brightness=0.7)
        manager.use_colors(new)
        self.assertEqual(self.shown, [(0, 9, 0)] * 3)
        with mock.patch.object(led_manager, "BLINK_INTERVAL_S", 60):
            manager.set_thermal_zone("danger")
        self.assertEqual(self.shown, [(9, 0, 0)] * 3)
        self.assertEqual(manager.config.led_brightness, 0.2)  # the strip was made with that
        with modules:
            manager.close()
        manager.try_color((1, 2, 3))
        self.assertEqual(self.shown, [(0, 0, 0)] * 3)

    def until_shown(self, *colors):
        end = time.monotonic() + 5
        while self.shown != list(colors):
            self.assertLess(time.monotonic(), end, f"{self.shown} instead of {colors}")
            time.sleep(0.001)

    def test_too_hot(self):
        manager, _, modules = self.process("recorder")
        amber, red, green, off = (60, 40, 0), (60, 0, 0), (0, 60, 0), (0, 0, 0)
        manager.set_state(State.RECORDING)
        manager.set_thermal_zone("warning")
        self.assertEqual(self.shown, [red, amber, red])
        manager.try_color((1, 2, 3))
        self.assertEqual(self.shown, [(1, 2, 3)] * 3)
        manager.try_color(None)
        self.assertEqual(self.shown, [red, amber, red])
        manager.set_thermal_zone("normal")
        self.assertEqual(self.shown, [red] * 3)
        manager.set_thermal_zone("warning")
        with mock.patch.object(led_manager, "BLINK_INTERVAL_S", 0.02):
            manager.set_thermal_zone("danger")
            for _ in range(2):
                self.until_shown(amber, off, amber)
                self.until_shown(amber, amber, amber)
            manager.set_state(State.IDLE)  # doesn't show until it has cooled down
            self.until_shown(amber, off, amber)
            manager.try_color((1, 2, 3))
            self.assertEqual(self.shown, [(1, 2, 3)] * 3)
            manager.try_color(None)
            blinking = manager._stop_blinking
            manager.set_thermal_zone("warning")
            self.assertEqual(self.shown, [green, amber, green])
            self.assertTrue(blinking.is_set())
            time.sleep(0.1)
            self.assertEqual(self.shown, [green, amber, green])  # steady
            manager.set_thermal_zone("danger")
            self.until_shown(amber, off, amber)
            with modules:
                manager.close()
            time.sleep(0.1)
        self.assertEqual(self.shown, [off] * 3)
        self.assertIsNone(self.user)  # blinking on would hang the next process

    def test_too_hot_is_never_dark_and_failures_are_logged_once(self):
        manager, _, modules = self.process("recorder")
        manager.config.led_thermal_colors = {"normal": (1, 1, 1)}
        with mock.patch.object(led_manager, "BLINK_INTERVAL_S", 0.01):
            manager.set_thermal_zone("danger")
            self.until_shown((60, 40, 0), (0, 0, 0), (60, 40, 0))
            with mock.patch.object(manager._strip, "show", side_effect=OSError, create=True) as show:
                with mock.patch.object(led_manager.logger, "exception") as logged:
                    time.sleep(0.2)
            self.assertGreater(show.call_count, 2)
            logged.assert_called_once()
            with modules:
                manager.close()

    def test_no_update_after_closing(self):
        manager, _, modules = self.process("recorder")
        with modules:
            manager.close()
        manager.set_thermal_zone("warning")
        manager.set_thermal_zone("danger")
        manager._set_color((1, 1, 1))  # was already past the first check
        self.assertIsNone(self.user)

    def test_closes_without_the_driver(self):
        manager, _, _ = self.process("recorder")
        with mock.patch.dict(sys.modules, {"adafruit_blinka": None}):
            manager.close()
        self.assertEqual(self.shown, [(0, 0, 0)] * 3)


class FsckShutdownTest(unittest.TestCase):
    """Uses real child processes in place of e2fsck."""

    DRIVE = usb_manager.UsbDrive("/dev/sda1", "sda", "2-1", "ext4", "", "uuid", 1)

    def setUp(self):
        self.manager = usb_manager.UsbManager(Config())
        self.manager._thread = mock.Mock()
        self.result = []

    def start_fsck(self, code):
        real_popen = subprocess.Popen

        def popen(cmd, **kwargs):
            self.proc = real_popen([sys.executable, "-c", code], **kwargs)
            return self.proc

        with mock.patch.object(usb_manager.subprocess, "Popen", popen):
            thread = threading.Thread(
                target=lambda: self.result.append(self.manager._fsck(self.DRIVE))
            )
            thread.start()
            while not self.manager._fsck_procs and thread.is_alive():
                time.sleep(0.01)
        self.addCleanup(thread.join, 5)
        return thread

    def test_stop_waits_for_a_check_that_is_about_to_finish(self):
        thread = self.start_fsck("import time; time.sleep(0.5)")
        self.manager.stop()
        self.assertEqual(self.proc.poll(), 0)
        thread.join(5)
        self.assertEqual(self.result, [True])

    def test_stop_ends_a_long_check(self):
        thread = self.start_fsck("import time; time.sleep(60)")
        with mock.patch.object(usb_manager, "_FSCK_FINISH_S", 0.2):
            self.manager.stop()
        self.assertIsNotNone(self.proc.poll())
        thread.join(5)
        self.assertFalse(self.manager._fsck_procs)

    def test_cancelled_check_does_not_mount_the_drive(self):
        self.start_fsck("raise SystemExit(32 | 1)").join(5)
        self.assertEqual(self.result, [False])

    def test_no_check_starts_during_shutdown(self):
        self.manager._stop.set()
        with mock.patch.object(usb_manager.subprocess, "Popen") as popen:
            self.assertFalse(self.manager._fsck(self.DRIVE))
        popen.assert_not_called()


class PulledDriveTest(unittest.TestCase):
    """A drive that the desktop mounted is pulled out and plugged in again, as on 2026-12-23."""

    DEAD = ("/dev/sdb1", "/media/pi/STEREOREC")

    def setUp(self):
        self.drives = [usb_manager.UsbDrive("/dev/sdb1", "sdb", "2-1", "ext4", "STEREOREC", "uuid", 1)]
        self.mounted = [("/dev/root", "/"), ("/dev/sdx1", "/srv/other"), ("systemd-1", "/mnt/later"), self.DEAD]
        self.ran, self.umount_works = [], True
        self.manager = usb_manager.UsbManager(Config())
        points = lambda: [mountpoint for _, mountpoint in self.mounted]  # noqa: E731
        devices = lambda: [drive.device for drive in self.drives]  # noqa: E731
        alive = lambda mountpoint: any(d in devices() and m == mountpoint for d, m in self.mounted)  # noqa: E731
        for patch in (
            mock.patch.multiple(
                usb_manager,
                list_usb_drives=lambda config: list(self.drives), _proc_mounts=lambda: list(self.mounted),
                ensure_dir=lambda path: None, is_writable_dir=lambda path, name: alive(path), _has_fs_errors=lambda device: False,
            ),
            mock.patch.object(usb_manager.os.path, "exists", lambda path: path in devices()),
            mock.patch.object(usb_manager.os.path, "ismount", lambda path: path.replace("\\", "/") in points()),
            mock.patch.object(usb_manager.os.path, "realpath", lambda path: path),
            mock.patch.object(usb_manager.os, "listdir", lambda path: ["pi"] if path == "/media" else []),
            mock.patch.object(usb_manager.os.path, "join", lambda *parts: "/".join(parts)),
            mock.patch.object(usb_manager.os, "rmdir", lambda path: self.ran.append(f"rmdir {path}")),
            mock.patch.object(usb_manager.subprocess, "run", self.run_command),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_command(self, command, **options):
        self.ran.append(" ".join(command))
        if command[0] == "mount":
            self.mounted.append((command[-2], command[-1]))
        elif self.umount_works:
            self.mounted = [entry for entry in self.mounted if entry[1] != command[-1]]
        return mock.Mock(returncode=0 if command[0] == "mount" or self.umount_works else 32, stderr="busy")

    def poll(self):
        self.manager._poll_once()
        return self.manager.mounts()

    def test_it_works_again_after_plugging_it_back_in(self):
        self.assertEqual(self.poll(), {"STEREOREC": "/media/pi/STEREOREC"})
        self.assertEqual(self.ran, [])
        self.drives = []
        self.assertEqual(self.poll(), {})
        self.assertEqual(self.ran, ["umount -l /media/pi/STEREOREC"])
        self.drives = [usb_manager.UsbDrive("/dev/sda1", "sda", "2-1", "ext4", "STEREOREC", "uuid", 1)]
        self.assertEqual(self.poll(), {"STEREOREC": "/media/stereorec/2-1"})
        self.assertEqual(self.poll(), {"STEREOREC": "/media/stereorec/2-1"})
        self.assertEqual(len(self.ran), 2)
        self.assertEqual(self.mounted[:3], [("/dev/root", "/"), ("/dev/sdx1", "/srv/other"), ("systemd-1", "/mnt/later")])

    def backup(self, connection):
        """A drive that StereoRec itself mounts. After dropping out it can have the same name again."""
        return usb_manager.UsbDrive("/dev/sda1", "sda", "2-2", "ext4", "STEREOBAK", "uuid2", 1, connection)

    def test_a_drive_that_drops_out_for_a_moment_is_used_again(self):
        works = {"STEREOBAK@2-2:uuid2": "/media/stereorec/2-2"}
        for noticed_late in (False, True):
            with self.subTest(noticed_late=noticed_late):
                self.drives, self.mounted = [self.backup("7")], []
                self.manager = usb_manager.UsbManager(Config())
                self.assertEqual(self.poll(), works)
                if noticed_late:  # the list of drives was made just before it dropped out
                    with mock.patch.object(self.manager, "_write_probe", return_value=False):
                        self.assertEqual(self.poll(), {})
                self.ran.clear()
                self.drives = [self.backup("8")]
                self.assertEqual(self.poll(), works)
                self.assertEqual(sum(command.startswith("mount ") for command in self.ran), 1)
                self.assertEqual(self.mounted, [("/dev/sda1", "/media/stereorec/2-2")])
                self.ran.clear()
                self.assertEqual(self.poll(), works)
                self.assertEqual(self.ran, [])  # and is then left alone

    def test_a_broken_drive_that_stays_plugged_in_is_not_mounted_again(self):
        self.drives, self.mounted = [self.backup("7")], []
        self.poll()
        with mock.patch.object(self.manager, "_write_probe", return_value=False):
            self.poll()
        self.ran.clear()
        self.assertEqual((self.poll(), self.poll()), ({}, {}))
        self.assertEqual(self.ran, [])

    def test_connection_number(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="12\n")) as opened:
            self.assertEqual(usb_manager._connection("sda"), "12")
        self.assertEqual(opened.call_args[0][0], "/sys/block/sda/diskseq")
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            self.assertEqual(usb_manager._connection("sda"), "")

    def test_left_over_from_before_a_restart(self):
        self.drives = [usb_manager.UsbDrive("/dev/sda1", "sda", "2-1", "ext4", "STEREOREC", "uuid", 1)]
        self.assertEqual(self.poll(), {"STEREOREC": "/media/stereorec/2-1"})

    def test_a_dead_mount_that_stays_is_tried_once(self):
        self.drives, self.umount_works = [], False
        self.poll()
        self.poll()
        self.assertEqual(self.ran, ["umount -l /media/pi/STEREOREC"])


class LabelLookupTest(unittest.TestCase):
    def test_label_and_mountpoint_with_spaces(self):
        links = {"/dev/disk/by-label/MY\\x20USB": "/dev/sda1"}
        mounts = "/dev/sda1 /media/pi/MY\\040USB exfat rw 0 0\n"
        with mock.patch.object(
            usb_manager.os.path, "realpath", lambda p: links.get(p.replace("label\\", "label/"), p)
        ), mock.patch("builtins.open", mock.mock_open(read_data=mounts)):
            self.assertEqual(usb_manager._resolve_by_label("MY USB"), "/media/pi/MY USB")
            self.assertIsNone(usb_manager._resolve_by_label("OTHER"))


if __name__ == "__main__":
    unittest.main()
