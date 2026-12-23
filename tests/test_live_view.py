"""The live view: password, pictures on request only, and never in the recorder's way."""

import contextlib
import http.client
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tests import fakes  # noqa: F401  must come before stereorec imports
from stereorec import app, live_view, preview
from stereorec.config import Config
from tools import live_view_network

PASSWORD = "abcd-efgh"


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class Frame:
    """A tiny stand-in for the reduced numpy picture."""

    shape = (2, 3, 3)

    def tobytes(self):
        return bytes(range(18))


class PageTest(unittest.TestCase):
    def setUp(self):
        self.pictures = mock.Mock()
        self.pictures.get.return_value = b"jpeg"
        patch = mock.patch.object(live_view, "_WRONG_PASSWORD_DELAY_S", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        self.server = live_view.LiveViewServer(("127.0.0.1", 0), PASSWORD, self.pictures)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, method, path, body=None, cookie=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body, {"Cookie": cookie} if cookie else {})
        reply = connection.getresponse()
        return reply.status, reply.read(), reply.headers

    def log_in(self):
        status, _, headers = self.ask("POST", "/login", f"password={PASSWORD}")
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        return headers["Set-Cookie"].split(";")[0]

    def test_nothing_without_the_password(self):
        for cookie in (None, "stereorec=", "stereorec=guess", "stereorec=\u00e9", "=;;"):
            self.assertEqual(self.ask("GET", "/picture", cookie=cookie)[0], 401)
            status, body, _ = self.ask("GET", "/", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertIn(b"Password", body)
            self.assertNotIn(b"/picture", body)
        self.pictures.get.assert_not_called()
        self.assertIsNone(self.server.last_picture_request)

    def test_wrong_passwords(self):
        for body in ("password=wrong", "password=", "", "other=1", "password=%ff"):
            status, page, headers = self.ask("POST", "/login", body)
            self.assertEqual(status, 403, body)
            self.assertIn(b"isn't right", page)
            self.assertNotIn("Set-Cookie", headers)

    def test_picture_after_logging_in(self):
        cookie = self.log_in()
        self.assertIn(b"/picture", self.ask("GET", "/", cookie=cookie)[1])
        status, body, headers = self.ask("GET", "/picture", cookie=cookie)
        self.assertEqual((status, body), (200, b"jpeg"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIsNotNone(self.server.last_picture_request)

    def test_phone_keyboard_adds_a_space(self):
        self.assertEqual(self.ask("POST", "/login", f"password={PASSWORD}+")[0], 303)

    def test_no_picture_available(self):
        self.pictures.get.return_value = None
        self.assertEqual(self.ask("GET", "/picture", cookie=self.log_in())[0], 503)

    def test_other_addresses(self):
        cookie = self.log_in()
        for path in ("/config.json", "/../config.json", "/picture.ppm"):
            self.assertEqual(self.ask("GET", path, cookie=cookie)[0], 404)
        self.assertEqual(self.ask("POST", "/picture", "x", cookie=cookie)[0], 400)
        self.assertEqual(self.ask("POST", "/login", "x" * 1001)[0], 400)

    def test_guessing_in_parallel_is_not_faster(self):
        start = time.monotonic()
        guesses = [
            threading.Thread(target=self.server.check_password, args=("wrong",)) for _ in range(5)
        ]
        for guess in guesses:
            guess.start()
        for guess in guesses:
            guess.join()
        self.assertGreaterEqual(time.monotonic() - start, 0.24)

    def test_refuses_to_run_without_a_password(self):
        with self.assertRaises(ValueError):
            live_view.LiveViewServer(("127.0.0.1", 0), "", self.pictures)


class HandoverTest(unittest.TestCase):
    """Recorder side and page side together, through a real folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.copies = []
        for name, value in (("_POLL_S", 0.01), ("_MIN_INTERVAL_S", 0.01), ("_FRAME_WAIT_S", 0.2)):
            self.patch(preview, name, value)
        self.patch(preview, "_copy_small", self.copy)
        self.patch(live_view, "_PICTURE_WAIT_S", 0.5)
        self.tap = preview.PreviewTap(self.dir)
        self.pictures = live_view.PictureSource(self.dir, convert=lambda ppm: ppm)

    def patch(self, *args):
        patch = mock.patch.object(*args)
        patch.start()
        self.addCleanup(patch.stop)

    def copy(self, request):
        self.copies.append(request)
        return Frame()

    def run_camera(self):
        self.tap.start()
        self.addCleanup(self.tap.stop)
        done = threading.Event()

        def frames():
            while not done.wait(0.01):
                self.tap.on_frame("frame")

        thread = threading.Thread(target=frames, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(done.set)

    def test_one_copy_per_request_and_none_otherwise(self):
        self.run_camera()
        time.sleep(0.2)
        self.assertEqual(self.copies, [])
        self.assertEqual(self.pictures.get(), b"P6 3 2 255\n" + bytes(range(18)))
        time.sleep(0.2)
        self.assertEqual(len(self.copies), 1)

    def test_everyone_watching_shares_a_picture(self):
        self.run_camera()
        watchers = [threading.Thread(target=self.pictures.get) for _ in range(8)]
        for watcher in watchers:
            watcher.start()
        for watcher in watchers:
            watcher.join()
        self.assertEqual(len(self.copies), 1)

    def test_an_old_picture_is_never_shown(self):
        with open(os.path.join(self.dir, preview.PICTURE_NAME), "wb") as fh:
            fh.write(b"from the last game")
        self.assertIsNone(self.pictures.get())  # no recorder running

    def test_page_not_running(self):
        self.tap._dir = os.path.join(self.dir, "missing")
        self.run_camera()
        time.sleep(0.1)
        self.assertTrue(self.tap._thread.is_alive())
        self.assertEqual(self.copies, [])

    def test_a_failing_copy_turns_it_off_quietly(self):
        self.patch(preview, "_copy_small", mock.Mock(side_effect=KeyError("YUV420")))
        self.run_camera()
        self.assertIsNone(self.pictures.get())
        self.tap._thread.join(2)
        self.assertFalse(self.tap._thread.is_alive())
        self.tap._wanted.set()
        self.tap.on_frame("frame")  # must not raise

    def test_slow_copies_turn_it_off(self):
        self.patch(preview, "_SLOW_COPY_S", -1.0)
        self.tap.start()
        for _ in range(preview._MAX_SLOW_COPIES):
            self.assertFalse(self.tap._given_up)
            self.tap._wanted.set()
            self.tap.on_frame("frame")
        self.tap._thread.join(2)
        self.assertFalse(self.tap._thread.is_alive())


class RealPictureTest(unittest.TestCase):
    def test_colors_and_size(self):
        try:
            import io

            import numpy
            from PIL import Image
        except ImportError:
            self.skipTest("needs numpy and Pillow")
        for fmt, pixel in (("XBGR8888", (200, 100, 20, 255)), ("XRGB8888", (20, 100, 200, 255))):
            full = numpy.zeros((1080, 1920, 4), numpy.uint8)
            full[:] = pixel
            fake = types.ModuleType("picamera2")
            fake.MappedArray = lambda *args: contextlib.nullcontext(mock.Mock(array=full))
            request = mock.Mock(config={"main": {"format": fmt}})
            with mock.patch.dict(sys.modules, {"picamera2": fake}):
                small = preview._copy_small(request)
            self.assertFalse(numpy.shares_memory(small, full))
            with tempfile.TemporaryDirectory() as tmp:
                preview.PreviewTap(tmp)._write(small)
                with open(os.path.join(tmp, preview.PICTURE_NAME), "rb") as fh:
                    jpeg = live_view._to_jpeg(fh.read())
            image = Image.open(io.BytesIO(jpeg))
            self.assertEqual((image.format, image.size), ("JPEG", (960, 540)))
            for got, expected in zip(image.getpixel((400, 300)), (200, 100, 20)):
                self.assertAlmostEqual(got, expected, delta=4)


class SwitchOffTest(unittest.TestCase):
    def reason(self, phones, temp=50.0, last_picture=None):
        """(reason, minutes until it switched off), with a clock that only sleep() moves."""
        clock = [1000.0]
        server = mock.Mock(last_picture_request=last_picture)

        def sleep(seconds):
            clock[0] += seconds
            self.assertLess(clock[0], 10000, "never switched off")

        with mock.patch.object(live_view.time, "monotonic", lambda: clock[0]), mock.patch.object(
            live_view, "phones_connected", lambda: phones(clock[0] - 1000)
        ), mock.patch.object(live_view, "read_cpu_temp_c", return_value=temp):
            reason = live_view.wait_until_done(server, Config(), sleep)
        return reason, (clock[0] - 1000) / 60

    def test_nobody_connected(self):
        reason, minutes = self.reason(lambda now: 0)
        self.assertIn("nobody", reason)
        self.assertAlmostEqual(minutes, 10, delta=0.2)

    def test_ten_minutes_after_the_last_phone_left(self):
        minutes = self.reason(lambda now: 1 if now < 1800 else 0)[1]
        self.assertAlmostEqual(minutes, 40, delta=0.4)

    def test_phones_cannot_be_counted(self):
        self.assertAlmostEqual(self.reason(lambda now: None)[1], 10, delta=0.2)
        minutes = self.reason(lambda now: None, last_picture=1300.0)[1]
        self.assertAlmostEqual(minutes, 15, delta=0.2)

    def test_too_hot_even_with_someone_watching(self):
        reason, minutes = self.reason(lambda now: 1, temp=75.0)
        self.assertIn("75.0C", reason)
        self.assertEqual(minutes, 0)

    def test_counting_phones(self):
        out = "Station aa:bb (on wlan0)\n\tinactive time: 1 ms\nStation cc:dd (on wlan0)\n"
        done = mock.Mock(returncode=0, stdout=out)
        with mock.patch.object(live_view.subprocess, "run", return_value=done):
            self.assertEqual(live_view.phones_connected(), 2)
        with mock.patch.object(live_view.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(live_view.phones_connected())


class NetworkTest(unittest.TestCase):
    def commands(self, action, fails=(), firewall=False):
        """The commands ``action`` runs, up to their first few words, and its exit code."""
        ran = []

        def run(*command, stdin=None):
            ran.append(" ".join(command))
            return not any(ran[-1].startswith(fail) for fail in fails)

        def firewall_is_up():
            changes = [c for c in ran if c.startswith("nft")]
            return changes[-1].startswith("nft -f") if changes else firewall

        with mock.patch.object(live_view_network, "run", run), mock.patch.object(
            live_view_network, "firewall_is_up", firewall_is_up
        ), mock.patch.object(live_view_network.os.path, "exists", return_value=True), mock.patch.object(
            live_view_network.time, "sleep"
        ):
            return action(), ran

    def test_firewall_comes_first(self):
        code, ran = self.commands(live_view_network.up)
        self.assertEqual(code, 0)
        self.assertEqual(ran[0], "nft -f -")
        self.assertIn("connection up stereorec-live", ran[-1])

    def test_no_wifi_without_the_firewall(self):
        code, ran = self.commands(live_view_network.up, fails=["nft"])
        self.assertEqual((code, ran), (1, ["nft -f -"]))

    def test_wifi_is_switched_off_if_the_network_fails(self):
        code, ran = self.commands(live_view_network.up, fails=["nmcli --wait"])
        self.assertEqual(code, 1)
        self.assertEqual(ran[-2], "nmcli radio wifi off")
        self.assertTrue(ran[-1].startswith("nft delete"))

    def test_down_leaves_other_wifi_alone(self):
        self.assertEqual(self.commands(live_view_network.down), (0, []))

    def test_firewall_stays_while_the_wifi_may_be_on(self):
        code, ran = self.commands(live_view_network.down, fails=["nmcli radio"], firewall=True)
        self.assertEqual(code, 1)
        self.assertFalse(any(c.startswith("nft delete") for c in ran))

    def test_setup_keeps_existing_passwords(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {"NETWORK_FILE": os.path.join(tmp, "n"), "PASSWORD_FILE": os.path.join(tmp, "p")}

            def write(path, content):
                with open(path, "w") as fh:
                    fh.write(content)

            with mock.patch.multiple(
                live_view_network, run=mock.Mock(return_value=True), write_secret=write, **files
            ), mock.patch.object(live_view_network.subprocess, "run"), mock.patch("builtins.print") as out:
                self.assertEqual(live_view_network.setup(), 0)
                first = [call[0][0] for call in out.call_args_list]
                out.reset_mock()
                self.assertEqual(live_view_network.setup(), 0)
                self.assertEqual([call[0][0] for call in out.call_args_list], first)
        wifi, page = first[1].split()[-1], first[3].split()[-1]
        self.assertRegex(wifi, r"^\w{4}(-\w{4}){3}$")
        self.assertRegex(page, r"^\w{4}-\w{4}$")


class AppTest(unittest.TestCase):
    def test_off_by_default(self):
        recorder = app.RecorderApp(Config())
        self.assertIsNone(recorder.preview)
        self.assertIsNone(recorder.camera_manager._frame_tap)

    def test_enabled(self):
        recorder = app.RecorderApp(Config(live_view_enabled=True))
        request = mock.Mock()
        with mock.patch.object(recorder.preview, "on_frame"):
            recorder.camera_manager.set_frame_tap(recorder.preview.on_frame)
            recorder.camera_manager._pre_callback(request)
            recorder.preview.on_frame.assert_called_once_with(request)


if __name__ == "__main__":
    unittest.main()
