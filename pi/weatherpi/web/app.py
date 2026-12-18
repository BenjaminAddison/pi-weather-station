"""Dashboard (D24): the v1 dashboard, ported to the weatherpi package.

Endpoints (unchanged from v1): ``/``, ``/health``, ``/api/current``,
``/api/history?range=24h|7d|30d|all``, ``/api/export.csv?range=24h|7d|30d|all``.
v2 additions: ``/api/current`` returns ``rain_mm_today`` and ``temp_present``; ``/api/history``
also takes ``all`` and returns the window's ``start`` and ``end`` (the dashboard's range picker
drives both the charts and the CSV export); Chart.js is served from ``/static`` instead of a CDN.
2.1.0 (D30, D31): ``/api/current`` returns ``today`` (min/max/range with their times) and
``clock_synced``; ``/api/history`` returns ``days`` (each local day's min and max, for the
chart's stepped lines) and ``mm_per_tip`` (the rain chart is in mm);
``/api/daily.csv?range=...`` is the per-day summary. D34: the raw
export's columns are ``time,temp_c,rain_tip,timestamp_utc`` (``time`` is station-local).

"Today" and every day boundary are local midnights in the station's timezone (the Pi's
system timezone, set at claim), converted to UTC to match the stored timestamps.

Build an app with :func:`create_app`. ``weatherpi.web.app:app`` also works (for
``uvicorn weatherpi.web.app:app``); it's created on first access, not at import time.
"""

import csv
import io
import json
import time as _time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from weatherpi import __version__, hw, paths
from weatherpi.config import load_config
from weatherpi.db import Database

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

HISTORY_RANGES = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
EXPORT_EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)
# Handlers run in a threadpool and each thread keeps its own SQLite connection (and page
# cache). AnyIO's default allows 40 threads; a Pi Zero has one core and 512 MB.
WORKER_THREADS = 4


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    anyio.to_thread.current_default_thread_limiter().total_tokens = WORKER_THREADS
    yield


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _reload_system_tz() -> None:
    # The claim (and later admin changes) set the timezone while this service runs;
    # tzset() makes the C library re-read /etc/localtime. Not available on Windows.
    if hasattr(_time, "tzset"):
        _time.tzset()


def local_date(ts: datetime, tz: tzinfo | None = None) -> date:
    """The calendar date of ``ts`` in ``tz`` (None: the system's local timezone)."""
    return ts.astimezone(tz).date() if tz is not None else ts.astimezone().date()


def midnight_utc(day: date, tz: tzinfo | None = None) -> datetime:
    """Local midnight at the start of ``day`` in ``tz`` (None: system local), as aware UTC.

    The offset is resolved for that midnight itself, so it's right on DST-change days too.
    """
    if tz is None:
        # A naive datetime's .astimezone() asks the OS what the local offset was at that time.
        return datetime.combine(day, time()).astimezone(UTC)
    return datetime.combine(day, time(), tzinfo=tz).astimezone(UTC)


def local_midnight_utc(now: datetime, tz: tzinfo | None = None) -> datetime:
    """Start of "today" in ``tz`` (default: the system's local timezone), as an aware UTC time."""
    if tz is None:
        _reload_system_tz()
    return midnight_utc(local_date(now, tz), tz)


def day_windows(first: date, last: date, tz: tzinfo | None = None) -> list:
    """``[(iso_date, start_utc, end_utc)]`` for each local day from ``first`` to ``last``."""
    out = []
    day = first
    while day <= last:
        nxt = day + timedelta(days=1)
        out.append((day.isoformat(), midnight_utc(day, tz), midnight_utc(nxt, tz)))
        day = nxt
    return out


def _as_utc(ts: datetime) -> datetime:
    """Stored timestamps are aware UTC; tolerate naive ones (assume UTC)."""
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


#: the CSV export's local time: Excel reads this as a date and time in any locale (D34)
EXPORT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def export_local_time(stored: str, tz: tzinfo | None) -> str:
    """A stored UTC timestamp as station-local ``YYYY-MM-DD HH:MM:SS`` (D34); "" if it can't be
    read (the row is still exported, with its ``timestamp_utc``)."""
    try:
        ts = _as_utc(datetime.fromisoformat(stored))
    except (TypeError, ValueError):
        return ""
    local = ts.astimezone(tz) if tz is not None else ts.astimezone()
    return local.strftime(EXPORT_TIME_FORMAT)


def _local_hhmm(stored: str | None, tz: tzinfo | None) -> str | None:
    if stored is None:
        return None
    ts = _as_utc(datetime.fromisoformat(stored))
    return (ts.astimezone(tz) if tz is not None else ts.astimezone()).strftime("%H:%M")


def _one_decimal(value: float | None) -> float | None:
    """The dashboard shows temperatures with one decimal; stats are rounded the same way."""
    return None if value is None else round(value, 1)


def _spread(lo: float | None, hi: float | None) -> float | None:
    # From the rounded values, so the Range shown is exactly Max minus Min as shown.
    return None if lo is None or hi is None else round(hi - lo, 1)


def _clock_synced_default() -> bool:
    return paths.TIMESYNC_SYNCED_FILE.exists()


def _json_bytes(obj: Any) -> bytes:
    """JSON exactly as FastAPI's JSONResponse encodes it."""
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


class TTLCache:
    """The v1 in-memory cache: a handful of fixed keys, each kept for ``ttl`` seconds.

    An entry whose expiry is more than ``ttl`` ahead of the clock means the clock was set
    back (NTP correcting a clock that ran ahead, or a time set from the Companion app); it
    is dropped, so a backwards step can't keep an old value on the dashboard for hours.
    """

    def __init__(self, ttl: float, clock: Callable[[], datetime] = _utc_now):
        self.ttl = timedelta(seconds=ttl)
        self._clock = clock
        self._entries: dict[str, tuple[datetime, Any]] = {}

    def get(self, key: str) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expiry, value = entry
        now = self._clock()
        if now < expiry <= now + self.ttl:
            return value
        self._entries.pop(key, None)
        return None

    def set(self, key: str, value: Any) -> None:
        if self.ttl > timedelta(0):
            now = self._clock()
            # Some keys carry the date; drop expired ones so they don't pile up day by day.
            stale = [k for k, (expiry, _) in self._entries.items()
                     if not now < expiry <= now + self.ttl]
            for old in stale:
                del self._entries[old]
            self._entries[key] = (now + self.ttl, value)

    def clear(self) -> None:
        self._entries.clear()


def create_app(
    config: dict | None = None,
    db: Database | None = None,
    *,
    clock: Callable[[], datetime] = _utc_now,
    tz: tzinfo | None = None,
    temp_present: Callable[[], bool] | None = None,
    clock_synced: Callable[[], bool] = _clock_synced_default,
) -> FastAPI:
    """Build the dashboard app.

    ``clock`` (aware UTC "now"), ``tz`` (timezone for "today", default system local),
    ``temp_present`` (is the DS18B20 there?) and ``clock_synced`` (has NTP set the clock since
    boot?) exist for tests and the dev sample dashboard.
    """
    config = config if config is not None else load_config()
    db = db if db is not None else Database(config["database"]["path"])
    web_cfg = config["web"]
    station_name = str(config.get("station", {}).get("name") or "WeatherPi")
    refresh_interval = int(web_cfg["refresh_interval"])
    stale_threshold = int(web_cfg["stale_threshold"])
    mm_per_tip = float(config["rain"]["mm_per_tip"])
    if temp_present is None:
        def temp_present() -> bool:
            return hw.temp_sensor_id() is not None

    cache = TTLCache(float(web_cfg["cache_ttl"]), clock)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    app = FastAPI(title=station_name, version=__version__, docs_url=None, redoc_url=None,
                  lifespan=_lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.state.db = db
    app.state.config = config
    app.state.cache = cache

    # The handlers that touch the database are plain ``def``: FastAPI runs them in its
    # threadpool, so a slow query (a year of history on a Pi Zero) doesn't stall every other
    # request. ``async def`` handlers would run the blocking sqlite calls on the event loop.
    @app.get("/health")
    def health() -> dict:
        heartbeat = db.get_heartbeat()
        now = clock()
        stale_seconds = None
        logger_alive = False
        if heartbeat:
            if heartbeat.tzinfo is None:  # tolerate naive values (assume UTC)
                heartbeat = heartbeat.replace(tzinfo=UTC)
            stale_seconds = int((now - heartbeat).total_seconds())
            logger_alive = stale_seconds <= stale_threshold
        return {
            "status": "ok",
            "logger_alive": logger_alive,
            "last_heartbeat": heartbeat.isoformat() if heartbeat else None,
            "stale_seconds": stale_seconds,
        }

    # ---------- daily min / max (D30) ----------

    def today_stats(now: datetime) -> dict:
        """Today's min, max and range so far, cached like the rest. Both /api/current and the
        last day of /api/history's ``days`` come from here, so they always agree."""
        start = local_midnight_utc(now, tz)
        day = local_date(now, tz)
        key = f"today:{day.isoformat()}"  # a new key at midnight: no stale "today"
        cached = cache.get(key)
        if cached is not None:
            return cached
        end = midnight_utc(day + timedelta(days=1), tz)
        ext = db.temperature_extremes(start, end)
        lo, hi = _one_decimal(ext["min_c"]), _one_decimal(ext["max_c"])
        stats = {
            "date": day.isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "count": ext["count"],
            "min_c": lo,
            "min_at": ext["min_at"],
            "min_time": _local_hhmm(ext["min_at"], tz),
            "max_c": hi,
            "max_at": ext["max_at"],
            "max_time": _local_hhmm(ext["max_at"], tz),
            "range_c": _spread(lo, hi),
        }
        cache.set(key, stats)
        return stats

    def past_days(start: datetime, today: dict) -> list[dict]:
        """Each whole local day from the one holding ``start`` up to yesterday."""
        yesterday = date.fromisoformat(today["date"]) - timedelta(days=1)
        windows = day_windows(local_date(start, tz), yesterday, tz)
        bounds = {label: (s, e) for label, s, e in windows}
        rows = []
        for r in db.daily_temperature_extremes(windows):
            s, e = bounds[r["date"]]
            lo, hi = _one_decimal(r["min_c"]), _one_decimal(r["max_c"])
            rows.append({
                "date": r["date"], "start": s.isoformat(), "end": e.isoformat(),
                "count": r["count"], "min_c": lo, "max_c": hi, "range_c": _spread(lo, hi),
            })
        return rows

    def with_today(days: list[dict], today: dict) -> list[dict]:
        if not today["count"]:
            return days
        keys = ("date", "start", "end", "count", "min_c", "max_c", "range_c")
        return [*days, {k: today[k] for k in keys}]

    # ---------- endpoints ----------

    @app.get("/api/current")
    def current() -> dict:
        now = clock()
        today = today_stats(now)
        # Per date: a value cached before local midnight would show yesterday's rain as today's
        # for up to cache_ttl.
        key = f"current:{today['date']}"
        cached = cache.get(key)
        if cached is not None:
            return {**cached, "today": today}
        today_start = datetime.fromisoformat(today["start"])
        temps = db.get_temperature_range(today_start, now, valid_only=True)
        tips = len(db.get_rain_range(today_start, now))
        payload = {
            "temp_c": temps[-1]["temp_c"] if temps else None,
            "temp_present": bool(temp_present()),
            "rain_today": tips,
            "rain_mm_today": round(tips * mm_per_tip, 3),
            "today_start": today["start"],
            "updated": now.isoformat(),
            "clock_synced": bool(clock_synced()),
        }
        cache.set(key, payload)
        return {**payload, "today": today}

    @app.get("/api/history")
    def history(range: str = "24h") -> Response:
        if range not in HISTORY_RANGES and range != "all":
            range = "24h"
        now = clock()
        today = today_stats(now)
        # Per date as well: after midnight the cached days would be missing yesterday.
        key = f"history:{range}:{today['date']}"
        cached = cache.get(key)
        if cached is None:
            start = now - HISTORY_RANGES[range] if range in HISTORY_RANGES else EXPORT_EARLIEST
            temps = db.get_temperature_range(start, now, valid_only=True)
            rains = db.get_rain_range(start, now)
            if range == "all":  # the window starts at the first reading (or now, if none)
                firsts = [datetime.fromisoformat(temps[0]["timestamp"])] if temps else []
                firsts += rains[:1]
                start = min((_as_utc(t) for t in firsts), default=now)
            head = {
                "temps": temps,
                "rains": [r.isoformat() for r in rains],
                "range": range,
                "start": start.isoformat(),
                "end": now.isoformat(),
            }
            # Encoded once and cached as bytes (the same JSON FastAPI would send): encoding a
            # year of readings took ~1 s and ~45 MB on every request on a fast PC, many times
            # that on a Pi Zero. The object is left open so today's entry can follow it.
            cached = (_json_bytes(head)[:-1], past_days(start, today))
            cache.set(key, cached)
        head_bytes, days = cached
        # Today's entry is added fresh, so the chart's today step matches the Today row.
        tail = {"days": with_today(days, today), "mm_per_tip": mm_per_tip}
        body = head_bytes + b"," + _json_bytes(tail)[1:]
        return Response(content=body, media_type="application/json")

    @app.get("/api/daily.csv")
    def daily_csv(range: str = "all") -> Response:
        """One row per local day: date, min_c, max_c, range_c (D30). Today is so far."""
        now = clock()
        today = today_stats(now)
        if range in HISTORY_RANGES:
            start = now - HISTORY_RANGES[range]
        else:
            range = "all"
            first = db.first_temperature_time()
            start = min(_as_utc(first), now) if first else now
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["date", "min_c", "max_c", "range_c"])
        for d in with_today(past_days(start, today), today):
            writer.writerow([d["date"], f"{d['min_c']:.1f}", f"{d['max_c']:.1f}",
                             f"{d['range_c']:.1f}"])
        filename = f"weatherpi_daily_{range}_{now:%Y%m%d-%H%M%S}.csv"
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/export.csv")
    def export_csv(range: str = "all") -> Response:
        now = clock()
        if range in HISTORY_RANGES:
            start = now - HISTORY_RANGES[range]
        else:
            range, start = "all", EXPORT_EARLIEST

        if tz is None:
            _reload_system_tz()  # the claim may have set the timezone while this runs

        def rows() -> Iterator[str]:
            # Streamed in batches: the whole history never sits in memory as one string.
            buf = io.StringIO()
            writer = csv.writer(buf)
            # D34: local time first (Excel-friendly), the stored UTC value last; B and C
            # unchanged
            writer.writerow(["time", "temp_c", "rain_tip", "timestamp_utc"])
            for batch in db.iter_export_range(start, now):
                for ts, temp_c, rain_tip in batch:
                    writer.writerow([
                        export_local_time(ts, tz),
                        "" if temp_c is None else temp_c,
                        "" if rain_tip is None else rain_tip,
                        ts,
                    ])
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
            yield buf.getvalue()

        filename = f"weatherpi_{range}_{now:%Y%m%d-%H%M%S}.csv"
        return StreamingResponse(
            rows(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "station_name": station_name,
                "refresh_interval": refresh_interval,
                "stale_threshold": stale_threshold,
            },
        )

    return app


_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    # Lazy module attribute ``app`` (PEP 562): importing this module never opens the DB.
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
