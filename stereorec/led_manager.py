"""NeoPixel status LEDs: pixel 0 mirrors the state machine, pixel 1 (if present)
mirrors the thermal zone. Disabled or unavailable hardware degrades to a
logged no-op everywhere -- a flaky strip must never affect recording.
"""

from __future__ import annotations

import logging
import threading
from typing import Dict, Optional, Tuple

from stereorec.config import Config
from stereorec.states import State

logger = logging.getLogger(__name__)

try:
    import board
    import neopixel

    NEOPIXEL_AVAILABLE = True
except (ImportError, NotImplementedError):
    board = None  # type: ignore[assignment]
    neopixel = None  # type: ignore[assignment]
    NEOPIXEL_AVAILABLE = False

STATE_PIXEL_INDEX = 0
THERMAL_PIXEL_INDEX = 1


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
        # The thermal thread and the main thread both set pixels.
        self._lock = threading.Lock()
        self._colors: Dict[int, tuple] = {}  # what each pixel normally shows now
        self._tried: Optional[Tuple[int, tuple]] = None  # shown on one of them instead, see try_color()
        self._state: Optional[tuple] = None  # last arguments of set_state()
        self._zone: Optional[str] = None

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
        color = self.config.led_state_colors.get(state.name, (0, 0, 0))
        if state == State.RECORDING and on_backup_drive:
            color = self.config.backup_color()
        self._set_pixel(STATE_PIXEL_INDEX, color)

    def set_thermal_zone(self, zone: str) -> None:
        if self._strip is None or self.config.led_count < 2:
            return
        self._zone = zone
        color = self.config.led_thermal_colors.get(zone, (0, 0, 0))
        self._set_pixel(THERMAL_PIXEL_INDEX, color)

    def set_updating(self) -> None:
        """Show the update-in-progress color on the state pixel.

        Used by tools/check_for_update.py while stereorec.service is stopped
        for a stop -> pull -> restart cycle, so nothing else is driving pixel 0.
        """
        if self._strip is None:
            return
        self._set_pixel(STATE_PIXEL_INDEX, self.config.led_update_color)

    def try_color(self, wanted: Optional[Tuple[int, tuple]]) -> None:
        """Show (pixel, color) instead of what that pixel normally shows. None ends it."""
        with self._lock:
            if self._strip is None or wanted == self._tried:
                return
            before, self._tried = self._tried, wanted
            for index in {one[0] for one in (before, wanted) if one and 0 <= one[0] < self.config.led_count}:
                self._draw(index)

    def use_colors(self, config: Config) -> None:
        """Take over the colors, and only those, of a config that was loaded again."""
        self.config.led_state_colors = config.led_state_colors
        self.config.led_thermal_colors = config.led_thermal_colors
        self.config.led_update_color = config.led_update_color
        if self._state is not None:
            self.set_state(*self._state)
        if self._zone is not None:
            self.set_thermal_zone(self._zone)

    def _set_pixel(self, index: int, color) -> None:
        with self._lock:
            if self._strip is None:  # closed in the meantime
                return
            self._colors[index] = tuple(color)
            self._draw(index)

    def _draw(self, index: int) -> None:
        """Call with the lock held."""
        color = self._colors.get(index, (0, 0, 0))
        if self._tried is not None and self._tried[0] == index:
            color = tuple(self._tried[1])
        try:
            self._strip[index] = color
            self._strip.show()
        except Exception:
            logger.exception("Failed to update LED pixel %d", index)

    def close(self) -> None:
        """Turn the LEDs off and let go of them, so another process can use them."""
        with self._lock:
            if self._strip is None:
                return
            try:
                self._strip.fill((0, 0, 0))
                self._strip.show()
            except Exception:
                logger.exception("Failed to blank LED strip")
            self._strip = None
            try:
                _release_hardware()
            except Exception:
                logger.exception("Failed to release the LED hardware")
