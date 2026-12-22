"""The updater always restarts the recorder, and crash reports say why."""

import glob
import logging
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  (must come before stereorec imports)
from stereorec import tool_logs, util
from stereorec.config import Config
from tools import check_for_update as updater
from tools import correct_aspect
from tools import log_failure_report as failure_report


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


RECORDER_UNIT = "stereorec.service"
TIMER_UNIT = "stereorec-update.timer"


class UpdaterTest(unittest.TestCase):
    """Runs main() on a real clone of a real repo; only systemd, LEDs and pip are fake."""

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

        self.git(self.origin, "init", "-q", "-b", "main")
        self.push(
            {
                "stereorec/app.py": "VERSION = 1\n",
                "requirements.txt": "a\n",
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

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, where, *args):
        result = subprocess.run(
            ["git", "-C", where, *args], check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    def push(self, files):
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

    # -- problems found while recording: never interrupt it, however often it's retried

    def assert_recording_untouched(self):
        for _ in range(2):
            self.assertEqual(self.run_updater(), 1)
            self.assertNotIn("stop", self.events)
        self.assert_on(1)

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
    def test_width_is_even_and_matches_the_validated_size(self):
        self.assertEqual(correct_aspect.corrected_width(2028, correct_aspect.DEFAULT_SQUEEZE), 5404)
        for width in range(1000, 1100):
            self.assertEqual(correct_aspect.corrected_width(width, 2.665) % 2, 0)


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
