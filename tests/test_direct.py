"""Recording straight to a computer instead of to the drives."""

import io
import logging
import os
import sys
import threading
import time
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  must come before stereorec imports
from stereorec import app as app_module
from stereorec import audio, recorder, recording_pause, recording_switch
from stereorec.config import Config
from stereorec.states import State
from tests import test_recovery
from tools import copy_videos


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class DirectCase(test_recovery.RecorderCase):
    def setUp(self):
        super().setUp()
        self.network = True
        self.app._tick()

    def sessions(self):
        found = {}
        for folder in self.drives.values():
            for path, _, files in os.walk(folder):
                found[os.path.relpath(path, folder)] = sorted(files)
        return found


class DirectTest(DirectCase):
    """What the orchestrator does. The pipe itself isn't used."""

    def tick(self, count=1):
        for _ in range(count):
            self.app._tick()
        return self.recorder.is_recording

    def begin(self):
        recording_switch.turn_on("direct-1")
        self.assertTrue(self.tick(3))
        self.assertEqual(self.recorder.started_in, [os.path.join(self.run_dir, "direct-1")])

    def test_start_and_stop_without_touching_the_drives(self):
        before = self.sessions()
        self.begin()
        self.assertEqual(self.app._state, State.RECORDING)
        recording_switch.turn_off()
        self.assertFalse(self.tick(3))
        self.assertEqual(self.app._state, State.IDLE)
        self.assertEqual(self.sessions().keys(), before.keys())
        self.assertIsNone(recording_switch.read_report()["ended"])

    def test_works_without_any_drive(self):
        self.mounts.clear()
        self.begin()

    def test_drive_pulled_or_full_meanwhile(self):
        self.begin()
        self.free = dict.fromkeys(self.free, 1.0)
        self.assertTrue(self.tick(2))
        self.mounts.clear()
        self.assertTrue(self.tick(2))
        self.assertEqual(self.recorder.stops, 0)

    def test_problems_end_it_without_trying_again(self):
        for cause, reason in (
            (self.app_stall, "stall"), (lambda: self.app._on_fault("drive_stuck"), "drive_stuck"), (self.app_hot, "too_hot"),
        ):
            self.recorder.started_in.clear()
            self.begin()
            cause()
            self.assertFalse(self.tick(5))
            self.assertEqual(len(self.recorder.started_in), 1)
            self.assertEqual(recording_switch.read_report()["ended"], reason)
            self.assertFalse(recording_switch.is_on())
        self.assertEqual(self.app._restart_attempts, 0)

    def app_stall(self):
        self.app._on_stall()

    def app_hot(self):
        self.app.thermal_manager._danger_pending = True

    def test_camera_that_does_not_open(self):
        self.camera.works = False
        recording_switch.turn_on("direct-1")
        self.assertFalse(self.tick(4))
        self.assertEqual(recording_switch.read_report()["ended"], "camera")
        self.assertEqual(self.app._state, State.IDLE)

    def test_it_just_stops_when_the_network_drops(self):
        self.begin()
        self.network = False
        self.assertTrue(self.tick())
        self.now += 59
        self.assertTrue(self.tick())  # it may still come back
        self.now += 1
        self.assertFalse(self.tick())
        self.assertEqual(recording_switch.read_report()["ended"], "no_network")
        self.now += 1000
        self.assertFalse(self.tick(3))
        self.assertEqual(self.app._state, State.IDLE)
        self.assertEqual(len(self.recorder.started_in), 1)
        # Once there has been a network again, everything is as usual.
        self.network = True
        self.assertFalse(self.tick())
        self.now += 5
        self.assertFalse(self.tick())
        self.network = False
        self.assertFalse(self.tick())
        self.now += 60
        self.assertTrue(self.tick())
        self.assertTrue(self.recorder.started_in[1].startswith(self.drives["A"]))

    def test_unplugged_right_after_it(self):
        self.begin()
        recording_switch.turn_off()
        self.assertFalse(self.tick(2))
        self.network = False
        self.assertFalse(self.tick())
        self.now += 60
        self.assertTrue(self.tick())  # it had ended normally, so this is the usual rule

    def test_a_normal_recording_afterwards(self):
        self.begin()
        recording_switch.turn_off()
        self.tick()
        recording_switch.turn_on()
        self.assertTrue(self.tick(2))
        self.assertTrue(self.recorder.started_in[1].startswith(self.drives["A"]))

    def test_copying_ends_it(self):
        self.begin()
        recording_pause.request(60)
        self.assertFalse(self.tick(2))

    def test_only_a_pipe_of_our_own(self):
        for name in ("", "x", "../direct-1", "direct-/../../etc/passwd"):
            recording_switch.turn_on(name)
            self.assertIsNone(recording_switch.direct_pipe(), name)


class FakeCamera(test_recovery.FakeCamera):
    """Delivers frames to the real recorder."""

    def __init__(self):
        super().__init__()
        self.sent = b""
        self.going = False

    def open(self):
        self.picam2 = mock.Mock()
        self.picam2.start_recording.side_effect = self.start_recording
        self.picam2.stop_recording.side_effect = self.stop_recording
        return True

    def start_recording(self, encoder, output):
        self.output, self.going, self.sent = output, True, b""
        output.start()
        self.thread = threading.Thread(target=self.frames, daemon=True)
        self.thread.start()

    def frames(self):
        count = 0
        while self.going:
            frame = b"%08d" % count * 512
            self.output.outputframe(frame)
            self.sent += frame
            count += 1
            time.sleep(0.002)

    def stop_recording(self):
        self.going = False
        self.thread.join(5)
        self.output.stop()


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes, like on the Pi")
class PipeTest(DirectCase):
    """The real recorder and the real tool, with a pipe between them."""

    def setUp(self):
        super().setUp()
        self.camera = self.app.camera_manager = FakeCamera()
        self.recorder = self.app.recorder = recorder.Recorder(self.camera, Config(), on_fault=self.app._on_fault)
        for patch in (
            mock.patch.object(recorder, "_MONITOR_INTERVAL_S", 0.1),
            mock.patch.object(recorder, "_FINISH_WAIT_S", 0.2),
            mock.patch.object(audio, "resolve_audio_device", lambda config: None),
            mock.patch.object(audio.subprocess, "Popen", side_effect=lambda *a, **k: fakes.FakeProc()),
            mock.patch.object(copy_videos, "_START_WAIT_S", 3),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.app._ensure_stopped)
        self.result = []

    def begin(self, seconds):
        """Start the tool. Returns the computer's end of the connection."""
        read, write = os.pipe()
        out, err = os.fdopen(write, "w"), io.StringIO()

        def run():
            with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
                code = copy_videos.main(["--ssh", f"direct {seconds}"])
                try:
                    out.close()
                except OSError:
                    pass
            self.result.append((code, err.getvalue().strip()))

        self.tool = threading.Thread(target=run)
        self.tool.start()
        return os.fdopen(read, "rb", buffering=0)

    def tick_until(self, done, seconds=8):
        end = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), end)
            self.app._tick()
            time.sleep(0.02)

    def receive(self, computer):
        """Read everything on a thread of its own."""
        got = []

        def read():
            while data := computer.read(65536):
                got.append(data)

        thread = threading.Thread(target=read)
        thread.start()
        return got, thread

    def pipes(self):
        return [name for name in os.listdir(self.run_dir) if name.startswith("direct-")]

    def finish(self):
        self.tick_until(lambda: not self.tool.is_alive())
        self.app._tick()
        self.assertEqual(self.pipes(), [])
        self.assertFalse(recording_switch.is_on())
        self.assertFalse(self.recorder.is_recording)

    def test_every_byte_arrives_until_the_time_is_over(self):
        before = self.sessions()
        with self.begin(1) as computer:
            got, thread = self.receive(computer)
            self.finish()
            thread.join(5)
        self.assertEqual(self.result, [(0, "")])
        self.assertGreater(len(self.camera.sent), 100_000)
        self.assertEqual(b"".join(got), self.camera.sent)
        self.assertEqual(self.sessions().keys(), before.keys())

    def test_stop_command(self):
        with self.begin(0) as computer:
            got, thread = self.receive(computer)
            self.tick_until(lambda: len(got) > 5)
            recording_switch.turn_off()
            self.finish()
            thread.join(5)
        self.assertEqual(self.result, [(0, "")])
        self.assertEqual(b"".join(got), self.camera.sent)

    def test_computer_that_vanishes(self):
        computer = self.begin(0)
        self.tick_until(lambda: self.recorder.is_recording)
        computer.read(1000)
        computer.close()
        self.finish()
        self.assertEqual(self.result[0][0], 1)

    def test_network_cable_pulled(self):
        """The connection just goes quiet: nobody says it's over, and nobody reads any more."""
        pool = recorder.BufferPool(50_000_000)
        with mock.patch.object(copy_videos, "_COMPUTER_GONE_S", 1.0), mock.patch.object(
            recorder.BufferPool, "for_config", lambda config: pool
        ):
            computer = self.begin(0)
            self.addCleanup(computer.close)
            self.tick_until(lambda: self.recorder.is_recording)
            computer.read(1000)
            began = time.monotonic()
            self.tick_until(lambda: pool.used > 100_000)
            self.finish()
        self.assertGreater(time.monotonic() - began, 0.9)
        self.assertEqual(self.result[0][0], 1)
        self.tick_until(lambda: pool.used == 0, 2)  # what couldn't be sent takes no memory

    def test_slow_computer_is_not_gone(self):
        with mock.patch.object(copy_videos, "_COMPUTER_GONE_S", 0.5), self.begin(2) as computer:
            got = []

            def read():
                while data := computer.read(65536):
                    got.append(data)
                    time.sleep(0.05)  # slower than the camera

            thread = threading.Thread(target=read)
            thread.start()
            self.finish()
            thread.join(10)
        self.assertEqual(self.result, [(0, "")])
        self.assertEqual(b"".join(got), self.camera.sent)

    def test_tool_that_is_killed(self):
        path = os.path.join(self.run_dir, "direct-1")
        os.mkfifo(path)
        pipe = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        recording_switch.turn_on("direct-1")
        self.tick_until(lambda: self.recorder.is_recording)
        os.close(pipe)
        self.tick_until(lambda: not self.recorder.is_recording)
        self.assertFalse(recording_switch.is_on())

    def test_computer_that_hangs_does_not_cost_the_next_recording(self):
        with mock.patch.object(recorder.BufferPool, "for_config", lambda config: recorder.BufferPool(300_000)):
            computer = self.begin(0)  # and never read from it
            self.tick_until(lambda: not self.recorder.is_recording and self.app._direct_ended, 15)
        self.assertEqual(self.app._direct_ended, "drive_stuck")
        self.assertEqual(self.recorder.unsaved_mb, 0)
        self.assertEqual(self.recorder._pool.used, 0)
        self.app._tick()
        recording_switch.turn_on()
        self.app._tick()
        self.assertTrue(self.recorder.is_recording)
        self.assertTrue(self.recorder._current_path.startswith(self.drives["A"]))
        computer.close()
        self.tool.join(10)
        self.assertFalse(self.tool.is_alive())

    def test_refused_while_recording(self):
        recording_switch.turn_on()
        self.app._tick()
        with self.begin(1) as computer:
            self.assertEqual(computer.read(), b"")
            self.tool.join(5)
        self.assertIn("already recording", self.result[0][1])
        self.app._tick()
        self.assertTrue(self.recorder.is_recording)


if __name__ == "__main__":
    unittest.main()
