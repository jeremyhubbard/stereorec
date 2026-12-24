"""Continuous session video writer.

Writes one file per recording run into the session directory. A run that is
safely stopped and later resumed within the same session (stall/low-space/
thermal recovery) starts a new, separately-numbered file rather than trying to
append to an already-finalized one -- the simplest way to guarantee zero
footage loss with Picamera2/ffmpeg's standard recording API.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import threading
import time
from typing import Callable, List, Optional, Tuple

from stereorec import audio
from stereorec.camera_manager import CameraManager
from stereorec.config import Config
from stereorec.drive_writer import BufferPool, ComputerWriter, DriveWriter
from stereorec.state_manager import StateManager

logger = logging.getLogger(__name__)

_MONITOR_INTERVAL_S = 5.0
# How long stop() waits for the drive to take the end of the file. After that it's
# finished in the background, so a stuck drive doesn't delay the next recording.
_FINISH_WAIT_S = 2.0
# Log it when this much footage is waiting for the drive.
_BACKLOG_WARN_S = 5.0
_CLOCK_STEP_S = 1.0
_CLOCK_CHECK_S = 0.5
# Fault reason: nothing is broken, but the recording has to continue in a new file.
CLOCK_CORRECTED = "clock_corrected"


def _clock_offset() -> float:
    """How far the system clock is ahead of the clock that never gets corrected."""
    while True:
        before = time.monotonic()
        now = time.time()
        if time.monotonic() - before < _CLOCK_STEP_S / 4:  # not interrupted in between
            return now - before


def _release_encoder(picam2, encoder) -> None:
    """Free an encoder that failed to start. Picamera2 doesn't do that itself.

    It would keep its share of the video hardware, and its thread would keep a CPU
    core busy, so every later attempt would fail too.
    """
    active = getattr(picam2, "_encoders", None)
    if isinstance(active, (set, list)) and encoder in active:
        return  # it did start; closing the camera stops it
    try:
        encoder.stop()
    except Exception as exc:
        logger.warning("Could not stop the failed encoder cleanly: %s", exc)
    device = getattr(encoder, "vd", None)
    if device is not None and not device.closed:
        device.close()


class Recorder:
    def __init__(
        self,
        camera_manager: CameraManager,
        config: Config,
        on_fault: Optional[Callable[[str], None]] = None,
    ):
        self.camera_manager = camera_manager
        self.config = config
        self._on_fault = on_fault
        self._current_path: Optional[str] = None
        self._recording = False
        self._monitor_stop = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        # Set once an audio recording's ffmpeg dies on its own (mic unplugged,
        # device busy, unsupported format...). Every later run in this session
        # is video-only, so a bad microphone costs one recovery cycle and
        # never puts video at risk again.
        self._audio_failed = False
        # Highest file number used so far in this session. File
        # numbers keep counting up across a failover to the backup drive, so the
        # order of a session's files is clear even when they're split over two drives.
        self._last_index = 0
        self._pool = BufferPool.for_config(config)
        self._writers: List[DriveWriter] = []  # those not yet known to be done
        self._output = None  # of the current or latest recording

    def new_session(self) -> None:
        """Number the files from 1 again, and give the microphone another chance."""
        self._last_index = 0
        self._audio_failed = False

    def start(self, session_dir: str, state_manager: StateManager) -> bool:
        if self._pool.used > self._pool.limit // 2:
            logger.warning(
                "Not recording yet: the drive still has to take %d MB of earlier footage",
                self.unsaved_mb,
            )
            return False
        index, filename = self._next_filename(session_dir)
        writer = DriveWriter(os.path.join(session_dir, filename), self._pool)
        self._writers = [w for w in self._writers if not w.done] + [writer]
        if not self._start(writer, self.config, state_manager):
            return False
        self._last_index = index
        state_manager.register_video_file(filename)
        state_manager.set_recording_active(True)
        return True

    def start_direct(self, pipe: str) -> bool:
        """Record into a named pipe that leads to a computer. Uses no drive.

        With RAM of its own: if the computer hangs, the next real recording must not suffer.
        """
        config = dataclasses.replace(self.config, video_container="ts")
        return self._start(ComputerWriter(pipe, BufferPool.for_config(config)), config, None)

    def _start(self, writer: DriveWriter, config: Config, state_manager: Optional[StateManager]) -> bool:
        picam2 = self.camera_manager.picam2
        if picam2 is None:
            logger.warning("Camera not open -- cannot start recording")
            return False
        try:
            from picamera2.encoders import H264Encoder
        except ImportError:
            logger.warning("picamera2 encoders/outputs unavailable -- cannot record")
            return False

        encoder = output = None
        try:
            encoder = H264Encoder(
                bitrate=self.config.bitrate, iperiod=self.config.keyframe_interval_frames
            )
            logger.info("Recording via Picamera2 H264Encoder (V4L2 hardware path on Pi 4)")

            if self._audio_failed:
                audio_device = None
                logger.warning("Audio disabled for this session after an earlier failure")
            else:
                audio_device = audio.resolve_audio_device(self.config)
            output = audio.make_output(writer, audio_device, config)

            picam2.start_recording(encoder, output)
        except Exception:
            logger.exception("Failed to start recording")
            if encoder is not None:
                _release_encoder(picam2, encoder)
            if output is not None:
                # picam2.close() doesn't stop outputs; a leftover ffmpeg would
                # keep the microphone busy for the next attempt.
                output.stop()
            if self._on_fault:
                self._on_fault("start_failed")
            return False

        if audio_device:
            logger.info("Recording audio from %s", audio_device)
        else:
            logger.info("Recording without audio")
        self._output = output
        self._current_path = writer.path
        self._recording = True

        self._monitor_stop = threading.Event()  # one per run, see _monitor_loop
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="recorder",
            args=(self._monitor_stop, output, state_manager),
            daemon=True,
        )
        self._monitor_thread.start()
        logger.info("Recording started: %s", writer.path)
        return True

    def _next_filename(self, session_dir: str) -> Tuple[int, str]:
        ext = self.config.video_container
        prefix = self.config.video_filename_prefix
        index = self._last_index + 1
        while True:
            name = f"{prefix}.{ext}" if index == 1 else f"{prefix}_{index}.{ext}"
            if not os.path.exists(os.path.join(session_dir, name)):
                return index, name
            index += 1

    def _monitor_loop(
        self, stop: threading.Event, output, state_manager: Optional[StateManager]
    ) -> None:
        """Watch one recording run: ffmpeg alive and producing, drive keeping up.

        Never touches the drive itself, so a stuck drive can't stop the watching.
        Everything about the run is passed in rather than read from self: if this
        thread outlives stop()'s join, it must not mistake the next run for its own.
        """
        writer = output.writer
        behind = False
        clock = _clock_offset()
        last_size: Optional[int] = None
        next_check = time.monotonic() + _MONITOR_INTERVAL_S
        while not stop.wait(min(_CLOCK_CHECK_S, _MONITOR_INTERVAL_S)):
            clock_now = _clock_offset()
            if abs(clock_now - clock) > _CLOCK_STEP_S:
                logger.info("The system clock was corrected by %+.0f s", clock_now - clock)
                if output.device is not None:  # see audio.steady_timestamps()
                    output.out_of_step = True
                    self._raise_fault(stop, CLOCK_CORRECTED)
                    return
            clock = clock_now

            if time.monotonic() < next_check:
                continue
            next_check = time.monotonic() + _MONITOR_INTERVAL_S

            if writer.error is not None:
                self._raise_fault(stop, "drive_write_failed")
                return

            proc = output.process
            returncode = proc.poll() if proc is not None else None
            if returncode is not None:
                self._handle_ffmpeg_exit(stop, output, returncode)
                return

            size = writer.received
            if last_size is not None and size <= last_size:
                logger.error("Recording not growing: %s", writer.path)
                self._raise_fault(stop, "drive_stuck" if writer.full else "no_growth")
                return
            last_size = size

            backlog = writer.seconds(writer.pending)
            if backlog > _BACKLOG_WARN_S:
                logger.warning(
                    "The drive isn't keeping up: %.0fs of video is waiting in memory", backlog
                )
                behind = True
            elif behind:
                logger.info("The drive has caught up")
                behind = False

            if stop.is_set():
                return
            if state_manager is not None:
                state_manager.touch()

    def _handle_ffmpeg_exit(
        self, stop: threading.Event, output, returncode: int
    ) -> None:
        # ffmpeg only exits by itself if something broke. It never touches the
        # drive, so with audio on, that's most likely the microphone.
        if stop.is_set():
            return
        logger.error("ffmpeg exited unexpectedly (code %s) while recording %s", returncode, output.writer.path)
        if output.device:
            logger.warning(
                "Disabling audio (%s) for the rest of this session -- "
                "recovery will resume video-only",
                output.device,
            )
            self._audio_failed = True
        self._raise_fault(stop, "ffmpeg_exited")

    def _raise_fault(self, stop: threading.Event, reason: str) -> None:
        # Once this run is being stopped, its faults no longer matter.
        if self._on_fault and not stop.is_set():
            self._on_fault(reason)

    def stop(self, state_manager: Optional[StateManager] = None) -> None:
        stop_start = time.monotonic()
        self._monitor_stop.set()
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=5)
            self._monitor_thread = None
        join_elapsed = time.monotonic() - stop_start
        if join_elapsed > 0.5:
            logger.warning("Recorder monitor thread join took %.1fs", join_elapsed)

        if self._recording:
            picam2 = self.camera_manager.picam2
            if picam2 is not None:
                try:
                    finalize_start = time.monotonic()
                    picam2.stop_recording()
                    logger.info(
                        "Recording stopped: %s (stop_recording took %.1fs)",
                        self._current_path,
                        time.monotonic() - finalize_start,
                    )
                except Exception:
                    logger.exception("Error stopping recording")
            self._recording = False
            # After a clock correction, recording has to resume quickly.
            wait_s = 0.0 if self._output.out_of_step else _FINISH_WAIT_S
            self._report_writer(self._output.writer, wait_s)

        if state_manager is not None:
            state_manager.set_recording_active(False)

        logger.debug("Recorder.stop() total: %.1fs", time.monotonic() - stop_start)

    def _report_writer(self, writer: DriveWriter, wait_s: float) -> None:
        finished = writer.wait(wait_s)
        if writer.error is not None:
            return  # already logged, and expected if the drive was pulled
        logger.info(
            "%s: %d MB, at most %.1fs of it waiting for the drive at once",
            os.path.basename(writer.path),
            writer.received // 2**20,
            writer.seconds(writer.max_pending),
        )
        if not finished:
            logger.warning(
                "The drive still has to take %d MB of %s -- finishing it in the background",
                writer.pending // 2**20,
                writer.path,
            )

    def finish_writing(self, timeout: float) -> bool:
        """Before exiting: wait for footage that's still in RAM. False if some was lost."""
        deadline = time.monotonic() + timeout
        for writer in self._writers:
            if not writer.wait(max(0.0, deadline - time.monotonic())):
                logger.error(
                    "The drive is stuck -- giving up on the last %d MB of %s",
                    writer.pending // 2**20,
                    writer.path,
                )
        return self.saved

    @property
    def saved(self) -> bool:
        """Is every finished file really on its drive? It isn't yet once RAM is empty: the kernel
        still holds the newest video then, until the writer's fsync."""
        return all(writer.done for writer in self._writers)

    @property
    def unsaved_mb(self) -> int:
        """Only what's still in this program's RAM, see saved."""
        return self._pool.used // 2**20

    @property
    def progress(self) -> Optional[dict]:
        """How the current file is doing, for the desktop app's endurance test. None if there's none."""
        output = self._output
        if not self._recording or output is None:
            return None
        writer = output.writer
        return {
            "file": "/".join(writer.path.split(os.sep)[-2:]),
            "frames": output.frames,
            "seconds": round(writer.age, 2),
            "waiting": round(writer.seconds(writer.pending), 1),  # seconds of video not on the drive yet
            "waited": round(writer.seconds(writer.max_pending), 1),  # the most so far
        }

    @property
    def is_recording(self) -> bool:
        return self._recording
