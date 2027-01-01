"""The updater always restarts the recorder, and crash reports say why."""

import contextlib
import glob
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  (must come before stereorec imports)
from stereorec import recording_pause, recording_switch, releases, tool_logs, util
from stereorec.config import Config
from tools import check_for_update as updater
from tools import correct_aspect, hardware_test, make_release
from tools import log_failure_report as failure_report
from tools import test_frame_size as frame_size


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


RECORDER_UNIT = "stereorec.service"
TIMER_UNIT = "stereorec-update.timer"


class UpdaterTest(unittest.TestCase):
    """Runs main() on a real clone of a real repo; only systemd, LEDs and pip are fake."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.key, cls.other_key = (os.path.join(tmp.name, name) for name in ("ours", "theirs"))
        for key in (cls.key, cls.other_key):
            command = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", key]
            subprocess.run(command, check=True, stdin=subprocess.DEVNULL, capture_output=True)

    def signer(self, key):
        return f'{releases.SIGNER} namespaces="git" {self.read(key + ".pub")}'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.origin, self.device, self.units, self.ram = (
            os.path.join(tmp.name, name) for name in ("origin", "device", "units", "ram")
        )
        for path in (self.origin, self.units, self.ram):
            os.mkdir(path)
        env = {
            "GIT_CONFIG_GLOBAL": os.devnull,  # e.g. core.autocrlf on a Windows machine
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = env[f"GIT_{role}_EMAIL"] = "test"
        self.start_patch(mock.patch.dict(os.environ, env))

        self.released = 0
        self.git(self.origin, "init", "-q", "-b", "main")
        self.push(
            {
                "stereorec/app.py": "VERSION = 1\n",
                "requirements.txt": "a\n",
                releases.SIGNERS_NAME: "# keys\n" + self.signer(self.key),
                "systemd/" + RECORDER_UNIT: "unit v1\n",
                "systemd/" + TIMER_UNIT: "timer v1\n",
                "systemd/optional.service": "optional v1\n",
            }
        )
        self.git(self.origin, "clone", "-q", self.origin, self.device)
        self.install(RECORDER_UNIT, "unit v1\n")
        self.install(TIMER_UNIT, "timer v1\n")

        self.events = []
        self.results = {}  # event -> result, or a list of results to use in turn
        led = mock.Mock()
        led.open.return_value = True
        led.set_updating.side_effect = lambda: self.events.append("led on")
        led.close.side_effect = lambda: self.events.append("led off")
        for name, replacement in {
            "REPO_DIR": self.device,
            "UNIT_DIR": self.units,
            "FAILED_MARKER": os.path.join(tmp.name, "failed"),
            "Config": mock.Mock(load=lambda: Config(fallback_log_dir=self.ram)),
            "setup_logging": mock.Mock(),
            "systemctl": self.systemctl,
            "verify_units": lambda units: self.step("verify", record=False),
            "pip_install_requirements": lambda source: self.step("pip"),
            "flush_log_to_usb": mock.Mock(),
            "LedManager": mock.Mock(return_value=led),
            "START_RETRY_DELAY_S": 0,
            "_state": None,
        }.items():
            self.start_patch(mock.patch.object(updater, name, replacement))
        self.start_patch(mock.patch.object(updater.signal, "signal"))
        self.start_patch(mock.patch.object(util, "_fsync_dir"))
        self.start_patch(mock.patch.object(recording_pause, "RUN_DIR", self.ram))

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, where, *args):
        result = subprocess.run(
            ["git", "-C", where, *args], check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    def push(self, files, key=None):
        """A new release, signed with our key unless told otherwise."""
        self.commit(files)
        self.release(key or self.key)

    def release(self, key):
        self.released += 1
        config = ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}")
        self.git(self.origin, *config, "tag", "-s", "-m", "release", f"v1.{self.released}.0")

    def commit(self, files):
        for path, content in files.items():
            self.write(os.path.join(self.origin, path), content)
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-q", "-m", "change")

    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="\n") as fh:
            fh.write(content)

    def read(self, *path):
        with open(os.path.join(*path)) as fh:
            return fh.read()

    def install(self, unit, content):
        self.write(os.path.join(self.units, unit), content)

    def systemctl(self, action, *units):
        return self.step(" ".join((action,) + units))

    def step(self, name, record=True):
        if record:
            self.events.append(name)
        result = self.results.get(name, True)
        if isinstance(result, list):
            result = result.pop(0) if result else True
        if isinstance(result, BaseException):
            raise result
        return result() if callable(result) else result

    def run_updater(self):
        self.events.clear()
        return updater.main()

    def assert_on(self, version):
        self.assertEqual(self.read(self.device, "stereorec", "app.py"), f"VERSION = {version}\n")

    # -- updating

    def test_update(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, ["stop", "led on", "led off", "start"])
        self.assert_on(2)
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, [])

    def test_pip_runs_before_the_stop_and_only_if_requirements_changed(self):
        self.push({"requirements.txt": "a\nb\n"})
        self.run_updater()
        self.assertEqual(self.events[:2], ["pip", "stop"])

    # -- only signed releases

    def test_commit_without_a_release_is_ignored(self):
        self.commit({"stereorec/app.py": "VERSION = 2\n"})
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, [])
        self.assert_on(1)

    def test_unsigned_releases(self):
        self.commit({"stereorec/app.py": "VERSION = 2\n"})
        self.git(self.origin, "tag", "v2.0.0")
        self.git(self.origin, "tag", "-a", "-m", "not signed", "v2.0.1")
        self.assert_recording_untouched()

    def test_release_signed_with_another_key(self):
        # Bringing that key along doesn't help.
        files = {"stereorec/app.py": "VERSION = 2\n", releases.SIGNERS_NAME: self.signer(self.other_key)}
        self.push(files, key=self.other_key)
        self.assert_recording_untouched()

    def test_no_keys_means_no_updates(self):
        self.write(os.path.join(self.device, releases.SIGNERS_NAME), "# none\n")
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.assert_recording_untouched()

    def fake_tag(self, name, change):
        """Publish the newest release again as ``name``, altered but with its signature."""
        tag = subprocess.run(
            ["git", "-C", self.origin, "cat-file", "tag", f"v1.{self.released}.0"], check=True, capture_output=True
        ).stdout
        made = subprocess.run(
            ["git", "-C", self.origin, "hash-object", "-t", "tag", "-w", "--stdin"],
            input=change(tag), check=True, capture_output=True, text=False,
        ).stdout.decode().strip()
        self.git(self.origin, "update-ref", f"refs/tags/{name}", made)

    def test_signature_moved_to_another_commit(self):
        old = self.git(self.origin, "rev-parse", "HEAD").encode()
        self.commit({"stereorec/app.py": "VERSION = 2\n"})
        new = self.git(self.origin, "rev-parse", "HEAD").encode()
        self.fake_tag("v1.1.0", lambda tag: tag.replace(old, new))
        self.assert_recording_untouched()

    def test_release_under_another_name(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.fake_tag("v9.0.0", lambda tag: tag)
        self.git(self.origin, "tag", "-d", "v1.2.0")
        self.assert_recording_untouched()

    def test_bad_release_does_not_hide_a_good_one(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.commit({"stereorec/app.py": "VERSION = 3\n"})
        self.git(self.origin, "tag", "v9.0.0")
        self.assertEqual(self.run_updater(), 0)
        self.assert_on(2)

    def test_never_goes_back_to_an_older_release(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.run_updater()
        self.git(self.origin, "tag", "-d", "v1.2.0")
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, [])
        self.assert_on(2)

    def test_versions_are_compared_as_numbers(self):
        self.released = 8
        for version in (2, 3):  # v1.9.0 and v1.10.0
            self.push({"stereorec/app.py": f"VERSION = {version}\n"})
        self.run_updater()
        self.assert_on(3)

    def test_new_key_works_from_the_next_release_on(self):
        both = self.signer(self.key) + self.signer(self.other_key)
        self.push({releases.SIGNERS_NAME: both})
        self.run_updater()
        self.push({"stereorec/app.py": "VERSION = 2\n"}, key=self.other_key)
        self.assertEqual(self.run_updater(), 0)
        self.assert_on(2)

    def test_make_release(self):
        def make(version, key=self.key):
            with mock.patch.object(make_release, "REPO_DIR", self.origin), contextlib.redirect_stdout(io.StringIO()):
                make_release.release(version, key)

        self.commit({"stereorec/app.py": "VERSION = 2\n"})
        for version, key in (("1.1.0", self.key), ("2", self.key), ("2.0.0", self.other_key)):
            with self.assertRaises(SystemExit):
                make(version, key)
        self.write(os.path.join(self.origin, "stereorec/app.py"), "VERSION = 3\n")
        with self.assertRaises(SystemExit):  # not committed
            make("2.0.0")
        self.git(self.origin, "checkout", "-q", ".")
        # A key that only this release brings: cameras don't have it yet.
        self.commit({releases.SIGNERS_NAME: self.signer(self.key) + self.signer(self.other_key)})
        with self.assertRaises(SystemExit):
            make("2.0.0", self.other_key)
        self.assertEqual(self.git(self.origin, "tag"), "v1.1.0")
        make("2.0.0")
        self.assertEqual(self.run_updater(), 0)
        self.assert_on(2)

    # -- problems found while recording: never interrupt it, however often it's retried

    def assert_recording_untouched(self):
        for _ in range(2):
            self.assertEqual(self.run_updater(), 1)
            self.assertNotIn("stop", self.events)
        self.assert_on(1)

    def test_no_update_while_videos_are_copied(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        with mock.patch.object(updater.recording_pause, "is_requested", return_value=True):
            self.assertEqual(self.run_updater(), 0)
        self.assertNotIn("stop", self.events)
        self.assert_on(1)
        self.assertEqual(self.run_updater(), 0)  # afterwards it goes through
        self.assert_on(2)

    def test_no_update_during_a_recording(self):
        self.push({"stereorec/app.py": "VERSION = 2\n", "requirements.txt": "b\n"})
        idle = {"wanted": False, "recording": False}
        for status in ({"wanted": True, "recording": True}, {"wanted": True, "recording": False},
                       {"wanted": False, "recording": True}):
            recording_switch.report(status)
            self.assertEqual(self.run_updater(), 0)
            self.assertEqual(self.events, [])  # not even pip: the recording needs the processor
        recording_switch.clear_report()
        recording_switch.turn_on()  # the recorder hasn't reacted yet, or has just crashed
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, [])
        self.assert_on(1)

        recording_switch.turn_off()
        recording_switch.report(idle)
        self.assertEqual(self.run_updater(), 0)  # afterwards it goes through
        self.assert_on(2)

    def test_recording_started_while_the_update_is_prepared(self):
        self.push({"stereorec/app.py": "VERSION = 2\n", "requirements.txt": "b\n"})
        self.results["pip"] = lambda: recording_switch.turn_on() or True
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, ["pip"])
        self.assert_on(1)
        recording_switch.turn_off()
        self.results.clear()
        self.assertEqual(self.run_updater(), 0)  # it doesn't count as a failed attempt
        self.assert_on(2)

    def test_syntax_error(self):
        self.push({"stereorec/app.py": "VERSION = = 2\n"})
        self.assert_recording_untouched()

    def test_pip_failure(self):
        self.push({"stereorec/app.py": "VERSION = 2\n", "requirements.txt": "b\n"})
        self.results["pip"] = False
        self.assert_recording_untouched()

    def test_service_file_systemd_rejects(self):
        self.push({"stereorec/app.py": "VERSION = 2\n", "systemd/" + RECORDER_UNIT: "bad\n"})
        self.results["verify"] = False
        self.assert_recording_untouched()
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v1\n")

    def test_rewritten_history(self):
        self.git(self.origin, "commit", "-q", "--amend", "-m", "rewritten")
        self.release(self.key)
        self.assert_recording_untouched()

    def test_conflicting_local_edit(self):
        self.push({"requirements.txt": "b\n"})
        self.write(os.path.join(self.device, "requirements.txt"), "mine\n")
        self.assert_recording_untouched()
        self.assertEqual(self.read(self.device, "requirements.txt"), "mine\n")

    # -- problems after the stop: roll back, and don't do it again

    def test_version_that_does_not_start_is_rolled_back_and_tried_once(self):
        self.write(os.path.join(self.device, "requirements.txt"), "mine\n")
        self.push({"stereorec/app.py": "VERSION = 2\n", "systemd/" + RECORDER_UNIT: "unit v2\n"})
        self.results["start"] = [False] * updater.START_ATTEMPTS
        self.assertEqual(self.run_updater(), 1)
        self.assertEqual(self.events[-3:], ["stop", "daemon-reload", "start"])
        self.assert_on(1)
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v1\n")
        self.assertEqual(self.read(self.device, "requirements.txt"), "mine\n")

        self.assertEqual(self.run_updater(), 1)
        self.assertEqual(self.events, [])

        self.push({"stereorec/app.py": "VERSION = 3\n"})  # a fix gets its chance
        self.assertEqual(self.run_updater(), 0)
        self.assert_on(3)
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v2\n")

    def test_failed_daemon_reload_is_rolled_back(self):
        self.push({"stereorec/app.py": "VERSION = 2\n", "systemd/" + RECORDER_UNIT: "unit v2\n"})
        self.results["daemon-reload"] = [False]
        self.assertEqual(self.run_updater(), 1)
        self.assertEqual(self.events[-1], "start")
        self.assert_on(1)
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v1\n")

    def test_stop_timeout_still_restarts(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.results["stop"] = False
        self.assertEqual(self.run_updater(), 1)
        self.assertEqual(self.events, ["stop", "start"])
        self.assertEqual(self.run_updater(), 1)
        self.assertEqual(self.events, [])

    def test_unexpected_error_still_restarts(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        with mock.patch.object(updater, "apply_update", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_updater()
        self.assertEqual(self.events, ["stop", "led on", "led off", "start"])

    def test_killed_while_stopping_still_restarts(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.results["stop"] = lambda: updater._handle_termination(15, None)
        with self.assertRaises(SystemExit):
            self.run_updater()
        self.assertEqual(self.events, ["stop", "start"])

    def test_failed_start_is_retried(self):
        self.push({"stereorec/app.py": "VERSION = 2\n"})
        self.results["start"] = [False, True]
        self.assertEqual(self.run_updater(), 0)
        self.assert_on(2)

    # -- service files

    def test_changed_service_files_are_installed(self):
        self.push(
            {
                "systemd/" + RECORDER_UNIT: "unit v2\n",
                "systemd/optional.service": "optional v2\n",
                "systemd/new.service": "new\n",
            }
        )
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, ["stop", "led on", "daemon-reload", "led off", "start"])
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v2\n")
        # Never installs units the owner hasn't.
        self.assertEqual(sorted(os.listdir(self.units)), sorted([RECORDER_UNIT, TIMER_UNIT]))

    def test_leftover_old_service_file_is_updated_without_stopping(self):
        self.push({"systemd/" + RECORDER_UNIT: "unit v2\n"})
        self.run_updater()
        self.install(RECORDER_UNIT, "unit v1\n")  # as an older updater would leave it
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.events, ["daemon-reload"])
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "unit v2\n")

    def test_hand_edited_service_file_is_left_alone(self):
        self.install(RECORDER_UNIT, "my own unit\n")
        self.push({"systemd/" + RECORDER_UNIT: "unit v2\n", "systemd/" + TIMER_UNIT: "timer v2\n"})
        self.assertEqual(self.run_updater(), 0)
        self.assertEqual(self.read(self.units, RECORDER_UNIT), "my own unit\n")
        self.assertEqual(self.read(self.units, TIMER_UNIT), "timer v2\n")


class UpdateLogTest(unittest.TestCase):
    def test_waits_for_the_drive_to_come_back(self):
        with tempfile.TemporaryDirectory() as ram, tempfile.TemporaryDirectory() as usb:
            with open(os.path.join(ram, updater.LOG_FILENAME), "w") as fh:
                fh.write("log")
            with mock.patch.object(
                tool_logs, "resolve_mount", side_effect=[None, None, usb]
            ), mock.patch.object(tool_logs.time, "sleep"):
                updater.flush_log_to_usb(Config(fallback_log_dir=ram), wait_s=30)
            self.assertTrue(glob.glob(os.path.join(usb, "STEREOREC", "update_logs", "*.log")))


class CorrectAspectTest(unittest.TestCase):
    def test_width_is_even_and_twice_the_camera_width(self):
        self.assertEqual(correct_aspect.corrected_width(1920, correct_aspect.DEFAULT_SQUEEZE), 4056)
        self.assertEqual(correct_aspect.corrected_width(1920, 2), 3840)
        for width in range(1000, 1100):
            self.assertEqual(correct_aspect.corrected_width(width, 2.1125) % 2, 0)


class FrameSizeTest(unittest.TestCase):
    GOOD = {
        "encoded_size": [1920, 1440],
        "sensor_size": [2028, 1520],
        "crop": [0, 0, 4056, 3040],
        "full_crop": [0, 0, 4056, 3040],
        "fps": 29.97,
        "damaged_frames": 0,
    }

    def problems(self, name="full_view", **changes):
        candidate = next(c for c in frame_size.CANDIDATES if c.name == name)
        return frame_size.problems(candidate, {**self.GOOD, **changes})

    def test_good_size_has_no_problems(self):
        self.assertEqual(self.problems(), [])

    def test_each_problem_is_reported(self):
        for changes, text in (
            ({"encoded_size": [1908, 1440]}, "cut off"),
            ({"sensor_size": [1332, 990]}, "mode"),
            ({"crop": [100, 0, 3800, 3040]}, "only 3800x3040"),
            ({"fps": 22.0}, "22.0 fps"),
            ({"damaged_frames": 33}, "33 frames"),
            ({"error": "RuntimeError: no memory"}, "no memory"),
        ):
            found = self.problems(**changes)
            self.assertEqual(len(found), 1, found)
            self.assertIn(text, found[0])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_damaged_picture_is_found(self):
        with tempfile.TemporaryDirectory() as out:
            clip = os.path.join(out, "clip.h264")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:d=1"]
                + ["-pix_fmt", "yuv420p", "-c:v", "libx264", "-threads", "1", clip],
                check=True,
            )
            self.assertEqual(frame_size.damaged_frames(clip), 0)
            with open(clip, "r+b") as fh:
                fh.seek(os.path.getsize(clip) // 2)
                fh.write(b"\xa7" * 400)
            self.assertGreater(frame_size.damaged_frames(clip), 0)
            with open(clip, "wb"):
                pass
            with self.assertRaises(ValueError):
                frame_size.damaged_frames(clip)

    def test_only_the_current_size_exceeds_the_encoder(self):
        too_big = [c.name for c in frame_size.CANDIDATES if max(c.size) > 1920]
        self.assertEqual(too_big, ["too_wide"])
        tall = [c.name for c in frame_size.CANDIDATES if c.needs_higher_level]
        self.assertEqual(tall, ["full_view", "full_view_max"])

    def test_best_is_the_widest_view_then_the_most_detail(self):
        results = {
            "too_wide": {**self.GOOD, "encoded_size": [1920, 1080], "sensor_size": [2028, 1080]},
            "same_view": {
                **self.GOOD,
                "encoded_size": [1920, 1080],
                "sensor_size": [2028, 1080],
                "crop": [0, 440, 4056, 2160],
                "full_crop": [0, 440, 4056, 2160],
            },
            "full_view": self.GOOD,
            "full_view_max": {**self.GOOD, "encoded_size": [1920, 1520]},
        }
        self.assertEqual(frame_size.best(results).name, "full_view_max")
        results["full_view_max"]["fps"] = 24.0
        self.assertEqual(frame_size.best(results).name, "full_view")
        results["full_view"] = {"error": "no memory"}
        self.assertEqual(frame_size.best(results).name, "same_view")
        self.assertIsNone(frame_size.best({"too_wide": results["too_wide"]}))

    def test_tall_frames_ask_for_level_5_1(self):
        applied = []

        class V4L2Encoder:  # same structure as Picamera2 0.3.36
            def _start(self):
                applied.append(list(self._controls))

        class H264Encoder(V4L2Encoder):
            def __init__(self, **options):
                self.options = options

            def _start(self):
                self._controls = [("period", 30), ("level", "4.2")]
                super()._start()

        modules = {
            "picamera2.encoders.v4l2_encoder": mock.Mock(V4L2Encoder=V4L2Encoder),
            "videodev2": mock.Mock(
                V4L2_CID_MPEG_VIDEO_H264_LEVEL="level", V4L2_MPEG_VIDEO_H264_LEVEL_5_1="5.1"
            ),
        }
        with mock.patch.dict(sys.modules, modules), mock.patch.object(
            sys.modules["picamera2.encoders"], "H264Encoder", H264Encoder
        ):
            for candidate in frame_size.CANDIDATES:
                frame_size.make_encoder(candidate, Config())._start()
        levels = [dict(controls)["level"] for controls in applied]
        self.assertEqual(levels, ["4.2", "4.2", "4.2", "5.1", "5.1"])
        self.assertTrue(all(("period", 30) in controls for controls in applied))

    def test_crashed_or_hung_recording_is_reported(self):
        candidate = frame_size.CANDIDATES[0]
        with tempfile.TemporaryDirectory() as out:
            crashed = mock.Mock(stdout="segfault", returncode=-11)
            with mock.patch.object(frame_size.subprocess, "run", return_value=crashed):
                self.assertIn("-11", frame_size.record_separately(candidate, out, 1)["error"])
            hung = subprocess.TimeoutExpired("x", 1)
            with mock.patch.object(frame_size.subprocess, "run", side_effect=hung):
                self.assertIn("no result", frame_size.record_separately(candidate, out, 1)["error"])

    def run_tool(self, out, picam2):
        cls = mock.Mock(return_value=picam2)
        picam2.camera_controls = {"ScalerCrop": ((0, 0, 64, 64), (0, 0, 4056, 3040), None)}
        picam2.capture_request().get_metadata.return_value = {"ScalerCrop": (0, 0, 4056, 3040)}
        picam2.camera_configuration.return_value = {"raw": {"size": (2028, 1520)}}
        probed = {"encoded_size": [1920, 1440], "fps": 30.0, "longest_gap_s": 0.04}
        writer = mock.Mock(error=None, received=1, max_pending=0)
        writer.seconds.return_value = 0.0

        class Exited(BaseException):
            pass

        def run(command, **kwargs):  # the child process, but in this one
            name = command[command.index("--only") + 1]
            with mock.patch.object(frame_size.os, "_exit", side_effect=Exited):
                with self.assertRaises(Exited):
                    frame_size.record_only(name, Config(), out, 0.01)
            return mock.Mock(stdout="", returncode=0)

        encoder = lambda candidate, config: mock.Mock()  # noqa: E731
        with mock.patch.object(sys.modules["picamera2"], "Picamera2", cls), mock.patch.multiple(
            frame_size,
            recorder_is_running=lambda: False,
            cpu_times=lambda: (1, 2),
            probe=lambda path: dict(probed),
            similarity=lambda *args: 0.98,
            damaged_frames=lambda path: 0,
            DriveWriter=lambda path, pool: writer,
            SETTLE_S=0,
            make_encoder=encoder,
            read_throttled_flags=lambda: "0x0",
        ), mock.patch.object(frame_size.subprocess, "run", run), mock.patch.object(
            frame_size.traceback, "print_exc"
        ), mock.patch.object(frame_size.os, "sync", create=True), mock.patch.object(
            sys, "argv", ["x", "--seconds", "0.01", "--out", out]
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(frame_size.main(), 0)
        with open(os.path.join(out, "frame_sizes.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_one_rejected_size_does_not_stop_the_others(self):
        with tempfile.TemporaryDirectory() as out:
            picam2 = mock.MagicMock()
            picam2.configure.side_effect = [RuntimeError("no memory"), None, None, None, None]
            results = self.run_tool(out, picam2)
        self.assertIn("no memory", results["too_wide"]["error"])
        self.assertEqual([r["error"] for r in results.values() if "error" in r][1:], [])
        self.assertEqual(picam2.close.call_count, 5)
        self.assertEqual(picam2.set_controls.call_args[0][0], {"ScalerCrop": (0, 0, 4056, 3040)})


class HardwareTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def test_drive_test_measures_and_cleans_up(self):
        result = hardware_test.test_drive(self.dir, bytes_per_s=2e6, seconds=0.3, burst_mb=1)
        self.assertGreater(result["top_speed_mb_per_s"], 0)
        self.assertEqual(os.listdir(self.dir), [])

    def test_drive_pause_is_reported(self):
        real = time.monotonic
        jumps = iter([0.0] * 12 + [3.0] * 10_000)  # the clock leaps during a write
        with mock.patch.object(hardware_test.time, "monotonic", lambda: real() + next(jumps)):
            result = hardware_test.test_drive(self.dir, 2e6, 0.3, burst_mb=0)
        self.assertGreaterEqual(result["most_behind_s"], 2.5)

    def test_session_check_finds_a_lost_ending_and_logged_problems(self):
        session = os.path.join(self.dir, "STEREOREC", "s")
        os.makedirs(os.path.join(session, "logs"))
        state = {"state": "SHUTDOWN", "recording_active": False, "video_files": ["video.ts"]}
        with open(os.path.join(session, "state.json"), "w") as fh:
            json.dump(state, fh)
        with open(os.path.join(session, "logs", "stereorec.log"), "w") as fh:
            fh.write(
                "2026-12-21 23:00:00,100 INFO [MainThread] x: Recording started: /m/video.ts\n"
                "2026-12-21 23:00:09,100 WARNING [recorder] x: The drive isn't keeping up\n"
            )
        self.assertEqual(hardware_test.newest_session({"A": self.dir}, 0), session)
        stopped = time.mktime((2026, 12, 21, 23, 1, 0, 0, 0, -1))
        with mock.patch.object(
            frame_size, "probe", return_value={"duration_s": 50.0}
        ), mock.patch.object(frame_size, "damaged_frames", return_value=0):
            result = hardware_test.check_session(session, stopped)
        self.assertEqual(result["missing_at_the_end_s"], 10.0)
        self.assertEqual(len(result["problems_logged"]), 1)

    def test_recorder_is_always_started_again(self):
        for outcome in (KeyboardInterrupt(), SystemExit(1), RuntimeError("bug")):
            calls = []
            drives = mock.Mock()
            drives.release.side_effect = RuntimeError("stuck")
            with mock.patch.multiple(
                hardware_test,
                systemctl=lambda *args, calls=calls: calls.append(args) or True,
                Drives=lambda config, names, drives=drives: drives,
                run_steps=mock.Mock(side_effect=outcome),
            ), mock.patch.object(hardware_test.os, "geteuid", lambda: 0, create=True), mock.patch.object(
                hardware_test.signal, "SIGHUP", 1, create=True
            ), mock.patch.object(hardware_test.signal, "signal"), mock.patch.object(
                sys, "argv", ["x"]
            ), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises((RuntimeError, SystemExit)):
                    hardware_test.main()
            self.assertIn(("start", "stereorec"), calls[-2:])

    def run_on_two_drives(self, present=("NEW", "BAK"), interrupt=None):
        """Run all steps on fake drives that, as on the Pi, are only mounted while one
        program manages them. Returns (exit code, systemctl calls, results, printed)."""
        test = self
        calls, active, env = [], [], {}
        mounts = {name: os.path.join(self.dir, name) for name in present}
        for mount in mounts.values():
            os.mkdir(mount)

        class FakeUsb:
            def __init__(self, config):
                self.config = config

            def start(self):
                test.assertEqual(active, [], "two programs manage the drives at once")
                active.append(self)

            def mounts(self):
                return {n: mounts[n] for n in self.config.usb_labels() if n in mounts}

            def stop(self):
                active.remove(self)

            def unmount_owned(self):
                pass

        def systemctl(*args):
            calls.append(args)
            if args[0] == "set-environment":
                env.update(pair.split("=", 1) for pair in args[1:])
            elif args[0] == "unset-environment":
                for key in args[1:]:
                    del env[key]
            elif args == ("start", "stereorec") and env:
                test.assertEqual(active, [], "the service can't mount the drives")
                test.assertEqual(env["STEREOREC_ANY_USB_DRIVE"], "0")
                name = env["STEREOREC_USB_LABEL"]
                session = os.path.join(mounts[name], "STEREOREC", "session_" + name)
                os.makedirs(os.path.join(session, "logs"))
                with open(os.path.join(session, "logs", "stereorec.log"), "w") as fh:
                    fh.write("log of " + name)
                state = {"state": "SHUTDOWN", "recording_active": False, "video_files": []}
                with open(os.path.join(session, "state.json"), "w") as fh:
                    json.dump(state, fh)
                later = time.time() + 5  # file times can be coarser than time.time()
                os.utime(os.path.join(session, "state.json"), (later, later))
                if interrupt:
                    raise interrupt
            return True

        printed = io.StringIO()
        with mock.patch.multiple(
            hardware_test,
            UsbManager=FakeUsb,
            systemctl=systemctl,
            shell=lambda command: "",
            test_drive=lambda *args: {"tested": args[0]},
            NAMED_DRIVES_WAIT_S=0.0,
        ), mock.patch.object(frame_size, "compare", return_value={}), mock.patch.object(
            hardware_test.os, "geteuid", lambda: 0, create=True
        ), mock.patch.object(hardware_test.signal, "SIGHUP", 1, create=True), mock.patch.object(
            hardware_test.signal, "signal"
        ), mock.patch.object(
            sys, "argv", ["x", "--drives", "NEW", "BAK", "--record-seconds", "0"]
        ), contextlib.redirect_stdout(printed):
            code = hardware_test.main()
        self.assertEqual(active, [])
        self.assertEqual(env, {}, "the override outlived the test")
        self.assertIn(("start", "stereorec"), calls[-2:])
        found = glob.glob(os.path.join(self.dir, "*", "STEREOREC", "hardware_tests", "*", "*"))
        return code, calls, {os.path.basename(path): path for path in found}, printed.getvalue()

    def test_both_named_drives_are_tested_and_recorded_on(self):
        code, _, files, _ = self.run_on_two_drives()
        self.assertEqual(code, 0)
        with open(files["results.json"], encoding="utf-8") as fh:
            results = json.load(fh)
        for name in ("NEW", "BAK"):
            self.assertEqual(results["drives"][name]["tested"], os.path.join(self.dir, name))
            session = os.path.join(self.dir, name, "STEREOREC", "session_" + name)
            self.assertEqual(results["recorder"][name]["session"], session)
            with open(files[f"stereorec_{name}.log"]) as fh:
                self.assertEqual(fh.read(), "log of " + name)

    def test_missing_drive_stops_the_test_before_it_starts(self):
        code, calls, files, printed = self.run_on_two_drives(present=("BAK",))
        self.assertEqual((code, files), (1, {}))
        self.assertIn("not writable: NEW", printed)
        self.assertNotIn("set-environment", [call[0] for call in calls])

    def test_interrupted_recording_leaves_no_override(self):
        code, _, _, printed = self.run_on_two_drives(interrupt=KeyboardInterrupt())
        self.assertEqual(code, 1)
        self.assertIn("Interrupted", printed)


class FailureReportTest(unittest.TestCase):
    def report(self, *args):
        with mock.patch.object(failure_report, "_run", return_value="Result=success"):
            return failure_report.build_report("stereorec.service", Config(), *args)

    def test_given_result_beats_the_one_reset_by_the_restart(self):
        self.assertIn("Failure result: watchdog\n", self.report("watchdog"))

    def test_result_falls_back_to_systemctl(self):
        self.assertIn("Failure result: success\n", self.report())

    def test_only_the_newest_reports_are_kept_in_ram(self):
        with tempfile.TemporaryDirectory() as ram:
            for i in range(30):
                open(os.path.join(ram, f"stereorec-failure_u_20200101_0000{i:02}.log"), "w").close()
            path = failure_report.write_report(Config(fallback_log_dir=ram), "u", "new")
            left = glob.glob(os.path.join(ram, "*"))
            self.assertEqual(len(left), failure_report.MAX_RAM_REPORTS)
            self.assertIn(path, left)


if __name__ == "__main__":
    unittest.main()
