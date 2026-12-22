"""Config loading: one bad value never costs the rest, and every problem is reported."""

import dataclasses
import json
import os
import tempfile
import unittest
from unittest import mock

from stereorec import config as config_module
from stereorec.config import Config

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigTest(unittest.TestCase):
    def load(self, content):
        """Load a config file with this content (text, or an object to write as JSON)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w") as fh:
                fh.write(content if isinstance(content, str) else json.dumps(content))
            with mock.patch.dict(os.environ, {"STEREOREC_CONFIG": path}, clear=True):
                return Config.load()

    def test_example_config_is_clean(self):
        with open(os.path.join(REPO, "config.example.json")) as fh:
            example = json.load(fh)
        config = self.load(example)
        self.assertEqual(config.problems, [])
        self.assertEqual((config.frame_width, config.frame_height), (2028, 1080))
        self.assertTrue(config.led_enabled)

    def test_every_default_passes_its_own_check(self):
        # Also proves every field's type is one the checker knows.
        config = self.load(json.dumps(dataclasses.asdict(Config())))
        self.assertEqual(config.problems, [])
        self.assertEqual(config, Config())

    def test_bad_value_is_skipped_and_the_rest_applies(self):
        config = self.load({"min_free_mb": "1024", "bitrate": 20000000})
        self.assertEqual(config.min_free_mb, 1024)
        self.assertIsInstance(config.min_free_mb, int)
        self.assertEqual(config.bitrate, 20000000)
        self.assertEqual(len(config.problems), 1)
        self.assertIn("min_free_mb", config.problems[0])

    def test_rejected_values(self):
        for key, value in {
            "auto_start": "false",  # would count as true
            "led_enabled": 1,
            "framerate": 29.5,
            "frame_width": 0,
            "bitrate": True,
            "min_free_mb": -1,
            "temp_danger_c": None,
            "usb_label": None,
            "video_container": "avi",
            "usb_port_priority": "2-1",  # would be read as "2", "-", "1"
            "sensor_mode_index": "3",
            "led_update_color": [0, 60],
            "led_state_colors": {"IDLE": [0, 999, 0]},
        }.items():
            with self.subTest(key=key):
                config = self.load({key: value})
                self.assertEqual(getattr(config, key), getattr(Config(), key))
                self.assertEqual(len(config.problems), 1)

    def test_accepted_values(self):
        for key, value, expected in (
            ("temp_danger_c", 75, 75.0),
            ("bitrate", 2e7, 20000000),
            ("sensor_mode_index", None, None),
            ("audio_sync_s", -0.2, -0.2),
            ("backup_usb_label", "STEREOBAK", "STEREOBAK"),
            ("usb_port_priority", ["2-1", "2-2"], ("2-1", "2-2")),
            ("led_state_colors", {"IDLE": [0, 1, 2]}, {"IDLE": (0, 1, 2)}),
        ):
            with self.subTest(key=key):
                config = self.load({key: value})
                self.assertEqual(getattr(config, key), expected)
                self.assertEqual(config.problems, [])

    def test_broken_file_records_at_the_camera_resolution(self):
        for content in ('{"bitrate": 1 "framerate": 30}', "[]", ""):
            with self.subTest(content=content):
                config = self.load(content)
                self.assertEqual((config.frame_width, config.frame_height), (2028, 1080))
                self.assertEqual(len(config.problems), 1)

    def test_infinite_and_nan_numbers(self):
        for number in ("Infinity", "NaN", "1e999"):
            for key in ("bitrate", "temp_danger_c"):
                with self.subTest(number=number, key=key):
                    config = self.load('{"%s": %s}' % (key, number))
                    self.assertEqual(getattr(config, key), getattr(Config(), key))
                    self.assertEqual(len(config.problems), 1)

    def test_missing_file_and_unknown_key(self):
        with mock.patch.dict(os.environ, {"STEREOREC_CONFIG": "/no/such/file"}, clear=True):
            self.assertEqual(len(Config.load().problems), 1)
        self.assertIn("bitrte", self.load({"bitrte": 1}).problems[0])
        # Internal, not a setting.
        self.assertIn("problems", self.load({"problems": []}).problems[0])

    def test_problems_are_logged(self):
        config = self.load({"bitrate": "x"})
        with self.assertLogs(config_module.logger, "ERROR") as logs:
            config.log_problems()
        self.assertIn("bitrate", logs.output[0])


if __name__ == "__main__":
    unittest.main()
