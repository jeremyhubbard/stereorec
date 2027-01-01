# StereoRec

A self-contained, high-reliability stereo video recorder for the
**Raspberry Pi 4** with an **Arducam synchronized dual-camera (side-by-side) system**,
using **Picamera2**. Designed for long-duration unattended operation through power loss,
USB removal, camera faults, and process crashes.
 
## Design priority (most important first)

1. **Never lose completed recorded footage.**
2. Detect and recover from failures automatically.
3. Continue recording with minimal interruption.
4. Maintain accurate session metadata.
5. Optimize performance only after reliability requirements are met.

Every design decision below is in service of that ordering. The most important property —
losing as little recorded footage as possible — is pursued through durable, crash-resilient
writes rather than by hoping nothing goes wrong. (The trade-offs of the current single-file
approach, and an alternative that hardens it further, are discussed under
[Potential improvements](#potential-improvements).)

---

## How it works

### Side-by-side stereo as a single stream
The Arducam Camarray/stereo HAT hardware-syncs both sensors and multiplexes them into
**one** wide CSI frame (left + right side-by-side). Picamera2 therefore sees a single
camera, and we encode a single H.264 stream — no synchronization between two encoders
required. On startup the camera manager logs the libcamera enumeration and the advertised
`sensor_modes`, and **refuses to start** if more than one camera appears (the single-stream
assumption would otherwise silently capture one sensor). The combined resolution comes from
`frame_width`/`frame_height` in `config.py` (default `2028x1080`) or, preferably, an
exact advertised mode pinned via `sensor_mode_index` — see *Camera setup* below. That is the camera's
side; the recorder shrinks the picture to at most `1920x1080` for the encoder, with both eyes whole.

### Continuous recording (one-or-more files per session)
Recording writes a **continuous video file**, directly into the session directory on the
USB drive:

```
STEREOREC/20260530_213100/video.ts
```

* **One encoder runs for the whole recording run** — the stream is not broken into pieces
  on a timer, so no gaps are introduced while recording normally.
* **MPEG-TS** is the default container for crash resilience: a TS file truncated by a power
  cut is still largely playable up to the point of truncation. The container is configurable
  via `video_container` (`"ts"` default, or `"mp4"` using fragmented MP4 so a crash still
  leaves a mostly-playable file — see the Configuration section).
* **A slow drive doesn't stop the camera.** ffmpeg writes to a buffer in RAM and a separate thread
  copies it to the drive (`drive_writer.py`), so the drive can pause for up to `write_buffer_s`
  (90 s) without losing a frame. State and log writes have their own threads for the same reason.
* **A power cut costs about the last 30 s of video**, which is how long the kernel may hold data in
  RAM, plus whatever the buffer holds if the drive is stuck at that moment. Footage used to be forced
  out every 5 s, but on a slow drive that itself froze the picture for seconds at a time. A finished
  file is still flushed (`fsync`) right away.
* Progress and status are persisted to `state.json` (below) so a crash can be reconciled on
  the next boot.
* **A session can produce more than one video file.** If recording is safely stopped and
  later resumed *within the same boot* — a camera stall recovers, free space comes back
  above `min_free_mb`, or the CPU cools back out of the thermal danger zone (see
  [Thermal protection](#thermal-protection)) — the recorder starts a fresh, separately
  numbered file (`video.ts`, then `video_2.ts`, `video_3.ts`, ...) rather than trying to
  append to one that's already been finalized. Each file is independently playable, and
  none of them are ever overwritten, so this never costs completed footage; `state.json`
  lists every file produced during the session.

> An alternative recording model with a stronger "never lose completed footage" guarantee —
> and the trade-offs that come with it — is discussed under
> [Potential improvements](#potential-improvements).

### Session layout on the USB drive

```
STEREOREC/
└── 20260530_213100/            # session_id = boot timestamp
    ├── state.json              # persistent state for crash recovery
    ├── video.ts                # the session recording (video_2.ts, ... if resumed)
    └── logs/
        └── stereorec.log       # rotating (plus any flushed RAM fallback logs)
```

`state.json` (rewritten durably on every state transition, on `recording_active` changes,
and periodically while recording):
```json
{
  "session_id": "20260530_213100",
  "drive": "STEREOREC",
  "state": "RECORDING",
  "video_files": ["video.ts"],
  "current_video_file": "video.ts",
  "recording_active": true,
  "updated_at": "2026-05-30T21:45:03",
  "pid": 1234
}
```

### Crash recovery on boot
Every start uses a **new** `session_id` (boot timestamp) and never resumes into a previous
session folder. Before settling into `IDLE`, the orchestrator inspects past runs for
observability (`_check_previous_sessions` in `app.py`):

* A prior `state.json` showing `recording_active: true` is logged as a warning (the previous
  run ended while it was still recording), but it changes nothing — previous session
  directories and their files are left untouched.
* Because the video is written in a crash-resilient container, an unclean shutdown leaves at
  most the **tail** of the current (last) video file incomplete; every earlier file in the
  session, and everything written before the crash in the last one, remains playable.

### State machine
The six states (`stereorec/states.py`) and what each means:

| State | Meaning |
|---|---|
| `BOOTING` | Initial state; subsystems coming up. Left once boot completes. |
| `IDLE` | Healthy and ready, but not recording (on a network without a start command, videos being copied, or low space). |
| `RECORDING` | Camera streaming and the recorder is writing the session video file. |
| `RECOVERING` | A fault was detected (USB loss, stall, encoder fault) or recording is wanted but conditions aren't yet met; the orchestrator is retrying. |
| `ERROR` | Recovery attempts exhausted. The orchestrator still keeps self-healing so it can return to `RECORDING` if hardware recovers. After 5 failures in a row (starts that failed, or recordings that broke), it stays here between attempts until recording has run for 60 s without a problem. |
| `SHUTDOWN` | Terminal; graceful shutdown in progress. Reachable from any state. |

Transitions are **not** strictly linear. The allowed set (enforced by `transition_allowed`;
any other transition is rejected and logged) is:

```
BOOTING    → IDLE, RECORDING, RECOVERING, ERROR
IDLE       → RECORDING, RECOVERING, ERROR
RECORDING  → IDLE, RECOVERING, ERROR
RECOVERING → RECORDING, IDLE, ERROR
ERROR      → IDLE, RECOVERING, RECORDING
*          → SHUTDOWN        (always allowed)
self → self                  (always allowed, treated as a no-op)
```

All transitions are validated, logged, and thread-safe. Only the orchestrator thread
mutates state, so there is no silent drift. `state.json` is rewritten durably on every
transition, on `recording_active` changes, and periodically while recording.

### Threading model
There is exactly **one** thread that mutates the recording pipeline and state — the
orchestrator (`RecorderApp.run` in `app.py`). Every other thread only sets
thread-safe flags, which the orchestrator drains each tick. This is
the core invariant that prevents state drift.

| Thread (name) | Owner | Responsibility | How it talks to the orchestrator |
|---|---|---|---|
| main / orchestrator | `app.py` | the single tick loop: handles faults, drives state, pets the watchdog | — |
| `usb-poller` | `usb_manager.py` | every `usb_poll_interval_s`: finds USB drives, mounts unmounted ones, cleans up dead mounts | publishes a thread-safe, priority-ordered `{drive id: mount_path}` snapshot of writable drives; the orchestrator reads `mounts()` on its own thread and picks the drive |
| `frame-health` | `camera_manager.py` | a monitor that flags a stall if no frame arrives for `frame_stall_threshold_s` | `set_stall_callback` → sets `_stall_pending` flag |
| `recorder` | `recorder.py` | watches the recording: ffmpeg alive and producing, drive keeping up | `on_fault` callback → sets `_fault_pending` flag |

The camera's own `pre_callback` (run by Picamera2 inside libcamera's thread) also fires per
frame; it does nothing but update a timestamp for the frame-health monitor.

### The orchestrator tick
`_tick()` runs every `main_loop_interval_s` (0.5 s) and performs, in order:

1. `_handle_faults()` — atomically read+clear the `_stall_pending` / `_fault_pending` flags;
   if either is set, enter `RECOVERING` and tear down the pipeline.
2. `_drive_state()` — reconcile actual state toward intent: if USB is absent → safe-stop and
   `IDLE`/`RECOVERING`; if a session dir isn't built yet → build it; gate on free space;
   then `_ensure_recording()` or `_ensure_stopped()` depending on `_want_record` (see [When it records](#when-it-records)).
3. Pet the systemd watchdog (`WATCHDOG=1`), every tick and also between the slow steps of a
   stop or restart, so a slow but healthy recovery isn't killed. If any step above hangs, the
   pings stop and systemd restarts the process.

The whole body is wrapped so a tick exception is logged and the loop continues; a fatal
loop error transitions to `ERROR` and the process exits non-zero for systemd to restart.

### Recovery model
Worker threads (USB poller, frame-health monitor) never touch the pipeline directly;
they raise thread-safe flags. The orchestrator drains these each tick
and drives **actual** state toward the **intent** (`_want_record`) given current
conditions. On any fault:

| Fault | Detection | Action |
|---|---|---|
| USB removed | poller marks mount gone (write-probe also catches stale mounts) | safe-stop (finalizing the current file); continue on the backup drive in a **new** file if one is configured and present (see [Backup drive failover](#backup-drive-failover)), otherwise `RECOVERING` and auto-resume into a **new** video file on reinsert |
| Camera stall | frame-health monitor: no frame for `frame_stall_threshold_s` | log `Camera stall detected`, restart camera pipeline, resume into a new video file |
| Encoder/recorder fault | ffmpeg exits or stops producing, a write to the drive fails, or the buffer fills up | log `Recording fault (...)`, tear down + retry (bounded, then `ERROR` but keeps self-healing) |
| Process crash / power loss | systemd `Restart=always`; boot reconciliation | start a new session; every already-finalized file stays playable, at most the last one is truncated at the crash point |
| Process hang | systemd `WatchdogSec` (sd_notify pings stop) | systemd restarts the process; `stereorec-failure-report@.service` also fires (see [Diagnosing watchdog/crash restarts](#diagnosing-watchdogcrash-restarts)) |
| Low disk space | `shutil.disk_usage` gate vs `min_free_mb` | finalize the current file and fail over to the backup drive if it has room; otherwise refuse to start / stop recording (keeping every recorded file), notify `LOW_SPACE`, return to `IDLE` |
| Thermal danger zone | CPU temp ≥ `temp_danger_c` (see [Thermal protection](#thermal-protection)) | safely finalize the current file, `RECOVERING`, auto-resume into a new file once cooled below `temp_danger_c - temp_recovery_hysteresis_c` |

---

## Repository layout

```
stereorec/                       # /opt/stereorec on the Pi
├── stereorec/
│   ├── __init__.py          # package marker + __version__ + design-priority docstring
│   ├── __main__.py          # entry point: python -m stereorec
│   ├── app.py               # orchestrator: state machine, watchdog, recovery
│   ├── config.py            # all tunables (+ JSON/env overrides)
│   ├── states.py            # state machine + transition rules
│   ├── drive_writer.py      # RAM buffer between ffmpeg and the USB drive
│   ├── state_manager.py     # thread-safe persistent state.json
│   ├── usb_manager.py       # labelled-drive detection + hotplug polling
│   ├── camera_manager.py    # Picamera2 wrapper + frame-health monitor
│   ├── recorder.py          # continuous session video writer (multi-file-aware)
│   ├── audio.py             # USB mic detection + ALSA audio muxed into the recording
│   ├── thermal_manager.py   # CPU temperature monitor (warning/danger zones)
│   ├── network.py           # is the camera on a network?
│   ├── recording_switch.py  # recording on command, and the recorder's status
│   ├── recording_pause.py   # pauses the recorder while videos are copied
│   ├── releases.py          # checks the signature of a release
│   ├── preview.py           # small pictures for the live view, only on request
│   ├── live_view.py         # the live view page, a separate program
│   ├── led_manager.py       # NeoPixel status LEDs (state, and heat)
│   ├── led_control.py       # colors that the app tries on the LEDs, or has changed
│   ├── sd_notify.py         # systemd readiness + watchdog pings
│   ├── logging_setup.py     # rotating logs (USB + RAM fallback)
│   ├── tool_logs.py         # logging shared by the scripts in tools/
│   └── util.py              # durable/atomic filesystem primitives
├── tools/
│   ├── correct_aspect.py       # offline anamorphic aspect-ratio correction
│   ├── check_for_update.py     # signed release + restart, see Auto-updating over Ethernet
│   ├── make_release.py         # signs a release, on your own computer
│   ├── fan_test.py             # finds the PWM frequency and lowest speed of the enclosure fans
│   ├── update_button_watcher.py  # optional GPIO button -> on-demand update check
│   ├── log_failure_report.py   # crash diagnostics bundle, see Diagnosing watchdog/crash restarts
│   ├── check_service_health.py # periodic "is stereorec still running" check, see same section
│   ├── copy_videos.py          # answers the desktop app: start, stop, copy, delete
│   ├── device_commands.py      # and update, restart, switch off, logs, ...
│   ├── live_view_network.py    # Wi-Fi network, firewall and passwords for the live view
│   └── list_usb_drives.py      # lists USB drives + port ids in recording priority order
├── systemd/
│   ├── stereorec.service
│   ├── stereorec-update.service   # one-shot: runs check_for_update.py
│   ├── stereorec-update.timer     # triggers the above every few minutes
│   ├── stereorec-update-button.service  # optional: runs update_button_watcher.py
│   ├── stereorec-failure-report@.service  # started on a crash: runs log_failure_report.py
│   ├── stereorec-health-check.service     # one-shot: runs check_service_health.py
│   ├── stereorec-health-check.timer       # triggers the above every few minutes
│   ├── stereorec-live-view.service        # optional: Wi-Fi network and page, see Live view
│   └── journald-volatile.conf     # keeps the journal in RAM, see Reducing SD-card wear
├── tests/                   # run off the Pi, see Testing & fault-injection
├── .gitignore
├── release_signers          # public keys that may sign releases
├── config.example.json
├── requirements.txt
├── SupportedResolutions.txt # sensor modes this HAT reports
├── TODO.md                  # planned features and open checks
└── README_pi4.md
```

---

## First-time setup & camera bring-up

Do this once on a fresh Raspberry Pi OS install to confirm the hardware works **before**
deploying the service. Steps 1–2 overlap with the **Installation** section below — if you do
bring-up first you can skip re-installing those packages.

### 1. OS and Python version
* **Raspberry Pi OS Bookworm or Trixie, 64-bit** (either release works). Use the **system
  Python** that ships with the OS — **Python 3.11** on Bookworm, **Python 3.13** on Trixie.
  Do *not* install a separate Python interpreter: Picamera2/libcamera bindings are compiled
  against the system Python and won't be visible to an unrelated build. The code targets
  **Python ≥ 3.9** (uses `from __future__ import annotations` and PEP 585 generics), so both
  releases are fine.
  ```bash
  python3 --version          # 3.11.x on Bookworm, 3.13.x on Trixie
  sudo apt update && sudo apt full-upgrade -y && sudo reboot
  ```

### 2. System packages
```bash
sudo apt install -y python3-picamera2 ffmpeg python3-venv git
```
Picamera2 and libcamera **must** come from apt, never pip — they ship compiled bindings
matched to the system libcamera. (Package names are identical on Bookworm and Trixie.)

### 3. Arducam driver / device tree
The synchronized stereo HAT needs Arducam's Camarray driver plus a model-specific
`dtoverlay=imx477` and `camera_auto_detect=0` line in `/boot/firmware/config.txt` so both sensors are combined into one
side-by-side stream. Follow Arducam's install guide for your exact HAT, then reboot. Full
details and how to confirm the combiner is active are in
[Camera setup](#camera-setup-arducam-camarray--stereo-hat) below.

### 4. Verify the camera with libcamera tools (no Python)
```bash
# List cameras + sensor modes. For the stereo HAT you want exactly ONE camera.
rpicam-hello --list-cameras            # older OS: libcamera-hello --list-cameras

# 5-second preview — confirms frames actually flow:
rpicam-hello -t 5000

# Record a 5-second test clip and inspect the combined frame:
rpicam-vid -t 5000 --width 2028 --height 1520 -o /tmp/test.h264
ffprobe /tmp/test.h264
```
Play the clip: every frame should show **both** eyes, side by side and squeezed horizontally. If
it shows one camera's view, the combiner isn't active — fix that before continuing. The frame
size doesn't tell you: this HAT packs both eyes into a normal 4:3 mode (see
[Camera setup](#camera-setup-arducam-camarray--stereo-hat)).

### 5. Verify with Picamera2 (Python)
```bash
python3 - <<'PY'
from picamera2 import Picamera2
print("cameras:", [c.get("Model") for c in Picamera2.global_camera_info()])
p = Picamera2()
for i, m in enumerate(p.sensor_modes):
    print(i, m["size"], m.get("fps"), m.get("format"))
p.close()
PY
```
Copy the size you want into `frame_width`/`frame_height` (or set `sensor_mode_index`)
in config.json. You can also just run the app — it logs enumeration + `sensor_modes[i]` the
first time it opens the camera:
```bash
python3 -m stereorec        # watch the sensor_modes lines, then Ctrl-C
```

### 6. Project virtualenv
The recorder itself needs **no extra pip packages** — Picamera2 and ffmpeg come from apt. A
virtualenv still keeps any optional tooling (and the NeoPixel libraries below) isolated:
```bash
python3 -m venv --system-site-packages ~/stereorec-venv
source ~/stereorec-venv/bin/activate
```
`--system-site-packages` is **required** so the venv can still import the apt-installed
picamera2/libcamera. On recent Raspberry Pi OS (both Bookworm and Trixie) the system Python
is "externally managed" (PEP 668), so always install into a venv rather than system-wide.

Make sure your user can access the camera (Raspberry Pi OS usually adds the desktop user to
`video` automatically):
```bash
sudo usermod -aG video "$USER"     # then log out/in
```

### 7. (Optional) NeoPixel status LEDs — Raspberry Pi 4
> **The recorder drives these LEDs itself** (`stereorec/led_manager.py`), as a live status
> indicator, when `led_enabled: true` in config.json — see
> [Status LEDs](#7-optional-neopixel-status-leds--raspberry-pi-4) in the Configuration section. Do the wiring/bring-up bring-up
> below first, using the standalone `led_test.py` to confirm the wiring independently of the
> recorder, then move on to **7b** to verify the integrated indicator.

On the Pi 4 the standard Adafruit method works using the PCM hardware and DMA on **GPIO21**:
```bash
source ~/stereorec-venv/bin/activate
pip install adafruit-blinka adafruit-circuitpython-neopixel rpi_ws281x
sudo usermod -aG gpio "$USER"          # then log out/in
```
Wire the LED **DIN** to **GPIO21 (physical pin 40)**, share ground with the Pi, and power the
strip from a suitable **5V** supply (for anything beyond a few LEDs, level-shift the 3.3V data
line up to 5V). Test — the `rpi_ws281x` DMA backend **requires root**:
```python
# led_test.py
import board, neopixel
pixels = neopixel.NeoPixel(board.D21, 3, pixel_order=neopixel.GRB, auto_write=True)
pixels.fill((0, 40, 0))     # dim green
```
```bash
sudo ~/stereorec-venv/bin/python led_test.py
```
(`3` above matches the recorder's default `led_count`; use your actual strip length if
different.) Note: don't use GPIO12, 13, 18 or 19 for the LEDs. They share the PWM
hardware that the enclosure fans need (see `tools/fan_test.py`). An older build with the LEDs on GPIO18
keeps working without fans, as long as its `config.json` says `"led_gpio_pin": 18`.

### 7b. Verify the integrated status indicator
With the wiring confirmed above, enable it in the recorder itself:
```json
{ "led_enabled": true, "led_gpio_pin": 21, "led_count": 3 }
```
Then run the app **as root** (same requirement as `led_test.py`, and the default for the
systemd service — see [Installation](#installation-raspberry-pi-4-raspberry-pi-os-bookworm-or-trixie)):
```bash
sudo /opt/stereorec/venv/bin/python -m stereorec
```
Confirm the LEDs, all in the same color, follow the state machine live — blue during `BOOTING`, green in `IDLE`, red
once `RECORDING` starts, raspberry (purple-red) when recording on a backup drive after a
failover, yellow if forced into `RECOVERING` (e.g. pull the USB). **If recording shows
green and idle shows red**, the strip's color order doesn't match `led_pixel_order`: set
`"led_pixel_order": "RGB"` in config.json (the default `"GRB"` suits most WS2812 strips, but
not all). When the CPU gets hot, the second one turns amber. While it's too hot, all of them show amber instead and the second one blinks (see
[Thermal protection](#thermal-protection)). They should all go dark within `TimeoutStopSec` of
Ctrl-C/`SIGTERM` (the graceful shutdown blanks the strip while the Pi still has power).

---

## Installation (Raspberry Pi 4, Raspberry Pi OS Bookworm or Trixie)

```bash
# 1) System packages (Picamera2, ffmpeg, gpiozero come from apt, not pip; git to clone).
sudo apt update
sudo apt install -y python3-picamera2 ffmpeg python3-venv python3-gpiozero bluez git

# 2) Deploy the code -- a git clone, not a plain copy, so it can be updated later with
#    `git pull` (see Auto-updating over Ethernet below).
sudo git clone https://github.com/jeremyhubbard/stereorec.git /opt/stereorec
sudo cp /opt/stereorec/config.example.json /opt/stereorec/config.json   # then edit

# 3) Virtualenv that can still see the apt-installed picamera2/libcamera.
#    Also installs the NeoPixel LED packages (adafruit-blinka, neopixel, rpi_ws281x) --
#    only actually used if led_enabled: true in config.json.
sudo python3 -m venv --system-site-packages /opt/stereorec/venv
sudo /opt/stereorec/venv/bin/pip install -r requirements.txt

# 4) (Optional) Label the USB drive STEREOREC. Any USB drive works without a label, and
#    StereoRec mounts it itself (see Auto-mounting the USB and Backup drive failover). A
#    label makes that drive always the primary, whatever port it's in. Replaces only the
#    partition's existing label; no data is touched.
#    For FAT32:   sudo fatlabel /dev/sda1 STEREOREC
#    For exFAT:   sudo exfatlabel /dev/sda1 STEREOREC
#    For ext4:    sudo e2label  /dev/sda1 STEREOREC
#    (ext4 recommended. exFAT drives got corrupted repeatedly in testing, and FAT32 caps a
#     single file at 4 GB, which a long recording run will exceed.)

# 5) Install and enable the service. Point ExecStart at the venv python if using one:
#    edit systemd/stereorec.service -> ExecStart=/opt/stereorec/venv/bin/python -m stereorec
#    No User= is set, so it runs as root by default (needed for the NeoPixel DMA
#    backend and for camera/GPIO access); its RuntimeDirectory=stereorec line creates
#    /run/stereorec (tmpfs) automatically for the RAM fallback_log_dir default -- no
#    manual log-directory setup needed.
#    Also install the crash diagnostics companion (no `enable` needed --
#    stereorec.service starts it on demand when it fails; see
#    Diagnosing watchdog/crash restarts below):
sudo cp systemd/stereorec.service systemd/stereorec-failure-report@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stereorec
journalctl -u stereorec -f

#    Also enable the periodic "is it actually running" health check -- unlike the update
#    timer below, this is useful on every deployment, not just dev devices (see
#    Diagnosing watchdog/crash restarts):
sudo cp systemd/stereorec-health-check.service systemd/stereorec-health-check.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stereorec-health-check.timer

# 6) Set up the power button (recommended for an unattended/enclosed deployment) --
#    see "GPIO shutdown button" under Safe shutdown & power-down below.

# 7) (Development devices only -- see Auto-updating over Ethernet below) enable
#    periodic update checks, and optionally the on-demand GPIO button watcher:
sudo cp systemd/stereorec-update.service systemd/stereorec-update.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stereorec-update.timer
sudo cp systemd/stereorec-update-button.service /etc/systemd/system/   # optional
sudo systemctl enable --now stereorec-update-button.service            # optional
```

### Run on boot (final deployment)
For an unattended device, the app should start automatically on every power-up. This is
handled by **systemd** — the right tool for a headless, must-stay-running service: it starts
at boot, restarts on crash (`Restart=always`), pets the watchdog (`WatchdogSec=60`), and
logs to the journal.
(`rc.local`, `cron @reboot`, and desktop-autostart all lack restart supervision and/or need
a GUI session, so they are not used here.)

The unit ships ready for this: `WantedBy=multi-user.target` means it launches on a normal
headless boot once *enabled*. The one command that makes it boot-persistent is
`systemctl enable`:

```bash
sudo systemctl enable --now stereorec   # enable = start on every boot; --now also starts it now
```

Verify it survives a reboot:

```bash
systemctl is-enabled stereorec   # -> enabled
systemctl status stereorec       # -> active (running)
sudo reboot                      # then re-check status to confirm it came up unattended
```

Notes for the boot path:
* **No USB at boot is fine** — the app waits and starts on hotplug, so startup never depends on the
  drive being present.

### When it records
| | |
|---|---|
| **No network** (at the field) | Records by itself as soon as there's a USB drive. |
| **On a network** (at home) | Records only after a start command, normally from the desktop app. |

* **What counts as a network:** anything live plugged into the network port, or the Pi being on
  somebody else's Wi-Fi. Internet isn't needed. The [live view](#live-view-over-wi-fi)'s own Wi-Fi
  doesn't count.
* **Plugging in the cable stops a recording that started by itself,** after 5 seconds. A shorter
  contact doesn't.
* **Unplugging it starts one after a minute.** Switch the Pi off first if you don't want that. A
  recording that was started by command just goes on.
* **After power-up** it waits until 30 seconds after the start of Linux before it decides that there's
  no network, because a cable takes a moment to show.
* A recording started by command goes on after a crash or an update, but not after a restart of the Pi.
* Each recording that starts after a break gets its own session folder.

The same commands on the Pi itself:
```bash
sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/copy_videos.py start   # or: stop, status
```
With `"auto_start": false` it never records by itself, only by command.

### Running manually (development / first run)
```bash
cd /opt/stereorec
PYTHONPATH=/opt/stereorec /opt/stereorec/venv/bin/python -m stereorec
```

Without a network it starts recording by itself; on one it waits for the start command (see
[When it records](#when-it-records)). Set `STEREOREC_AUTOSTART=0` (or `"auto_start": false` in
config.json) to always wait.

When it should record and there's no drive yet, the app waits in `RECOVERING` and begins the
moment a USB drive is detected.

### Stopping the recorder without powering off the Pi
To end recording/the app while leaving the Pi itself running:

```bash
sudo systemctl stop stereorec
```
This sends the service `SIGTERM` — the same graceful path as a full shutdown (see below): the
current video file is finalized, the camera is closed, LEDs are blanked, and logs are flushed,
all without touching system power. `stop` alone doesn't affect autostart, so it will start
again on the next reboot; to also prevent that, use `sudo systemctl disable stereorec` (or
`disable --now` to stop *and* disable in one command). Bring it back with
`sudo systemctl start stereorec` (or `enable --now` to re-enable autostart and start it).

If you're running it manually in the foreground (`python -m stereorec` in a terminal) instead
of via systemd, `Ctrl-C` triggers the same graceful shutdown handler.

### Safe shutdown & power-down
Cutting power mid-write is what truncates the recording (and can leave the USB filesystem
dirty). To end the recording cleanly and halt **before** power is removed, trigger a normal
shutdown and let it finish.

**No app changes are needed.** A systemd shutdown sends the service `SIGTERM`
(`KillSignal=SIGTERM`, `KillMode=mixed`, `TimeoutStopSec=90` in the unit); the app's signal handler runs its
graceful `_shutdown()`, which finalizes the recording, closes the camera, and flushes logs,
after which the OS unmounts the USB. `sudo poweroff` already does exactly this — the button
below just makes it a one-press action in the field.

**GPIO shutdown button (built into Raspberry Pi OS) — the recommended way to power this
device on and off.** For an unattended/enclosed deployment with no keyboard or display, this
one device-tree line is the whole solution: no app code is needed, it gives both a clean
poweroff *and* power-on-from-halt from the same button, and it composes with everything above
since a clean poweroff is just a normal systemd shutdown (`stereorec` gets `SIGTERM` like any
other stop). Add one line to `/boot/firmware/config.txt` (on Bullseye it's `/boot/config.txt`):
```
dtoverlay=gpio-shutdown
```
* Wire a **momentary button** between **GPIO3 (pin 5)** and **GND (pin 6)**.
* Press → clean `poweroff` (service gets SIGTERM → recording finalized → USB unmounted → halt).
* The same GPIO3 button also **powers the Pi back on** from halt.
* Procedure: press → wait for the green **ACT LED to stop** (or ~15–20 s) → *then* cut power.
* GPIO3 is I²C1 SCL; if you use I²C, pick another pin with
  `dtoverlay=gpio-shutdown,gpio_pin=27` (only GPIO3 gives power-on-from-halt).

For **unattended / accidental** power loss (nobody to press the button), use a UPS or
supercapacitor HAT that raises a GPIO on input-power loss; a small listener runs
`sudo shutdown -h now` and the UPS holds power until the halt completes.

#### Blanking the NeoPixel LEDs on shutdown
The button triggers a normal systemd shutdown, so `stereorec`'s `SIGTERM` handler runs
**while the Pi still has power** — the window in which the strip can be sent an "all off"
frame. This is handled automatically: turning the LEDs off is the very last step of
`RecorderApp._shutdown()` (`stereorec/app.py`). The recording color stays on until then, so
**LEDs off means the recording is saved and the drives are unmounted**. Still wait for the
board's green LED to stop before cutting power. No separate `leds-off.service` or extra script
is needed.

> **Caveat:** this only helps while the Pi still has power (during the stop phase, before the
> halt / before you cut power). If power is yanked abruptly the LEDs simply lose their supply
> and go dark anyway — so blanking matters mainly when the LED 5V rail can outlive the Pi's
> control and would otherwise freeze on its last color.

### Disabling WiFi/Bluetooth to save power
StereoRec is a standalone, offline device — recording is written straight to the USB drive
and read back later by pulling the drive, and the systemd `sd_notify` socket used for
readiness/watchdog pings is local IPC, not network (see [Configuration](#configuration)) — so
neither radio is needed at runtime. Disabling both saves power, which matters most on
battery/UPS-backed deployments. Add to `/boot/firmware/config.txt` (on Bullseye,
`/boot/config.txt`) and reboot:

```
dtoverlay=disable-wifi
dtoverlay=disable-bt
```

This also rules out the [live view](#live-view-over-wi-fi), which needs the Wi-Fi.

This disables the radios at the hardware/driver level (more thorough than just stopping
services — it actually powers them down), and needs a reboot to take effect. Confirm with
`ip link` (no `wlan0`) and `hciconfig` or `bluetoothctl list` (no controller).

If you'd rather keep the radios available but idle most of the time instead of permanently
disabling them, `rfkill` is a lighter, no-reboot alternative that persists across reboots:
```bash
sudo rfkill block wifi
sudo rfkill block bluetooth
```

> Installation still installs `bluez` (the Bluetooth stack) via apt even though nothing in
> `stereorec/` uses it — harmless to leave installed alongside `disable-bt` (the package
> just has nothing to talk to), but it can be dropped from that `apt install` line too if
> Bluetooth is permanently off.

### Live view over Wi-Fi
Shows what the camera sees on a phone, without internet: the Pi makes its own Wi-Fi network
(`StereoRec`) with a page at `http://10.5.5.1`. A new picture appears about every 2 seconds.
Off by default.

* **When it's on:** from power-up until nobody has been connected for 10 minutes. The Wi-Fi
  then stays off until the Pi restarts.
* **Heat:** it has no limit of its own. The recorder's [thermal protection](#thermal-protection)
  still pauses recording at 80 °C, and the page has no new pictures until recording resumes.
* **Two passwords,** one for the Wi-Fi and one for the page. `setup` makes them up. They're stored
  only on the Pi, never in the repo. Phones can reach the page and nothing else on the Pi.
* **Picture upside down?** The "Flip 180°" button turns it, and the phone remembers that. It only
  changes the page, never the recording.
* **Pictures only while recording.** With the network cable plugged in, start a recording first.
* **Recording comes first.** The recorder copies a small picture only when an open page asks for
  one, and stops doing that if it ever takes too long. The page is a separate low-priority program.

> **While the live view is on, the Pi can't be on another Wi-Fi network,** and it can't be reached
> over Wi-Fi with SSH. Use the network cable.

**Setup**, over the network cable:
```bash
# 1) Remove dtoverlay=disable-wifi from /boot/firmware/config.txt if it's there, then reboot.
# 2) Packages, and your own country code (the Wi-Fi stays blocked until one is set):
sudo apt install -y network-manager nftables dnsmasq-base iw qrencode
sudo raspi-config nonint do_wifi_country US
# 3) Make the network and passwords. Shows them, with a QR code to join and one to open the page:
sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/live_view_network.py setup
# 4) Put "live_view_enabled": true in /opt/stereorec/config.json, then:
sudo cp /opt/stereorec/systemd/stereorec-live-view.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable stereorec-live-view.service
sudo reboot
```
To see the passwords again, run the tool with `show`. If you print the QR code for the Wi-Fi, keep
the page password off the camera.

**On the phone:** join the network, then open the page.
* **Android** asks whether to stay connected without internet: say yes. If the page doesn't load,
  turn off mobile data while watching.
* **iPhone** shows "No Internet Connection" but normally stays connected. It may switch to another
  network it knows.

**If something's wrong:**
```bash
journalctl -b -u stereorec-live-view       # why it didn't start, or why it turned off
grep -i "live view" stereorec.log          # pictures handed over, and the slowest copy
```

**Turning it off for good:** set `live_view_enabled` to `false`, run
`sudo systemctl disable --now stereorec-live-view.service`, and restart. The Wi-Fi stays off;
`sudo nmcli radio wifi on` turns it back on for other networks.

### Recording and copying from a computer
A desktop app (a separate project, SoccerVideoApp) starts and stops recordings over the network cable
and copies them. On the Pi, `tools/copy_videos.py` answers it over SSH:

* **Copying ends a recording.** The drives stay mounted and the state LED is green (`IDLE`). The next
  one needs a start command, or no network: then it starts by itself once copying is done, or 5
  minutes after the computer was last heard from.
* **Updates wait** until copying is done, because an update restarts the recorder.
* **Straight to the computer:** for testing, a recording can go to the app instead of the drives. No
  drive is needed. If anything goes wrong, or the computer or the network disappears for 20 seconds, it
  just stops and the computer keeps what it has. After a dropped network the recorder stays off, and doesn't
  start by itself, until it has seen a network again or the Pi restarts.
* **`ready`** answers whether everything is fine for a game: drives, microphone, power, temperature,
  software. It only looks, apart from a tiny file per drive to see if it can be written to, which it
  deletes again. The app adds a short recording straight to the computer.
* **`measure`** tells how the recording is doing right now: frames so far, video waiting for the drive,
  temperatures and power. The app's endurance test asks it every 15 seconds. It reads only what the
  recorder already knows, so it doesn't touch the drives.
* **`speed`** measures one USB drive for the app's drive test: 128 MB as fast as it can, then 30 seconds
  at the pace of a recording, to see how long the drive pauses. It deletes its test data again, and
  refuses while something is recorded or copied.
* **`colors`, `show-color` and `set-colors`** are for the app's color picker. A color that's tried shows
  on the LEDs themselves, for two minutes at most and never while recording. Saving changes only the LED colors
  in `config.json`, keeps the file as it was as `config.json.old`, and needs no restart.
* **Other commands:** `info`, `update` (now, instead of waiting for the timer), `restart`, `off`,
  `passwords` (of the live view) and `logs`. While it's recording, `update`, `restart` and `off` refuse.
* **Deleting needs a copy.** The tool deletes a recording only after comparing every video with the
  checksum of the computer's copy, and only while nothing is recorded. Nothing else it does changes a
  recording. The session's small log files stay.
* **The app's SSH key** can run this tool and nothing else. It needs `sudo` without a password, as on a
  standard Raspberry Pi OS; check with `sudo -n true`, which should print nothing.

### Auto-updating over Ethernet
> **Assumption this leans on: Ethernet is only ever connected to this device during
> development, never during an unattended field recording.** That's what makes it safe to
> treat "a newer release exists" as "safe to stop recording, update, and restart" without any
> live in-process pause/resume or way to defer an update mid-recording. If a deployment ever
> needs ethernet plugged in during real field recording, disable this first (see below) — the
> WiFi/Bluetooth radios being off doesn't help here, since this uses the wired interface.

`/opt/stereorec` is a git working tree (see Installation, step 2), so it can pick up new
[signed releases](#signed-releases) from its git remote. Commits without a release are ignored. `systemd/stereorec-update.timer` runs
`tools/check_for_update.py` every 5 minutes (`OnUnitActiveSec=5min`; negligible cost when
offline since the check just times out fast):

1. `git fetch` (15s timeout) — no network/unreachable just means "nothing to do."
2. Find the newest release **signed with a key from `release_signers`**, as that file is on the
   device now. Others are logged as `Refusing release ...` and ignored. Older than what's installed
   means already up to date.
3. Otherwise, **check the new commit while recording continues**. It's unpacked in RAM, then:
   it must be a fast-forward that doesn't touch files edited on the device, every Python file
   must compile, and systemd must accept any changed service files. If `requirements.txt`
   changed, `pip install` runs too. If anything fails, the error is logged and the recorder is
   never touched. The next check tries again.
4. Only then interrupt recording: `systemctl stop stereorec` (graceful — finalizes the file
   exactly like a manual stop), light the LEDs with `led_update_color` (cyan by default — see
   [Status LEDs](#configuration)), switch to the new commit, install changed service files, and
   start `stereorec` again. If it was recording, it goes on in a new session.
   * **If the new version doesn't start,** code and service files are rolled back and the old
     version is started. This catches a crash while the program is loading (a bad import, say),
     not one that comes later.
   * **A commit that fails at this stage is tried only once,** so it can't keep interrupting
     recordings. It's remembered in `/run/stereorec-update-failed` until you publish a newer release,
     delete that file, or reboot.
   * **The recorder is always started again**, even if stopping it timed out or a step crashed.
     A failed start is tried 3 times, then logged as `CRITICAL`.
   * It also compares `config.example.json`'s keys against your (gitignored, never-modified)
     `config.json` and logs a warning listing any new fields the example has that yours doesn't.

**Service files.** Files from `systemd/` that are already installed in `/etc/systemd/system/` are
kept up to date automatically. Even with no new commit, each check updates any that are behind,
without stopping the recorder (some `stereorec.service` settings then wait for its next restart).
Not touched:
* **Units you haven't installed.** New or optional ones still need the `cp` and `enable` commands
  from [Installation](#installation-raspberry-pi-4-raspberry-pi-os-bookworm-or-trixie).
* **Units you've edited by hand.** They're logged as `edited by hand` and left alone. Put your own
  settings in a drop-in instead (`sudo systemctl edit stereorec`), which survives updates.
* `journald-volatile.conf`, which is installed elsewhere.

Slow steps are logged with their elapsed time.

> **If the updater itself gets killed mid-run** (observed cause: `pip install` +
> `py_compile`'s own timeouts can sum to well over systemd's default oneshot timeout —
> `stereorec-update.service` sets `TimeoutStartSec=1200` to fix that directly), a SIGTERM
> handler still force-restarts `stereorec` and flushes whatever log was captured before exiting
> — so a kill during or after `stop` but before this script's own `start` no longer leaves the recorder
> stopped until a manual reboot. Look for a `CRITICAL` log line naming the phase it died in
> (`py_compile`, `pip install`, `stopping service`, `installing`, `restarting service`, ...) if this
> ever fires.

The updater's own logs never touch the SD card either: it writes to
`<fallback_log_dir>/stereorec-update.log` (RAM/tmpfs) and copies that file onto
`<mount>/STEREOREC/update_logs/stereorec-update.log` at the end of every run if the USB
drive is mounted (after an update it waits up to 30 s for the drive to come back) — same wear-reduction goal as
[Reducing SD-card wear](#reducing-sd-card-wear).

**On-demand check.** Instead of waiting up to 5 minutes, click **Update now** in the desktop app, or:
```bash
sudo systemctl start stereorec-update.service    # runs one check immediately
```
or wire an optional momentary button between **GPIO17 (physical pin 11)** and **GND**, and
enable `stereorec-update-button.service` (Installation step 7) — pressing it runs the same
on-demand check via `tools/update_button_watcher.py`. GPIO17 is free on this build (GPIO3 is
the shutdown button, GPIO21 is the LED data line); override the pin with
`STEREOREC_UPDATE_BUTTON_PIN` if it's needed for something else.

**Checking status:**
```bash
systemctl list-timers stereorec-update.timer   # last/next run
journalctl -u stereorec-update -e              # last check's log
git -C /opt/stereorec log -1 --oneline         # commit currently deployed
```

**Disabling for a field deployment** (in addition to simply not connecting ethernet):
```bash
sudo systemctl disable --now stereorec-update.timer
sudo systemctl disable --now stereorec-update-button.service   # if the button was enabled
```

### Signed releases
The updater runs new code as root, so it installs only releases signed with a key whose public half is
in `release_signers`. Someone who gets into the GitHub account can't make one. A release is a signed git
tag such as `v1.2.0`, so this works the same with any other git server.

**Once, on your own computer** (never on a camera):
```bash
python tools/make_release.py new-key main      # asks for a passphrase
python tools/make_release.py new-key backup    # in case the first one is lost
git add release_signers && git commit -m "Add the release keys"
```
The private keys are in `~/.ssh/stereorec_release_main` and `..._backup`. Move the backup key to a USB
stick somewhere safe. **If both are lost, cameras can only be updated by hand.**

**For every release,** commit, run the tests, then:
```bash
python tools/make_release.py 1.0.0             # asks for the passphrase, then shows the push command
```

* **The first time:** cameras with the older updater still install whatever is on `main`. That's how they
  get this check, so add the keys *before* pushing it. A camera without keys refuses every update, and
  then needs a `sudo git -C /opt/stereorec pull` by hand.
* **Changing keys:** a new key works from the release *after* the one that adds it, because a camera
  judges by the keys it has. Removing a key works the same way.
* **If a key is stolen,** remove it from `release_signers` and release that, signed with the other key.
* **Never move back:** a release has to build on the version that's installed. To undo one, `git revert`
  it and release that.
* **Not covered:** the packages that `pip` downloads when `requirements.txt` changes, and someone keeping
  new releases from arriving.

### Diagnosing watchdog/crash restarts
`stereorec.service` restarts on its own (`Restart=always`) after any non-clean stop, so a
watchdog timeout, an OOM kill, or an uncaught fatal exception never leaves the recorder down
-- but by the time you notice the gap in session folders, the process that could explain *why*
is already gone. `ExecStopPost=` in `stereorec.service` closes that gap: on any stop where
systemd's result isn't `success` -- **not** on a normal `systemctl stop`/SIGTERM shutdown, which
exits 0 -- it starts `stereorec-failure-report@<result>.service` in the background (so the restart
isn't delayed). (`OnFailure=` would be the obvious choice, but systemd 252 on Bookworm skips it
whenever `Restart=` is about to restart the service.) That unit
runs `tools/log_failure_report.py` to snapshot the evidence before it ages out of the
journal/kernel ring buffer:

* `Failure result:` at the top -- the authoritative answer (`watchdog`, `oom-kill`, `signal`,
  `exit-code`, ...).
* `systemctl show` for the unit -- restart count and timestamps. Its own `Result` may already say
  `success`, because the service has usually restarted by then.
* The last 200 `journalctl -u stereorec` lines -- both systemd's own lifecycle messages
  (e.g. `Watchdog timeout (limit 1min)!`) and the app's own log lines that made it to the
  journal (`StandardOutput=journal`), including the `camera_manager.py` breadcrumbs logged
  right before each call that's known to be able to hang instead of raising (querying camera
  info, constructing `Picamera2`, `configure()`, `start()`) -- the last one logged pinpoints
  where a hang actually happened.
* A `dmesg -T` tail, CPU temp/throttled flags, and `free -h` -- the same signals
  `_diagnostics_snapshot()` logs on a stall/fault, for the same reason: narrowing down
  thermal/under-voltage/OOM vs. a genuine driver-level hang.

Like the updater, it never touches the SD card: it writes to
`<fallback_log_dir>/stereorec-failure_<unit>_<timestamp>.log` (RAM/tmpfs) and copies that file
onto `<mount>/STEREOREC/failure_reports/` if the USB drive is mounted at the time. In a crash loop
it writes at most 3 reports per cause every 10 minutes, and RAM keeps only the newest 20.

If the failure result is `start-limit-hit`, the report leads with a loud banner calling that
out specifically: it's the one `Result` where `Restart=always` has stopped mattering. systemd
hit `StartLimitBurst` (too many failures in too short a window) and gave up on the unit entirely; it will sit stopped, LEDs dark,
until someone runs `systemctl reset-failed stereorec && systemctl start stereorec` (or reboots)
— unlike every other cause here, which self-heals. `stereorec.service` sets
`StartLimitIntervalSec=0` so this shouldn't happen: systemd keeps restarting it however often it
fails. Seeing it means the installed unit file is out of date (see *Service files* under
[Auto-updating over Ethernet](#auto-updating-over-ethernet)).

**Checking status:**
```bash
journalctl -u 'stereorec-failure-report@*' -e   # the report itself (also on the journal)
ls /run/stereorec/stereorec-failure_*.log       # or <USB>/STEREOREC/failure_reports/
```

**The gap failure reports don't cover:** one is written when the failure happens, and that's it. If nobody's
watching the journal right then — or the failure is a `start-limit-hit` that nothing auto-heals
— the recorder can sit down for a long time with only that one report to show for it.
`systemd/stereorec-health-check.timer` runs `tools/check_service_health.py` every 5 minutes
(`OnBootSec=3min`) to make that loud and repeating instead of a single easy-to-miss event: it
checks `systemctl show stereorec -p ActiveState,SubState,Result,InactiveEnterTimestamp,NRestarts`
and logs a `WARNING` (or `CRITICAL`, with the recovery command spelled out, for
`start-limit-hit` specifically) every single run stereorec isn't `active` — purely detection,
it never restarts anything itself. Like the others, it logs even on the healthy path (`INFO`,
not `DEBUG`) so an empty `stereorec-health.log` unambiguously means the checker itself never
ran, not "everything's fine" — the same ambiguity the updater's own no-op logging had.

```bash
journalctl -u stereorec-health-check -e            # last check's result
cat /run/stereorec/stereorec-health.log             # or <USB>/STEREOREC/health_logs/
```

### Camera setup (Arducam Camarray / stereo HAT)
This build assumes the HAT enumerates as a **single** camera producing one **combined
side-by-side** frame. The Camarray's on-board ArduChip must be told to *concatenate* both
sensors; without its driver/overlay it falls back to passing through a **single sensor**,
and `--list-cameras` will show stock single-sensor modes (for IMX477: `1332x990`,
`2028x1080`, `2028x1520`, `4056x2160`, `4056x3040`). That is the most common setup mistake.

```bash
# 1) Install Arducam's Camarray support for YOUR exact HAT per Arducam's current docs
#    (typically their install script). Then set the overlay in /boot/firmware/config.txt
#    (on a Pi 4 running Bullseye the file is /boot/config.txt):
#        camera_auto_detect=0
#        dtoverlay=imx477          # 12MP IMX477 stereo CamArray: the ArduChip presents
#                                  # BOTH sensors as ONE imx477 camera
#    Then reboot. (A different CamArray sensor needs a different overlay — check the docs.)

# 2) Confirm that ONE camera appears, and see its modes:
rpicam-hello --list-cameras        # (or libcamera-hello --list-cameras)
```

> The `imx477` / `camera_auto_detect=0` lines above are from Arducam's CamArray quick-start
> for the 12MP IMX477 synchronized stereo kit; confirm the exact overlay for your board in
> [Arducam's docs](https://docs.arducam.com/Raspberry-Pi-Camera/Multi-Camera-CamArray/quick-start/).

How to tell the combiner is active:
* `--list-cameras` shows exactly **one** camera.
* A test clip shows **both** eyes in every frame, side by side.
* The mode sizes don't settle it. This HAT reports the same sizes as a single IMX477 and
  squeezes both eyes into them (see *No automated aspect-ratio self-check* below).

Then:
* Set `frame_width`/`frame_height` to a **real advertised size**, or pin it
  with `sensor_mode_index` (read the indices from the `sensor_modes[i]` log lines).
* If `--list-cameras` shows **two** cameras instead of one combined stream, this
  single-stream build refuses to start (`expected_camera_count`) — that's the separate
  dual-camera hardware path and needs a different architecture.
* If your module ships a custom tuning JSON, point `tuning_file` at it.

**Getting each eye undistorted (aspect ratio).** Each eye occupies half the combined width
at full height, so the combined frame must be **twice a single eye's aspect ratio**:

```
combined_aspect = 2 × (eye_width / eye_height)
each eye = (combined_width / 2) × combined_height   ← must match the sensor's native shape
```

The IMX477 is a **4:3** sensor, so each eye stays correct only when the combined frame is
**8:3 (≈2.667:1)**. Choose a combined size whose half-width : height is 4:3:

| Combined | Per eye | Per-eye aspect | Result |
|---|---|---|---|
| `1920×720` | 960×720 | 4:3 | ✅ correct |
| `4056×1520` | 2028×1520 | 4:3 | ✅ correct (full readout) |
| `2560×720` | 1280×720 | 16:9 | ⚠️ each eye stretched/cropped |

If the halves look horizontally stretched or vertically squished, the combined aspect isn't
8:3 — e.g. `2560×720` is **32:9**, which gives 16:9 eyes. Whatever you pick **must
still be an advertised combined mode** (above); a non-advertised size makes libcamera
scale/crop and distort the split. The ArduChip's real output is authoritative: read
`sensor_modes[i]` and check `width/2 : height` — ≈4:3 means the eyes are geometric; 16:9 means
the combiner is cropping to widescreen by design.

**In practice, on this HAT the ArduChip reports combined frames anamorphically** — packed
into a standard single-sensor-shaped mode (e.g. `2028×1520`, itself 4:3) rather than a
visibly wide one; see the next section. The recorder makes no attempt to correct this live:
it only shrinks the frame to `1920×1080` for the encoder, and correction is a deliberate
**offline** step run afterward on the recorded file:

```bash
python3 tools/correct_aspect.py /media/pi/STEREOREC/<session>/video.ts
# a recording from before the recorder shrank the frame (its right eye is cut off):
python3 tools/correct_aspect.py <video> --squeeze 2
# or with an explicit target width:
python3 tools/correct_aspect.py <video> --target-width 4056
```

It stretches the frame's width via ffmpeg's `scale` filter (re-encoding, since the geometry
changes) to un-squeeze the two eyes back to their correct proportions. The default squeeze
factor (`2.1125`) is for the `2028×1080` mode recorded at `1920×1080`. Each eye is squeezed to half
its width, so the frame needs `2`, times `2028 / 1920` because the recorder shrank it. This was checked
on game footage from before the shrinking (2026-12-23): balls come out round at `2`, and egg-shaped at
the `2.665` used earlier. Videos corrected with the old factors (`2.665`, `2.815`) are a third too wide.
Recompute it for your own mode/HAT if different: the `2028×1520` mode is also recorded at
`1920×1080`, so by calculation it needs `1.5`. Doing this live isn't possible: the encoder takes at most 1920 columns.

> **No automated aspect-ratio self-check.** An earlier design of this recorder warned
> automatically when the captured frame looked "too narrow" to be a combined stereo pair,
> on the assumption that a genuine combined frame is always visibly wide. On this HAT that
> assumption doesn't hold: the ArduChip packs both eyes **anamorphically** into a standard
> single-sensor-shaped frame (see *Frame rate, resolution & bit depth* below and
> *Getting each eye undistorted* immediately below) — a perfectly valid combined capture can
> report a narrow, 4:3-looking size. Because a narrow frame is therefore not reliable
> evidence the combiner is inactive, the recorder does not attempt that check; confirm the
> combiner is active by cross-checking `sensor_modes[i]` against Arducam's documented modes
> for your exact HAT instead, and via the `rpicam-hello`/Picamera2 steps in *First-time setup*
> above.

### Frame rate, resolution & bit depth (>50 fps)
Frame rate is capped by the **sensor mode** (resolution × raw bit depth), not just the
`framerate` control. This HAT's `imx477` exposes three bit-depth families, each covering all
resolutions — max fps for each, from `rpicam-hello --list-cameras`:

| Resolution | 8-bit | 10-bit | 12-bit |
|---|---|---|---|
| `1332×990` (binned) | 147.9 | 120.5 | 101.7 |
| `2028×1080` | 92.3 | 74.7 | 62.8 |
| `2028×1520` | 66.4 | 53.8 | 45.2 |
| `4056×2160` | 24.3 | 19.6 | 16.4 |
| `4056×3040` (full) | 17.4 | 14.0 | 11.7 |

For a given resolution, **lower bit depth = higher fps**, so exceeding 50 fps means trading
down resolution *or* bit depth. At `2028×1520`, **10-bit reaches 53.8 fps** while **12-bit
tops out at 45.2 fps** — so 10-bit is what lets that resolution clear 50 fps (8-bit → 66.4).
`2028×1080` gives more headroom (10-bit → 74.7 fps), and `1332×990` runs 100+ fps at any depth.
The bit depth is the **raw sensor** readout; the recorded H.264 is 8-bit either way, so
dropping 12-bit → 10-bit to gain fps costs nothing in the final video's color.

The ArduChip delivers **both eyes packed into one of these standard 4:3 frames**, which you
reframe to the target stereo aspect (see *Getting each eye undistorted* above) downstream — so
these 4:3 modes *are* the combined stereo frames, not a single sensor.

**Selecting it.** Pin the exact mode and set `framerate`. The `sensor_modes` *index* (not the
`rpicam-hello` order) is what `config.py` wants — enumerate them in Python first (bring-up
step 5) to find the 10-bit `2028×1520` entry, then:
```json
{ "sensor_mode_index": <index of the 10-bit 2028×1520 mode>, "framerate": 50 }
```
Keep `framerate` at or below the mode's ceiling (≤~53 for 2028×1520 10-bit); higher requests
are clamped.

> **Pi 4 hardware encoder — measured.** The often-cited ~1080p ceiling is a throughput
> guideline, not a hard frame-size cap. Measured on this hardware (all comfortably on the
> **hardware** encoder):
>
> | Mode | ~Pixels/sec | h264 clock | CPU |
> |---|---|---|---|
> | `2028×1520` @ ~50 fps (10-bit) | ~166 MP/s | 312 MHz | ~20% |
> | `4056×3040` @ ~11.7 fps (12-bit) | ~144 MP/s | 500 MHz | ~10% |
>
> Since `4056×3040` is the **largest** sensor mode and it encodes in hardware, every
> resolution the camera offers is within the encoder's **frame-size** capability. The real
> ceiling is **throughput (resolution × fps)** plus clock headroom — note the clock already
> rose to 500 MHz at full resolution. The untested corner is **high-fps 8-bit** modes
> (`2028×1080` @ 92 fps, `2028×1520` @ 66 fps, `4056×3040` @ 17 fps ≈ 200–215 MP/s), ~25–30%
> more throughput than measured above — very likely fine, but spot-check those with the runtime
> probes below before assuming.
>
> Two limits move **downstream** of the encoder: **USB write throughput** must sustain the
> `bitrate` in real time, and a very large frame (e.g. `4056×3040`) is well beyond standard
> H.264 levels — the Pi will encode it, but many players/decoders won't open a frame that big,
> so verify your playback/merge chain.

### Testing frame sizes
**The Pi 4's H.264 encoder takes at most 1920 columns.** It doesn't refuse a wider frame: it drops
everything past column 1920. At `2028` wide that's the outer 108 columns of the right eye.

**Frames with more than 1088 rows are damaged** (measured at 1920 wide). The encoder accepts 1152 rows,
and even 1520 at level 5.1, without an error, but everything below about row 1100 comes out as garbage.
So `1920×1080` is the largest size that records both eyes whole. The recorder shrinks the picture of any
larger camera mode to that. The test below checks this by decoding every clip.

`tools/test_frame_size.py` records a short clip at several sizes that fit, with both eyes squeezed
in whole, reports what was really saved, and names the best one: the most of the scene, then the
most detail, at a steady 30 fps:
```bash
sudo systemctl stop stereorec
sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/test_frame_size.py
sudo systemctl start stereorec
```
It takes about 2 minutes and doesn't change `config.json`. The clips, stills and `report.txt` go to
`STEREOREC/frame_size_tests/<time>/` on the USB drive.

### Verifying the hardware encoder is being used
The encoded file **does not record** whether hardware or software H.264 was used, so you check
at **runtime, in a separate terminal (or SSH session), while a recording is active** — these
are live-state probes and read as "idle" when nothing is recording. (Running as the systemd
service, the recording is already going in the background, so one extra shell is enough;
running manually in the foreground, use a second terminal.)

```bash
# 1) H.264 hardware clock — non-zero while the HW encoder runs, 0 if it isn't (i.e. software).
vcgencmd measure_clock h264            # e.g. frequency(28)=333333000 (active) vs =0 (idle/SW)

# 2) Is the hardware encoder's V4L2 node open by the recorder?
v4l2-ctl --list-devices                # find "bcm2835-codec-encode" → usually /dev/video11
sudo fuser -v /dev/video11             # (or: sudo lsof /dev/video11) shows the holding PID

# 3) CPU load — HW encode = low CPU; software x264 pins a core near 100% (and may drop frames).
htop                                   # or: top -H
```

If, during an active recording, the h264 clock stays at 0, nothing holds `/dev/video11`, and a
core is maxed, you're on **software** encoding — drop to a smaller / lower-fps mode until the
hardware path engages. For reference, `2028×1520` 10-bit @ ~50 fps was measured here at
**~312 MHz h264 clock and ~20% CPU** — i.e. comfortably on the hardware encoder.

### Auto-mounting the USB
**No setup is needed.** StereoRec mounts USB drives itself (`auto_mount_usb`, on by
default). It runs as root, so it can. Any USB storage drive that nothing else has mounted is
mounted at `/media/stereorec/<port>` (for example `/media/stereorec/2-1`) and unmounted
cleanly when the service stops. A pulled drive's dead mount is cleaned up automatically, also if the
desktop made it, so the drive can be plugged back in. It never mounts the SD card, or the USB disk the OS boots
from.

Supported filesystems: exFAT, FAT32 (`vfat`), ext2/3/4, and NTFS (through the kernel's `ntfs3`
driver). On a disk with several partitions, the largest supported one is used. A drive that
fails to mount is logged once and not retried until it's unplugged.

**ext4 protection.** For ext2/3/4 drives that StereoRec mounts itself:
* **Mounted with `errors=remount-ro`.** If the kernel finds a filesystem error while
  recording, the drive stops accepting writes instead of carrying on into a damaged
  filesystem. The write check notices within one poll and recording fails over to the next
  drive. The drive isn't remounted until it's unplugged and plugged back in.
* **Checked with `e2fsck -p` only when it needs it.** A drive that was unmounted cleanly, or
  simply yanked, mounts immediately: the kernel replays the journal by itself. Only a drive
  whose filesystem is flagged with errors gets checked first. `dumpe2fs -h` reads that flag
  in under a second.
  * **No waiting on other drives.** The check runs in the background, so any other drive
    mounts and records in the meantime. Look for `flagged with filesystem errors -- checking
    it with e2fsck` in the log.
  * **Never cut short.** Stopping a repair halfway can leave the filesystem worse off. If the
    service is stopped during a check, it waits up to 15 s, then asks `e2fsck` to stop at a safe
    point; the drive is checked again next time. With
    only one drive, the LED stays yellow (not recording) until the check finishes. On a video
    drive that's usually well under a minute. During setup, a yellow LED that won't turn red is
    the cue to swap in another drive.
  * **Not mounted if unfixable.** If `e2fsck -p` finds errors it can't fix safely, the drive
    isn't mounted at all, so footage already on it isn't put at risk. The log names the drive
    and the command to repair it by hand (`sudo e2fsck -f /dev/sdX1`), which is best done
    after copying the footage off.
  * **Turning it off:** set `"fsck_before_mount": false`.

**One-time setup for ext4 drives: turn off periodic checks.** ext4 can be set to force a
full check every N mounts or every N days. The Pi has no battery-backed clock, so date-based
checks can fire at random. Recent `mkfs.ext4` turns both off, but drives formatted elsewhere
may still have them. Run this once per drive (unmounted):
```bash
sudo tune2fs -c 0 -i 0 /dev/sdX1
```

Drives that are already mounted are used where they are. That covers desktop auto-mount
(`/media/pi/...`) and fstab entries, and StereoRec doesn't check or remount those itself. An
fstab entry is still a valid alternative if you prefer one; `nofail` matters so a missing
drive never blocks boot:

```fstab
LABEL=STEREOREC  /media/pi/STEREOREC  exfat  defaults,nofail,uid=pi,gid=pi,x-systemd.automount  0  0
```
For an ext4 drive in fstab, use `ext4` with `defaults,nofail,noatime,errors=remount-ro,x-systemd.automount`,
and set the last field to `2` so the OS checks it at boot.

Labelled drives are also found by label under `/media/*`, `/mnt`, `/run/media/*`, or via
`/dev/disk/by-label/<label>` + `/proc/mounts`.

### Verifying the USB filesystem
Check what filesystem is actually on the drive (matters for the FAT32 4 GB limit and the
`fsync` durability assumption in [Operational notes](#operational-notes--limitations)):

```bash
lsblk -f                       # FSTYPE, LABEL, UUID for every partition
blkid /dev/sda1                # TYPE="exfat" LABEL="STEREOREC" UUID="..."
findmnt /media/pi/STEREOREC    # FSTYPE column once it's mounted
df -T /media/pi/STEREOREC      # -T prints the filesystem type
```

Check its health/integrity — **unmount first**, never `fsck` a mounted filesystem (stop the
service first too, since it holds the mount open while recording):

```bash
sudo systemctl stop stereorec
sudo umount /media/pi/STEREOREC
sudo fsck.exfat -n /dev/sda1   # exFAT, -n = dry-run/read-only check
sudo fsck.ext4  -n /dev/sda1   # ext4
sudo fsck.vfat  -n /dev/sda1   # FAT32
```

Drop `-n` (add `-y` for ext4/vfat) to actually repair rather than just report. `dmesg | tail`
after an unclean shutdown or a suspected bad unmount often shows kernel-level filesystem
errors even before you run `fsck`. Re-run `systemctl start stereorec` once you're done.

### Backup drive failover

Plug in two USB drives and the second one acts as a backup. Recording goes to the primary.
When the primary is removed, stops accepting writes, or drops below `min_free_mb`, the
recorder finalizes the current file and carries on on the next drive in a new file. Drives
are never written at the same time: each piece of footage exists on exactly one drive.

**Which drive is the primary.** Drives are ranked in this order:
1. A drive labelled `usb_label` (`STEREOREC`), then one labelled `backup_usb_label` if set.
   Labels are optional, but a labelled drive always outranks an unlabelled one.
2. Every other USB drive (`use_any_usb_drive`, on by default), ordered by **physical USB
   port**: ports listed in `usb_port_priority` first, then the rest by port number.

So without labels, the port decides. Pick a port for the primary and one for the backup,
then pin them. Plug a drive into each and run:
```bash
sudo STEREOREC_CONFIG=/opt/stereorec/config.json python3 /opt/stereorec/tools/list_usb_drives.py
```
It lists every drive with its `PORT`, in the order the recorder will use them. Put the two
port ids in config.json:
```json
{ "usb_port_priority": ["2-1", "2-2"] }
```
A port's id depends on whether the drive is USB 3 or USB 2: the same blue port is `2-1` for a
USB 3 drive but `1-1.x` for a USB 2 drive. Run the tool with the drives you'll actually use,
or list both ids.

**Labels instead of ports.** If you'd rather go by drive than by port, label them (same
commands as Installation step 4) and name the backup in config.json:
```bash
sudo exfatlabel /dev/sdb1 STEREOBAK      # or fatlabel / e2label, matching the filesystem
```
```json
{ "usb_label": "STEREOREC", "backup_usb_label": "STEREOBAK" }
```
To record **only** to labelled drives and ignore every other USB drive, set
`"use_any_usb_drive": false`.

**Don't give two drives the same label.** Both drives are still used, but the port decides
which one is the primary, and the log warns `2 drives are labelled STEREOREC`. The desktop
also mounts the second one as `/media/pi/STEREOREC1`. Give the backup its own label
(`STEREOBAK`). Before a fix on 2026-12-19, two same-label drives could hide one of them, so
failover had nowhere to go.

> **Any USB drive plugged in can be recorded to** while `use_any_usb_drive` is on. StereoRec
> never formats or deletes anything; it only adds a `STEREOREC/` folder. Even so, a personal
> drive left plugged in may end up holding footage.

**How it chooses a drive:**
* **The highest-ranked drive is preferred.** At every start or restart of recording, the
  primary is used if it's present, writable, and has at least `min_free_mb` free.
* **A healthy recording is never interrupted to change drives.** If the primary comes back
  while recording on the backup, recording stays on the backup. It moves back to the primary
  the next time recording stops and restarts for any reason (a stall, thermal stop, or the
  backup filling up).
* **When no drive has room**, recording stops and the app goes to `IDLE`, as with a single
  drive. When no drive is present, it waits in `RECOVERING`.

**What lands where.** Each drive gets its own `STEREOREC/<session_id>/` folder with its own
`state.json` and `logs/`. The `state.json` lists only the files on that drive, and names the
drive in `drive`: its label, or `<label or USB>@<port>:<filesystem UUID>` (for example
`USB@2-1:1A2B-3C4D`) for a drive without one of the configured labels. File numbers keep
counting up across both drives, so the order is
clear even when a session is split:
```
primary  STEREOREC/20260530_213100/video.ts, video_3.ts
backup   STEREOREC/20260530_213100/video_2.ts
```
The log follows the active drive. The log on each drive covers the time that drive was in use,
plus the RAM fallback log from before it was first used.

**Seeing it on the LED.** While recording on a backup drive, the LEDs show raspberry
(purple-red) instead of the usual red. They go back to red once recording returns to the drive
the session started on.

**Cost of a switch.** A switch is a normal stop and resume: the current file is finalized and
the camera reopens, so expect a gap of a few seconds, the same as unplugging a single drive.

**Power.** The Pi 4's USB ports share about 1.2 A. Two flash drives are fine. Two bus-powered
SSDs or hard drives need a powered USB hub.

The tools that copy their own logs to USB (`check_for_update.py`, `log_failure_report.py`,
`check_service_health.py`) use a labelled drive if one is mounted, otherwise the first drive
StereoRec mounted under `/media/stereorec/`.

### USB microphone audio

Plug a USB microphone into the Pi and its audio is recorded into the same `video.ts` as an
AAC track (`stereorec/audio.py`). Nothing to install: ALSA and ffmpeg are already on the
system, and the service runs as root, so it can open the device.

* **How it's wired.** The ffmpeg process that already muxes Picamera2's H.264 stream also
  reads the mic (`-f alsa`). Audio and video therefore land in one file with one wall-clock
  timebase, and there's no second pipeline to fail or keep in sync. Picamera2's built-in
  `FfmpegOutput(audio=True)` isn't used: it hard-codes PulseAudio, which a headless systemd
  service doesn't have.
* **Detection.** At the start of each recording run, the recorder looks in `/proc/asound` for
  the first `USB-Audio` card with a capture device and opens it as
  `plughw:CARD=<id>,DEV=<n>`. No mic means a video-only recording, as before. Set
  `audio_device` to pin a specific device, or `audio_enabled: false` to turn audio off.
* **Failure policy: video always wins.** If ffmpeg exits by itself while recording with audio
  (the mic was unplugged, the device is busy, or the format is unsupported), the recorder
  raises an `ffmpeg_exited` fault and normal recovery takes over. Audio is then **disabled for
  the rest of the session**, so the resumed file (`video_2.ts`, ...) is video-only. Restarting
  the service re-enables it. Look for `Recording audio from ...` / `Disabling audio ...` in
  `stereorec.log`.
* **A drive fault doesn't cost audio.** ffmpeg never writes to the drive itself, so if the drive is
  yanked or goes read-only, the recorder sees that separately (a `drive_write_failed` fault), and
  audio stays on for the file on the drive it fails over to.
* **Stop cost.** With audio on, a stop takes about 2 s longer. ffmpeg's live mic input never
  reaches end-of-file, so after the video drains, ffmpeg is sent SIGTERM; it still writes a
  clean file.
* **Clock corrections.** The Pi has no battery-backed clock, so it's wrong after power-up until the
  network corrects it. If that happens while recording with a microphone, the recorder continues in
  a new file (`video_2.ts`, ...), because ffmpeg can't keep sound and picture together across the
  step. About 7 s of footage is missing between the two files (measured 2026-12-22). That isn't counted as a failure. The log says `The system clock was
  corrected by ...`. Without a microphone the file simply continues, with the step taken out
  (`steady_timestamps` in `audio.py`). Forward steps under about 10 s then stay in as a short
  freeze, because they can't be told apart from a camera pause. The session folder keeps the name,
  and so the date, it got before the correction.
* **Sync.** Both streams are stamped with wall-clock time as ffmpeg receives them. Video
  arrives after the hardware encoder's latency, so audio may lead slightly. If ball kicks
  visibly lead or lag the sound, adjust `audio_sync_s` (negative = audio earlier).

Verify it on the Pi:

```bash
arecord -l                                            # mic should appear as a capture card
arecord -D plughw:CARD=Device,DEV=0 -f S16_LE -r 48000 -c 1 -d 5 /tmp/t.wav   # 5 s test
ffprobe -v error -show_entries stream=codec_type,codec_name,sample_rate \
  /media/pi/STEREOREC/<session>/video.ts              # expect a video AND an audio stream
```

(`Device` is the card id that `arecord -l` and `/proc/asound/cards` show; it varies by
microphone.)

---

## Post-processing

Each session recording is already a directly-playable file (or files — see *Continuous
recording* above) — there is no assembly step. Play or inspect them with any standard tool:

```bash
ffprobe /media/pi/STEREOREC/20260530_213100/video.ts   # container/stream info + duration
ffplay  /media/pi/STEREOREC/20260530_213100/video.ts   # quick playback check
```

If a particular player struggles with the MPEG-TS container, repackage to MP4 without
re-encoding (fast, lossless):

```bash
ffmpeg -i /media/pi/STEREOREC/20260530_213100/video.ts -c copy -fflags +genpts out.mp4
```

If the recording still looks anamorphically squeezed (see *Getting each eye undistorted* in
Camera setup below), run it through `tools/correct_aspect.py` to un-squeeze it:

```bash
python3 tools/correct_aspect.py /media/pi/STEREOREC/20260530_213100/video.ts
```

---

## Thermal protection
The recorder may run enclosed and in indirect sunlight, so `stereorec/thermal_manager.py`
polls the SoC temperature (`/sys/class/thermal/thermal_zone0/temp`) every
`temp_poll_interval_s` and tracks three zones:

| Zone | Trigger | Effect |
|---|---|---|
| `normal` | below `temp_warning_c` | none. |
| `warning` | ≥ `temp_warning_c` | the second LED shows the warning color, without blinking; recording is unaffected. |
| `danger` | ≥ `temp_danger_c` | the LEDs show the danger color and the second one blinks, **and** the current recording is safely finalized** (not discarded) and the orchestrator moves to `RECOVERING`. |

Recording auto-resumes into a **new** video file once the temperature drops back below
`temp_danger_c - temp_recovery_hysteresis_c` (the hysteresis gap prevents rapidly flapping
in and out of the danger zone right at the threshold). This is treated like the other
faults in the [Recovery model](#recovery-model) table — footage up to the safe-stop is never
lost, only the small window while the CPU is too hot to trust the encode is skipped.

If `led_enabled: true`, the second LED is amber in the warning zone, while the others go on showing the
recorder's state. All the LEDs show amber instead of the recorder's state for as long as it's in the
danger zone, and the second one blinks (see
[Status LEDs](#7-optional-neopixel-status-leds--raspberry-pi-4) / **7b**). A single LED shows no warning and doesn't blink. The
safe-stop behavior and logging apply regardless of whether LEDs are enabled at all.

The temperatures are logged every 10 minutes, and the highest ones when the recorder stops:

```bash
grep -i "temperatures" stereorec.log
```

`throttled=0x0` means the Pi hasn't slowed itself down or run short of power since it started. The
camera's temperature comes from the sensor itself and is left out if the camera board doesn't pass
it on.

Rated temperatures (check the data sheet of your exact parts):

| Part | Rated for | Notes |
|---|---|---|
| Raspberry Pi 4 | 0 to 50 °C air around it | The CPU itself may be hotter. It slows down from 80 °C. |
| IMX477 camera sensor | -20 to 75 °C, full picture quality up to 60 °C | Nothing found for Arducam's board. |
| WS2812B LEDs | up to 65, 80 or 85 °C, depending on the version | |

Tune `temp_warning_c` / `temp_danger_c` / `temp_recovery_hysteresis_c` / `temp_poll_interval_s`
in `config.json` — see [Configuration](#configuration) below. On a dev machine with no
readable thermal zone, the monitor logs one warning and reports `normal` permanently rather
than failing.

---

## Configuration

Defaults live in the `Config` dataclass in `stereorec/config.py`. `Config.load()` applies
overrides in this order (later wins):

1. **Defaults** baked into the dataclass.
2. **JSON file** pointed to by `STEREOREC_CONFIG` (see `config.example.json`). Any key that
   matches a dataclass field is applied. A value of the wrong type or out of range is skipped
   and that field keeps its default; unknown keys are ignored. A file that isn't valid JSON is
   ignored entirely. Every problem is logged at startup as `Config: ...` in `stereorec.log` —
   config can never crash startup. To check a file by hand:
   `python3 -m json.tool /opt/stereorec/config.json`.
3. **Per-field env vars** (string-typed): `STEREOREC_USB_LABEL`,
   `STEREOREC_BACKUP_USB_LABEL` (empty turns failover off), `STEREOREC_LOG_LEVEL`,
   and the booleans `STEREOREC_AUTOSTART`, `STEREOREC_AUDIO` and `STEREOREC_ANY_USB_DRIVE`
   (`1`/`true`/`yes`/`on`).

#### Full field reference (default in parentheses)

**Storage / USB**
| Field | Default | Purpose |
|---|---|---|
| `usb_label` | `"STEREOREC"` | Filesystem label of the primary drive. |
| `backup_usb_label` | `null` | Filesystem label of an optional backup drive (e.g. `"STEREOBAK"`), ranked right after `usb_label`. Must differ from `usb_label`. See [Backup drive failover](#backup-drive-failover). |
| `use_any_usb_drive` | `true` | Also record to USB drives without one of the labels above, ranked after labelled drives by USB port. `false` = labelled drives only. |
| `auto_mount_usb` | `true` | Mount USB drives that nothing else has mounted (needed on a headless Pi); unmounted on shutdown. |
| `auto_mount_dir` | `"/media/stereorec"` | Where auto-mounted drives go, one folder per port. Never put this under `/run/stereorec`: systemd manages that folder and may delete it when the service stops. |
| `fsck_before_mount` | `true` | Before auto-mounting an ext2/3/4 drive flagged with filesystem errors, run `e2fsck -p` in the background; skip the drive if errors remain. Unflagged drives mount immediately. See [Auto-mounting the USB](#auto-mounting-the-usb). |
| `usb_port_priority` | `[]` | USB port ids in priority order, e.g. `["2-1", "2-2"]` (find them with `tools/list_usb_drives.py`). Unlisted ports follow in port-number order. |
| `mount_roots` | `("/media","/mnt","/run/media")` | Roots scanned to resolve the labelled mount. |
| `min_free_mb` | `1024` | Refuse to start / stop recording below this free space. |
| `low_space_warn_mb` | `2048` | Emit `LOW_SPACE` below this free space. |
| `usb_poll_interval_s` | `2.0` | Hotplug poll interval. |

**Camera / encoder**
| Field | Default | Purpose |
|---|---|---|
| `frame_width` / `frame_height` | `2028` / `1080` | Combined size the camera delivers. Recorded at `1920×1080` at most. Should match a real advertised sensor mode (on this HAT, typically one of the anamorphic 4:3 modes — see *Camera setup*). |
| `framerate` | `30` | **No effect yet:** it isn't passed to the camera, so recording is always 30 fps. |
| `bitrate` | `12000000` | H.264 target bitrate (bits/sec). |
| `keyframe_interval_frames` | `30` | Encoder `iperiod`; one IDR/sec keeps the stream seekable. |
| `camera_num` | `0` | libcamera camera index to open. |
| `expected_camera_count` | `1` | Refuse to start unless libcamera reports exactly this many cameras. |
| `tuning_file` | `null` | Optional Arducam libcamera tuning JSON (abs path or resolvable name). |
| `sensor_mode_index` | `null` | Record at the size of this entry in `picam2.sensor_modes` (its bit depth isn't applied yet); `null` = use `frame_width`/`frame_height`. |

**Video output**
| Field | Default | Purpose |
|---|---|---|
| `video_container` | `"ts"` | `"ts"` (MPEG-TS, crash-resilient) or `"mp4"` (fragmented MP4 via `-movflags frag_keyframe+empty_moov`, so a crash still leaves a mostly-playable file). |
| `video_filename_prefix` | `"video"` | Base filename; `<prefix>.<ext>`, then `<prefix>_2.<ext>`, `<prefix>_3.<ext>`, ... on each resume within a session. |
| `write_buffer_s` | `90` | Seconds of footage to hold in RAM while the USB drive isn't accepting data (about 1.7 MB per second at the default bitrate; never more than half the free RAM). |

**Audio** (see [USB microphone audio](#usb-microphone-audio))
| Field | Default | Purpose |
|---|---|---|
| `audio_enabled` | `true` | Record a USB microphone's audio into the video file when one is plugged in. With no mic present it's a no-op. Env override: `STEREOREC_AUDIO`. |
| `audio_device` | `null` | ALSA capture device. `null` = auto-detect the first USB microphone; otherwise used verbatim, e.g. `"plughw:CARD=Device,DEV=0"`. |
| `audio_samplerate` | `48000` | Capture sample rate (Hz). `plughw` resamples if the mic doesn't support it natively. |
| `audio_channels` | `1` | Capture channels (most USB mics are mono). |
| `audio_codec` | `"aac"` | ffmpeg audio encoder. |
| `audio_bitrate` | `128000` | Audio bitrate (bits/sec). |
| `audio_sync_s` | `0.0` | Seconds added to audio timestamps (ffmpeg `-itsoffset`). Negative = audio earlier. Tune if sound visibly leads or lags the picture. |

**Health / recovery**
| Field | Default | Purpose |
|---|---|---|
| `frame_stall_threshold_s` | `4.0` | No frame for this long → camera stall. |
| `frame_monitor_interval_s` | `1.0` | Frame-health monitor poll interval. |
| `max_camera_restart_attempts` | `5` | Failures in a row (failed starts, stalls, recording faults) before `ERROR`. The count resets once recording has run for 60 s. |
| `recovery_retry_interval_s` | `3.0` | Minimum spacing between recovery attempts. |

**Thermal** (see [Thermal protection](#thermal-protection))
| Field | Default | Purpose |
|---|---|---|
| `temp_warning_c` | `70.0` | ≥ this → warning zone (second LED amber). |
| `temp_danger_c` | `80.0` | ≥ this → danger zone: amber LEDs **and** safe-stop recording. |
| `temp_recovery_hysteresis_c` | `5.0` | Must drop below `temp_danger_c - hysteresis` before auto-resuming, to avoid flapping. |
| `temp_poll_interval_s` | `5.0` | Thermal monitor poll interval. |

**Status LEDs** (see [NeoPixel status LEDs](#7-optional-neopixel-status-leds--raspberry-pi-4))
| Field | Default | Purpose |
|---|---|---|
| `led_enabled` | `false` | Drive the NeoPixel strip as a live status indicator. |
| `led_gpio_pin` | `21` | BCM GPIO pin (`board.D<pin>`). Not 12, 13, 18 or 19 if there are fans. |
| `led_count` | `3` | How many LEDs. They all show the same, except the second one when it's hot: amber in the warning zone, blinking in the danger zone. |
| `led_brightness` | `0.2` | 0–1 brightness scale. |
| `led_pixel_order` | `"GRB"` | Matches the wiring test's `led_test.py`. |
| `led_state_colors` | see `config.py` | `{state_name: (r,g,b)}` — defaults: `BOOTING` blue, `IDLE` green, `RECORDING` red, `RECORDING_BACKUP` raspberry `(60,0,5)`, `RECOVERING` yellow, `ERROR` magenta, `SHUTDOWN` off. `RECORDING_BACKUP` shows while recording on a drive other than the one this session first recorded to, i.e. after a [failover](#backup-drive-failover); it's back to plain red once recording returns to that drive. Overriding this field replaces the whole map. A missing state shows as off, except `RECORDING_BACKUP`: that's then as bright as your `RECORDING` color, with the least blue the LED can show. |
| `led_thermal_colors` | see `config.py` | `{"warning"/"danger": (r,g,b)}` — defaults: both amber `(60,40,0)`. `"warning"` is for the second LED, `"danger"` for all of them. `"normal"` from older versions is ignored. |
| `led_update_color` | `(0,60,60)` cyan | Color shown by `tools/check_for_update.py` while an update is in progress — see [Auto-updating over Ethernet](#auto-updating-over-ethernet). |

**Live view** (see [Live view over Wi-Fi](#live-view-over-wi-fi))
| Field | Default | Purpose |
|---|---|---|
| `live_view_enabled` | `false` | Let the live view run. Also needs its service. |
| `live_view_idle_minutes` | `10` | Turn it off, until the Pi restarts, after this long with nobody connected. |

**Loop / logging / misc**
| Field | Default | Purpose |
|---|---|---|
| `main_loop_interval_s` | `0.5` | Orchestrator tick period. |
| `log_filename` | `"stereorec.log"` | Log file name (USB + fallback). |
| `log_max_bytes` | `5242880` | Rotating handler size cap. |
| `log_backup_count` | `5` | Rotating backups kept. |
| `log_level` | `"INFO"` | Root logger level. |
| `fallback_log_dir` | `"/run/stereorec"` | RAM (tmpfs) dir used before/without USB — see [Reducing SD-card wear](#reducing-sd-card-wear). |
| `disable_fallback_log` | `false` | Skip the fallback handler entirely (console/journald + USB only). |
| `detach_fallback_when_usb_present` | `true` | Detach the RAM fallback handler once the USB log attaches; reattach on removal. |
| `session_dirname_format` | `"%Y%m%d_%H%M%S"` | `strftime` for `session_id`. |
| `auto_start` | `true` | Record by itself when there's no network and a drive is ready. See [When it records](#when-it-records). |

---

## Testing & fault-injection

### On the Pi: test the real hardware
One command tests the USB drives, the frame sizes and a real recording on each drive, and saves a
report. Name the drives by label; the test stops right away if one is missing:
```bash
sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/hardware_test.py --drives STEREOBAK STEREOREC1
```
It takes about 12 minutes for two drives, stops the recorder while it runs, and starts it again at the
end. `config.json` isn't changed. Keep the camera still and pointed at something detailed. Results go
to `STEREOREC/hardware_tests/<time>/` on the first drive you name. Without `--drives`, every USB drive
gets the speed test, but only the recorder's usual drive gets a real recording.

You can exercise most logic on a dev machine (Picamera2 absent → those subsystems
degrade gracefully and log warnings) but full recording requires the Pi + cameras.

With the network cable plugged in, start a recording first (see [When it records](#when-it-records)).

### 0. Quick import / syntax check (any machine)
```bash
python3 -m py_compile stereorec/*.py tools/*.py
python3 -m unittest discover -s tests     # recovery logic, against fake hardware
```

### 1. USB removal / reinsertion
* **Physical:** while `RECORDING`, pull the thumb drive.
  Expect within a few seconds: log `USB drive ... removed or not writable`, the recorder
  safe-stops, state → `RECOVERING`. Reinsert → state resumes `RECORDING` into a **new**
  video file. Verify the file written before removal is intact and plays up to the removal
  point, and that `state.json`'s `video_files` lists both.
* **Simulated (no drive):** use a RAM disk and toggle it. It has to be a real mount; a plain
  folder is ignored on purpose, so recordings can't land on the SD card by mistake.
  ```bash
  sudo mkdir -p /mnt/STEREOREC && sudo mount -t tmpfs -o size=1500M tmpfs /mnt/STEREOREC
  sudo STEREOREC_CONFIG=./config.json venv/bin/python -m stereorec   # service stopped first
  # In another shell:
  sudo mount -o remount,ro /mnt/STEREOREC   # detected as removed (write-probe fails)
  sudo mount -o remount,rw /mnt/STEREOREC   # detected as reinserted
  ```

### 2. Camera stall / failure
* **Stall (silent):** simulate frames stopping. Easiest is to lower the threshold and
  briefly starve the pipeline, or temporarily monkeypatch the frame callback. A clean way
  is to add a hidden test hook, but you can also unplug/disable the camera:
  ```bash
  # Disable the camera at runtime to force stall detection:
  sudo modprobe -r <camera_module>     # or physically disconnect the CSI cable
  ```
  Expect: `Camera stall detected` logged after `frame_stall_threshold_s`, state →
  `RECOVERING`, pipeline restart attempts. Re-enable → recording resumes.
* **Encoder failure:** set an absurd resolution/bitrate the encoder rejects, or revoke
  write perms on the session dir mid-recording; the recorder logs
  `Failed to start recording` or `Recording fault (...)`, and the orchestrator retries.

### 3. Process crash / power-loss recovery
* **Crash:** kill the process hard while recording:
  ```bash
  sudo systemctl kill -s SIGKILL stereorec      # or: kill -9 <pid>
  ```
  systemd (`Restart=always`) restarts it. On boot a **new** session starts; the previous
  session's file is left in place and remains playable up to the crash point.
* **Power loss:** pull power mid-recording. After reboot, confirm the prior session's file
  is playable up to the truncation point.
* **Hang (watchdog):** simulate a hang to prove `WatchdogSec` works:
  ```bash
  sudo systemctl kill -s SIGSTOP stereorec      # freeze the process
  # Within WatchdogSec (60s) systemd should kill + restart it.
  journalctl -u stereorec -e
  ```
  Also confirm `stereorec-failure-report@watchdog.service` ran and its report says
  `Failure result: watchdog` -- see [Diagnosing watchdog/crash restarts](#diagnosing-watchdogcrash-restarts):
  ```bash
  journalctl -u 'stereorec-failure-report@*' -e
  ```

### 4. Low disk space
* **Real:** fill the drive until free space < `min_free_mb`.
* **Simulated with a small loopback "USB":**
  ```bash
  # Create a 64 MB exFAT image labelled STEREOREC and mount it.
  dd if=/dev/zero of=/tmp/usb.img bs=1M count=64
  mkfs.exfat -n STEREOREC /tmp/usb.img
  sudo mkdir -p /mnt/STEREOREC
  sudo mount -o loop,uid=$(id -u),gid=$(id -g) /tmp/usb.img /mnt/STEREOREC
  # Set mount_roots=["/mnt"] and min_free_mb high (e.g. 60) to trigger LOW_SPACE/refusal.
  ```
  Expect: recording refused or stopped with `LOW_SPACE`, state returns to `IDLE`; the
  recorded file remains safe.

### 5. Thermal danger simulation
* Temporarily lower `temp_warning_c` / `temp_danger_c` (e.g. to a few degrees below the
  current idle CPU temp) in `config.json` and restart. Expect: the LEDs (if
  `led_enabled`) show the second one amber in the warning zone, then all amber with the second one blinking, a log line noting the danger zone, the
  current recording safely finalized (not discarded), state → `RECOVERING`. Restore the
  normal thresholds (or let the CPU cool) and confirm recording resumes into a new video
  file once back below `temp_danger_c - temp_recovery_hysteresis_c`.
* Real thermal stress (e.g. `stress-ng --cpu 4`) exercises the same path end-to-end if you'd
  rather not touch the thresholds.

### 6. Auto-update (dev machines with ethernet only)
* **Happy path:** [release](#signed-releases) a trivial commit (e.g. a comment change), then
  `sudo systemctl start stereorec-update.service` for an immediate check (or wait for the
  timer). Expect: the LEDs turn the `led_update_color` cyan, `journalctl -u stereorec-update
  -f` shows the update found → service stopped → started → `Update applied successfully`, `stereorec` restarts into
  a new session, and `git -C /opt/stereorec log -1` shows the new commit.
* **Signature:** push a tag that isn't signed (`git tag v99.0.0`, then push it) and trigger a check.
  Expect: `Refusing release v99.0.0: it isn't signed`, and the recorder keeps running. Delete the tag again:
  `git push origin :v99.0.0` and `git tag -d v99.0.0`.
* **Rollback:** release a commit with a deliberate syntax error, trigger a check the same way.
  Expect: `py_compile failed`, then `recording was not interrupted`, and the recorder keeps
  running the old commit. For the rollback itself, release a commit that compiles but can't start
  (e.g. `import nonexistent` at the top of `stereorec/app.py`). Expect: `The new version doesn't
  start`, a rollback (`git -C /opt/stereorec log -1` shows the *old* commit), recording again on
  the old version, and `Not updating to ...` on later checks instead of another interruption.
* **Button (if wired):** press the GPIO17 button and confirm the same check runs immediately
  (`journalctl -u stereorec-update -f`), and that a second press while one is already running
  doesn't start an overlapping run (`systemctl status stereorec-update.service` shows only one
  active invocation).

### 7. Dropped frames
Count the frames in a recording and divide by its duration. The result should be very close to 30:
```bash
ffprobe -v error -select_streams v:0 -count_packets \
  -show_entries stream=nb_read_packets:format=duration -of default=nw=1 video.ts
```
If it's clearly lower, find out whether the USB drive is the limit: record for a minute to a RAM
disk (the *Simulated* setup in test 1, with `"use_any_usb_drive": false` and no labelled drive
plugged in) and compare.
* **Fine in RAM, drops on the drive:** the drive can't keep up. Use a faster one or lower `bitrate`.
* **Drops in both:** the camera or encoder is the limit. Use a smaller frame size, and check
  `vcgencmd measure_clock h264` and `htop` while it records.

### Verifying the recording
```bash
ffprobe /media/pi/STEREOREC/<session>/video.ts     # container/stream info + duration
ffplay  /media/pi/STEREOREC/<session>/video.ts     # quick playback check
ls -la  /media/pi/STEREOREC/<session>/             # session dir contents (video.ts, video_2.ts, ...)
cat     /media/pi/STEREOREC/<session>/state.json   # video_files should match what's on disk
```

---

## Reducing SD-card wear

Maintaining the SD card's long-term health is a priority for an unattended deployment, so the
recorder never writes its steady-state logs there. The recorder never writes **video,
`state.json`, or (in steady state) logs** to the SD card — those all go to the USB drive, or,
before/without a USB drive, to RAM.

`stereorec/logging_setup.py` implements three levers, all on by default:
1. **`fallback_log_dir` defaults to `/run/stereorec`** — a tmpfs (RAM-backed) directory, not
   the SD card. The systemd unit's `RuntimeDirectory=stereorec` creates it automatically,
   and `RuntimeDirectoryPreserve=yes` keeps its contents when the service stops or restarts
   (they're still lost on reboot).
2. **`detach_fallback_when_usb_present: true`** (default) — once the USB log attaches
   (`attach_usb_log`), the RAM fallback handler is detached, so steady-state recording writes
   logs only to the USB drive; `detach_usb_log` reattaches the RAM fallback when the USB goes
   away, so logging continues uninterrupted.
3. **`disable_fallback_log: true`** disables the fallback handler entirely (console/journald +
   USB only), for anyone who wants to opt out of the RAM fallback altogether.

Because the RAM fallback is volatile (cleared on reboot/power loss), `attach_usb_log` also
calls `flush_fallback_to_usb`, which copies any log files still sitting in `fallback_log_dir`
onto the USB drive (as `<session>/logs/stereorec.fallback*`) as soon as it mounts — so
whatever accumulated in RAM before the drive was available (typically just the boot window)
is preserved rather than lost to the next power cycle.

journald (`StandardError=journal`) is a separate potential SD writer if persistent journaling
is enabled system-wide. `systemd/journald-volatile.conf` keeps it RAM-only instead:
```bash
sudo cp systemd/journald-volatile.conf /etc/systemd/journald.conf.d/journald-volatile.conf
sudo systemctl restart systemd-journald
```
Confirm with `ls -ld /var/log/journal` (should not exist) or `journalctl --disk-usage`. Like
the RAM fallback log, this is volatile -- journal contents are cleared on every reboot/power
loss, which is exactly the tradeoff being made to keep it off the SD card.

**Resulting behavior:** once a USB drive mounts, no log writes hit the SD card at all.
The SD is touched only during the boot window before the USB mounts (and while it's absent),
and even then the writes land on tmpfs (RAM), not flash — `disable_fallback_log: true` removes
even that.

---

## Potential improvements

> **Status: design discussion — nothing changed in code.** These are directions to
> investigate **if you are seeing missing chunks of footage or corrupted video**, especially
> at regular intervals. They revisit the recording model; read alongside
> [Continuous recording](#continuous-recording-one-or-more-files-per-session).

### Segmented recording as a reliability upgrade
The current build records **one continuous file per session**. An alternative is to split
recording into many fixed-length (e.g. 60-second) **independently-playable MPEG-TS segments**:

```
segment_000001.ts
segment_000002.ts
segment_000003.ts
```

Each segment would be encoded by a fresh encoder (starting on a keyframe/IDR), written to a
`*.part` temp file, and only **atomically renamed** to its final `segment_NNNNNN.ts` name once
complete (with `fsync(file)` → `rename()` → `fsync(dir)` for durability), then appended to a
`manifest.json`. The payoff is a stronger guarantee: a crash / USB pull / encoder fault could
only ever lose the *current* `.part` segment — every previously completed segment is already
durable and never overwritten.

### The costs that guarantee brings
That reliability is not free, and its mechanics can *look exactly like* the corruption /
missing-footage problems you may be chasing:

1. **A gap at every segment boundary.** A fresh encoder per segment means `stop_encoder()` at
   the end of one segment and `start_encoder()` for the next. Frames that arrive in the short
   window between those two calls are **not written to any file** — a small dropout every
   `segment_seconds`. The Pi 4's hardware H.264 encoder makes that restart cheaper than on a
   Pi 5, but the gap still exists at every boundary. **Regularly spaced** missing frames are
   the signature of this.
2. **A fault discards the whole in-progress segment.** On USB loss, camera stall, or encoder
   fault the current `.part` is thrown away. A single transient stall therefore costs up to a
   full `segment_seconds` of video — which reads as a "big missing segment."
3. **Join artifacts on merge.** Independently-encoded TS segments concatenated with
   stream-copy can glitch some players at the joins (timestamp discontinuities), needing a
   `+genpts` flag or a re-encode.

### Are we solving a problem we actually have?
Segmentation optimizes for **surviving unclean power loss with near-zero footage loss.** If
this deployment rarely loses power unexpectedly (stable supply / UPS / graceful shutdown),
that guarantee may be buying very little while the costs above would actively degrade the
footage. Worth deciding explicitly rather than adopting by default.

### Options to investigate (roughly increasing effort)
* **A — Longer segments (if segmenting).** Larger `segment_seconds` (e.g. 300–600) → fewer
  boundaries → fewer boundary gaps and fewer merge joins. Trade-off: a discarded partial loses
  more video.
* **B — Keep the partial instead of discarding it.** On fault, finalize (save) the current
  in-progress file rather than deleting it — a truncated TS is still largely playable. Removes
  the "lose a whole chunk per stall" behavior.
* **C — Split without restarting the encoder.** Let one continuous encode be split at keyframe
  boundaries by the muxer (ffmpeg's `-f segment` / `segment_time`, or Picamera2 output
  splitting) instead of tearing the encoder down each segment. Gets crash-resilient chunks
  **without** the per-boundary gap. Most promising if boundary dropouts are the real issue.
* **D — Keep the continuous single file (today's model).** Simplest output, no boundary gaps
  or join artifacts — at the cost of the strong "never lose completed footage on power loss"
  guarantee (a crash can still cost the tail of the file).

### Confirm the cause before changing anything
* Compare the recorded duration against wall-clock: **evenly spaced** dropouts point to
  boundary gaps (only relevant if you have adopted segmenting); **large holes** point to
  fault-driven restarts.
* `grep` the logs for `Camera stall detected` and `Recording fault` to
  see which failure mode is actually firing.
* `ffprobe` the file (or individual chunks) around a bad spot: corruption *inside* the stream
  implicates the encoder / CPU load; corruption only *at joins* implicates a boundary path.

---

## Operational notes & limitations

* **Reliability over connectivity / performance.** Picamera2 being absent will not crash the process; subsystems degrade and log.
* **FAT32 4 GB limit** caps a single video file at 4 GB — a long recording run will exceed it; prefer ext4. (Multi-file-per-session on recovery, above, does not work around this — each individual file is still capped.)
* **Filesystem durability** assumes the USB honors `fsync`. Cheap drives that lie about
  flush can still lose the tail of the recording on power loss; the design minimizes but
  cannot fully eliminate that on dishonest hardware.
* **New session per boot,** and per recording that starts after a break. `session_id` is the time of
  that, so each creates a fresh session folder; previous sessions are left intact, never resumed into.
* **Runs as root.** The systemd unit has no `User=` directive, so the service runs as root —
  required for the NeoPixel `rpi_ws281x` DMA backend and for reliable camera/GPIO access.
* **Anamorphic capture.** The recorder writes the ArduChip frame shrunk to `1920×1080`, without
  live aspect-ratio correction; see *Getting each eye undistorted* and `tools/correct_aspect.py`
  if the footage needs to be un-squeezed afterward.
* **Thermal safe-stop is footage-preserving but not seamless.** A sustained danger-zone
  temperature ends the current file and waits for the CPU to cool before resuming into a new
  one — by design, since the alternative is risking the encode during a thermal-throttle event.
* **Auto-update stops and restarts recording.** If `stereorec-update.timer` is enabled and the
  device is on a network with a newer commit available, it *will* stop the current recording
  (safely, finalizing the file), update, and restart — see
  [Auto-updating over Ethernet](#auto-updating-over-ethernet). This is only safe under this
  build's explicit assumption that ethernet is connected during development, not during an
  unattended field recording; disable the timer before any deployment where that might not hold.

## License

Copyright 2026 jeremyhubbard. Licensed under the [Apache License 2.0](LICENSE).
