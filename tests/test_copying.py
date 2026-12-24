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

    def run_tool(self, line, answer=""):
        out, err = io.BytesIO(), io.StringIO()
        folders = {"sda1": self.root, "sdb1": self.root2} if hasattr(self, "root2") else {"sda1": self.root}
        with mock.patch.object(copy_videos, "drive_folders", return_value=folders), mock.patch.object(
            copy_videos.sys, "stdout", io.TextIOWrapper(out, write_through=True)
        ), mock.patch.object(copy_videos.sys, "stdin", io.StringIO(answer)), contextlib.redirect_stderr(err):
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

    # -- deleting

    def second_drive(self):
        """The game goes on on the other drive, and the recorder has stopped."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root2 = tmp.name
        self.rest = os.path.join(tmp.name, "game", "video_3.ts")
        for name, content in (("video_3.ts", b"rest"), ("state.json", b"{}")):
            os.makedirs(os.path.dirname(self.rest), exist_ok=True)
            with open(os.path.join(os.path.dirname(self.rest), name), "wb") as fh:
                fh.write(content)
        recording_pause.request(60)
        recording_pause.confirm(True)
        patch = mock.patch.object(copy_videos, "_fsync_dir")  # not possible on Windows
        self.fsync = patch.start()
        self.addCleanup(patch.stop)

    def delete_line(self, first=None, rest=None):
        first = first or hashlib.sha256(self.content).hexdigest()
        rest = rest or hashlib.sha256(b"rest").hexdigest()
        return f"delete game sda1 video.ts {first} sdb1 video_3.ts {rest}"

    def all_there(self):
        return os.path.exists(os.path.join(self.root, "game", "video.ts")) and os.path.exists(self.rest)

    def test_delete_a_game_on_two_drives(self):
        self.second_drive()
        code, out, err = self.run_tool(self.delete_line(), "delete\n")
        self.assertEqual((code, err, out.decode().split()[-2:]), (0, "", ["ready", "deleted"]))
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "game"))), ["notes.txt", "state.json", "video_2.ts"])
        self.assertEqual(os.listdir(os.path.dirname(self.rest)), ["state.json"])
        self.assertEqual(sorted(os.listdir(self.root)), ["game", "logs", "secret.ts"])
        self.assertEqual(self.fsync.call_count, 2)

    def test_nothing_is_deleted_unless_everything_is_right(self):
        self.second_drive()
        other = "0" * 64
        for line, answer in (
            (self.delete_line(rest=other), "delete\n"),  # only the last one differs
            (self.delete_line(first=other), "delete\n"),
            (self.delete_line(), ""),  # the computer is gone
            (self.delete_line(), "\n"),
            (self.delete_line().replace("video_3.ts", "video_4.ts"), "delete\n"),
            (self.delete_line().replace("video.ts", "../secret.ts"), "delete\n"),
            (self.delete_line().replace("delete game", "delete .."), "delete\n"),
            (self.delete_line().replace("sda1", "sdc1"), "delete\n"),
            (f"delete game sda1 notes.txt {hashlib.sha256(b'private').hexdigest()}", "delete\n"),
            (f"delete logs sda1 video.ts {hashlib.sha256(b'not a session').hexdigest()}", "delete\n"),
            ("delete game", "delete\n"),
            ("delete game sda1 video.ts", "delete\n"),
        ):
            code, out, _ = self.run_tool(line, answer)
            self.assertNotEqual(code, 0, line)
            self.assertNotIn(b"deleted", out)
            self.assertTrue(self.all_there(), line)
        self.assertTrue(os.path.exists(os.path.join(self.root, "secret.ts")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "logs", "video.ts")))

    def test_nothing_is_deleted_while_recording(self):
        self.second_drive()
        recording_pause.confirm(False)
        code, _, err = self.run_tool(self.delete_line(), "delete\n")
        self.assertEqual(code, 1)
        self.assertIn("recording", err)
        recording_pause.confirm(True)

        class Late:  # the pause ends while the computer is still thinking
            def readline(self):
                recording_pause.cancel()
                return "delete\n"

        with mock.patch.object(copy_videos, "drive_folders", return_value={"sda1": self.root, "sdb1": self.root2}), mock.patch.object(
            copy_videos.sys, "stdin", Late()
        ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(copy_videos.main(["--ssh", self.delete_line()]), 1)
        self.assertTrue(self.all_there())

    def test_pause_gives_up_if_the_recorder_does_not_answer(self):
        with mock.patch.object(copy_videos, "_PAUSE_WAIT_S", 0):
            self.assertEqual(self.run_tool("pause")[0], 1)
        self.assertFalse(recording_pause.is_requested())


if __name__ == "__main__":
    unittest.main()
