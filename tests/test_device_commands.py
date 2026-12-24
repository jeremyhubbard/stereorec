"""The app's commands for the camera as a device: update, restart, logs and so on."""

import contextlib
import io
import json
import logging
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  must come before stereorec imports
from stereorec import recording_pause, recording_switch
from stereorec.config import Config
from tools import check_for_update, copy_videos, device_commands, live_view_network

IDLE = {"wanted": False, "recording": False, "saved": True, "problem": None}


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class DeviceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.ran, self.head, self.newest = [], "old", "old"
        self.on_run = lambda command: None
        for patch in (
            mock.patch.object(recording_pause, "RUN_DIR", self.dir),
            mock.patch.object(device_commands.subprocess, "run", self.run_command),
            mock.patch.object(check_for_update, "git_fetch", lambda: True),
            mock.patch.object(check_for_update, "git_rev_parse", lambda ref: self.head if ref == "HEAD" else self.newest),
            mock.patch.object(Config, "load", lambda: Config(fallback_log_dir=self.dir, backup_usb_label="STEREOBAK")),
            mock.patch.object(device_commands, "list_usb_drives", lambda config: []),
            mock.patch.object(copy_videos, "drive_folders", lambda: {"sda1": self.dir}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        recording_switch.report(IDLE)

    def run_command(self, command, **options):
        self.assertIn("timeout", options)
        self.ran.append(" ".join(command))
        self.on_run(self.ran[-1])
        return subprocess.CompletedProcess(command, 0, stdout=f"{self.head} 2026-12-23\n" if command[0] == "git" else "log line\n", stderr="")

    def ask(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = copy_videos.main(["--ssh", " ".join(words)])
        return code, json.loads(out.getvalue() or "null"), err.getvalue().strip()

    def test_update(self):
        self.assertEqual(self.ask("update"), (0, {"updated": False, "version": "old", "date": "2026-12-23"}, ""))
        self.assertFalse([line for line in self.ran if "systemctl" in line])
        self.newest = "new"

        def install(line):
            if line == "systemctl start stereorec-update.service":
                self.head = "new"

        self.on_run = install
        self.assertEqual(self.ask("update"), (0, {"updated": True, "version": "new", "date": "2026-12-23"}, ""))

    def test_update_that_fails_says_why(self):
        self.newest = "new"
        with open(os.path.join(self.dir, "stereorec-update.log"), "w") as fh:
            fh.write("t ERROR x: older\nt ERROR check_for_update: py_compile failed\nt INFO x: done\n")
        code, _, said = self.ask("update")
        self.assertEqual(code, 1)
        self.assertIn("kept its old version. check_for_update: py_compile failed", said)
        with mock.patch.object(check_for_update, "git_fetch", lambda: False):
            self.assertIn("can't reach GitHub", self.ask("update")[2])
        recording_pause.request(60)
        self.assertIn("being copied", self.ask("update")[2])

    def test_nothing_that_interrupts_a_recording(self):
        self.newest = "new"
        recording_switch.report({**IDLE, "wanted": True, "recording": True})
        for word in ("update", "restart", "off"):
            code, _, said = self.ask(word)
            self.assertEqual(code, 1)
            self.assertIn("is recording", said)
        self.assertEqual(self.ran, [])

    def test_restart_and_off(self):
        self.assertEqual(self.ask("restart")[0], 0)
        self.assertEqual(self.ask("off")[0], 0)
        self.assertTrue(self.ran[0].startswith("systemd-run ") and self.ran[0].endswith("systemctl reboot"))
        self.assertTrue(self.ran[1].endswith("systemctl poweroff"))

    def test_info(self):
        with mock.patch.object(device_commands.shutil, "disk_usage", return_value=mock.Mock(free=60e9)):
            code, answer, _ = self.ask("info")
        self.assertEqual((code, answer["version"], answer["temperature"]), (0, "old", None))
        self.assertEqual(answer["drives"], [{"name": "sda1", "free": 60e9, "hours": 10.8}])

    def test_ready(self):
        drives = [mock.Mock(device="/dev/sda1", label="STEREOREC"), mock.Mock(device="/dev/sdb1", label="")]
        with mock.patch.multiple(
            device_commands,
            list_usb_drives=lambda config: drives,
            _mountpoint_of=lambda device, mounts: self.dir if device == "/dev/sda1" else None,
            _proc_mounts=lambda: [],
            resolve_audio_device=lambda config: None,
            read_throttled_flags=lambda: "0x50000",
        ), mock.patch.object(device_commands.shutil, "disk_usage", return_value=mock.Mock(free=60e9)):
            code, answer, _ = self.ask("ready")
            self.assertEqual((code, answer["newer"], answer["by_itself"]), (0, False, False))  # is-enabled said "log line"
            self.newest = "new"
            self.assertTrue(self.ask("ready")[1]["newer"])
            with mock.patch.object(check_for_update, "git_fetch", lambda: False):
                self.assertIsNone(self.ask("ready")[1]["newer"])
        self.assertEqual(answer["labels"], ["STEREOREC", "STEREOBAK"])
        self.assertEqual(answer["drives"], [
            {"name": "STEREOREC", "device": "sda1", "writable": True, "hours": 10.8},
            {"name": "sdb1", "device": "sdb1", "writable": False, "hours": 0.0},
        ])
        self.assertEqual((answer["recorder"], answer["recording"], answer["microphone"]), (True, False, False))
        self.assertEqual(answer["throttled"], "0x50000")
        self.assertFalse([line for line in self.ran if not line.startswith(("git", "systemctl is-enabled"))])
        self.assertEqual(os.listdir(self.dir), ["report.json"])  # nothing is left on the drive

    def test_measure(self):
        progress = {"file": "s/video.ts", "frames": 900, "seconds": 30.0, "waiting": 0.1, "waited": 2.0}
        recording_switch.report({**IDLE, "wanted": True, "recording": True, "progress": progress, "camera_temperature": 61.0})
        code, answer, _ = self.ask("measure")
        self.assertEqual((code, answer["recording"], answer["progress"], answer["camera_temperature"]), (0, True, progress, 61.0))
        self.assertFalse([line for line in self.ran if not line.startswith("vcgencmd")])
        recording_switch.clear_report()
        self.assertIn("doesn't answer", self.ask("measure")[2])

    def test_speed(self):
        drives = [mock.Mock(device="/dev/sda1", label="STEREOREC"), mock.Mock(device="/dev/sdb1", label="STEREOBAK")]
        free = [60000]
        with mock.patch.multiple(
            device_commands,
            list_usb_drives=lambda config: drives,
            _mountpoint_of=lambda device, mounts: self.dir if device == "/dev/sda1" else None,
            _proc_mounts=lambda: [],
            free_space_mb=lambda mount: free[0],
            _SPEED_MB=4, _SPEED_S=0.3,
        ):
            code, answer, _ = self.ask("speed", "sda1")
            self.assertEqual((code, answer["pauses"], answer["needed_mb_per_s"]), (0, [], 1.52))
            self.assertGreater(answer["top_speed_mb_per_s"], 0)
            self.assertEqual(os.listdir(self.dir), ["report.json"])  # the test data is gone again
            for name in ("sdb1", "sdc1", "../sda1", "/dev/sda1"):
                self.assertIn("isn't in the camera", self.ask("speed", name)[2])
            with mock.patch("tools.hardware_test.test_drive", side_effect=OSError(5, "Input/output error")):
                self.assertEqual(self.ask("speed", "sda1")[:2], (0, {"error": "Writing to it failed (Input/output error)"}))
            free[0] = 1000
            self.assertIn("full", self.ask("speed", "sda1")[1]["error"])
            recording_pause.request(60)
            self.assertIn("being copied", self.ask("speed", "sda1")[2])
            recording_pause.cancel()
            recording_switch.report({**IDLE, "wanted": True, "recording": True})
            self.assertIn("is recording", self.ask("speed", "sda1")[2])

    def test_passwords(self):
        self.assertIn("isn't set up", self.ask("passwords")[2])
        network, page = os.path.join(self.dir, "network"), os.path.join(self.dir, "page")
        with open(network, "w") as fh:
            fh.write("[wifi]\nssid=StereoRec\n[wifi-security]\npsk=ab%c-d\n")
        with open(page, "w") as fh:
            fh.write("page-word\n")
        with mock.patch.multiple(live_view_network, NETWORK_FILE=network, PASSWORD_FILE=page):
            _, answer, _ = self.ask("passwords")
        self.assertEqual(
            answer, {"network": "StereoRec", "wifi_password": "ab%c-d", "page": "http://10.5.5.1", "page_password": "page-word"}
        )

    def test_logs(self):
        for number in range(7):
            folder = os.path.join(self.dir, f"2026122{number}_100000", "logs")
            os.makedirs(folder)
            with open(os.path.join(folder, "stereorec.log"), "w") as fh:
                fh.write("x" * (2 * device_commands._LOG_BYTES if number == 6 else 5) + f"end of {number}")
        text = self.ask("logs")[1]["text"]
        self.assertIn("log line", text)
        self.assertEqual([n for n in range(7) if f"end of {n}" in text], [2, 3, 4, 5, 6])
        self.assertLess(len(text), 1.1 * device_commands._LOG_BYTES)

    def test_nothing_else(self):
        for words in (["update", "x"], ["speed"], ["speed", "sda1", "x"], ["systemctl", "stop", "ssh"], ["reboot;", "ls"], ["power"]):
            self.assertEqual(self.ask(*words)[0], 2)
        self.assertEqual(self.ran, [])


if __name__ == "__main__":
    unittest.main()
