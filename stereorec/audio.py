"""USB microphone capture, muxed into the video file by the recorder's ffmpeg.

Audio never gets its own pipeline: the same ffmpeg process that already muxes
Picamera2's H.264 stream into the session file also reads the microphone, so
audio and video land in one file with one set of timestamps.

Picamera2's own ``FfmpegOutput(audio=True)`` hard-codes ``-f pulse``, which
needs a PulseAudio/PipeWire user session -- something a headless root systemd
service doesn't have. ``RecorderFfmpegOutput`` below reads the microphone directly
from ALSA instead. It also handles video-only recordings.

Like the camera code, nothing here may crash the process: no microphone, no
ALSA, or no Picamera2 just means "record without audio".
"""

from __future__ import annotations

import glob
import logging
import os
import re
import signal
import subprocess
from typing import List, Optional

from stereorec.config import Config
from stereorec.drive_writer import DriveWriter

logger = logging.getLogger(__name__)

_ASOUND_ROOT = "/proc/asound"
# " 2 [Device         ]: USB-Audio - USB PnP Sound Device"
_CARD_LINE_RE = re.compile(r"^\s*(\d+)\s+\[(\S+)\s*\]:\s+(\S+)\s+-\s+(.*)$")
_CARD_ID_RE = re.compile(r"CARD=([^,]+)")

# How long stop() lets ffmpeg drain the last video frames after stdin closes.
# With a live audio input ffmpeg never reaches EOF on its own, so it is always
# terminated (SIGTERM -> clean trailer/flush) once this expires.
_AUDIO_STOP_GRACE_S = 2.0
# Without audio, ffmpeg exits by itself at end of video; this only bounds the wait.
_VIDEO_STOP_GRACE_S = 10.0
# How long to wait after SIGTERM (and then after SIGKILL) for ffmpeg to exit.
_EXIT_WAIT_S = 5.0
# How long after a camera stall is noticed its recording can still be running.
_STALL_MARGIN_S = 6.0

try:
    from picamera2.outputs import FfmpegOutput
    from picamera2.outputs.output import Output

    _PICAMERA2_OUTPUTS_AVAILABLE = True
except ImportError:
    FfmpegOutput = object  # type: ignore[assignment,misc]
    Output = None  # type: ignore[assignment]
    _PICAMERA2_OUTPUTS_AVAILABLE = False


def find_usb_capture_device() -> Optional[str]:
    """Return an ALSA device string for the first USB microphone, or None.

    Uses ``plughw`` so ALSA converts to the requested sample rate/channel
    count, since many cheap USB mics only support 44.1 kHz or mono. Addresses
    the card by its stable id, not its index, because the index can change
    across boots and replugs.
    """
    try:
        with open(os.path.join(_ASOUND_ROOT, "cards"), "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return None

    for line in lines:
        match = _CARD_LINE_RE.match(line)
        if not match:
            continue
        index, card_id, driver, name = match.groups()
        if driver != "USB-Audio":
            continue
        capture_pcms = sorted(glob.glob(os.path.join(_ASOUND_ROOT, f"card{index}", "pcm*c")))
        if not capture_pcms:
            continue  # USB playback-only device (e.g. a DAC)
        dev = re.sub(r"\D", "", os.path.basename(capture_pcms[0])) or "0"
        device = f"plughw:CARD={card_id},DEV={dev}"
        logger.info("USB microphone found: %s (%s)", device, name.strip())
        return device
    return None


def resolve_audio_device(config: Config) -> Optional[str]:
    """Pick the ALSA capture device to record from, or None for video-only."""
    if not config.audio_enabled:
        return None
    if not config.audio_device:
        return find_usb_capture_device()

    # An explicit device is used verbatim. When it names a card, check that
    # card is actually present, so an unplugged mic doesn't cost a failed
    # ffmpeg start and a recovery cycle.
    match = _CARD_ID_RE.search(config.audio_device)
    if match and not os.path.exists(os.path.join(_ASOUND_ROOT, match.group(1))):
        logger.warning("Configured audio_device %s not present", config.audio_device)
        return None
    return config.audio_device


def _kill_with_parent() -> None:
    """preexec_fn: have the kernel SIGKILL ffmpeg if this process dies.

    Matters more with audio than without: an orphaned ffmpeg keeps the
    microphone open, so the restarted service couldn't open it again.
    """
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def steady_timestamps(config: Config, with_audio: bool) -> List[str]:
    """ffmpeg options that keep a corrected system clock from leaving a hole in the video.

    Both streams are timed by the system clock. The Pi has no battery-backed clock, so
    it's wrong after power-up until the network corrects it, often by minutes or days.
    Unhandled, the picture then freezes for that long, or ffmpeg drops everything.

    A step back, or a step forward that's too long to be a camera stall, is replaced by
    one frame. Real pauses have to stay, or the picture would run ahead of the sound.

    With a microphone this only keeps the end of the file clean. ffmpeg spreads the step
    over about 2 s of sound but not of video, so they no longer match, and ffmpeg 7 stops
    writing when they're far apart. The recorder therefore starts a new file.
    """
    longest_pause = config.frame_stall_threshold_s + _STALL_MARGIN_S

    def rule(one_frame: str) -> str:
        step = "PTS-PREV_INPTS"
        return (
            f"setts=ts='if(eq(N,0),PTS,PREV_OUTPTS+"
            f"if(between({step},0,{longest_pause:g}/TB),{step},{one_frame}))'"
        )

    # Without the first option, ffmpeg itself drops everything after a step of over 30 h.
    options = ["-dts_error_threshold", "1000000000", "-bsf:v", rule("1/30/TB")]
    return options + (["-bsf:a", rule("PREV_INDURATION")] if with_audio else [])


class RecorderFfmpegOutput(FfmpegOutput):  # type: ignore[misc,valid-type]
    """Picamera2 FfmpegOutput with its own start()/stop(), with or without ALSA audio.

    Of outputframe() only the counting is new. The stock class falls short in ways that matter here:

    * Its ffmpeg writes to the drive itself, so the camera stops whenever the drive
      pauses. Here ffmpeg writes to a pipe, and ``writer`` does the rest.
    * Up to v0.3.34 it drops its ffmpeg reference as soon as a write fails, which
      hides the exit from the recorder's monitor. ``process`` keeps it until stop().
    * Its video-only stop() waits for ffmpeg forever, which could hang the
      orchestrator.
    * Its audio input is hard-coded to PulseAudio (see the module docstring).
    """

    def __init__(self, writer: DriveWriter, device: Optional[str], config: Config):
        super().__init__(writer.path)
        self.writer = writer
        self.device = device
        self.config = config
        self.process: Optional[subprocess.Popen] = None
        # Set when sound and picture no longer match. stop() then doesn't let ffmpeg
        # finish what it's still holding.
        self.out_of_step = False
        self.frames = 0  # from the encoder so far

    def outputframe(self, *args, **kwargs) -> None:  # the parameters differ between Picamera2 versions
        self.frames += 1
        super().outputframe(*args, **kwargs)

    def command(self) -> List[str]:
        config = self.config
        audio_input: List[str] = []
        audio_codec: List[str] = []
        # fmt: off
        if self.device is not None:
            audio_input = [
                "-itsoffset", str(config.audio_sync_s),
                "-f", "alsa",
                "-sample_rate", str(config.audio_samplerate),
                "-channels", str(config.audio_channels),
                "-thread_queue_size", "1024",
                "-i", self.device,
            ]
            audio_codec = ["-c:a", config.audio_codec, "-b:a", str(config.audio_bitrate)]
        video_input = [
            "-use_wallclock_as_timestamps", "1",
            "-thread_queue_size", "64",
            "-i", "-",
        ]
        if config.video_container == "mp4":
            # Fragmented MP4 keeps a crashed recording mostly playable, similar
            # in spirit to MPEG-TS.
            container = ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov"]
        else:
            container = ["-f", "mpegts"]
        # fmt: on
        return (
            ["ffmpeg", "-loglevel", "warning"]
            + audio_input
            + video_input
            + audio_codec
            + ["-c:v", "copy"]
            + steady_timestamps(config, with_audio=self.device is not None)
            + container
            + ["pipe:1"]
        )

    def start(self) -> None:
        command = self.command()
        logger.debug("ffmpeg command: %s", command)
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            preexec_fn=_kill_with_parent,
        )
        self.writer.start(self.process.stdout)
        self.ffmpeg = self.process  # what the inherited outputframe() writes to
        # Skip FfmpegOutput.start() (it would launch its own ffmpeg); the base
        # Output.start() just flips the recording flag.
        Output.start(self)

    def stop(self) -> None:
        """End the stream. Returns once ffmpeg has exited, in bounded time.

        The end of the file may still be in RAM then: see ``writer.wait()``.

        Waiting for the exit also means the microphone is released before
        recovery starts the next file, which would otherwise find it busy.
        """
        Output.stop(self)
        self.writer.finishing()
        proc, self.process = self.process, None
        self.ffmpeg = None
        if proc is None:
            return
        try:
            proc.stdin.close()  # end of the video stream
        except OSError:
            pass  # ffmpeg already exited
        grace = _AUDIO_STOP_GRACE_S if self.device is not None else _VIDEO_STOP_GRACE_S
        if self.out_of_step:
            grace = 0
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            if self.device is None:
                logger.warning("ffmpeg still running %.0fs after end of video", grace)
        proc.terminate()  # ffmpeg still writes a clean trailer on SIGTERM
        try:
            proc.wait(timeout=_EXIT_WAIT_S)
            return
        except subprocess.TimeoutExpired:
            logger.warning("ffmpeg did not exit after SIGTERM -- killing it")
        proc.kill()
        try:
            proc.wait(timeout=_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            logger.error("ffmpeg is still running after SIGKILL")


def make_output(
    writer: DriveWriter, device: Optional[str], config: Config
) -> RecorderFfmpegOutput:
    """Build the Picamera2 output: with audio if a device was found, else video-only."""
    if not _PICAMERA2_OUTPUTS_AVAILABLE:
        raise RuntimeError("picamera2 outputs unavailable")
    return RecorderFfmpegOutput(writer, device, config)
