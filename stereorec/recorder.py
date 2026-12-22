"""Continuous session video writer.

Writes one file per recording run into the session directory. A run that is
safely stopped and later resumed within the same session (stall/low-space/
thermal recovery) starts a new, separately-numbered file rather than trying to
append to an already-finalized one -- the simplest way to guarantee zero
footage loss with Picamera2/ffmpeg's standard recording API.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Optional, Tuple

from stereorec import audio
from stereorec.camera_manager import CameraManager
from stereorec.config import Config
from stereorec.state_manager import StateManager
from stereorec.util import fsync_file, is_writable_dir

logger = logging.getLogger(__name__)

_MONITOR_INTERVAL_S = 5.0


class Recorder:
    def __init__(
        self,
        camera_manager: CameraManager,
        config: Config,
        on_saved: Optional[Callable[[], None]] = None,
        on_fault: Optional[Callable[[str], None]] = None,
    ):
        self.camera_manager = camera_manager
        self.config = config
        self._on_saved = on_saved
        self._on_fault = on_fault
        self._current_path: Optional[str] = None
        self._recording = False
        self._monitor_stop = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        # Set once an audio recording's ffmpeg dies on its own (mic unplugged,
        # device busy, unsupported format...). Every later run in this process
        # is video-only, so a bad microphone costs one recovery cycle and
        # never puts video at risk again.
        self._audio_failed = False
        # Highest file number used so far in this process (= this session). File
        # numbers keep counting up across a failover to the backup drive, so the
        # order of a session's files is clear even when they're split over two drives.
        self._last_index = 0

    def start(self, session_dir: str, state_manager: StateManager) -> bool:
        picam2 = self.camera_manager.picam2
        if picam2 is None:
            logger.warning("Camera not open -- cannot start recording")
            return False
        try:
            from picamera2.encoders import H264Encoder
        except ImportError:
            logger.warning("picamera2 encoders/outputs unavailable -- cannot record")
            return False

        index, filename = self._next_filename(session_dir)
        path = os.path.join(session_dir, filename)
        output = None
        try:
            encoder = H264Encoder(
                bitrate=self.config.bitrate, iperiod=self.config.keyframe_interval_frames
            )
            if self.config.prefer_hardware_encoder:
                logger.info("Recording via Picamera2 H264Encoder (V4L2 hardware path on Pi 4)")

            if self.config.video_container == "mp4":
                # Fragmented MP4 keeps a crashed recording mostly playable, similar
                # in spirit to MPEG-TS.
                output_args = ["-movflags", "frag_keyframe+empty_moov", path]
            else:
                output_args = [path]

            if self._audio_failed:
                audio_device = None
                logger.warning("Audio disabled for this session after an earlier failure")
            else:
                audio_device = audio.resolve_audio_device(self.config)
            output = audio.make_output(output_args, audio_device, self.config)

            picam2.start_recording(encoder, output)
        except Exception:
            logger.exception("Failed to start recording")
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
        self._last_index = index
        self._current_path = path
        self._recording = True
        state_manager.register_video_file(filename)
        state_manager.set_recording_active(True)

        self._monitor_stop = threading.Event()  # one per run, see _monitor_loop
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="recorder",
            args=(self._monitor_stop, path, output, state_manager),
            daemon=True,
        )
        self._monitor_thread.start()
        logger.info("Recording started: %s", path)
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
        self, stop: threading.Event, path: str, output, state_manager: StateManager
    ) -> None:
        """Watch one recording run: ffmpeg alive, file growing, footage flushed.

        Everything about the run is passed in rather than read from self: if a
        slow drive makes this thread outlive stop()'s join, it must not mistake
        the next run for its own.
        """
        last_size: Optional[int] = None
        sync_warned = False
        while not stop.wait(_MONITOR_INTERVAL_S):
            proc = output.process
            returncode = proc.poll() if proc is not None else None
            if returncode is not None:
                self._handle_ffmpeg_exit(stop, path, output, returncode)
                return

            try:
                size = os.path.getsize(path)
            except OSError:
                logger.error("Recording output missing: %s", path)
                self._raise_fault(stop, "output_missing")
                return

            if last_size is not None and size <= last_size:
                logger.error("Recording output not growing: %s", path)
                self._raise_fault(stop, "no_growth")
                return
            last_size = size

            # Without this, footage sits in RAM until the kernel gets round to
            # writing it (about 30s by default), and a power cut loses all of it.
            try:
                fsync_file(path)
            except OSError as exc:
                if not sync_warned:
                    logger.warning("Could not flush %s to the drive: %s", path, exc)
                    sync_warned = True

            if stop.is_set():
                return
            state_manager.touch()
            if self._on_saved:
                self._on_saved()

    def _handle_ffmpeg_exit(
        self, stop: threading.Event, path: str, output, returncode: int
    ) -> None:
        # ffmpeg only exits by itself if something broke: either the drive
        # (yanked, or read-only after a filesystem error) or, with audio on,
        # most likely the microphone. Check the drive first, so a drive fault
        # doesn't cost audio on the drive recording fails over to.
        if stop.is_set():
            return
        logger.error("ffmpeg exited unexpectedly (code %s) while recording %s", returncode, path)
        if not is_writable_dir(os.path.dirname(path)):
            logger.error(
                "The recording drive stopped accepting writes -- treating this as "
                "a drive fault, not a microphone fault (audio stays on)"
            )
            self._raise_fault(stop, "drive_unwritable")
            return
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
                        "Recording finalized: %s (stop_recording took %.1fs)",
                        self._current_path,
                        time.monotonic() - finalize_start,
                    )
                except Exception:
                    logger.exception("Error stopping recording")
            try:
                fsync_file(self._current_path)
            except OSError as exc:  # expected if the drive was pulled
                logger.warning("Could not flush %s to the drive: %s", self._current_path, exc)
            self._recording = False

        if state_manager is not None:
            state_manager.set_recording_active(False)

        logger.debug("Recorder.stop() total: %.1fs", time.monotonic() - stop_start)

    @property
    def is_recording(self) -> bool:
        return self._recording
