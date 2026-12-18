#!/usr/bin/env python3
"""DEV ONLY (D27): run the real WeatherPi dashboard on sample data, without a Pi.

Not part of the product: never installed on the Pi, not in the SD card image or the app
installer. It runs the real ``weatherpi.web`` app (and, with --live, the real
``weatherpi.logger.Logger`` loop) against a sample SQLite database, with the fake hardware
adapters (``WEATHERPI_FAKE=1``). It's for looking at the page and the charts before deploying;
it isn't a pretend Pi for the Companion app (there is none, D27).

    python tools/sample-dashboard.py                    # http://127.0.0.1:8080
    python tools/sample-dashboard.py --reset --days 14  # new sample history
    python tools/sample-dashboard.py --clock unsynced   # show the "clock not set" notice
    python tools/sample-dashboard.py --reset --clean    # demo data: no spikes, no missing day

What the sample data has (D30):
* ``--days`` of history at the write interval: a daily cycle (coolest about 05:30, warmest
  about 14:30, station time), different every day, and some rain.
* Rows like the pre-2.1.0 logger stored them: a few with one 85 °C or -127 °C poll averaged
  in (+~6 °C / -~15 °C spikes), a few that are exactly 85.0 or -127.0, and one whole day
  with no readings, so the per-day lines show a gap.

With ``--live`` (the default) the real Logger keeps adding a reading every
``--write-interval`` seconds from a fake probe that now and then returns 85 °C, -127 °C or
nothing; the 2.1.0 logger drops those, so new rows stay clean. Rain tips arrive at random.

The clock notice follows ``<root>/run/systemd/timesync/synchronized`` (timesyncd's flag on the
Pi): create or delete it to switch the notice, or let ``--flip-clock-minutes`` do it.
"""

import argparse
import math
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SAST = timezone(timedelta(hours=2), "SAST")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", default=env("SAMPLE_ROOT")
                   or str(Path(tempfile.gettempdir()) / "weatherpi-sample"),
                   help="folder for the sample database and the clock flag (WEATHERPI_ROOT)")
    p.add_argument("--reset", action="store_true",
                   help="delete the sample database and make a new one")
    p.add_argument("--days", type=int, default=int(env("SAMPLE_DAYS", "10")),
                   help="days of history to seed (default 10)")
    p.add_argument("--clean", action="store_true",
                   help="seed without the old logger's bad rows and the missing day (for demos)")
    p.add_argument("--seed", type=int, default=int(env("SAMPLE_SEED", "2026")),
                   help="random seed for the sample data")
    p.add_argument("--live", action=argparse.BooleanOptionalAction,
                   default=env("SAMPLE_LIVE", "1") == "1",
                   help="run the real logger loop with a fake probe (default: on)")
    p.add_argument("--write-interval", type=int, default=int(env("SAMPLE_WRITE_INTERVAL", "300")),
                   help="live: seconds between stored readings (default 300, the Pi's default)")
    p.add_argument("--history-interval", type=int,
                   default=int(env("SAMPLE_HISTORY_INTERVAL", "300")),
                   help="seeded history: seconds between readings (default 300: 10 polls each)")
    p.add_argument("--cache-ttl", type=int, default=int(env("SAMPLE_CACHE_TTL", "300")),
                   help="dashboard cache in seconds (the Pi uses 300)")
    p.add_argument("--tz", default=env("SAMPLE_TZ", "Africa/Johannesburg"),
                   help="station timezone for 'today' (default Africa/Johannesburg)")
    p.add_argument("--clock", choices=("synced", "unsynced"), default=env("SAMPLE_CLOCK", "synced"),
                   help="start with timesyncd's 'synchronized' flag present or not")
    p.add_argument("--flip-clock-minutes", type=float,
                   default=float(env("SAMPLE_FLIP_CLOCK_MINUTES", "0")),
                   help="toggle the clock flag this often (0 = never)")
    p.add_argument("--host", default=env("SAMPLE_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env("SAMPLE_PORT", "8080")))
    return p.parse_args(argv)


def station_tz(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except (ImportError, KeyError, ValueError):  # no tz database (Windows without tzdata)
        if name == "Africa/Johannesburg":
            return SAST  # no DST, so a fixed offset is exact
        sys.exit(f"Unknown timezone {name!r} here; pip install tzdata")


# ---------- the weather ----------

class Weather:
    """A daily temperature cycle: coolest about 05:30, warmest about 14:30 (station time)."""

    COOLEST, WARMEST = 5.5, 14.5

    def __init__(self, seed: int, tz: tzinfo):
        self.seed = seed
        self.tz = tz
        self._days: dict[date, tuple[float, float]] = {}

    def day(self, d: date) -> tuple[float, float]:
        if d not in self._days:
            r = random.Random(self.seed * 100_003 + d.toordinal())  # the same day every run
            low = r.uniform(9.0, 16.0)
            self._days[d] = (low, low + r.uniform(8.0, 17.0))
        return self._days[d]

    def at(self, ts: datetime) -> float:
        local = ts.astimezone(self.tz)
        d, h = local.date(), local.hour + local.minute / 60 + local.second / 3600
        if self.COOLEST <= h < self.WARMEST:  # warming up to today's high
            lo, hi = self.day(d)
            frac = (h - self.COOLEST) / (self.WARMEST - self.COOLEST)
            return lo + (hi - lo) * (1 - math.cos(math.pi * frac)) / 2
        if h >= self.WARMEST:  # cooling from today's high to tomorrow's low
            hi, lo = self.day(d)[1], self.day(d + timedelta(days=1))[0]
            frac = (h - self.WARMEST) / (24 - self.WARMEST + self.COOLEST)
        else:  # after midnight: still cooling from yesterday's high
            hi, lo = self.day(d - timedelta(days=1))[1], self.day(d)[0]
            frac = (h + 24 - self.WARMEST) / (24 - self.WARMEST + self.COOLEST)
        return hi - (hi - lo) * (1 - math.cos(math.pi * frac)) / 2


# ---------- seeding ----------

def seed(db_path: Path, weather: Weather, rnd: random.Random, days: int, interval: int,
         now: datetime, clean: bool = False) -> dict:
    """History like the pre-2.1.0 logger would have stored it (sentinels averaged in), or with
    ``clean`` like the 2.1.0 logger stores it (no sentinels, no missing day)."""
    polls = max(1, interval // 30)  # the logger polls every 30 s and stores the average
    start = now - timedelta(days=days)
    gap_day = None if clean else (now - timedelta(days=3)).astimezone(weather.tz).date()
    temps, rains, kinds = [], [], {"85 averaged": 0, "-127 averaged": 0, "85.0": 0, "-127.0": 0}
    ts = start
    while ts <= now:
        if ts.astimezone(weather.tz).date() != gap_day:
            value = weather.at(ts) + rnd.gauss(0, 0.25)
            roll = 1.0 if clean else rnd.random()
            if roll < 0.004:
                value += (85.0 - value) / polls
                kinds["85 averaged"] += 1
            elif roll < 0.006:
                value += (-127.0 - value) / polls
                kinds["-127 averaged"] += 1
            elif roll < 0.007:
                value = 85.0
                kinds["85.0"] += 1
            elif roll < 0.0075:
                value = -127.0
                kinds["-127.0"] += 1
            stamp = ts + timedelta(microseconds=rnd.randint(0, 999_999))
            temps.append((stamp.isoformat(), value))
        ts += timedelta(seconds=interval)
    for d in range(days):  # rain on about a third of the days, in short spells
        if rnd.random() < 0.35:
            spell = start + timedelta(days=d, hours=rnd.uniform(12, 20))
            for _ in range(rnd.randint(3, 40)):
                spell += timedelta(seconds=rnd.uniform(20, 300))
                if spell < now:
                    rains.append((spell.isoformat(),))
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany("INSERT INTO temperature_readings (timestamp, temp_c) VALUES (?, ?)",
                         temps)
        conn.executemany("INSERT INTO rain_events (timestamp) VALUES (?)", rains)
        conn.execute("INSERT OR REPLACE INTO status (key, value) VALUES ('last_alive', ?)",
                     (now.isoformat(),))
    conn.close()
    return {"readings": len(temps), "rain tips": len(rains), "no data on": str(gap_day), **kinds}


# ---------- live ----------

def fake_probe(weather: Weather, rnd: random.Random):
    def read() -> float | None:
        roll = rnd.random()
        if roll < 0.03:
            return 85.0  # power-on reset value
        if roll < 0.05:
            return -127.0  # lost probe
        if roll < 0.06:
            return None  # no reading at all
        return round((weather.at(datetime.now(UTC)) + rnd.gauss(0, 0.25)) * 16) / 16  # 12-bit

    return read


def start_live(cfg: dict, db, weather: Weather, rnd: random.Random,
               stop: threading.Event) -> None:
    from weatherpi.logger import Logger

    logger = Logger(cfg, db, read_temperature=fake_probe(weather, rnd))
    threading.Thread(target=logger.run, args=(stop,), daemon=True, name="logger").start()

    def rain() -> None:
        raining = False
        while not stop.wait(30):
            raining = rnd.random() < (0.9 if raining else 0.01)
            if raining and logger.rain_sensor is not None and rnd.random() < 0.5:
                logger.rain_sensor.simulate_tip()

    threading.Thread(target=rain, daemon=True, name="rain").start()


def start_clock_flipper(flag: Path, minutes: float, stop: threading.Event) -> None:
    def flip() -> None:
        while not stop.wait(minutes * 60):
            if flag.exists():
                flag.unlink()
                print("clock flag removed: the page shows the 'clock not set' notice", flush=True)
            else:
                flag.touch()
                print("clock flag set: the notice goes away", flush=True)

    threading.Thread(target=flip, daemon=True, name="clock").start()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    root = Path(args.root).resolve()
    os.environ["WEATHERPI_ROOT"] = str(root)  # read by weatherpi.paths at import
    os.environ["WEATHERPI_FAKE"] = "1"
    sys.path.insert(0, str(REPO / "pi"))

    import uvicorn

    from weatherpi import config as wconfig
    from weatherpi import paths
    from weatherpi.db import Database
    from weatherpi.web.app import create_app

    tz = station_tz(args.tz)
    rnd = random.Random(args.seed)
    weather = Weather(args.seed, tz)

    db_path = paths.DB_FILE
    if args.reset and db_path.parent.exists():
        shutil.rmtree(db_path.parent)
    fresh = not db_path.exists()
    db = Database(db_path)
    if fresh:
        summary = seed(db_path, weather, rnd, args.days, args.history_interval,
                       datetime.now(UTC), clean=args.clean)
        print("seeded", db_path, summary, flush=True)

    flag = paths.TIMESYNC_SYNCED_FILE
    flag.parent.mkdir(parents=True, exist_ok=True)
    if args.clock == "synced":
        flag.touch()
    elif flag.exists():
        flag.unlink()

    cfg = wconfig.load_config(root / "no-config.yaml")
    cfg["database"]["path"] = str(db_path)
    cfg["temp"]["write_interval"] = args.write_interval
    cfg["temp"]["poll_interval"] = min(wconfig.MAX_POLL_INTERVAL, args.write_interval)
    cfg["web"]["cache_ttl"] = args.cache_ttl
    cfg["station"]["name"] = "WeatherPi (sample data)"

    stop = threading.Event()
    if args.live:
        start_live(cfg, db, weather, rnd, stop)
    if args.flip_clock_minutes > 0:
        start_clock_flipper(flag, args.flip_clock_minutes, stop)

    app = create_app(cfg, db, tz=tz, temp_present=lambda: True)
    print(f"Sample dashboard: http://{args.host}:{args.port}/  (data in {root})", flush=True)
    try:
        uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="info")
    finally:
        stop.set()


if __name__ == "__main__":
    main()
