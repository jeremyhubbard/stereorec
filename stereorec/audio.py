"""USB microphone capture, muxed into the video file by the recorder's ffmpeg.

Audio never gets its own pipeline: the same ffmpeg process that already muxes
Picamera2's H.264 stream into the session file also reads the microphone, so
audio and video land in one file with one set of timestamps.

Picamera2's own ``FfmpegOutput(audio=True)`` hard-codes ``-f pulse``, which
needs a PulseAudio/PipeWire user session -- something a headless root systemd
service doesn't have. ``AlsaFfmpegOutput`` below is the same output, but reads
the microphone directly from ALSA instead.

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
from typing import Optional

from stereorec.config import Config

logger = logging.getLogger(__name__)

_ASOUND_ROOT = "/proc/asound"
# " 2 [Device         ]: USB-Audio - USB PnP Sound Device"
_CARD_LINE_RE = re.compile(r"^\s*(\d+)\s+\[(\S+)\s*\]:\s+(\S+)\s+-\s+(.*)$")
_CARD_ID_RE = re.compile(r"CARD=([^,]+)")

# How long stop() lets ffmpeg drain the last video frames after stdin closes.
# With a live audio input ffmpeg never reaches EOF on its own, so it is always
# terminated (SIGTERM -> clean trailer/flush) once this expires.
_AUDIO_STOP_GRACE_S = 2.0
# How long to wait after that SIGTERM for ffmpeg to write its trailer and exit.
_AUDIO_EXIT_WAIT_S = 5.0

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


class AlsaFfmpegOutput(FfmpegOutput):  # type: ignore[misc,valid-type]
    """Picamera2 FfmpegOutput that muxes in audio from an ALSA device.

    Reuses FfmpegOutput's stop()/outputframe(); only the ffmpeg command line
    in start() differs (``-f alsa`` instead of ``-f pulse``).
    """

    def __init__(self, output_spec: str, device: str, config: Config):
        super().__init__(
            output_spec,
            audio=True,
            audio_device=device,
            audio_sync=config.audio_sync_s,
            audio_samplerate=config.audio_samplerate,
            audio_codec=config.audio_codec,
            audio_bitrate=config.audio_bitrate,
        )
        self.audio_channels = config.audio_channels
        self.timeout = _AUDIO_STOP_GRACE_S

    def start(self) -> None:
        # fmt: off
        audio_input = [
            "-itsoffset", str(self.audio_sync),
            "-f", "alsa",
            "-sample_rate", str(self.audio_samplerate),
            "-channels", str(self.audio_channels),
            "-thread_queue_size", "1024",
            "-i", self.audio_device,
        ]
        video_input = [
            "-use_wallclock_as_timestamps", "1",
            "-thread_queue_size", "64",
            "-i", "-",
        ]
        codecs = [
            "-c:a", self.audio_codec, "-b:a", str(self.audio_bitrate),
            "-c:v", "copy",
        ]
        # fmt: on
        command = (
            ["ffmpeg", "-loglevel", "warning", "-y"]
            + audio_input
            + video_input
            + codecs
            + self.output_filename.split()
        )
        logger.debug("ffmpeg command: %s", " ".join(command))
        self.ffmpeg = subprocess.Popen(
            command, stdin=subprocess.PIPE, preexec_fn=_kill_with_parent
        )
        # Skip FfmpegOutput.start() (it would launch its own pulse ffmpeg);
        # the base Output.start() just flips the recording flag.
        Output.start(self)

    def stop(self) -> None:
        # FfmpegOutput.stop() SIGTERMs ffmpeg but doesn't wait for it to exit.
        # Wait here, so the microphone is released before recovery starts the
        # next file, which would otherwise fail with "device busy".
        proc = self.ffmpeg
        super().stop()
        if proc is None:
            return
        try:
            proc.wait(timeout=_AUDIO_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            logger.warning("ffmpeg did not exit after SIGTERM -- killing it")
            try:
                proc.kill()
                proc.wait(timeout=_AUDIO_EXIT_WAIT_S)
            except Exception:
                pass


def make_output(output_spec: str, device: Optional[str], config: Config):
    """Build the Picamera2 output: with audio if a device was found, else video-only."""
    if device is not None and _PICAMERA2_OUTPUTS_AVAILABLE:
        return AlsaFfmpegOutput(output_spec, device, config)
    from picamera2.outputs import FfmpegOutput as _FfmpegOutput

    return _FfmpegOutput(output_spec)
