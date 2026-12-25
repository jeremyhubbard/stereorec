"""When recording starts: by itself without a network, by command on one."""

import contextlib
import io
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  must come before stereorec imports
from stereorec import app as app_module
from stereorec import led_control, network, recording_pause, recording_switch
from stereorec.config import Config
from stereorec.states import State
from tests import test_recovery
from tools import copy_videos


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class NetworkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.routes = os.path.join(self.dir, "route")
        for name, value in (("SYS_NET", os.path.join(self.dir, "net")), ("ROUTES", self.routes)):
            patch = mock.patch.object(network, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def port(self, name, carrier, *signs):
        folder = os.path.join(self.dir, "net", name)
        for sign in signs:
            os.makedirs(os.path.join(folder, sign), exist_ok=True)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "carrier"), "w") as fh:
            fh.write(carrier)

    def route(self, *lines):
        with open(self.routes, "w") as fh:
            fh.write("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n")
            for name, destination, gateway, mask in lines:
                fh.write(f"{name}\t{destination}\t{gateway}\t0003\t0\t0\t100\t{mask}\t0\t0\t0\n")

    def test_what_counts_as_a_network(self):
        self.assertFalse(network.connected())  # nothing can be read
        self.port("lo", "1\n")
        self.port("eth0", "0\n", "device")
        # The live view's own Wi-Fi: on, but it leads nowhere.
        self.port("wlan0", "1\n", "device", "wireless", "phy80211")
        self.route(("wlan0", "0005050A", "00000000", "00FFFFFF"))
        self.assertFalse(network.connected())
        self.port("eth0", "1\n", "device")
        self.assertTrue(network.connected())  # a cable is enough, whatever is on the other end
        self.port("eth0", "0\n", "device")
        self.route(("wlan0", "00000000", "0100A8C0", "00000000"))
        self.assertTrue(network.connected())  # somebody else's Wi-Fi

    def test_short_changes_do_not_count(self):
        now, there = 5.0, False
        with mock.patch.object(network, "connected", lambda: there), mock.patch.object(
            network, "time", mock.Mock(monotonic=lambda: now)
        ):
            watch = network.NetworkWatch()

            def absent(at, connected):
                nonlocal now, there
                now, there = at, connected
                watch.update()
                return watch.absent

            self.assertFalse(absent(5, False))  # just switched on: the cable may not show yet
            self.assertTrue(absent(31, False))
            for at in range(40, 60, 4):  # a bad contact
                self.assertTrue(absent(at, True))
                self.assertTrue(absent(at + 2, False))
            self.assertTrue(absent(100, True))
            self.assertFalse(absent(105, True))
            self.assertFalse(absent(110, False))  # the router may only be restarting
            self.assertFalse(absent(169, False))
            self.assertFalse(absent(169.5, True))
            self.assertFalse(absent(170, False))
            self.assertTrue(absent(230, False))

            watch = network.NetworkWatch()
            self.assertTrue(absent(4000, False))  # restarted after a crash: at once
            watch = network.NetworkWatch()
            self.assertFalse(absent(4000, True))


class SwitchCase(test_recovery.RecorderCase):
    def tick(self, count=1):
        for _ in range(count):
            self.app._tick()
        return self.recorder.is_recording

    def restart(self):
        """The recorder crashes and systemd starts it again."""
        self.finish_state_writes()
        app_module.logging_setup.detach_usb_log()
        old = self.app
        self.app = app_module.RecorderApp(Config(recovery_retry_interval_s=0))
        self.app.session_id = "after_restart"
        self.app.usb_manager = old.usb_manager
        self.app.camera_manager = test_recovery.FakeCamera()
        self.recorder = self.app.recorder = test_recovery.FakeRecorder()


class SwitchTest(SwitchCase):
    def test_on_a_network_only_the_command_starts_it(self):
        self.network = True
        self.assertFalse(self.tick(5))
        self.assertEqual(self.app._state, State.IDLE)
        self.assertIsNone(self.app.camera_manager.picam2)
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        recording_switch.turn_off()
        self.assertFalse(self.tick(5))
        self.assertEqual(self.app._state, State.IDLE)

    def test_connecting_stops_a_recording_that_started_by_itself(self):
        self.assertTrue(self.tick())
        self.network = True
        self.assertTrue(self.tick())
        self.now += 3
        self.network = False
        self.assertTrue(self.tick())  # only a flicker
        self.network = True
        self.assertTrue(self.tick())
        self.now += 5
        self.assertFalse(self.tick(3))
        self.assertEqual((self.app._state, self.recorder.stops), (State.IDLE, 1))
        recording_switch.turn_on()
        self.assertTrue(self.tick())

    def test_a_started_recording_survives_the_network(self):
        self.network = True
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        for _ in range(3):  # the router restarts
            self.network = not self.network
            self.now += 50
            self.assertTrue(self.tick())
        self.now += 100
        self.assertTrue(self.tick())  # unplugged for good: it goes on by itself
        self.assertEqual((self.recorder.stops, self.recorder.sessions), (0, 1))
        self.network = True
        self.assertTrue(self.tick())
        self.now += 5
        self.assertFalse(self.tick())

    def test_command_right_after_connecting(self):
        self.assertTrue(self.tick())
        self.network = True
        self.assertTrue(self.tick())
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        self.now += 5
        self.assertTrue(self.tick())
        self.assertEqual(self.recorder.stops, 0)

    def test_after_a_crash_it_goes_on_as_before(self):
        self.network = True
        self.tick()
        self.restart()
        self.assertFalse(self.tick(3))
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        self.restart()
        self.assertTrue(self.tick())
        self.network = False
        self.restart()
        self.assertTrue(self.tick())  # at the field: without waiting

    def test_right_after_power_up(self):
        self.now = 12.0
        self.assertFalse(self.tick())
        self.assertEqual(self.app._state, State.BOOTING)  # nothing decided yet
        self.now = 31.0
        self.assertTrue(self.tick())
        self.assertEqual(self.recorder.sessions, 1)

    def test_taken_from_home_to_the_field(self):
        self.network = True
        self.tick()
        self.network = False
        self.assertFalse(self.tick())
        self.now += 59
        self.assertFalse(self.tick())
        self.now += 1
        self.assertTrue(self.tick())

    def test_auto_start_off(self):
        self.app.config.auto_start = False
        self.assertFalse(self.tick(3))
        self.assertEqual(self.app._state, State.IDLE)
        recording_switch.turn_on()
        self.assertTrue(self.tick())

    def test_files_that_cannot_be_written_do_not_prevent_recording(self):
        with mock.patch.object(recording_switch.os, "replace", side_effect=OSError("full")):
            self.assertTrue(self.tick(3))
        self.assertEqual(self.recorder.stops, 0)

    def test_copying_ends_a_recording_for_good(self):
        self.network = True
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        recording_pause.request(60)
        self.assertFalse(self.tick())
        recording_pause.cancel()
        self.assertFalse(self.tick(3))

    def test_every_recording_gets_its_own_folder(self):
        self.network = True
        self.tick()
        for number in range(2):
            with mock.patch.object(app_module, "datetime") as clock:
                clock.datetime.now.return_value.strftime.return_value = f"game{number}"
                recording_switch.turn_on()
                self.assertTrue(self.tick())
            recording_switch.turn_off()
            self.assertFalse(self.tick())
        folders = [os.path.basename(folder) for folder in self.recorder.started_in]
        self.assertEqual(folders, ["game0", "game1"])
        self.finish_state_writes()
        for folder in self.recorder.started_in:
            with open(os.path.join(folder, "state.json"), encoding="utf-8") as fh:
                self.assertFalse(json.load(fh)["recording_active"])


def patient_unlink(path, unlink=os.unlink):
    """Windows, unlike the Pi, refuses to delete a file that's being read at that moment."""
    for _ in range(100):
        try:
            return unlink(path)
        except PermissionError:
            time.sleep(0.01)


class ColorTest(SwitchCase):
    def test_colors_are_only_tried_while_not_recording(self):
        self.network = True
        leds = self.app.led_manager = mock.Mock()
        led_control.show(0, (1, 2, 3))
        self.tick()
        leds.try_color.assert_called_with((0, (1, 2, 3)))
        recording_switch.turn_on()
        self.assertTrue(self.tick())
        leds.try_color.assert_called_with(None)
        leds.use_colors.assert_not_called()
        led_control.colors_changed()
        self.tick(3)
        leds.use_colors.assert_called_once()


class CommandTest(SwitchCase):
    """The commands themselves, with a recorder that's running meanwhile."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(recording_pause.os, "unlink", patient_unlink)
        patch.start()
        self.addCleanup(patch.stop)
        self.network = True
        self.tick()

    def command(self, *words):
        """Run the tool while the recorder ticks. Returns the exit code, the answer and the message."""
        out, err, result = io.StringIO(), io.StringIO(), []
        with mock.patch.object(copy_videos, "_START_WAIT_S", 1.5), contextlib.redirect_stdout(
            out
        ), contextlib.redirect_stderr(err):
            thread = threading.Thread(target=lambda: result.append(copy_videos.main(["--ssh", *words])))
            thread.start()
            while thread.is_alive():
                self.app._tick()
                thread.join(0.05)
        return result[0], json.loads(out.getvalue() or "null"), err.getvalue().strip()

    def test_start_and_stop(self):
        idle, busy = {"recording": False, "problem": None}, {"recording": True, "problem": None}
        self.assertEqual(self.command("status"), (0, idle, ""))
        self.assertEqual(self.command("start"), (0, busy, ""))
        self.assertEqual(self.command("start"), (0, busy, ""))
        self.assertEqual(self.command("status"), (0, busy, ""))
        self.assertEqual(self.recorder.stops, 0)
        self.assertEqual(self.command("stop"), (0, idle, ""))
        self.assertFalse(self.recorder.is_recording)

    def test_stop_waits_until_the_video_is_on_the_drive(self):
        self.assertEqual(self.command("start")[0], 0)
        self.recorder.saved = False
        with mock.patch.object(copy_videos, "_STOP_WAIT_S", 0.5):
            code, _, said = self.command("stop")
        self.assertEqual(code, 1)
        self.assertIn("didn't finish saving", said)
        self.recorder.saved = True
        self.assertEqual(self.command("stop")[0], 0)

    def test_start_ends_a_forgotten_pause(self):
        recording_pause.request(300)
        self.tick()
        self.assertEqual(self.command("start")[0], 0)
        self.assertTrue(self.tick(3))

    def test_a_start_that_fails_says_why_and_does_not_start_later(self):
        def no_drive():
            self.mounts.clear()

        def full():
            self.mounts = dict(self.drives)
            self.free = dict.fromkeys(self.free, 1.0)

        def broken():
            self.free = dict.fromkeys(self.free, 9999.0)
            self.camera.works = False

        for cause, words in ((no_drive, "no USB drive"), (full, "are full"), (broken, "no picture")):
            cause()
            code, _, said = self.command("start")
            self.assertEqual(code, 1)
            self.assertIn(words, said)
        self.camera.works = True
        self.assertFalse(self.tick(3))

    def test_recorder_that_is_not_running(self):
        recording_switch.clear_report()
        with mock.patch.object(copy_videos, "_START_WAIT_S", 0), mock.patch.object(
            copy_videos, "_STOP_WAIT_S", 0
        ), contextlib.redirect_stderr(io.StringIO()) as err:
            for word in ("start", "stop", "status"):
                self.assertEqual(copy_videos.main([word]), 1)
        self.assertEqual(err.getvalue().count("doesn't answer"), 3)
        self.assertFalse(recording_switch.is_on())

    def test_the_report_tells_how_it_is_going(self):
        self.recorder.progress, self.camera.sensor_temp_c = {"frames": 5}, 61.0
        self.app._reported_at = float("-inf")
        self.tick()
        report = recording_switch.read_report()
        self.assertEqual((report["progress"], report["camera_temperature"]), ({"frames": 5}, 61.0))
        self.recorder.progress = {"frames": 6}
        self.tick()
        self.assertEqual(recording_switch.read_report()["progress"], {"frames": 5})  # not at every tick

    def test_old_or_broken_reports_do_not_count(self):
        file = os.path.join(self.run_dir, recording_switch.REPORT_NAME)
        for content in ("", "[]", "{}", '{"at": 1e300}', '{"at": -100}', '{"at": "x"}'):
            with open(file, "w") as fh:
                fh.write(content)
            self.assertIsNone(recording_switch.read_report(), content)


if __name__ == "__main__":
    unittest.main()
