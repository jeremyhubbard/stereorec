"""NeoPixel status LEDs: they all show the same color, that of the recorder's state. When the
CPU gets hot, the second one shows the warning color instead. While it's too hot, all of them show
the danger color and the second one blinks.
Disabled or unavailable hardware degrades to a logged no-op everywhere -- a flaky strip must
never affect recording.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional, Tuple

from stereorec.config import Config
from stereorec.states import State
from stereorec.thermal_manager import ZONE_DANGER, ZONE_NORMAL, ZONE_WARNING

logger = logging.getLogger(__name__)

try:
    import board
    import neopixel

    NEOPIXEL_AVAILABLE = True
except (ImportError, NotImplementedError):
    board = None  # type: ignore[assignment]
    neopixel = None  # type: ignore[assignment]
    NEOPIXEL_AVAILABLE = False

THERMAL_PIXEL_INDEX = 1
BLINK_INTERVAL_S = 0.5  # this long on, then this long off
_OFF = (0, 0, 0)


def _release_hardware() -> None:
    """Have the driver let go of the LED hardware now.

    By default it does that when the process exits, which switches the hardware off for
    every process. The updater exits after it has started the recorder: the recorder's
    LEDs would then stay as they are, and its next LED update would hang forever.
    """
    try:
        from adafruit_blinka.microcontroller.bcm283x.neopixel import neopixel_cleanup
    except (ImportError, NotImplementedError):
        return  # not the Pi 4 driver
    neopixel_cleanup()


class LedManager:
    def __init__(self, config: Config):
        self.config = config
        self._strip = None
        # The main thread, the thermal thread and the blinking all use the strip.
        self._lock = threading.Lock()
        self._color: tuple = _OFF  # what the LEDs show unless it's too hot
        self._tried: Optional[tuple] = None  # shown instead of anything else, see try_color()
        self._state: Optional[tuple] = None  # last arguments of set_state()
        self._zone = ZONE_NORMAL
        self._stop_blinking: Optional[threading.Event] = None  # only there while it's too hot
        self._blinked_off = False
        self._failing = False

    def open(self) -> bool:
        if not self.config.led_enabled:
            logger.info("LED strip disabled via config (led_enabled=false)")
            return False
        if not NEOPIXEL_AVAILABLE:
            logger.warning("NeoPixel libraries not available -- LED status disabled")
            return False
        try:
            pin = getattr(board, f"D{self.config.led_gpio_pin}")
            order = getattr(neopixel, self.config.led_pixel_order)
            self._strip = neopixel.NeoPixel(
                pin,
                self.config.led_count,
                brightness=self.config.led_brightness,
                pixel_order=order,
                auto_write=False,
            )
            logger.info(
                "LED strip initialized: %d pixel(s) on GPIO%d",
                self.config.led_count,
                self.config.led_gpio_pin,
            )
            return True
        except Exception:
            logger.exception("Failed to initialize LED strip")
            self._strip = None
            return False

    def set_state(self, state: State, on_backup_drive: bool = False) -> None:
        if self._strip is None:
            return
        self._state = (state, on_backup_drive)
        color = self.config.led_state_colors.get(state.name, _OFF)
        if state == State.RECORDING and on_backup_drive:
            color = self.config.backup_color()
        self._set_color(color)

    def set_thermal_zone(self, zone: str) -> None:
        with self._lock:
            if self._strip is None or zone == self._zone:
                return
            self._zone = zone
            self._end_blinking()
            if zone == ZONE_DANGER:
                self._blinked_off = False
                self._stop_blinking = threading.Event()
                # Its own thread: the main one can be busy for seconds, stopping the recording.
                threading.Thread(
                    target=self._blink, args=(self._stop_blinking,), name="led-blink", daemon=True
                ).start()
            self._draw()

    def set_updating(self) -> None:
        """Show the update-in-progress color.

        Used by tools/check_for_update.py while stereorec.service is stopped
        for a stop -> pull -> restart cycle, so nothing else is driving the LEDs.
        """
        self._set_color(self.config.led_update_color)

    def try_color(self, wanted: Optional[tuple]) -> None:
        """Show this color instead of what the LEDs normally show. None ends it."""
        with self._lock:
            if self._strip is None or wanted == self._tried:
                return
            self._tried = wanted
            self._draw()

    def use_colors(self, config: Config) -> None:
        """Take over the colors, and only those, of a config that was loaded again."""
        self.config.led_state_colors = config.led_state_colors
        self.config.led_thermal_colors = config.led_thermal_colors
        self.config.led_update_color = config.led_update_color
        if self._state is not None:
            self.set_state(*self._state)

    def _set_color(self, color) -> None:
        with self._lock:
            if self._strip is None:  # not opened, or closed in the meantime
                return
            self._color = tuple(color)
            self._draw()

    def _blink(self, stop: threading.Event) -> None:
        while not stop.wait(BLINK_INTERVAL_S):
            with self._lock:
                if stop.is_set():  # while waiting for the lock
                    return
                self._blinked_off = not self._blinked_off
                self._draw()

    def _end_blinking(self) -> None:
        """Call with the lock held."""
        if self._stop_blinking is not None:
            self._stop_blinking.set()
            self._stop_blinking = None

    def _draw(self) -> None:
        """Call with the lock held."""
        color = second = self._color
        if self._tried is not None:
            color = second = self._tried
        elif self._zone == ZONE_WARNING:
            second = self.config.thermal_color(ZONE_WARNING)
        elif self._zone == ZONE_DANGER:
            color = self.config.thermal_color(ZONE_DANGER)
            second = _OFF if self._blinked_off else color
        try:
            for index in range(len(self._strip)):
                self._strip[index] = tuple(second if index == THERMAL_PIXEL_INDEX else color)
            self._strip.show()
            self._failing = False
        except Exception:
            if not self._failing:  # once: blinking would fill the log
                logger.exception("Failed to update the LEDs")
            self._failing = True

    def close(self) -> None:
        """Turn the LEDs off and let go of them, so another process can use them."""
        with self._lock:
            if self._strip is None:
                return
            self._end_blinking()
            try:
                self._strip.fill(_OFF)
                self._strip.show()
            except Exception:
                logger.exception("Failed to blank LED strip")
            self._strip = None
            try:
                _release_hardware()
            except Exception:
                logger.exception("Failed to release the LED hardware")
