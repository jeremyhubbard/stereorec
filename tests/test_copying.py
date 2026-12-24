"""Copying videos to a computer: the pause, and the tool that sends the videos."""

import contextlib
import hashlib
import io
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  must come before stereorec imports
from stereorec import recording_pause
from tests import test_recovery
from tools import copy_videos


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class PauseCase:
    def use_pause_folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(recording_pause, "RUN_DIR", tmp.name)
        patch.start()
        self.addCleanup(patch.stop)
        return tmp.name


class PauseTest(unittest.TestCase, PauseCase):
    def test_ends_by_itself(self):
        folder = self.use_pause_folder()
        self.assertFalse(recording_pause.is_requested())
        recording_pause.request(5)
        self.assertTrue(recording_pause.is_requested())
        with mock.patch.object(recording_pause.time, "monotonic", return_value=recording_pause.time.monotonic() + 6):
            self.assertFalse(recording_pause.is_requested())
        for content in ("", "soon", "nan", "inf", "1e300"):  # never a pause that doesn't end
            with open(os.path.join(folder, recording_pause.REQUEST_NAME), "w") as fh:
                fh.write(content)
            self.assertFalse(recording_pause.is_requested(), content)


class PausedRecorderTest(test_recovery.RecorderCase):
    def test_pauses_with_the_drive_ready_then_records_again(self):
        self.app._tick()
        self.assertTrue(self.recorder.is_recording)
        recording_pause.request(60)
        self.recorder.unsaved_mb = 5
        self.app._tick()
        self.assertFalse(self.recorder.is_recording)
        self.assertFalse(recording_pause.is_confirmed())  # still writing to the drive
        self.recorder.unsaved_mb = 0
        self.app._tick()
        self.assertTrue(recording_pause.is_confirmed())
        self.assertIsNotNone(self.app.session_dir)
        self.assertEqual(self.recorder.stops, 1)
        recording_pause.cancel()
        self.app._tick()
        self.assertTrue(self.recorder.is_recording)  # no network, so by itself
        recording_pause.request(60)
        self.assertFalse(recording_pause.is_confirmed())  # not left over from the first time


class SendTest(unittest.TestCase, PauseCase):
    def setUp(self):
        self.use_pause_folder()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.content = os.urandom(2 * 1024 * 1024 + 7)
        self.write("game/state.json", b"{}")
        self.write("game/video.ts", self.content)
        self.write("game/notes.txt", b"private")
        self.write("game/video_2.ts", b"")
        self.write("logs/video.ts", b"not a session")
        self.write("secret.ts", b"secret")

    def write(self, name, content):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(content)

    def run_tool(self, line):
        out, err = io.BytesIO(), io.StringIO()
        with mock.patch.object(copy_videos, "drive_folders", return_value={"sda1": self.root}), mock.patch.object(
            copy_videos.sys, "stdout", io.TextIOWrapper(out, write_through=True)
        ), contextlib.redirect_stderr(err):
            code = copy_videos.main(["--ssh", line])
            copy_videos.sys.stdout.detach()
        return code, out.getvalue(), err.getvalue()

    def test_list(self):
        code, out, _ = self.run_tool("list")
        self.assertEqual(code, 0)
        files = [{"name": "video.ts", "size": len(self.content)}]
        self.assertEqual(json.loads(out), {"recordings": [{"drive": "sda1", "session": "game", "files": files}]})

    def test_send_whole_and_from_the_middle(self):
        checksum = hashlib.sha256(self.content).hexdigest()
        for offset in (0, 1, 1024 * 1024, 1024 * 1024 + 5, len(self.content)):
            code, out, err = self.run_tool(f"send sda1 game video.ts {offset}")
            self.assertEqual((code, err), (0, f"sha256 {checksum}\n"))
            self.assertEqual(out, self.content[offset:])
        self.assertTrue(recording_pause.is_requested())  # sending keeps the pause going

    def test_nothing_else_can_be_sent(self):
        for line in (
            "send sda1 game notes.txt 0",
            "send sda1 .. secret.ts 0",
            "send sda1 game ../../etc/shadow 0",
            "send sda1 logs video.ts 0",
            "send sdb1 game video.ts 0",
            "send sda1 game video.ts -1",
            "send sda1 game video.ts",
            "list; cat /etc/shadow",
            "delete sda1 game video.ts",
            "'",
            "",
        ):
            code, out, _ = self.run_tool(line)
            self.assertNotEqual(code, 0, line)
            self.assertEqual(out, b"", line)

    def test_pause_gives_up_if_the_recorder_does_not_answer(self):
        with mock.patch.object(copy_videos, "_PAUSE_WAIT_S", 0):
            self.assertEqual(self.run_tool("pause")[0], 1)
        self.assertFalse(recording_pause.is_requested())


if __name__ == "__main__":
    unittest.main()
