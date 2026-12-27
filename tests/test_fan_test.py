"""The fan test never fights the LEDs over the PWM hardware, and always leaves the fans running."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  (must come before stereorec imports)
from stereorec.config import Config
from tools import fan_test


class FakePwm:
    """The kernel's PWM files, with its rules about the order of changes."""

    def __init__(self):
        self.values = {}
        self.exported = []

    def write(self, path, value):
        folder, name = os.path.split(path)
        if name == "export":
            self.exported.append(value)
            self.values[os.path.join(folder, f"pwm{value}")] = {"period": 0, "duty_cycle": 0, "enable": 0}
            return
        new = dict(self.values[folder], **{name: value})
        if not new["period"] or new["duty_cycle"] > new["period"]:
            raise OSError(22, "Invalid argument")
        self.values[folder] = new

    def read(self, path):
        folder, name = os.path.split(path)
        return str(self.values[folder][name])


class FanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.chip = tmp.name
        self.pwm = FakePwm()
        self.config = Config(led_enabled=True, led_gpio_pin=21)
        self.answers = mock.Mock(return_value="y")
        for target, value in {
            "_write": self.pwm.write,
            "_read": self.pwm.read,
            "find_chip": lambda: self.chip,
            "pin_problem": lambda pin: None,
        }.items():
            self.patch(mock.patch.object(fan_test, target, value))
        self.patch(mock.patch.object(fan_test.Config, "load", lambda: self.config))
        self.patch(mock.patch.object(fan_test.time, "sleep"))
        self.patch(mock.patch.object(fan_test.signal, "signal"))
        self.patch(mock.patch.dict(os.environ))
        self.patch(mock.patch("builtins.input", self.answers))

    def patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, *argv):
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            return fan_test.main(list(argv))

    def speeds(self):
        """Each fan's (percent, frequency)."""
        return [
            (100 * v["duty_cycle"] // v["period"], 10**9 // v["period"]) if v["enable"] else None
            for _, v in sorted(self.pwm.values.items())
        ]

    def test_refuses_while_the_leds_use_the_same_hardware(self):
        for pin in (12, 13, 18, 19):
            self.config = Config(led_enabled=True, led_gpio_pin=pin)
            self.assertEqual(self.run_main(), 1)
            self.assertIn("GPIO21", self.out.getvalue())
        self.assertEqual(self.pwm.values, {})

    def test_default_led_pins_leave_the_fans_alone(self):
        with open(os.path.join(fan_test.REPO_DIR, "config.example.json"), encoding="utf-8") as fh:
            example = json.load(fh)["led_gpio_pin"]
        for pin in (Config().led_gpio_pin, example):
            self.assertIsNone(fan_test.led_problem(Config(led_enabled=True, led_gpio_pin=pin)))

    def test_leds_that_are_off_dont_matter(self):
        self.config = Config(led_enabled=False, led_gpio_pin=18)
        self.assertEqual(self.run_main("--speed", "50"), 0)

    def test_says_when_pwm_is_off(self):
        self.chip = None
        self.assertEqual(self.run_main(), 1)
        self.assertIn("restart the Pi", self.out.getvalue())

    def test_sets_a_speed_and_leaves_it(self):
        self.assertEqual(self.run_main("--speed", "60", "--hz", "1000"), 0)
        self.assertEqual(self.pwm.exported, [0, 1])
        self.assertEqual(self.speeds(), [(60, 1000)] * 2)

    def test_changes_frequency_both_ways(self):
        fan = fan_test.Fan(self.chip, 0)
        for percent, hz in ((100, 100), (100, 25000), (20, 100), (0, 10000)):
            fan.set(percent, hz)
            self.assertEqual(self.speeds(), [(percent, hz)])

    def test_whole_test_ends_at_full_speed(self):
        self.answers.side_effect = lambda question: "n" if "again" in question else "y"
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.speeds(), [(100, 25000)] * 2)
        self.assertIn("Fan 2 (GPIO13), starts from: 10% at 25000 Hz", self.out.getvalue())

    def test_fan_that_never_works_is_reported(self):
        self.answers.return_value = "n"
        self.assertEqual(self.run_main(), 0)
        self.assertIn("good frequencies: NONE", self.out.getvalue())

    def test_interrupted_test_ends_at_full_speed(self):
        for stop in (KeyboardInterrupt, EOFError):
            self.answers.side_effect = ["y", "y", stop]  # while both fans are stopped
            self.assertEqual(self.run_main(), 130)
            self.assertEqual(self.speeds(), [(100, 25000)] * 2)

    def test_lost_connection_ends_at_full_speed(self):
        self.answers.side_effect = ["y", "y", SystemExit(129)]
        with self.assertRaises(SystemExit):
            self.run_main()
        self.assertEqual(self.speeds(), [(100, 25000)] * 2)

    def test_refuses_impossible_speeds(self):
        for argv in (("--speed", "101"), ("--speed", "-1"), ("--speed", "50", "--hz", "0")):
            with self.assertRaises(SystemExit):
                self.run_main(*argv)


if __name__ == "__main__":
    unittest.main()
