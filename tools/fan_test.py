#!/usr/bin/env python3
"""Find out how the two enclosure fans behave: which PWM frequency suits them, and how slow they can go.

    sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/fan_test.py
    sudo /opt/stereorec/venv/bin/python /opt/stereorec/tools/fan_test.py --speed 60 --hz 25000

The first form asks what you see and hear, since these fans can't report their speed, and ends with
a summary. The second sets both fans to a speed and leaves them there, e.g. to check for noise in
a recording. For 5 V fans with three wires: 5 V, ground and a PWM input where high means on
(GeeekPi/52Pi F-0011).

Before the first use:

1. With the Pi off, move the LED data wire from GPIO18 (pin 12) to GPIO21 (pin 40). The LEDs and
   the fans can't share the PWM hardware. Set "led_gpio_pin": 21 in config.json.
2. Connect the fans. Red: 5 V (pins 2 and 4). Black: ground (pins 34 and 39).
   Blue: GPIO12 (pin 32) for fan 1 and GPIO13 (pin 33) for fan 2.
3. In /boot/firmware/config.txt, change dtparam=audio=on to off (onboard audio uses the same
   hardware; USB microphones don't), and add this line under [all]. Then restart the Pi.
   dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4
4. Check that the LEDs still work.

The test leaves both fans at full speed when it ends, also after Ctrl-C or a lost connection.
"""

from __future__ import annotations

import argparse
import glob
import os
import signal
import subprocess
import sys
import time
from typing import Dict, List, Optional

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

from stereorec.config import Config  # noqa: E402
from stereorec.util import read_cpu_temp_c  # noqa: E402

FAN_PINS = (12, 13)  # fan 1 is PWM channel 0, fan 2 is channel 1
PWM_PINS = {12, 13, 18, 19}  # all driven by the same PWM hardware
PWM_DEVICE = "20c000.pwm"  # the one behind those pins; the Pi 4 has another for onboard audio
PWM_CLASS = "/sys/class/pwm"
FREQUENCIES = (25000, 10000, 1000, 100)
STEPS = (100, 80, 60, 40, 20)
START_STEPS = (10, 15, 20, 25, 30, 40, 50, 60, 80, 100)
STEP_S = 4.0
STOP_S = 5.0  # long enough for a small fan to stand still


def _read(path: str) -> str:
    with open(path, "r", encoding="ascii") as fh:
        return fh.read().strip()


def _write(path: str, value: int) -> None:
    with open(path, "w", encoding="ascii") as fh:
        fh.write(str(value))


class Fan:
    def __init__(self, chip: str, channel: int):
        self.name = f"Fan {channel + 1} (GPIO{FAN_PINS[channel]})"
        self._dir = os.path.join(chip, f"pwm{channel}")
        if not os.path.isdir(self._dir):
            _write(os.path.join(chip, "export"), channel)

    def set(self, percent: int, hz: int) -> None:
        period = 1_000_000_000 // hz
        old = int(_read(os.path.join(self._dir, "period")))
        if old != period:
            # The kernel refuses a period shorter than the current on-time, and any on-time
            # before the first period is set.
            if old:
                self._put("duty_cycle", 0)
            self._put("period", period)
        self._put("duty_cycle", period * percent // 100)
        self._put("enable", 1)

    def _put(self, name: str, value: int) -> None:
        _write(os.path.join(self._dir, name), value)


def find_chip() -> Optional[str]:
    for chip in sorted(glob.glob(os.path.join(PWM_CLASS, "pwmchip*"))):
        if PWM_DEVICE in os.path.realpath(chip):
            return chip
    return None


def led_problem(config: Config) -> Optional[str]:
    if config.led_enabled and config.led_gpio_pin in PWM_PINS:
        return (
            f"The LEDs are set to GPIO{config.led_gpio_pin}, which uses the same PWM hardware as the fans. "
            'Move their data wire to GPIO21 (pin 40) and set "led_gpio_pin": 21 in config.json.'
        )
    return None


def pin_problem(pin: int) -> Optional[str]:
    """Whether the overlay sends PWM to this pin. None if it does, or if that can't be told."""
    try:
        done = subprocess.run(["pinctrl", "get", str(pin)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode or "PWM" in done.stdout:
        return None
    return f"GPIO{pin} isn't a PWM pin now ({done.stdout.strip()}). Check the dtoverlay line in config.txt."


def yes(question: str) -> bool:
    while True:
        answer = input(f"{question} [y/n] ").strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def test_frequencies(fan: Fan) -> List[int]:
    """The frequencies at which the speed can be controlled, without a disturbing noise."""
    good = []
    for hz in FREQUENCIES:
        while True:
            print(f"\n{fan.name} at {hz} Hz:", end="", flush=True)
            for percent in STEPS:
                print(f" {percent}%", end="", flush=True)
                fan.set(percent, hz)
                time.sleep(STEP_S)
            print()
            if not yes("Show that again?"):
                break
        if yes("Did it get slower in steps?") and yes("Without whining or clicking?"):
            good.append(hz)
    return good


def test_start(fan: Fan, hz: int) -> Optional[int]:
    """The lowest speed in percent at which the fan starts from standstill."""
    print(f"\n{fan.name}: lowest speed at which it starts, at {hz} Hz. It stops before each try.")
    for percent in START_STEPS:
        fan.set(0, hz)
        time.sleep(STOP_S)
        fan.set(percent, hz)
        time.sleep(STEP_S)
        if yes(f"{percent}%: is it turning?"):
            return percent
    return None


def run_test(fans: List[Fan]) -> None:
    for fan in fans:
        fan.set(100, FREQUENCIES[0])
    results: Dict[str, str] = {}
    results["Both turn at full speed"] = "yes" if yes("Are both fans turning?") else "NO"
    results["Air goes in at the low fan and out at the high one"] = (
        "yes" if yes("Does air go in at the low fan and out at the high one?") else "NO"
    )
    for fan in fans:
        others = [other for other in fans if other is not fan]
        for other in others:
            other.set(0, FREQUENCIES[0])
        fan.set(0, FREQUENCIES[0])
        time.sleep(STOP_S)
        results[f"{fan.name}, signal off"] = "stops" if yes(f"\n{fan.name}: does it stand still?") else "KEEPS TURNING"
        fan.set(100, FREQUENCIES[0])
        input(f"Pull only the blue wire of {fan.name} off its pin, wait 5 seconds, then press Enter. ")
        results[f"{fan.name}, blue wire loose"] = "turns" if yes("Is it still turning?") else "stops"
        input("Put the blue wire back, then press Enter. ")
        good = test_frequencies(fan)
        results[f"{fan.name}, good frequencies"] = ", ".join(f"{hz} Hz" for hz in good) or "NONE"
        if good:
            lowest = test_start(fan, good[0])
            results[f"{fan.name}, starts from"] = "NEVER" if lowest is None else f"{lowest}% at {good[0]} Hz"
    print("\nSummary")
    for name, result in results.items():
        print(f"  {name}: {result}")
    temp = read_cpu_temp_c()
    if temp is not None:
        print(f"  CPU now: {temp:.1f} C")


def percentage(text: str) -> int:
    value = int(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be 0 to 100")
    return value


def frequency(text: str) -> int:
    value = int(text)
    if not 10 <= value <= 100_000:
        raise argparse.ArgumentTypeError("must be 10 to 100000")
    return value


def _quit(signum, frame) -> None:
    raise SystemExit(128 + signum)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Test the two enclosure fans.")
    parser.add_argument("--speed", type=percentage, help="only set both fans to this speed in percent, and leave them there")
    parser.add_argument("--hz", type=frequency, default=FREQUENCIES[0], help="PWM frequency for --speed (default: %(default)s)")
    args = parser.parse_args(argv)

    os.environ.setdefault("STEREOREC_CONFIG", os.path.join(REPO_DIR, "config.json"))
    problem = led_problem(Config.load())
    chip = find_chip()
    if problem is None and chip is None:
        problem = "The PWM hardware isn't switched on. Do step 3 at the top of this file, then restart the Pi."
    if problem is None:
        problem = next(filter(None, map(pin_problem, FAN_PINS)), None)
    if problem is not None:
        print(problem, file=sys.stderr)
        return 1

    try:
        fans = [Fan(chip, channel) for channel in range(len(FAN_PINS))]
        if args.speed is not None:
            for fan in fans:
                fan.set(args.speed, args.hz)
            print(f"Both fans are set to {args.speed}% at {args.hz} Hz, until the Pi restarts or this is run again.")
            return 0
    except PermissionError:
        print("Run this with sudo.", file=sys.stderr)
        return 1

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _quit)
    try:
        run_test(fans)
    except (KeyboardInterrupt, EOFError):
        return 130
    finally:
        for fan in fans:
            fan.set(100, FREQUENCIES[0])
    print("\nBoth fans are at full speed now.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
