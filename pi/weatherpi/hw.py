"""Hardware adapters (sensors + LED). Real on the Pi; in-memory fakes when WEATHERPI_FAKE=1.

Shared by the logger (W1) and the agent (W2). Keep the public functions stable.
"""

import glob
import math
import os
import threading
import time
from collections.abc import Callable

from weatherpi import paths

W1_GLOB = str(paths.ROOT / "sys/bus/w1/devices/28-*/w1_slave")
LED_DIR = str(paths.ROOT / "sys/class/leds/ACT")


# ---------- temperature (DS18B20 over 1-Wire sysfs) ----------

#: DS18B20 values that are never real readings (D30): 85.0 °C is the power-on reset value
#: (read before a conversion finished, e.g. after a brown-out), -127.0 °C is what drivers
#: report for a lost or disconnected probe. Both pass the CRC check, so they need their own.
INVALID_TEMPS_C = (85.0, -127.0)


def is_valid_temp(celsius: float | None) -> bool:
    """True for a usable reading: not missing, not NaN, not a DS18B20 sentinel value.

    The logger drops invalid polls before averaging; ``db.VALID_TEMP_SQL`` is the same rule
    in SQL, for rows stored before 2.1.0.
    """
    return celsius is not None and not math.isnan(celsius) and celsius not in INVALID_TEMPS_C

class _FakeTemp:
    present = True
    celsius: float | None = 21.5
    sensor_id = "28-00000fake001"


FAKE_TEMP = _FakeTemp()


def temp_sensor_id() -> str | None:
    if paths.FAKE:
        return FAKE_TEMP.sensor_id if FAKE_TEMP.present else None
    found = sorted(glob.glob(W1_GLOB))
    return os.path.basename(os.path.dirname(found[0])) if found else None


#: the DS18B20's measuring range; anything outside is a bad read
TEMP_MIN_C, TEMP_MAX_C = -55.0, 125.0
#: scratchpad temperature after power-on, before any conversion (reads back as 85.000 C with a
#: valid CRC, e.g. after a brown-out on a solar supply or a marginal parasite-power pull-up)
POWER_ON_RESET_MILLI_C = 85000


def parse_w1_slave(text: str) -> float | None:
    """Degrees C from the kernel's w1_slave text, or None if the read can't be trusted.

    Rejects: a CRC failure ("NO"); the 85.000 C power-on value; an all-zero scratchpad (the
    data line held low: the CRC of nine zero bytes is zero, so the kernel says "YES" and
    reports 0.000 C); and anything outside the sensor's range.
    """
    lines = text.splitlines()
    if len(lines) < 2 or not lines[0].strip().endswith("YES") or "t=" not in lines[1]:
        return None
    raw = lines[0].split(":", 1)[0].split()
    if len(raw) == 9 and all(b == "00" for b in raw):
        return None
    try:
        milli = int(lines[1].rsplit("t=", 1)[1].strip())
    except ValueError:
        return None
    if milli == POWER_ON_RESET_MILLI_C:
        return None
    celsius = milli / 1000.0
    if not TEMP_MIN_C <= celsius <= TEMP_MAX_C:
        return None
    return celsius


def read_temperature(retries: int = 3) -> float | None:
    """Return degrees C, or None if no sensor / bad read after retries."""
    if paths.FAKE:
        return FAKE_TEMP.celsius if FAKE_TEMP.present else None
    found = sorted(glob.glob(W1_GLOB))
    if not found:
        return None
    for _ in range(retries):
        try:
            with open(found[0], encoding="ascii", errors="replace") as f:
                value = parse_w1_slave(f.read())
            if value is not None:
                return value
        except OSError:
            pass
        time.sleep(0.2)
    return None


# ---------- rain gauge (reed switch, pull-up) ----------
#
# How a tip looks on GPIO 17: the bucket's magnet sweeps past the reed switch, which closes for
# roughly 50-150 ms (contact bounce settles in under a millisecond) and opens again.
#
# lgpio's debounce (what gpiozero's ``bounce_time`` sets with the lgpio pin factory, see
# lgGpioSetDebounce / xDebWatEvt in lgpio's lgPthAlerts.c) is a *glitch filter*: an edge is
# only reported once the level has stayed the same for the whole debounce time. With the old
# ``bounce_time: 0.5`` every closure shorter than 500 ms was thrown away, i.e. tips were lost.
# RPi.GPIO's ``bouncetime`` meant something else (ignore edges for N ms *after* one), which is
# what the setting was written for.
#
# So now: lgpio gets a short glitch filter (``rain.glitch_filter``, default 5 ms: longer than
# the contact bounce, far shorter than a closure), and ``rain.bounce_time`` keeps its RPi.GPIO
# meaning, the minimum time between two counted tips, applied here to the edge timestamps.

#: lgpio's filter must stay well below the shortest real closure (~50 ms)
MAX_GLITCH_FILTER = 0.02


class TipFilter:
    """Accepts a closing edge as a tip unless it comes within ``min_interval`` seconds of the
    last accepted one. Works on the edges' own timestamps, so a backlog in callback delivery
    (e.g. a slow database write) can't merge two real tips into one."""

    def __init__(self, min_interval: float, diff: Callable[[float, float], float] | None = None):
        self.min_interval = max(0.0, float(min_interval))
        self._diff = diff or (lambda later, earlier: later - earlier)
        self._last: float | None = None

    def accept(self, ticks: float) -> bool:
        if self._last is not None and self._diff(ticks, self._last) < self.min_interval:
            return False
        self._last = ticks
        return True


def _tip_button_class(gpiozero_module):
    class _TipButton(gpiozero_module.Button):
        """A Button that remembers the timestamp of the edge being handled."""

        edge_ticks: float | None = None

        def _pin_changed(self, ticks, state):
            self.edge_ticks = ticks
            super()._pin_changed(ticks, state)

    return _TipButton


class RainSensor:
    """Calls on_tip() for every bucket tip. Fake mode: call .simulate_tip() yourself."""

    def __init__(
        self,
        gpio_pin: int,
        on_tip: Callable[[], None],
        bounce_time: float = 0.5,
        glitch_filter: float = 0.005,
        pin_factory=None,
    ):
        self._on_tip = on_tip
        self._button = None
        self._filter: TipFilter | None = None
        if not paths.FAKE or pin_factory is not None:
            import gpiozero  # apt: python3-gpiozero (+ python3-lgpio pin factory)

            glitch = min(max(0.0, float(glitch_filter)), MAX_GLITCH_FILTER)
            button_cls = _tip_button_class(gpiozero)
            self._button = button_cls(
                gpio_pin, pull_up=True, bounce_time=glitch or None, pin_factory=pin_factory
            )
            self._filter = TipFilter(bounce_time, self._button.pin_factory.ticks_diff)
            self._button.when_pressed = self._pressed

    def _pressed(self) -> None:
        button = self._button
        ticks = getattr(button, "edge_ticks", None)
        if ticks is None:
            ticks = button.pin_factory.ticks()
        if self._filter is None or self._filter.accept(ticks):
            self._on_tip()

    def simulate_tip(self) -> None:
        self._on_tip()

    def level(self) -> int | None:
        """1 = open (idle), 0 = closed (magnet at switch); None in fake mode."""
        if self._button is None:
            return None
        return 0 if self._button.is_pressed else 1

    def close(self) -> None:
        if self._button is not None:
            self._button.close()


# ---------- ACT LED ----------

_led_lock = threading.Lock()
FAKE_LED_EVENTS: list[str] = []


def _led_write(name: str, value: str) -> None:
    try:
        with open(os.path.join(LED_DIR, name), "w", encoding="ascii") as f:
            f.write(value)
    except OSError:
        pass


def led_blink(pattern: str) -> None:
    """pattern: 'success' (3 quick) or 'fail' (1 long). Blocks ~1-1.5 s; restores mmc0 trigger."""
    if paths.FAKE:
        FAKE_LED_EVENTS.append(pattern)
        return
    with _led_lock:
        _led_write("trigger", "none")
        steps = [(0.15, 0.15)] * 3 if pattern == "success" else [(1.5, 0.0)]
        for on, off in steps:
            _led_write("brightness", "1")
            time.sleep(on)
            _led_write("brightness", "0")
            time.sleep(off)
        _led_write("trigger", "mmc0")
