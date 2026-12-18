"""SQLite layer (WAL). Schema unchanged from v1 so v1 backups restore cleanly.

Timestamps are ISO 8601 text in aware UTC (``datetime.isoformat()``, e.g.
``2026-12-11T08:15:00.123456+00:00``; v1 wrote the same format), so range queries compare
strings against bounds made the same way. Always pass aware UTC datetimes as bounds.

Durability: ``synchronous=FULL``. In WAL mode ``NORMAL`` doesn't fsync the WAL at commit (only
at checkpoints, every ~1000 pages), so a power cut could take every rain tip since the last
checkpoint with it, even though each insert had "succeeded" (tests/test_db_durability.py
shows it with a simulated power cut). The station writes a handful of rows an hour, so one
fsync per commit costs nothing measurable and very little SD wear.
"""

import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from weatherpi.hw import INVALID_TEMPS_C

SCHEMA = """
CREATE TABLE IF NOT EXISTS temperature_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    temp_c REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rain_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS status (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_temp_timestamp ON temperature_readings(timestamp);
CREATE INDEX IF NOT EXISTS idx_rain_timestamp ON rain_events(timestamp);
"""

TABLES = ("temperature_readings", "rain_events")

#: ``hw.is_valid_temp`` as SQL, for the daily statistics (D30). The logger drops these values
#: before averaging since 2.1.0; older rows (or a window where every poll was bad) can still
#: hold them. NULL can't be stored (NOT NULL), but is excluded anyway.
def valid_temp_sql(column: str = "temp_c") -> str:
    invalid = ", ".join(repr(float(v)) for v in INVALID_TEMPS_C)
    return f"{column} IS NOT NULL AND {column} NOT IN ({invalid})"


VALID_TEMP_SQL = valid_temp_sql()

#: days per statement in daily_temperature_extremes (3 bound parameters each)
_DAYS_PER_QUERY = 300


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _get_conn(self):
        if getattr(self._local, "conn", None) is None:
            self._local.conn = self._connect()
        try:
            yield self._local.conn
        except Exception:
            self._local.conn.close()
            self._local.conn = None
            raise

    def _init_db(self) -> None:
        with self._get_conn() as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    def insert_temperature(self, timestamp: datetime, temp_c: float) -> int:
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO temperature_readings (timestamp, temp_c) VALUES (?, ?)",
                (timestamp.isoformat(), temp_c),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def insert_rain(self, timestamp: datetime) -> int:
        with self._get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO rain_events (timestamp) VALUES (?)", (timestamp.isoformat(),)
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def set_timestamps(self, table: str, changes: list[tuple[int, datetime]]) -> None:
        """Rewrite the timestamps of rows (used to correct rows logged before the clock synced)."""
        if table not in TABLES:
            raise ValueError(f"unknown table {table!r}")
        with self._get_conn() as conn:
            conn.executemany(
                f"UPDATE {table} SET timestamp = ? WHERE id = ?",  # table is checked against TABLES
                [(ts.isoformat(), rowid) for rowid, ts in changes],
            )
            conn.commit()

    def update_heartbeat(self, timestamp: datetime) -> None:
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO status (key, value) VALUES (?, ?)",
                ("last_alive", timestamp.isoformat()),
            )
            conn.commit()

    def get_heartbeat(self) -> datetime | None:
        with self._get_conn() as conn:
            row = conn.execute("SELECT value FROM status WHERE key = ?", ("last_alive",)).fetchone()
            return datetime.fromisoformat(row[0]) if row and row[0] else None

    def get_temperature_range(
        self, start: datetime, end: datetime, *, valid_only: bool = False
    ) -> list[dict]:
        """Readings with ``start <= timestamp <= end``. ``valid_only`` leaves out the DS18B20
        sentinel rows (D30), for the dashboard; the CSV export keeps every stored row."""
        valid = f" AND {VALID_TEMP_SQL}" if valid_only else ""
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT timestamp, temp_c FROM temperature_readings "
                f"WHERE timestamp >= ? AND timestamp <= ?{valid} ORDER BY timestamp",
                (start.isoformat(), end.isoformat()),
            )
            return [{"timestamp": r[0], "temp_c": r[1]} for r in cursor.fetchall()]

    def first_temperature_time(self) -> datetime | None:
        """The oldest stored temperature's timestamp (an index lookup), or None."""
        with self._get_conn() as conn:
            (first,) = conn.execute("SELECT MIN(timestamp) FROM temperature_readings").fetchone()
            return datetime.fromisoformat(first) if first else None

    def temperature_extremes(self, start: datetime, end: datetime) -> dict:
        """Lowest and highest valid reading with ``start <= timestamp < end`` (D30).

        Returns ``{"count", "min_c", "min_at", "max_c", "max_at"}``; the values are None when
        there's no valid reading. On a tie the earliest reading wins. Runs in SQLite on the
        timestamp index; no rows are loaded into Python.
        """
        bounds = (start.isoformat(), end.isoformat())
        where = f"timestamp >= ? AND timestamp < ? AND {VALID_TEMP_SQL}"
        with self._get_conn() as conn:
            (count,) = conn.execute(
                f"SELECT COUNT(*) FROM temperature_readings WHERE {where}", bounds
            ).fetchone()
            out = {"count": count, "min_c": None, "min_at": None, "max_c": None, "max_at": None}
            if count:
                for key, order in (("min", "ASC"), ("max", "DESC")):
                    ts, temp_c = conn.execute(
                        f"SELECT timestamp, temp_c FROM temperature_readings WHERE {where} "
                        f"ORDER BY temp_c {order}, timestamp ASC LIMIT 1",
                        bounds,
                    ).fetchone()
                    out[f"{key}_c"], out[f"{key}_at"] = temp_c, ts
            return out

    def daily_temperature_extremes(
        self, days: Iterable[tuple[str, datetime, datetime]]
    ) -> list[dict]:
        """Min and max of the valid readings for each ``(label, start, end)`` day (D30).

        ``start``/``end`` are the day's local midnights in UTC (``end`` exclusive), so days
        follow the station's timezone, DST included. One GROUP BY per batch of days; the days
        are the outer loop of the join so each day is an index range on ``timestamp``.
        Days without a valid reading are left out. Returns ``[{"date", "count", "min_c",
        "max_c"}]`` in the order of the days.
        """
        days = [(label, s.isoformat(), e.isoformat()) for label, s, e in days]
        out: list[dict] = []
        with self._get_conn() as conn:
            for i in range(0, len(days), _DAYS_PER_QUERY):
                batch = days[i : i + _DAYS_PER_QUERY]
                values = ", ".join(["(?, ?, ?)"] * len(batch))
                params = [p for day in batch for p in day]
                rows = conn.execute(
                    f"WITH days(day, day_start, day_end) AS (VALUES {values}) "
                    "SELECT d.day, COUNT(t.temp_c), MIN(t.temp_c), MAX(t.temp_c) "
                    # CROSS JOIN keeps `days` as the outer loop (SQLite doesn't reorder it)
                    "FROM days AS d CROSS JOIN temperature_readings AS t "
                    "WHERE t.timestamp >= d.day_start AND t.timestamp < d.day_end "
                    f"AND {valid_temp_sql('t.temp_c')} "
                    "GROUP BY d.day ORDER BY d.day",
                    params,
                ).fetchall()
                out += [
                    {"date": day, "count": n, "min_c": lo, "max_c": hi} for day, n, lo, hi in rows
                ]
        return out

    def get_rain_range(self, start: datetime, end: datetime) -> list[datetime]:
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT timestamp FROM rain_events "
                "WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
                (start.isoformat(), end.isoformat()),
            )
            return [datetime.fromisoformat(r[0]) for r in cursor.fetchall()]

    def get_export_range(self, start: datetime, end: datetime) -> list[tuple]:
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT timestamp, temp_c, NULL FROM temperature_readings "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "UNION ALL "
                "SELECT timestamp, NULL, 1 FROM rain_events "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "ORDER BY timestamp",
                (start.isoformat(), end.isoformat(), start.isoformat(), end.isoformat()),
            )
            return cursor.fetchall()

    def iter_export_range(
        self, start: datetime, end: datetime, batch: int = 2000
    ) -> Iterator[list[tuple]]:
        """Like :meth:`get_export_range`, but yields the rows in batches.

        Uses its own connection (closed when the generator finishes or is closed), so a
        streaming response can be consumed from any thread without holding every row
        in memory at once.
        """
        conn = self._connect()
        try:
            cursor = conn.execute(
                "SELECT timestamp, temp_c, NULL FROM temperature_readings "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "UNION ALL "
                "SELECT timestamp, NULL, 1 FROM rain_events "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "ORDER BY timestamp",
                (start.isoformat(), end.isoformat(), start.isoformat(), end.isoformat()),
            )
            while rows := cursor.fetchmany(batch):
                yield rows
        finally:
            conn.close()

    def row_counts(self) -> dict[str, int]:
        with self._get_conn() as conn:
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}

    def backup_to(self, dest: str | Path) -> None:
        """Consistent copy via the SQLite online backup API (safe while the logger writes)."""
        with self._get_conn() as conn:
            target = sqlite3.connect(str(dest))
            try:
                conn.backup(target)
            finally:
                target.close()

    def close(self) -> None:
        if getattr(self._local, "conn", None) is not None:
            self._local.conn.close()
            self._local.conn = None
