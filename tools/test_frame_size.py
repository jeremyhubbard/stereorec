#!/usr/bin/env python3
"""Record a short clip at several frame sizes and report what each one really gives.

The Pi 4's H.264 encoder handles frames of at most 1920x1088. It doesn't refuse a
larger one: it silently drops everything past column 1920, which is the outer edge of
the right eye, and turns everything below row 1088 or so into garbage. The recorder
therefore has the camera's image processor shrink the picture to 1920x1080, and every
candidate here except "too_wide" does the same at its own size.

Stop the recorder first; the camera can only be used by one program:

    sudo systemctl stop stereorec
    sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/test_frame_size.py
    sudo systemctl start stereorec

Keep the camera still and pointed at something detailed. Clips, stills, report.txt and
frame_sizes.json go to STEREOREC/frame_size_tests/<time>/ on the USB drive. Nothing in
config.json is changed.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import itertools
import json
import os
import re
import subprocess
import sys
import time
import traceback
from typing import List, Optional, Tuple

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec import audio  # noqa: E402
from stereorec.camera_manager import rectangle  # noqa: E402
from stereorec.config import Config  # noqa: E402
from stereorec.drive_writer import BufferPool, DriveWriter  # noqa: E402
from stereorec.usb_manager import resolve_mount  # noqa: E402
from stereorec.util import (  # noqa: E402
    SESSION_ROOT_NAME,
    ensure_dir,
    read_cpu_temp_c,
    read_throttled_flags,
)

Size = Tuple[int, int]

MIN_FPS = 29.5
SETTLE_S = 2.0  # exposure and white balance
DRIVE_WAIT_S = 60.0
OVERHEAD_S = 120.0  # opening the camera, stills, ffprobe
# The largest frame H.264 level 4.2 allows, in 16x16 blocks. Picamera2 never asks for
# a higher level, and the encoder refuses a frame that's too big for its level.
LEVEL_4_2_BLOCKS = 8704
VISIBLE_GAP_S = 0.25


@dataclasses.dataclass(frozen=True)
class Candidate:
    name: str
    size: Size  # what the encoder is given
    mode: Size  # what the sensor delivers
    whole_mode: bool  # squeeze the sensor's whole picture in, even if that changes its shape
    note: str

    @property
    def needs_higher_level(self) -> bool:
        width, height = self.size
        return -(-width // 16) * -(-height // 16) > LEVEL_4_2_BLOCKS


CANDIDATES = (
    Candidate("too_wide", (2028, 1080), (2028, 1080), False, "what the recorder did before"),
    Candidate("same_view", (1920, 1080), (2028, 1080), True, "what the recorder does now"),
    Candidate("full_view_low", (1920, 1152), (2028, 1520), True, "full height, squeezed to fit"),
    Candidate("full_view", (1920, 1440), (2028, 1520), True, "full height, evenly scaled"),
    Candidate("full_view_max", (1920, 1520), (2028, 1520), True, "full height, every row kept"),
)


def cpu_times() -> Tuple[int, int]:
    """(busy, total) jiffies since boot."""
    with open("/proc/stat", "r", encoding="ascii") as fh:
        values = [int(v) for v in fh.readline().split()[1:9]]
    idle = values[3] + values[4]
    return sum(values) - idle, sum(values)


def probe(path: str) -> dict:
    """What actually ended up in the file."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-of", "json"]
        + ["-show_entries", "stream=width,height,level:packet=pts_time", path],
        capture_output=True,
        text=True,
        timeout=180,
    )
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or [{}]
    times = [float(p["pts_time"]) for p in data.get("packets", []) if "pts_time" in p]
    gaps = [b - a for a, b in itertools.pairwise(times)]
    duration = times[-1] - times[0] if len(times) > 1 else 0.0
    return {
        "encoded_size": [streams[0].get("width"), streams[0].get("height")],
        "level": streams[0].get("level"),
        "frames": len(times),
        "fps": round(len(gaps) / duration, 2) if duration else 0.0,
        "duration_s": round(duration, 1),
        "longest_gap_s": round(max(gaps), 3) if gaps else None,
        # [when, how long], in seconds
        "gaps": [
            [round(at - times[0], 1), round(gap, 2)]
            for at, gap in zip(times, gaps, strict=False)
            if gap > VISIBLE_GAP_S
        ],
    }


def damaged_frames(path: str, seconds: Optional[float] = None) -> int:
    """How many frames can't be decoded properly, in the whole file or its first seconds.

    The Pi 4's encoder accepts frames taller than 1088 rows without an error, but
    everything below that comes out as garbage.
    """
    limit = ["-t", str(seconds)] if seconds else []
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *limit, "-i", path]
        + ["-map", "0:v:0", "-f", "null", "-"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=300,
    )
    if result.returncode != 0:
        raise ValueError(f"can't decode {path}: {result.stderr.strip()[-200:]}")
    return result.stderr.count("error while decoding")


def similarity(clip: str, still: str, size: List[int], at_s: float) -> Optional[float]:
    """How close a frame of the clip is to the picture before encoding (SSIM; 1 = identical).

    Shows whether the bitrate is enough for the size. Needs a scene that doesn't move.
    """
    graph = (
        f"[1:v]crop={size[0]}:{size[1]}:0:0,scale=out_color_matrix=bt709:out_range=tv,"
        "format=yuv420p,setpts=0[still];[0:v]trim=end_frame=1,format=yuv420p,setpts=0[clip];"
        "[clip][still]ssim"
    )
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-ss", str(at_s), "-i", clip, "-i", still]
        + ["-lavfi", graph, "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    match = re.search(r"SSIM .*All:([\d.]+)", result.stderr)
    return round(float(match.group(1)), 4) if match else None


def best(results: dict) -> Optional[Candidate]:
    """The size that shows the most of the scene, then the one that keeps the most rows of it.

    Only sizes without problems count. The width can't decide it: 1920 is the encoder's
    limit, and every candidate that passes uses all of it. The sensor has no larger mode
    that reaches 30 fps.
    """
    good = [c for c in CANDIDATES if c.name in results and not problems(c, results[c.name])]
    return max(good, key=lambda c: (results[c.name]["crop"][3], c.size[1]), default=None)


def problems(candidate: Candidate, result: dict) -> List[str]:
    """Why this size isn't suitable; empty if it is."""
    found = []
    if result.get("error"):
        return [result["error"]]
    width, height = result["encoded_size"]
    if (width, height) != candidate.size:
        found.append(
            f"the encoder saved {width}x{height} of {candidate.size[0]}x{candidate.size[1]}, "
            "so part of the picture is cut off"
        )
    if tuple(result["sensor_size"]) != candidate.mode:
        found.append(f"the camera used mode {result['sensor_size']}, not {list(candidate.mode)}")
    crop, full = result["crop"], result["full_crop"]
    # The crop is rounded to whole pixels, so allow a little.
    if crop and full and (crop[2] < full[2] * 0.99 or crop[3] < full[3] * 0.99):
        found.append(f"only {crop[2]}x{crop[3]} of the sensor's {full[2]}x{full[3]} is used")
    if result["damaged_frames"]:
        found.append(f"the picture is damaged: {result['damaged_frames']} frames don't decode")
    if result["fps"] < MIN_FPS:
        found.append(f"only {result['fps']} fps")
    return found


def make_encoder(candidate: Candidate, config: Config):
    from picamera2.encoders import H264Encoder

    options = {"bitrate": config.bitrate, "iperiod": config.keyframe_interval_frames}
    if not candidate.needs_higher_level:
        return H264Encoder(**options)

    from picamera2.encoders.v4l2_encoder import V4L2Encoder
    from videodev2 import V4L2_CID_MPEG_VIDEO_H264_LEVEL, V4L2_MPEG_VIDEO_H264_LEVEL_5_1

    class Level51(V4L2Encoder):
        # Runs between H264Encoder._start(), which chooses the settings, and
        # V4L2Encoder._start(), which applies them.
        def _start(self):
            self._controls = [
                control for control in self._controls if control[0] != V4L2_CID_MPEG_VIDEO_H264_LEVEL
            ] + [(V4L2_CID_MPEG_VIDEO_H264_LEVEL, V4L2_MPEG_VIDEO_H264_LEVEL_5_1)]
            super()._start()

    class TallH264Encoder(H264Encoder, Level51):
        pass

    return TallH264Encoder(**options)


def record(candidate: Candidate, config: Config, out_dir: str, seconds: float) -> dict:
    from picamera2 import Picamera2

    tuning = Picamera2.load_tuning_file(config.tuning_file) if config.tuning_file else None
    picam2 = Picamera2(camera_num=config.camera_num, tuning=tuning)
    path = os.path.join(out_dir, f"{candidate.name}.ts")
    recording = False
    try:
        picam2.configure(
            picam2.create_video_configuration(
                main={"size": candidate.size},
                raw={"size": candidate.mode},
                sensor={"output_size": candidate.mode, "bit_depth": 12},
            )
        )
        full_crop = rectangle(picam2.camera_controls["ScalerCrop"][1])  # (min, max, default)
        if candidate.whole_mode and full_crop:
            picam2.set_controls({"ScalerCrop": tuple(full_crop)})
        picam2.start()
        time.sleep(SETTLE_S)

        # A still from before the encoder shows what the clip should contain.
        request = picam2.capture_request()
        try:
            metadata = request.get_metadata()
            request.save("main", os.path.join(out_dir, f"{candidate.name}_before_encoder.png"))
        finally:
            request.release()

        # The same path to the drive as a real recording, minus the microphone.
        writer = DriveWriter(path, BufferPool.for_config(config))
        output = audio.make_output(writer, None, config)
        encoder = make_encoder(candidate, config)
        busy, total = cpu_times()
        picam2.start_encoder(encoder, output)
        recording = True
        time.sleep(seconds)
        busy_end, total_end = cpu_times()
        temp = read_cpu_temp_c()
        sensor_size = list(picam2.camera_configuration()["raw"]["size"])
        picam2.stop_encoder()
        recording = False
        if not writer.wait(DRIVE_WAIT_S):
            return {"error": "the drive didn't take the clip in time"}
        if writer.error is not None:
            return {"error": f"writing the clip failed: {writer.error}"}
        clip = probe(path)
        still = os.path.join(out_dir, f"{candidate.name}_before_encoder.png")
        return {
            **clip,
            "damaged_frames": damaged_frames(path),
            "similarity": similarity(path, still, clip["encoded_size"], seconds / 2),
            "sensor_size": sensor_size,
            "crop": rectangle(metadata.get("ScalerCrop")),
            "full_crop": full_crop,
            "cpu_percent": round(100 * (busy_end - busy) / max(1, total_end - total)),
            "temp_c": round(temp, 1) if temp is not None else None,
            "throttled": read_throttled_flags(),
            "drive_backlog_s": round(writer.seconds(writer.max_pending), 1),
            "mbit_per_s": round(writer.received * 8 / seconds / 1e6, 1),
        }
    finally:
        if recording:
            picam2.stop_encoder()
        picam2.close()


def describe(candidate: Candidate, result: dict) -> str:
    size = f"{candidate.size[0]}x{candidate.size[1]}"
    lines = [f"{candidate.name} ({size}, {candidate.note})"]
    if not result.get("error"):
        lines.append(
            "  saved {0[0]}x{0[1]}, {1} fps, longest gap {2} s, CPU {3}%, {4} C, {5} Mbit/s, "
            "drive up to {6} s behind, similarity to the unencoded picture {7}".format(
                result["encoded_size"],
                result["fps"],
                result["longest_gap_s"],
                result["cpu_percent"],
                result["temp_c"],
                result["mbit_per_s"],
                result["drive_backlog_s"],
                result["similarity"],
            )
        )
    found = problems(candidate, result)
    lines += [f"  PROBLEM: {text}" for text in found] or ["  OK"]
    return "\n".join(lines)


def recorder_is_running() -> bool:
    try:
        result = subprocess.run(["systemctl", "is-active", "--quiet", "stereorec"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def use_recorder_config() -> None:
    """Test with the recorder's own settings; its service file sets this, a shell doesn't."""
    path = os.path.join(REPO_DIR, "config.json")
    if os.path.exists(path):
        os.environ.setdefault("STEREOREC_CONFIG", path)


def record_separately(candidate: Candidate, out_dir: str, seconds: float) -> dict:
    """Record one candidate in a process of its own.

    If the encoder refuses a size, it can stay blocked until the process that asked
    ends, and every size after it would fail as well.
    """
    path = os.path.join(out_dir, f"{candidate.name}.json")
    command = [sys.executable, os.path.abspath(__file__), "--only", candidate.name]
    command += ["--out", out_dir, "--seconds", str(seconds)]
    timeout = seconds + DRIVE_WAIT_S + OVERHEAD_S
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return {"error": f"no result after {timeout:.0f} s"}
    with open(os.path.join(out_dir, f"{candidate.name}.log"), "w", encoding="utf-8") as fh:
        fh.write(result.stdout)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"error": f"the test crashed (exit code {result.returncode})"}


def record_only(name: str, config: Config, out_dir: str, seconds: float) -> int:
    """The other end of record_separately()."""
    candidate = next(c for c in CANDIDATES if c.name == name)
    # Always .ts: the clips are for comparing, and ffprobe reads them the same way.
    config = dataclasses.replace(config, video_container="ts")
    try:
        result = record(candidate, config, out_dir, seconds)
    except Exception as exc:
        traceback.print_exc()
        result = {"error": f"{type(exc).__name__}: {exc}"}
    with open(os.path.join(out_dir, f"{name}.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
    sys.stdout.flush()
    os._exit(0)  # a failed encoder's thread could keep the process alive


def compare(out_dir: str, seconds: float) -> dict:
    """Record every candidate into out_dir and write the report there."""
    results = {}
    report = []
    for number, candidate in enumerate(CANDIDATES, 1):
        print(f"[{number}/{len(CANDIDATES)}] {candidate.name}: recording {seconds:g} s ...")
        result = record_separately(candidate, out_dir, seconds)
        results[candidate.name] = result
        report.append(describe(candidate, result))
        print(report[-1])

    winner = best(results)
    if winner:
        report.append(
            f"BEST: {winner.name}, {winner.size[0]}x{winner.size[1]} ({winner.note}). "
            "Compare the clips before relying on it."
        )
    else:
        report.append("BEST: none of the sizes passed")
    print(report[-1])

    with open(os.path.join(out_dir, "report.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(report) + "\n")
    with open(os.path.join(out_dir, "frame_sizes.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)
    return {"best": winner.name if winner else None, "sizes": results}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare frame sizes. Stop the stereorec service first."
    )
    parser.add_argument("--seconds", type=float, default=15, help="length of each clip (default 15)")
    parser.add_argument("--out", help="folder for the results (default: on the USB drive)")
    parser.add_argument("--only", choices=[c.name for c in CANDIDATES], help=argparse.SUPPRESS)
    args = parser.parse_args()
    use_recorder_config()
    if args.only:
        return record_only(args.only, Config.load(), args.out, args.seconds)

    if recorder_is_running():
        print("The recorder is using the camera. First run: sudo systemctl stop stereorec")
        return 1
    config = Config.load()
    out_dir = args.out
    if not out_dir:
        mount = resolve_mount(config)
        if not mount:
            print("No USB drive found. Plug one in, or choose a folder with --out")
            return 1
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(mount, SESSION_ROOT_NAME, "frame_size_tests", stamp)
    ensure_dir(out_dir)

    compare(out_dir, args.seconds)
    os.sync()
    print(f"\nResults are in {out_dir}")
    print("Start the recorder again with: sudo systemctl start stereorec")
    return 0


if __name__ == "__main__":
    sys.exit(main())
