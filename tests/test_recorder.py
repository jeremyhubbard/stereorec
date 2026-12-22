"""The recorder and its ffmpeg output: exits, flushing, awkward paths, bounded stops."""

import logging
import os
import tempfile
import threading
import unittest
from unittest import mock

from tests import fakes  # must come before stereorec imports
from stereorec import audio, recorder
from stereorec.config import Config

MIC = "plughw:CARD=Device,DEV=0"


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class OutputTest(unittest.TestCase):
    def start(self, args, device=None, exits_on="eof"):
        proc = fakes.FakeProc(exits_on)
        output = audio.make_output(args, device, Config())
        with mock.patch.object(audio.subprocess, "Popen", return_value=proc) as popen:
            output.start()
        return output, proc, popen.call_args[0][0]

    def test_path_with_spaces_stays_one_argument(self):
        path = "/media/pi/MY USB/STEREOREC/s/video.ts"
        for device in (None, MIC):
            _, _, command = self.start([path], device)
            self.assertEqual(command[-1], path)

    def test_microphone_only_when_there_is_one(self):
        self.assertNotIn("alsa", self.start(["v.ts"])[2])
        self.assertIn(MIC, self.start(["v.ts"], MIC)[2])

    def test_clean_stop(self):
        output, proc, _ = self.start(["v.ts"])
        output.stop()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.calls, [])

    def test_stop_with_audio_terminates_and_waits(self):
        output, proc, _ = self.start(["v.ts"], MIC, exits_on="term")
        output.stop()
        self.assertEqual(proc.calls, ["term"])

    def test_stop_returns_even_if_ffmpeg_never_exits(self):
        output, proc, _ = self.start(["v.ts"], exits_on="never")
        output.stop()
        self.assertEqual(proc.calls, ["term", "kill"])


class RecorderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.proc = fakes.FakeProc()
        self.faults = []
        self.fault_raised = threading.Event()
        self.fsync = mock.Mock()
        self.device = MIC
        self.grow = True
        for patcher in (
            mock.patch.object(recorder, "_MONITOR_INTERVAL_S", 0.01),
            mock.patch.object(recorder, "fsync_file", self.fsync),
            mock.patch.object(audio, "resolve_audio_device", lambda config: self.device),
            mock.patch.object(audio.subprocess, "Popen", side_effect=lambda *a, **k: self.proc),
            mock.patch.object(recorder.os.path, "getsize", self.getsize),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.size = 0
        self.picam2 = mock.Mock()
        self.picam2.start_recording.side_effect = self.start_recording
        self.picam2.stop_recording.side_effect = lambda: self.output.stop()
        self.rec = recorder.Recorder(
            mock.Mock(picam2=self.picam2), Config(), on_fault=self.on_fault
        )
        self.addCleanup(self.rec.stop)

    def getsize(self, path):
        self.size += self.grow
        return self.size

    def start_recording(self, encoder, output):
        self.output = output
        output.start()

    def on_fault(self, reason):
        self.faults.append(reason)
        self.fault_raised.set()

    def start(self):
        return self.rec.start(self.dir, mock.Mock())

    def test_bad_microphone_is_disabled_after_one_failure(self):
        self.assertTrue(self.start())
        self.proc.returncode = 1
        self.output.outputframe(b"x")  # Picamera2 now forgets the process
        self.assertIsNone(self.output.ffmpeg)
        self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["ffmpeg_exited"])
        self.rec.stop()

        self.proc = fakes.FakeProc()
        self.start()
        self.assertIsNone(self.output.device)

    def test_drive_fault_keeps_audio(self):
        with mock.patch.object(recorder, "is_writable_dir", return_value=False):
            self.start()
            self.proc.returncode = 1
            self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["drive_unwritable"])
        self.rec.stop()
        self.proc = fakes.FakeProc()
        self.start()
        self.assertEqual(self.output.device, MIC)

    def test_footage_is_flushed_while_recording_and_on_stop(self):
        flushed = threading.Event()
        self.fsync.side_effect = lambda path: flushed.set()
        self.start()
        path = os.path.join(self.dir, "video.ts")
        self.assertTrue(flushed.wait(5))
        self.rec._monitor_stop.set()
        self.rec._monitor_thread.join(5)
        self.fsync.reset_mock()
        self.rec.stop()
        self.fsync.assert_called_once_with(path)

    def test_failed_flush_does_not_stop_recording(self):
        self.fsync.side_effect = OSError("not supported")
        self.start()
        self.assertFalse(self.fault_raised.wait(0.1))
        self.rec.stop()
        self.assertFalse(self.rec.is_recording)

    def test_file_that_stops_growing_is_a_fault(self):
        self.grow = False
        self.start()
        self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["no_growth"])

    def test_monitor_stuck_past_stop_stays_silent(self):
        stop = threading.Event()
        stop.set()
        self.proc.returncode = 1
        self.rec._handle_ffmpeg_exit(stop, "x", mock.Mock(device=MIC), 1)
        self.rec._raise_fault(stop, "no_growth")
        self.assertEqual(self.faults, [])
        self.assertFalse(self.rec._audio_failed)

    def test_failed_start_does_not_leave_ffmpeg_running(self):
        def fail(encoder, output):
            output.start()
            raise RuntimeError("encoder rejected the format")

        self.picam2.start_recording.side_effect = fail
        self.assertFalse(self.start())
        self.assertIsNotNone(self.proc.returncode)
        self.assertEqual(self.faults, ["start_failed"])


if __name__ == "__main__":
    unittest.main()
