#!/usr/bin/env python3
"""Record a short clip at several frame sizes and report what each one really gives.

The Pi 4's H.264 encoder takes frames of at most 1920x1920. It doesn't refuse a
wider one: it silently drops everything past column 1920, which is the outer edge of
the right eye. Each candidate here (except "current") has the camera's image
processor shrink the picture to fit instead, so both eyes stay whole.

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
from typing import List, Optional, Tuple

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec import audio  # noqa: E402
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
VISIBLE_GAP_S = 0.25


@dataclasses.dataclass(frozen=True)
class Candidate:
    name: str
    size: Size  # what the encoder is given
    mode: Size  # what the sensor delivers
    whole_mode: bool  # squeeze the sensor's whole picture in, even if that changes its shape
    note: str


CANDIDATES = (
    Candidate("current", (2028, 1080), (2028, 1080), False, "what the recorder does now"),
    Candidate("same_view", (1920, 1080), (2028, 1080), True, "current height, both eyes whole"),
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
    if result["fps"] < MIN_FPS:
        found.append(f"only {result['fps']} fps")
    return found


def _rectangle(value) -> Optional[List[int]]:
    """A crop as [x, y, width, height]. libcamera and Picamera2 use different types."""
    if value is None:
        return None
    if hasattr(value, "to_tuple"):
        value = value.to_tuple()
    return [int(v) for v in value]


def record(candidate: Candidate, config: Config, out_dir: str, seconds: float) -> dict:
    from picamera2 import Picamera2
    from picamera2.encoders import H264Encoder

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
        full_crop = _rectangle(picam2.camera_controls["ScalerCrop"][1])  # (min, max, default)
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
        encoder = H264Encoder(bitrate=config.bitrate, iperiod=config.keyframe_interval_frames)
        busy, total = cpu_times()
        recording = True
        picam2.start_encoder(encoder, output)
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
            "similarity": similarity(path, still, clip["encoded_size"], seconds / 2),
            "sensor_size": sensor_size,
            "crop": _rectangle(metadata.get("ScalerCrop")),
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


def compare(config: Config, out_dir: str, seconds: float) -> dict:
    """Record every candidate into out_dir and write the report there."""
    # Always .ts: the clips are for comparing, and ffprobe reads them the same way.
    config = dataclasses.replace(config, video_container="ts")
    results = {}
    report = []
    for number, candidate in enumerate(CANDIDATES, 1):
        print(f"[{number}/{len(CANDIDATES)}] {candidate.name}: recording {seconds:g} s ...")
        try:
            result = record(candidate, config, out_dir, seconds)
        except Exception as exc:  # one bad size mustn't end the comparison
            result = {"error": f"{type(exc).__name__}: {exc}"}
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
    args = parser.parse_args()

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

    compare(config, out_dir, args.seconds)
    os.sync()
    print(f"\nResults are in {out_dir}")
    print("Start the recorder again with: sudo systemctl start stereorec")
    return 0


if __name__ == "__main__":
    sys.exit(main())
