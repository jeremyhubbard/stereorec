"""Writes footage to the USB drive from its own threads, through a buffer in RAM.

USB flash drives regularly stop accepting data for several seconds, sometimes for
much longer. If ffmpeg wrote to the drive itself, each pause would back up through
ffmpeg and the encoder and stop the camera. Instead ffmpeg writes to a pipe:

    ffmpeg --pipe--> reader thread --> RAM --> writer thread --> drive

The buffer comes after ffmpeg, not before it, because ffmpeg timestamps each frame
when it arrives: frames held back before ffmpeg would get the wrong times.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import BinaryIO, Deque, Optional

from stereorec.config import Config

logger = logging.getLogger(__name__)

_CHUNK_BYTES = 64 * 1024
# The bitrate is only a target, and the container adds a few percent.
_BITRATE_MARGIN = 1.15


def _available_memory() -> Optional[int]:
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class BufferPool:
    """The RAM all writers share, so files still waiting for a stuck drive can't add up."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0
        self.changed = threading.Condition()

    @classmethod
    def for_config(cls, config: Config) -> "BufferPool":
        bits_per_s = config.bitrate + (config.audio_bitrate if config.audio_enabled else 0)
        limit = int(bits_per_s / 8 * _BITRATE_MARGIN * config.write_buffer_s)
        available = _available_memory()
        if available is not None and limit > available // 2:
            logger.warning(
                "write_buffer_s=%g needs %d MB, but only %d MB of RAM is available -- using half of that",
                config.write_buffer_s,
                limit // 2**20,
                available // 2**20,
            )
            limit = available // 2
        return cls(limit)


class DriveWriter:
    """Copies one ffmpeg's output to one file. Nothing here blocks the caller."""

    def __init__(self, path: str, pool: BufferPool):
        self.path = path
        self.received = 0  # bytes from ffmpeg so far
        self.pending = 0  # bytes in RAM, not yet accepted by the drive
        self.max_pending = 0
        self.full = False  # out of RAM: ffmpeg, and so the camera, has to wait
        self.error: Optional[OSError] = None
        self._pool = pool
        self._chunks: Deque[bytes] = deque()
        self._eof = False
        self._finishing = False
        self._started_at = 0.0
        self._done = threading.Event()
        self._done.set()  # nothing to wait for until start()

    def start(self, stream: BinaryIO) -> None:
        self._done.clear()
        self._started_at = time.monotonic()
        for name, target, args in (
            ("video-reader", self._read_loop, (stream,)),
            ("video-writer", self._write_loop, ()),
        ):
            threading.Thread(target=target, args=args, name=name, daemon=True).start()

    def finishing(self) -> None:
        """Recording is stopping: take ffmpeg's last few packets even if RAM is full.

        Otherwise ffmpeg couldn't exit until the drive caught up.
        """
        with self._pool.changed:
            self._finishing = True
            self._pool.changed.notify_all()

    def wait(self, timeout: float) -> bool:
        """True once everything is on the drive (or the drive has failed)."""
        return self._done.wait(timeout)

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def seconds(self, size: int) -> float:
        """How many seconds of this recording ``size`` bytes hold."""
        return size * self.age / self.received if self.received else 0.0

    @property
    def age(self) -> float:
        """Seconds since the start."""
        return time.monotonic() - self._started_at

    # -- threads -----------------------------------------------------------

    def _read_loop(self, stream: BinaryIO) -> None:
        pool = self._pool
        try:
            while True:
                data = os.read(stream.fileno(), _CHUNK_BYTES)
                if not data:
                    break
                with pool.changed:
                    while (
                        pool.used + len(data) > pool.limit
                        and not self._finishing
                        and self.error is None
                    ):
                        if not self.full:
                            self.full = True
                            logger.error(
                                "The drive is stuck: %d MB of video is waiting and the buffer is "
                                "full -- footage is being lost",
                                pool.used // 2**20,
                            )
                        pool.changed.wait()
                    self.full = False
                    self.received += len(data)
                    if self.error is not None:
                        continue  # keep reading, so ffmpeg can still exit
                    self._chunks.append(data)
                    pool.used += len(data)
                    self.pending += len(data)
                    self.max_pending = max(self.max_pending, self.pending)
                    pool.changed.notify_all()
        except (OSError, ValueError):
            logger.exception("Could not read ffmpeg's output")
        finally:
            with pool.changed:
                self._eof = True
                pool.changed.notify_all()
            stream.close()

    def _next_chunk(self) -> Optional[bytes]:
        with self._pool.changed:
            while not self._chunks and not self._eof:
                self._pool.changed.wait()
            return self._chunks.popleft() if self._chunks else None

    def _release(self, size: int) -> None:
        self.pending -= size
        self._pool.used -= size
        self._pool.changed.notify_all()

    def _open(self) -> BinaryIO:
        return open(self.path, "wb", buffering=0)

    def _sync(self, fh: BinaryIO) -> None:
        os.fsync(fh.fileno())

    def _write_loop(self) -> None:
        # No fsync while recording: on a slow drive that causes the very pauses
        # this buffer is for. The kernel writes data out within about 30 s anyway.
        try:
            data = self._next_chunk()
            if data is None:
                return  # recording never got going: don't leave an empty file behind
            with self._open() as fh:
                while data is not None:
                    view = memoryview(data)
                    try:
                        while view:
                            view = view[fh.write(view) :]
                    finally:
                        with self._pool.changed:
                            self._release(len(data))
                    data = self._next_chunk()
                self._sync(fh)
        except OSError as exc:
            logger.error("Writing %s failed: %s", self.path, exc)
            with self._pool.changed:
                self.error = exc
                self._chunks.clear()
                self._release(self.pending)
        finally:
            self._done.set()


class ComputerWriter(DriveWriter):
    """Hands the video to tools/copy_videos.py instead, which sends it to a computer. ``path`` is a
    named pipe. Fails at once if nobody is reading it any more."""

    def _open(self) -> BinaryIO:
        fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)  # without this, it would wait for a reader
        os.set_blocking(fd, True)
        return os.fdopen(fd, "wb", buffering=0)

    def _sync(self, fh: BinaryIO) -> None:
        pass
