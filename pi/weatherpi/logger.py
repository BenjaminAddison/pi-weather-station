"""Sensor loop: temperature averages, rain tips and a heartbeat into SQLite.

Ported from v1 ``logger/weatherpi_logger.py``. Run with ``python3 -m weatherpi.logger``.

* Temperature is polled every ``temp.poll_interval`` seconds; every ``temp.write_interval``
  seconds the average of the valid readings since the last write is stored. A missing sensor
  (``None`` readings) is logged once and never crashes the loop. DS18B20 sentinel values
  (85 °C power-on reset, -127 °C lost probe; ``hw.is_valid_temp``) are dropped before
  averaging, because one of them averaged in shifts the stored value by several degrees (D30).
* Every rain-bucket tip is stored as one ``rain_events`` row (UTC timestamp).
* ``status.last_alive`` is written at startup and every ``logger.heartbeat_interval`` seconds.
* SIGTERM / SIGINT stop the loop cleanly.

Intervals are measured on a monotonic clock, so the wall-clock jump when the Pi (no RTC)
syncs NTP after boot can't stall or burst the writes. Stored timestamps use the wall clock;
rows written before the clock was synchronized are corrected once it is (see
:class:`ClockCorrector`).

A rain tip whose insert fails (database locked or briefly unwritable) is kept in memory and
retried on every poll instead of being dropped.
"""

import logging
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from weatherpi import clock as sysclock
from weatherpi import hw
from weatherpi.config import load_config
from weatherpi.db import Database

log = logging.getLogger("weatherpi.logger")


def _utc_now() -> datetime:
    return datetime.now(UTC)


#: rain tips kept in memory while the database refuses writes (about 280 mm of rain)
MAX_PENDING_TIPS = 1000
#: rows written before the clock synced that are remembered for correction
MAX_UNSYNCED_ROWS = 20000


class ClockCorrector:
    """Fixes the timestamps of rows written while the system clock wasn't synchronized.

    For every such row it remembers the monotonic time it was written. When the clock gets
    a better time, the true time of the row is ``now - (monotonic_now - monotonic_then)``;
    rows that are more than ``threshold`` seconds off are rewritten. Only rows written by this
    process are touched, so nothing older is ever moved.

    "A better time" is either NTP synchronizing the clock, or the clock being *stepped* while
    still unsynchronized: on a station with no network that is the Companion app setting the
    phone's time (``POST /v1/system/time``), or timesyncd restoring its saved time at boot.
    The Pi has no RTC, so after a power cut the clock restarts at the last saved time, behind
    by the length of the outage; without this, every row until someone connected kept that
    wrong date. After a step the rows stay tracked, so a later NTP sync can still fix them.
    """

    def __init__(self, db: Database, synchronized: Callable[[], bool | None],
                 wall: Callable[[], datetime], monotonic: Callable[[], float],
                 threshold: float = 2.0):
        self.db = db
        self._synchronized = synchronized
        self._wall = wall
        self._monotonic = monotonic
        self.threshold = timedelta(seconds=threshold)
        self._rows: list[tuple[str, int, float, datetime]] = []
        self._lock = threading.Lock()
        self._warned = False
        # Range of (wall - monotonic) over the tracked rows: the clock was stepped since one
        # of them was written exactly when the current offset falls outside it.
        self._lo: datetime | None = None
        self._hi: datetime | None = None

    def is_synced(self) -> bool:
        try:
            return self._synchronized() is not False  # unknown counts as synced (no change)
        except Exception:
            log.exception("Checking the clock failed")
            return True

    def remember(self, table: str, rowid: int, mono: float, recorded: datetime) -> None:
        with self._lock:
            if len(self._rows) >= MAX_UNSYNCED_ROWS:
                if not self._warned:
                    log.warning("Clock still not synchronized; no longer tracking new rows")
                    self._warned = True
                return
            self._rows.append((table, rowid, mono, recorded))
            offset = recorded - timedelta(seconds=mono)
            self._lo = offset if self._lo is None else min(self._lo, offset)
            self._hi = offset if self._hi is None else max(self._hi, offset)

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._rows)

    def check(self) -> None:
        """Called on every poll: correct what was remembered once the clock is synchronized
        or has been stepped."""
        wall_now, mono_now = self._wall(), self._monotonic()
        offset = wall_now - timedelta(seconds=mono_now)
        with self._lock:
            if not self._rows or self._lo is None or self._hi is None:
                return
            stepped = (offset - self._lo > self.threshold
                       or self._hi - offset > self.threshold)
        synced = self.is_synced()
        if not synced and not stepped:
            return
        with self._lock:
            rows, self._rows = self._rows, []
        by_table: dict[str, list[tuple[int, datetime]]] = {}
        shifts = []
        keep = []
        for table, rowid, mono, recorded in rows:
            true = wall_now - timedelta(seconds=mono_now - mono)
            if abs(true - recorded) > self.threshold:
                by_table.setdefault(table, []).append((rowid, true))
                shifts.append((true - recorded).total_seconds())
            if not synced:  # still not NTP time: keep tracking in case NTP corrects it again
                keep.append((table, rowid, mono, true))
        try:
            for table, changes in by_table.items():
                self.db.set_timestamps(table, changes)
        except Exception:
            log.exception("Correcting timestamps after the clock changed failed; will retry")
            with self._lock:
                self._rows = rows + self._rows
            return
        with self._lock:
            self._rows = keep + self._rows  # (+ rows other threads added meanwhile)
            offsets = [rec - timedelta(seconds=m) for _, _, m, rec in self._rows]
            self._lo, self._hi = (min(offsets), max(offsets)) if offsets else (None, None)
        if shifts:
            log.warning(
                "Clock %s: corrected %d row(s) written before it (shift %+.0f s to %+.0f s)",
                "synchronized" if synced else "was set", len(shifts), min(shifts), max(shifts))


class Logger:
    """The logger loop. Every external dependency is injectable so tests never really sleep.

    ``clock`` returns the (aware, UTC) wall-clock time used for stored timestamps;
    ``monotonic`` drives the intervals; ``sleep(seconds)`` waits between polls (by default it
    waits on the stop event, so a signal ends the wait immediately).
    """

    def __init__(
        self,
        config: dict,
        db: Database,
        *,
        clock: Callable[[], datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] | None = None,
        read_temperature: Callable[[], float | None] = hw.read_temperature,
        rain_sensor_factory: Callable[..., Any] = hw.RainSensor,
        clock_synchronized: Callable[[], bool | None] = sysclock.synchronized,
    ):
        self.db = db
        self.poll_interval = float(config["temp"]["poll_interval"])
        self.write_interval = float(config["temp"]["write_interval"])
        self.heartbeat_interval = float(config["logger"]["heartbeat_interval"])
        self.rain_pin = int(config["rain"]["gpio_pin"])
        self.rain_bounce = float(config["rain"]["bounce_time"])
        self.rain_glitch_filter = float(config["rain"].get("glitch_filter", 0.005))

        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._read_temperature = read_temperature
        self._rain_sensor_factory = rain_sensor_factory

        self.rain_sensor: Any = None
        self.temp_buffer: list[float] = []
        self._last_write = 0.0
        self._last_heartbeat = 0.0
        # "ok" | "missing" | "invalid"; None = not read yet. Only changes are logged.
        self._sensor_state: str | None = None
        self._started = False
        self.clock_fix = ClockCorrector(db, clock_synchronized, clock, monotonic)
        # (wall time, monotonic time, clock synced?) of tips not yet in the database
        self._pending_rain: deque[tuple[datetime, float, bool]] = deque()
        self._rain_lock = threading.Lock()
        self._dropped_tips = 0

    # ---------- lifecycle ----------

    def start(self) -> None:
        """Attach the rain sensor and write the startup heartbeat."""
        log.info(
            "Starting logger (rain pin=%s, tip gap=%ss, glitch filter=%ss, poll=%ss, write=%ss, "
            "heartbeat=%ss, db=%s)",
            self.rain_pin,
            self.rain_bounce,
            self.rain_glitch_filter,
            self.poll_interval,
            self.write_interval,
            self.heartbeat_interval,
            self.db.path,
        )
        self.rain_sensor = self._rain_sensor_factory(
            self.rain_pin,
            self.on_rain_tip,
            bounce_time=self.rain_bounce,
            glitch_filter=self.rain_glitch_filter,
        )
        now = self._monotonic()
        self._last_write = now
        self._write_heartbeat(now)
        self._started = True

    def stop(self) -> None:
        if self.rain_sensor is not None:
            try:
                self.rain_sensor.close()
            except Exception:
                log.exception("Error closing rain sensor")
            self.rain_sensor = None
        self._flush_pending_rain()
        if self._pending_rain:
            log.error("Stopping with %d rain tip(s) that could not be saved",
                      len(self._pending_rain))
        self.db.close()
        self._started = False
        log.info("Logger stopped cleanly")

    def run(self, stop_event: threading.Event) -> None:
        """Poll until ``stop_event`` is set, keeping a steady ``poll_interval`` cadence."""
        sleep = self._sleep or (lambda seconds: stop_event.wait(seconds))
        self.start()
        try:
            next_poll = self._monotonic()
            while not stop_event.is_set():
                self.step()
                next_poll += self.poll_interval
                delay = next_poll - self._monotonic()
                if delay < 0:  # fell behind (slow sensor read, suspended): don't burst
                    next_poll = self._monotonic()
                    delay = 0.0
                if not stop_event.is_set():
                    sleep(delay)
        finally:
            self.stop()

    # ---------- one poll ----------

    def step(self) -> None:
        """Read the sensor once, then write the average and the heartbeat if they're due."""
        if not self._started:
            raise RuntimeError("Logger.start() must be called before step()")
        self._flush_pending_rain()
        self.clock_fix.check()
        self._poll_temperature()
        now = self._monotonic()
        # Half a poll of slack: a poll landing at 299.998 s still counts as the 300 s one,
        # otherwise timer jitter would stretch every window by a whole poll interval.
        slack = self.poll_interval / 2
        if now - self._last_write >= self.write_interval - slack:
            self._flush_temperature(now)
        if now - self._last_heartbeat >= self.heartbeat_interval - slack:
            self._write_heartbeat(now)

    def _poll_temperature(self) -> None:
        try:
            temp = self._read_temperature()
        except Exception:
            log.exception("Temperature read failed")
            temp = None
        if temp is None:
            state = "missing"
        elif not hw.is_valid_temp(temp):
            state = "invalid"
        else:
            state = "ok"
        if state != self._sensor_state:
            if state == "ok":
                log.info("Temperature sensor reading OK (%.2f C)", temp)
            elif state == "missing":
                log.warning("Temperature sensor not found or unreadable; skipping readings")
            else:
                log.warning("Temperature sensor gave %.1f C (not a real reading); skipping it",
                            temp)
            self._sensor_state = state
        if state == "ok":
            self.temp_buffer.append(temp)

    def _flush_temperature(self, now: float) -> None:
        # The window restarts even when there was nothing to write, so each stored value is
        # the average of (at most) one write_interval of readings.
        self._last_write = now
        if not self.temp_buffer:
            return
        avg = sum(self.temp_buffer) / len(self.temp_buffer)
        synced = self.clock_fix.is_synced()
        wall = self._clock()
        try:
            rowid = self.db.insert_temperature(wall, avg)
        except Exception:
            log.exception("Temperature insert failed (%d readings kept)", len(self.temp_buffer))
            return
        if not synced:
            self.clock_fix.remember("temperature_readings", rowid, now, wall)
        self.temp_buffer.clear()

    def _write_heartbeat(self, now: float) -> None:
        try:
            self.db.update_heartbeat(self._clock())
            self._last_heartbeat = now
        except Exception:
            log.exception("Heartbeat write failed")

    # ---------- rain (called from the gpiozero thread) ----------

    def on_rain_tip(self) -> None:
        tip = (self._clock(), self._monotonic(), self.clock_fix.is_synced())
        with self._rain_lock:
            if len(self._pending_rain) >= MAX_PENDING_TIPS:
                self._pending_rain.popleft()
                self._dropped_tips += 1
                log.error("Rain backlog full: %d tip(s) lost so far", self._dropped_tips)
            self._pending_rain.append(tip)
        self._flush_pending_rain()

    def _flush_pending_rain(self) -> None:
        """Write queued tips in order; on failure keep them for the next try (each poll)."""
        with self._rain_lock:
            while self._pending_rain:
                wall, mono, synced = self._pending_rain[0]
                try:
                    rowid = self.db.insert_rain(wall)
                except Exception:
                    log.exception("Rain insert failed; %d tip(s) kept to retry",
                                  len(self._pending_rain))
                    return
                self._pending_rain.popleft()
                if not synced:
                    self.clock_fix.remember("rain_events", rowid, mono, wall)


def main() -> None:
    logging.basicConfig(
        stream=sys.stdout, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    config = load_config()
    db = Database(config["database"]["path"])
    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: object) -> None:
        log.info("Received signal %s, stopping", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    Logger(config, db).run(stop_event)


if __name__ == "__main__":
    main()
