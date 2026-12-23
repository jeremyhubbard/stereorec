"""The live view page: python -m stereorec.live_view

Run by systemd/stereorec-live-view.service as an unprivileged user, on the Wi-Fi network
that tools/live_view_network.py makes. It exits when nobody has been connected for a
while, and the service then turns the Wi-Fi off.

It never touches the camera or the drives. It asks the recorder for a picture through
stereorec/preview.py, and only while someone who knows the password has the page open.
"""

from __future__ import annotations

import hmac
import io
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import parse_qs

from stereorec.config import Config
from stereorec.preview import LIVE_DIR, PICTURE_NAME, WANTED_NAME

logger = logging.getLogger(__name__)

ADDRESS = "10.5.5.1"
PORT = 80
WIFI_DEVICE = "wlan0"
PASSWORD_CREDENTIAL = "page-password"

_PICTURE_MAX_AGE_S = 1.5
_PICTURE_WAIT_S = 4.0
_JPEG_QUALITY = 70
_WRONG_PASSWORD_DELAY_S = 1.0
_MAX_FORM_BYTES = 1000
_CHECK_INTERVAL_S = 10.0
_COOKIE = "stereorec"

_HEAD = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>StereoRec</title><style>
body { margin: 0; padding: 12px; background: #111; color: #eee; font: 18px sans-serif; }
input, button { font: inherit; padding: 10px; margin: 8px 0; box-sizing: border-box; width: 100%; }
form { max-width: 360px; margin: 15vh auto 0; }
#eyes { display: flex; flex-wrap: wrap; gap: 8px; }
.eye { flex: 1 1 320px; aspect-ratio: 16 / 9; overflow: hidden; background: #222; }
.eye img { display: block; width: 200%; height: 100%; }
.right img { margin-left: -100%; }
.flipped .eye { transform: rotate(180deg); }
#flip { width: auto; margin-top: 0; }
</style></head><body>
"""

LOGIN_PAGE = (
    _HEAD
    + """<form method="post" action="/login">
<label for="password">Password for the live view</label>
<input id="password" name="password" type="password" autocomplete="current-password" autofocus>
<button>Open</button><p>MESSAGE</p></form></body></html>
"""
)

# The recording holds both eyes side by side, each squeezed to half its width. The button is
# for cameras mounted upside down. Like the stitching, it turns each eye where it is.
LIVE_PAGE = (
    _HEAD
    + """<p id="status">Waiting for a picture...</p>
<button id="flip" type="button">Flip 180&deg;</button>
<div id="eyes"><div class="eye"><img alt=""></div><div class="eye right"><img alt=""></div></div>
<script>
const images = document.querySelectorAll("img"), status = document.getElementById("status");
const eyes = document.getElementById("eyes");
// The phone remembers the choice. If it refuses to store it, the button still works.
try { eyes.classList.toggle("flipped", localStorage.getItem("flipped") === "yes"); } catch (error) {}
document.getElementById("flip").onclick = () => {
  const flipped = eyes.classList.toggle("flipped");
  try { localStorage.setItem("flipped", flipped ? "yes" : "no"); } catch (error) {}
};
let shown = null;
async function next() {
  if (!document.hidden) {
    try {
      const reply = await fetch("/picture", {cache: "no-store"});
      if (reply.status === 401) { location.reload(); return; }
      if (reply.ok) {
        const url = URL.createObjectURL(await reply.blob());
        images.forEach(image => { image.src = url; });
        if (shown) URL.revokeObjectURL(shown);
        shown = url;
        status.textContent = "Live, a new picture about every 2 seconds";
      } else {
        status.textContent = "No new picture. The camera may not be recording right now.";
      }
    } catch (error) {
      status.textContent = "No connection. Check that the phone is still on the camera's Wi-Fi.";
    }
  }
  setTimeout(next, 2000);
}
next();
</script></body></html>
"""
)


def _to_jpeg(ppm: bytes) -> bytes:
    from PIL import Image  # installed along with Picamera2

    out = io.BytesIO()
    Image.open(io.BytesIO(ppm)).save(out, "JPEG", quality=_JPEG_QUALITY)
    return out.getvalue()


class PictureSource:
    """Gets pictures from the recorder: one at a time, shared by everyone watching."""

    def __init__(self, directory: str = LIVE_DIR, convert: Callable[[bytes], bytes] = _to_jpeg):
        self._wanted = os.path.join(directory, WANTED_NAME)
        self._picture = os.path.join(directory, PICTURE_NAME)
        self._convert = convert
        self._lock = threading.Lock()
        self._jpeg: Optional[bytes] = None
        self._time = 0.0

    def get(self) -> Optional[bytes]:
        """A picture taken just now, or None if the recorder doesn't deliver one."""
        with self._lock:
            if self._time and time.monotonic() - self._time < _PICTURE_MAX_AGE_S:
                return self._jpeg  # also remembers a failure, so waits don't add up
            self._jpeg = self._fetch()
            self._time = time.monotonic()
            return self._jpeg

    def _fetch(self) -> Optional[bytes]:
        try:
            # An old picture must never pass for a live one.
            if os.path.exists(self._picture):
                os.unlink(self._picture)
            with open(self._wanted, "wb"):
                pass
            deadline = time.monotonic() + _PICTURE_WAIT_S
            while time.monotonic() < deadline:
                time.sleep(0.05)
                try:
                    with open(self._picture, "rb") as fh:
                        return self._convert(fh.read())
                except FileNotFoundError:
                    continue
            os.unlink(self._wanted)
        except FileNotFoundError:
            pass  # the recorder took the request at the last moment
        except Exception:
            logger.exception("Could not get a picture")
        return None


class LiveViewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, password: str, pictures: PictureSource):
        if not password:
            raise ValueError("the live view needs a password")
        self.password = password.encode()
        self.pictures = pictures
        # Changes at every start, so nobody stays logged in from an earlier game.
        self.session = secrets.token_urlsafe(32)
        self.last_picture_request: Optional[float] = None
        self._login_lock = threading.Lock()
        super().__init__(address, Handler)

    def check_password(self, attempt: str) -> bool:
        with self._login_lock:  # one at a time, so guessing in parallel doesn't help
            if hmac.compare_digest(attempt.encode(), self.password):
                return True
            time.sleep(_WRONG_PASSWORD_DELAY_S)
            return False

    def handle_error(self, request, client_address) -> None:
        logger.debug("Connection from %s failed", client_address, exc_info=True)


class Handler(BaseHTTPRequestHandler):
    server: LiveViewServer
    server_version = "StereoRec"
    sys_version = ""
    timeout = 10  # seconds an idle connection is kept

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(200, LIVE_PAGE if self._logged_in() else LOGIN_PAGE.replace("MESSAGE", ""))
        elif self.path == "/picture":
            if not self._logged_in():
                self._send(401, "")
                return
            self.server.last_picture_request = time.monotonic()
            jpeg = self.server.pictures.get()
            if jpeg is None:
                self._send(503, "")
            else:
                self._send(200, jpeg, "image/jpeg")
        else:
            self._send(404, "")

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if self.path != "/login" or not 0 <= length <= _MAX_FORM_BYTES:
            self._send(400, "")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        # Phone keyboards like to add a space at the end.
        if self.server.check_password(form.get("password", [""])[0].strip()):
            cookie = f"{_COOKIE}={self.server.session}; HttpOnly; SameSite=Strict; Path=/"
            self._send(303, "", headers={"Location": "/", "Set-Cookie": cookie})
        else:
            logger.warning("Wrong live view password from %s", self.client_address[0])
            self._send(403, LOGIN_PAGE.replace("MESSAGE", "That password isn't right."))

    def _logged_in(self) -> bool:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(_COOKIE)
        except CookieError:
            return False
        return cookie is not None and hmac.compare_digest(
            cookie.value.encode(), self.server.session.encode()
        )

    def _send(self, status: int, body, content_type="text/html; charset=utf-8", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args) -> None:
        logger.debug(format, *args)


def phones_connected() -> Optional[int]:
    """How many phones are on the Wi-Fi, or None if that can't be read."""
    try:
        result = subprocess.run(
            ["iw", "dev", WIFI_DEVICE, "station", "dump"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return sum(line.startswith("Station ") for line in result.stdout.splitlines())


def wait_until_done(server: LiveViewServer, config: Config, sleep=time.sleep) -> str:
    """Returns the reason for turning the live view off, once there is one."""
    last_used = time.monotonic()
    warned = False
    while True:
        phones = phones_connected()
        if phones is None and not warned:
            logger.warning("Can't count the connected phones -- going by who has the page open")
            warned = True
        if phones:
            last_used = time.monotonic()
        last_used = max(last_used, server.last_picture_request or last_used)
        if time.monotonic() - last_used >= config.live_view_idle_minutes * 60:
            return f"nobody was connected for {config.live_view_idle_minutes:g} minutes"
        sleep(_CHECK_INTERVAL_S)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Config.load()
    config.log_problems()
    path = os.path.join(os.environ.get("CREDENTIALS_DIRECTORY", ""), PASSWORD_CREDENTIAL)
    with open(path, encoding="utf-8") as fh:
        password = fh.read().strip()
    server = LiveViewServer((ADDRESS, PORT), password, PictureSource())
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    logger.info("Live view at http://%s", ADDRESS)
    logger.info("Turning the live view off: %s", wait_until_done(server, config))
    return 0


if __name__ == "__main__":
    sys.exit(main())
