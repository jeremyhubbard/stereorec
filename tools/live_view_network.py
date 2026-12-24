#!/usr/bin/env python3
"""The Wi-Fi network for the live view. Run as root.

  setup    create the network and both passwords (existing ones are kept), then show them
  show     show the passwords again, with QR codes if qrencode is installed
  up       turn the Wi-Fi network on    (done by stereorec-live-view.service)
  down     turn the Wi-Fi off           (done by stereorec-live-view.service)
  enabled  exit code 0 if live_view_enabled is on in config.json

The passwords are only stored on this device, readable by root. Never put them in the
repo: it's public. For new passwords, delete PASSWORD_FILE and NETWORK_FILE, then run setup.
"""

from __future__ import annotations

import configparser
import os
import secrets
import subprocess
import sys
import time
import uuid
from typing import Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stereorec.config import Config  # noqa: E402
from stereorec.live_view import ADDRESS, PORT, WIFI_DEVICE  # noqa: E402
from stereorec.util import atomic_write_bytes  # noqa: E402

NETWORK = "stereorec-live"
SSID = "StereoRec"
NETWORK_FILE = f"/etc/NetworkManager/system-connections/{NETWORK}.nmconnection"
PASSWORD_FILE = "/etc/stereorec-live-view-password"
FIREWALL_TABLE = "stereorec_live"

# Without letters and digits that look alike: people type these on a phone.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_UP_ATTEMPTS = 5
_UP_RETRY_S = 3.0

# pmf=1 turns off "protected management frames", which keep some iPhones from joining.
_NETWORK_TEMPLATE = """[connection]
id={name}
uuid={uuid}
type=wifi
interface-name={device}
autoconnect=false

[wifi]
mode=ap
band=bg
ssid={ssid}

[wifi-security]
key-mgmt=wpa-psk
proto=rsn;
pairwise=ccmp;
group=ccmp;
pmf=1
psk={password}

[ipv4]
method=shared
address1={address}/24

[ipv6]
method=disabled
"""

# Phones get an address (DHCP, DNS) and the page. Everything else on the Pi is closed to
# them, and so is whatever the Pi's network cable leads to.
_FIREWALL = f"""table inet {FIREWALL_TABLE} {{
  chain input {{
    type filter hook input priority -10; policy accept;
    iifname "{WIFI_DEVICE}" udp dport {{ 53, 67 }} accept
    iifname "{WIFI_DEVICE}" tcp dport {{ 53, {PORT} }} accept
    iifname "{WIFI_DEVICE}" drop
  }}
  chain forward {{
    type filter hook forward priority -10; policy accept;
    iifname "{WIFI_DEVICE}" drop
    oifname "{WIFI_DEVICE}" drop
  }}
}}
"""


def new_password(groups: int) -> str:
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(groups))


def run(*command: str, stdin: str = None) -> bool:
    """Run a command; on failure print why."""
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=45)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{command[0]} failed: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"{' '.join(command)}: {result.stderr.strip()}", file=sys.stderr)
    return result.returncode == 0


def firewall_is_up() -> bool:
    try:
        command = ["nft", "list", "table", "inet", FIREWALL_TABLE]
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def write_secret(path: str, content: str) -> None:
    atomic_write_bytes(path, content.encode())  # created readable by its owner only


def setup() -> int:
    if not os.path.exists(PASSWORD_FILE):
        write_secret(PASSWORD_FILE, new_password(2) + "\n")
    if not os.path.exists(NETWORK_FILE):
        write_secret(
            NETWORK_FILE,
            _NETWORK_TEMPLATE.format(
                name=NETWORK,
                uuid=uuid.uuid4(),
                device=WIFI_DEVICE,
                ssid=SSID,
                password=new_password(4),
                address=ADDRESS,
            ),
        )
    if not run("nmcli", "connection", "load", NETWORK_FILE):
        return 1
    return show()


def passwords() -> Tuple[str, str, str]:
    """Name of the Wi-Fi network, its password, and the page's password."""
    network = configparser.ConfigParser(interpolation=None)
    with open(NETWORK_FILE, encoding="utf-8") as fh:
        network.read_file(fh)
    with open(PASSWORD_FILE, encoding="utf-8") as fh:
        page_password = fh.read().strip()
    return network["wifi"]["ssid"], network["wifi-security"]["psk"], page_password


def show() -> int:
    try:
        ssid, password, page_password = passwords()
    except OSError as exc:
        print(f"{exc}. Run setup first, as root.", file=sys.stderr)
        return 1
    print(f"Wi-Fi network:  {ssid}")
    print(f"Wi-Fi password: {password}")
    print(f"Page:           http://{ADDRESS}")
    print(f"Page password:  {page_password}")
    for title, text in (
        ("Join the Wi-Fi", f"WIFI:T:WPA;S:{ssid};P:{password};;"),
        ("Open the page", f"http://{ADDRESS}"),
    ):
        print(f"\n{title}:", flush=True)
        try:
            # Through stdin, so the password doesn't show up in the process list.
            subprocess.run(["qrencode", "-t", "ANSIUTF8"], input=text.encode(), check=False)
        except OSError:
            print("(for QR codes: sudo apt install qrencode)")
            break
    return 0


def up() -> int:
    if not os.path.exists(f"/sys/class/net/{WIFI_DEVICE}"):
        print(
            f"No {WIFI_DEVICE}: is dtoverlay=disable-wifi still in /boot/firmware/config.txt?",
            file=sys.stderr,
        )
        return 1
    # First the firewall, and no Wi-Fi without it.
    if not firewall_is_up() and not run("nft", "-f", "-", stdin=_FIREWALL):
        return 1
    run("rfkill", "unblock", "wifi")
    if run("nmcli", "radio", "wifi", "on"):
        for attempt in range(_UP_ATTEMPTS):
            if attempt:
                time.sleep(_UP_RETRY_S)  # the radio needs a moment after being switched on
            if run("nmcli", "--wait", "30", "connection", "up", NETWORK):
                return 0
    down()
    return 1


def down() -> int:
    if not firewall_is_up():
        return 0  # up() never ran, so this Wi-Fi isn't ours to turn off
    run("nmcli", "connection", "down", NETWORK)
    if not run("nmcli", "radio", "wifi", "off"):
        return 1  # keep the firewall while the Wi-Fi may still be on
    return 0 if run("nft", "delete", "table", "inet", FIREWALL_TABLE) else 1


def enabled() -> int:
    if Config.load().live_view_enabled:
        return 0
    print("live_view_enabled is off in config.json")
    return 1


COMMANDS = {"setup": setup, "show": show, "up": up, "down": down, "enabled": enabled}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    sys.exit(main())
