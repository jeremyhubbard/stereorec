"""The orchestrator's recovery and failover, plus camera and drive lookup."""

import logging
import tempfile
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  (must come before stereorec imports)
from stereorec import app as app_module
from stereorec import camera_manager, logging_setup, usb_manager, util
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

    def start(self, session_dir, state_manager):
        self.is_recording = True
        self.started_in.append(session_dir)
        return True

    def stop(self, state_manager=None):
        self.is_recording = False
        self.stops += 1
        self.during_stop()


class RecoveryTest(unittest.TestCase):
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
        for patcher in (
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
        self.addCleanup(logging_setup.detach_usb_log)

    def active(self):
        return self.app._active_label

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
