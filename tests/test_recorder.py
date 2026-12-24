"""The recorder and its ffmpeg output: exits, flushing, awkward paths, bounded stops."""

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests import fakes  # must come before stereorec imports
from stereorec import audio, drive_writer, recorder
from stereorec.config import Config
from stereorec.drive_writer import BufferPool, DriveWriter

MIC = "plughw:CARD=Device,DEV=0"


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class OutputTest(unittest.TestCase):
    def start(self, device=None, exits_on="eof", **config):
        proc = fakes.FakeProc(exits_on)
        output = audio.make_output(mock.Mock(path="v.ts"), device, Config(**config))
        with mock.patch.object(audio.subprocess, "Popen", return_value=proc) as popen:
            output.start()
        return output, proc, popen.call_args[0][0]

    def test_ffmpeg_never_writes_to_the_drive(self):
        for container, name in (("ts", "mpegts"), ("mp4", "mp4")):
            output, proc, command = self.start(video_container=container)
            self.assertEqual(command[-1], "pipe:1")
            self.assertIn(name, command)
            self.assertNotIn("v.ts", command)
            output.writer.start.assert_called_once_with(proc.stdout)

    def test_microphone_only_when_there_is_one(self):
        self.assertNotIn("alsa", self.start()[2])
        self.assertIn(MIC, self.start(MIC)[2])

    def test_clean_stop(self):
        output, proc, _ = self.start()
        output.stop()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.calls, [])

    def test_stop_with_audio_terminates_and_waits(self):
        output, proc, _ = self.start(MIC, exits_on="term")
        output.stop()
        self.assertEqual(proc.calls, ["term"])

    def test_stop_returns_even_if_ffmpeg_never_exits(self):
        output, proc, _ = self.start(exits_on="never")
        output.stop()
        self.assertEqual(proc.calls, ["term", "kill"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class ClockCorrectionTest(unittest.TestCase):
    """Real ffmpeg. The clock steps 2 s into a 4 s recording."""

    def times(self, path, stream):
        command = ["ffprobe", "-v", "error", "-select_streams", stream, "-of", "csv=p=0"]
        command += ["-show_entries", "packet=pts_time", path]
        lines = subprocess.run(command, capture_output=True, text=True, check=True).stdout.split()
        return [float(line.strip(",")) for line in lines]

    def record(self, step, video_only=False):
        """(video times, audio times) after the clock, or only the camera, skips ``step`` s."""
        options = audio.steady_timestamps(Config(), with_audio=True)
        skip = f"setts=ts='PTS+(9000+if(gte(PTS*TB,2),{step},0))/TB',"
        options[options.index("-bsf:v") + 1] = skip + options[options.index("-bsf:v") + 1]
        if not video_only:
            options[options.index("-bsf:a") + 1] = skip + options[options.index("-bsf:a") + 1]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.ts")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=64x64:r=30:d=4"]
                + ["-f", "lavfi", "-i", "sine=r=48000:d=4", "-c:v", "mpeg2video", "-bf", "0"]
                + ["-c:a", "aac", *options, "-f", "mpegts", path],
                check=True,
            )
            return self.times(path, "v:0"), self.times(path, "a:0")

    def test_clock_steps_leave_no_hole_and_keep_sync(self):
        for step in (25, 1383, 185_000, -3, -3600):
            with self.subTest(step=step):
                video, sound = self.record(step)
                self.assertEqual(len(video), 120)
                self.assertLess(max(b - a for a, b in zip(video, video[1:], strict=False)), 0.05)
                self.assertGreater(min(b - a for a, b in zip(video, video[1:], strict=False)), 0)
                self.assertLess(abs(video[-1] - sound[-1]), 0.1)

    def test_camera_pause_is_kept(self):
        video, _ = self.record(4, video_only=True)
        self.assertAlmostEqual(video[-1] - video[0], 4 + 119 / 30, delta=0.05)


class RecorderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.proc = fakes.FakeProc()
        self.faults = []
        self.fault_raised = threading.Event()
        self.device = MIC
        self.grow = True
        for patcher in (
            mock.patch.object(recorder, "_MONITOR_INTERVAL_S", 0.05),
            mock.patch.object(recorder, "_FINISH_WAIT_S", 0.2),
            mock.patch.object(audio, "resolve_audio_device", lambda config: self.device),
            mock.patch.object(audio.subprocess, "Popen", side_effect=lambda *a, **k: self.proc),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent = b""
        self.picam2 = mock.Mock()
        self.picam2.start_recording.side_effect = self.start_recording
        self.picam2.stop_recording.side_effect = lambda: self.output.stop()
        self.rec = recorder.Recorder(
            mock.Mock(picam2=self.picam2), Config(), on_fault=self.on_fault
        )
        self.addCleanup(self.rec.finish_writing, 10)
        self.addCleanup(self.rec.stop)
        self.ended = threading.Event()
        self.addCleanup(self.ended.set)

    def start_recording(self, encoder, output):
        self.output = output
        output.start()
        threading.Thread(target=self.camera, args=(output,), daemon=True).start()

    def camera(self, output):
        """Delivers frames, like Picamera2's encoder thread."""
        count = 0
        while self.grow and output.recording and not self.ended.wait(0.002):
            frame = b"%08d" % count * 64
            output.outputframe(frame)
            count += 1

    def freeze_drive(self):
        drive = fakes.FrozenDrive()
        self.addCleanup(drive.thaw)
        patcher = mock.patch.object(drive_writer, "open", drive.open, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return drive

    def on_fault(self, reason):
        self.faults.append(reason)
        self.fault_raised.set()

    def start(self):
        return self.rec.start(self.dir, mock.Mock())

    def test_bad_microphone_is_disabled_after_one_failure(self):
        self.assertTrue(self.start())
        self.proc.returncode = 1
        self.output.outputframe(b"x")  # Picamera2 now forgets the process
        self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["ffmpeg_exited"])
        self.rec.stop()

        self.proc = fakes.FakeProc()
        self.start()
        self.assertIsNone(self.output.device)

    def test_drive_fault_keeps_audio(self):
        with mock.patch.object(
            drive_writer, "open", side_effect=OSError("read-only file system"), create=True
        ):
            self.start()
            self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["drive_write_failed"])
        self.rec.stop()
        self.proc = fakes.FakeProc()
        self.start()
        self.assertEqual(self.output.device, MIC)

    def test_progress(self):
        self.assertIsNone(self.rec.progress)
        drive = self.freeze_drive()
        self.start()
        self.assertTrue(drive.reached.wait(5))
        time.sleep(0.5)
        one = self.rec.progress
        self.assertTrue(one["file"].endswith("/video.ts"))
        self.assertGreater(one["frames"], 20)
        self.assertGreater(one["waiting"], 0.2)  # the drive takes nothing
        self.assertGreaterEqual(one["waited"], one["waiting"])
        drive.thaw()
        time.sleep(0.3)
        two = self.rec.progress
        self.assertGreater(two["frames"], one["frames"])
        self.assertGreater(two["seconds"], one["seconds"])
        self.assertLess(two["waiting"], 0.2)
        self.assertGreaterEqual(two["waited"], 0.2)
        self.rec.stop()
        self.assertIsNone(self.rec.progress)

    def test_frozen_drive_does_not_disturb_recording_or_stopping(self):
        drive = self.freeze_drive()
        self.start()
        self.assertTrue(drive.reached.wait(5))
        self.assertFalse(self.fault_raised.wait(0.5))
        self.assertGreater(self.output.writer.pending, 0)
        began = time.monotonic()
        self.rec.stop()
        self.assertLess(time.monotonic() - began, 2)
        self.assertFalse(self.rec.finish_writing(0.05))

        drive.thaw()
        self.assertTrue(self.rec.finish_writing(10))
        self.assertEqual(self.rec.unsaved_mb, 0)
        with open(os.path.join(self.dir, "video.ts"), "rb") as fh:
            data = fh.read()
        self.assertEqual(len(data), self.output.writer.received)
        self.assertEqual(data, b"".join(b"%08d" % i * 64 for i in range(len(data) // 512)))

    def test_only_saved_once_the_kernel_has_written_it_too(self):
        syncing, written = threading.Event(), threading.Event()
        self.addCleanup(written.set)

        def slow_fsync(fd):
            syncing.set()
            written.wait(10)

        with mock.patch.object(drive_writer.os, "fsync", slow_fsync):
            self.start()
            time.sleep(0.3)
            self.rec.stop()
            self.assertTrue(syncing.wait(5))
            self.assertEqual(self.rec.unsaved_mb, 0)
            self.assertFalse(self.rec.saved)
            written.set()
            self.assertTrue(self.rec.finish_writing(5))
        self.assertTrue(self.rec.saved)

    def test_new_recording_waits_while_the_buffer_is_mostly_full(self):
        self.rec._pool.used = self.rec._pool.limit
        self.assertFalse(self.start())
        self.picam2.start_recording.assert_not_called()
        self.rec._pool.used = 0
        self.assertTrue(self.start())

    def test_ffmpeg_that_goes_quiet_is_a_fault(self):
        self.grow = False
        self.start()
        self.assertTrue(self.fault_raised.wait(5))
        self.assertEqual(self.faults, ["no_growth"])

    def step_clock(self, seconds):
        real = time.time
        patcher = mock.patch.object(recorder.time, "time", lambda: real() + seconds)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_corrected_clock_starts_a_new_file_without_waiting(self):
        for step in (42755, 25, -60):
            with self.subTest(step=step):
                self.faults.clear()
                self.fault_raised.clear()
                self.proc = fakes.FakeProc(exits_on="term")
                self.start()
                self.assertFalse(self.fault_raised.wait(0.2))
                self.step_clock(step)
                self.assertTrue(self.fault_raised.wait(5))
                self.assertEqual(self.faults, [recorder.CLOCK_CORRECTED])
                with mock.patch.object(self.proc, "wait", wraps=self.proc.wait) as wait:
                    self.rec.stop()
                self.assertEqual(wait.call_args_list[0], mock.call(timeout=0))
                self.assertEqual(self.proc.calls, ["term"])
                self.assertFalse(self.rec._audio_failed)

    def test_corrected_clock_does_not_interrupt_a_recording_without_sound(self):
        self.device = None
        self.start()
        self.step_clock(42755)
        self.assertFalse(self.fault_raised.wait(0.5))

    def test_interrupted_clock_reading_is_not_a_correction(self):
        with mock.patch.object(recorder, "time") as clock:
            # The process was paused for 3 s between the first two readings.
            clock.monotonic.side_effect = [10.0, 13.0, 13.0, 13.0]
            clock.time.side_effect = [113.0, 113.0]
            self.assertEqual(recorder._clock_offset(), 100.0)

    def test_monitor_stuck_past_stop_stays_silent(self):
        stop = threading.Event()
        stop.set()
        self.proc.returncode = 1
        self.rec._handle_ffmpeg_exit(stop, mock.Mock(device=MIC), 1)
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
        self.assertTrue(self.rec.finish_writing(5))
        self.assertEqual(os.listdir(self.dir), [])  # no empty video file

    def test_failed_encoder_is_released(self):
        encoder = mock.Mock()
        encoder.stop.side_effect = OSError("not streaming")
        encoder.vd.closed = False
        recorder._release_encoder(mock.Mock(_encoders=set()), encoder)
        encoder.vd.close.assert_called_once()

        running = mock.Mock()
        recorder._release_encoder(mock.Mock(_encoders={running}), running)
        running.stop.assert_not_called()


class DriveWriterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "MY USB.ts")
        self.drive = fakes.FrozenDrive()
        self.pool = BufferPool(limit=300_000)
        self.writer = DriveWriter(self.path, self.pool)
        out, self.pipe = os.pipe()
        self.stream = os.fdopen(out, "rb", buffering=0)

    def wait_until(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)

    def test_full_buffer_makes_ffmpeg_wait_then_nothing_is_lost(self):
        data = os.urandom(1_000_000)
        with mock.patch.object(drive_writer, "open", self.drive.open, create=True):
            self.writer.start(self.stream)
            feeder = threading.Thread(target=lambda: (os.write(self.pipe, data[:1]), self.feed(data[1:])))
            feeder.start()
            self.wait_until(lambda: self.writer.full)
            self.assertLessEqual(self.pool.used, self.pool.limit)
            self.assertTrue(feeder.is_alive())
            self.drive.thaw()
            feeder.join(10)
            self.assertTrue(self.writer.wait(10))
        self.assertFalse(self.writer.full)
        self.assertEqual(self.pool.used, 0)
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), data)

    def feed(self, data):
        with os.fdopen(self.pipe, "wb") as pipe:
            pipe.write(data)

    def test_stopping_with_a_full_buffer_lets_ffmpeg_exit(self):
        self.addCleanup(self.drive.thaw)
        with mock.patch.object(drive_writer, "open", self.drive.open, create=True):
            self.writer.start(self.stream)
            feeder = threading.Thread(target=self.feed, args=(bytes(600_000),))
            feeder.start()
            self.wait_until(lambda: self.writer.full)
            self.writer.finishing()
            feeder.join(5)
            self.assertFalse(feeder.is_alive())
            self.drive.thaw()
            self.assertTrue(self.writer.wait(10))

    def test_failed_drive_releases_the_memory_and_ffmpeg(self):
        self.writer = DriveWriter(os.path.join(self.path, "missing", "v.ts"), self.pool)
        self.writer.start(self.stream)
        self.feed(bytes(1_000_000))  # returns only if someone keeps reading
        self.assertTrue(self.writer.wait(5))
        self.wait_until(lambda: self.writer.received == 1_000_000)
        self.assertIsNotNone(self.writer.error)
        self.assertEqual(self.pool.used, 0)

    def test_buffer_holds_the_configured_time_but_never_most_of_the_ram(self):
        config = Config(write_buffer_s=60)
        with mock.patch.object(drive_writer, "_available_memory", return_value=4 * 2**30):
            limit = BufferPool.for_config(config).limit
        self.assertGreaterEqual(limit, 60 * (config.bitrate + config.audio_bitrate) / 8)
        with mock.patch.object(drive_writer, "_available_memory", return_value=100 * 2**20):
            self.assertEqual(BufferPool.for_config(config).limit, 50 * 2**20)


if __name__ == "__main__":
    unittest.main()
