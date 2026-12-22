"""Stand-ins for Picamera2 and ffmpeg, so recovery logic can be tested off the Pi.

Import this before any stereorec module: it registers a fake ``picamera2``.
"""

import subprocess
import sys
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

    def close(self):
        if self.proc.exits_on == "eof":
            self.proc.returncode = 0


class FakeProc:
    """A fake ffmpeg process. exits_on: "eof", "term", "kill" or "never"."""

    def __init__(self, exits_on="eof"):
        self.exits_on = exits_on
        self.returncode = None
        self.stdin = FakeStdin(self)
        self.calls = []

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
