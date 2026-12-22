"""Stand-ins for Picamera2 and ffmpeg, so recovery logic can be tested off the Pi.

Import this before any stereorec module: it registers a fake ``picamera2``.
"""

import os
import subprocess
import sys
import threading
import types


class Output:
    def __init__(self, pts=None):
        self.recording = False

    def start(self):
        self.recording = True

    def stop(self):
        self.recording = False


class FfmpegOutput(Output):
    """Behaves like Picamera2 v0.3.34: forgets ffmpeg as soon as a write fails."""

    def __init__(self, output_filename, **kwargs):
        super().__init__()
        self.output_filename = output_filename
        self.ffmpeg = None

    def outputframe(self, frame):
        if self.recording and self.ffmpeg:
            try:
                self.ffmpeg.stdin.write(frame)
            except Exception:
                self.ffmpeg = None


class H264Encoder:
    def __init__(self, **kwargs):
        pass


def _install():
    names = ("picamera2", "picamera2.encoders", "picamera2.outputs", "picamera2.outputs.output")
    mods = {name: types.ModuleType(name) for name in names}
    mods["picamera2"].Picamera2 = None  # tests patch camera_manager.Picamera2
    mods["picamera2.encoders"].H264Encoder = H264Encoder
    mods["picamera2.outputs"].FfmpegOutput = FfmpegOutput
    mods["picamera2.outputs.output"].Output = Output
    sys.modules.update(mods)


_install()


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        if self.proc.returncode is not None:
            raise BrokenPipeError()
        os.write(self.proc.pipe_in, data)  # "muxed": straight through

    def close(self):
        if self.proc.exits_on == "eof":
            self.proc.returncode = 0


class FakeProc:
    """A fake ffmpeg with a real stdout pipe. exits_on: "eof", "term", "kill" or "never"."""

    def __init__(self, exits_on="eof"):
        self.exits_on = exits_on
        pipe_out, self.pipe_in = os.pipe()
        self.stdout = os.fdopen(pipe_out, "rb", buffering=0)
        self._returncode = None
        self.stdin = FakeStdin(self)
        self.calls = []

    @property
    def returncode(self):
        return self._returncode

    @returncode.setter
    def returncode(self, code):
        if self._returncode is None:
            os.close(self.pipe_in)
        self._returncode = code

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        assert timeout is not None, "waiting for ffmpeg without a timeout can hang the recorder"
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        return self.returncode

    def terminate(self):
        self.calls.append("term")
        if self.exits_on == "term":
            self.returncode = 255

    def kill(self):
        self.calls.append("kill")
        if self.exits_on == "kill":
            self.returncode = -9


class FrozenDrive:
    """Replaces open() in drive_writer: writes hang until thaw(), like a stuck USB drive."""

    def __init__(self):
        self.moving = threading.Event()
        self.reached = threading.Event()  # a write is now hanging

    def thaw(self):
        self.moving.set()

    def open(self, path, mode, buffering):
        drive = self
        real = open(path, mode, buffering=buffering)

        class File:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                real.close()

            def fileno(self):
                return real.fileno()

            def write(self, data):
                drive.reached.set()
                drive.moving.wait(20)
                return real.write(data[:1000])  # drives may also take only part of it

        return File()
