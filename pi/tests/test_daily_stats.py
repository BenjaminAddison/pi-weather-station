"""Daily min / max / range (D30): the DB queries, the API, the daily CSV and the spike query.

The station's day is the local calendar day in Africa/Johannesburg (SAST, UTC+2, no DST), so
"today" at NOW (13:00Z = 15:00 SAST) runs from 2026-12-10T22:00Z. Timestamps are stored as
aware UTC ISO text, the same format v1 wrote.
"""

import copy
import csv
import io
import sqlite3
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from weatherpi import config, hw
from weatherpi.db import VALID_TEMP_SQL, Database
from weatherpi.web.app import create_app, day_windows

SAST = timezone(timedelta(hours=2), "SAST")
NOW = datetime(2026, 12, 11, 13, 0, tzinfo=UTC)  # 15:00 SAST
TODAY_START = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)  # 00:00 SAST
SPIKES_SQL = Path(__file__).resolve().parents[1] / "scripts" / "find-temp-spikes.sql"


def make_config(**web) -> dict:
    cfg = copy.deepcopy(config.load_config(Path("does-not-exist.yaml")))
    cfg["web"].update({"cache_ttl": 0, **web})
    return cfg


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "db" / "weatherpi.db")
    yield database
    database.close()


def sast(day: int, hh: int, mm: int = 0) -> datetime:
    """A December 2026 SAST wall time, as aware UTC."""
    return datetime(2026, 12, day, hh, mm, tzinfo=SAST).astimezone(UTC)


def raw_insert(db: Database, rows: list[tuple[str, float | None]]) -> None:
    """Insert exact timestamp strings (e.g. v1's), bypassing Database.insert_temperature."""
    conn = sqlite3.connect(db.path)
    with conn:
        conn.executemany(
            "INSERT INTO temperature_readings (timestamp, temp_c) VALUES (?, ?)", rows
        )
    conn.close()


def client_for(db, cfg=None, clock=lambda: NOW, **kw) -> TestClient:
    kw.setdefault("tz", SAST)
    kw.setdefault("clock_synced", lambda: True)
    return TestClient(create_app(cfg or make_config(), db, clock=clock, **kw))


@pytest.fixture
def normal_day(db):
    """Today: a cool morning and a warm afternoon. Yesterday: colder and hotter, so any leak
    across midnight shows up in today's numbers."""
    for hh, mm, t in [(0, 10, 15.2), (5, 40, 11.4), (9, 0, 18.0), (14, 15, 27.9)]:
        db.insert_temperature(sast(11, hh, mm), t)
    for hh, mm, t in [(3, 0, 6.0), (13, 0, 33.3), (23, 59, 14.0)]:
        db.insert_temperature(sast(10, hh, mm), t)
    return db


# ---------- validity rule ----------

@pytest.mark.parametrize("value, ok", [
    (21.5, True), (0.0, True), (-5.0, True), (84.9, True),
    (85.0, False), (-127.0, False), (None, False), (float("nan"), False),
])
def test_is_valid_temp(value, ok):
    assert hw.is_valid_temp(value) is ok


def test_sql_rule_matches_python_rule(db):
    values = [21.5, 85.0, -127.0, 0.0, 84.9, -126.9]
    raw_insert(db, [(f"2026-12-11T0{i}:00:00+00:00", v) for i, v in enumerate(values)])
    conn = sqlite3.connect(db.path)
    kept = [r[0] for r in conn.execute(
        f"SELECT temp_c FROM temperature_readings WHERE {VALID_TEMP_SQL} ORDER BY timestamp"
    )]
    conn.close()
    assert kept == [v for v in values if hw.is_valid_temp(v)]


# ---------- DB: today's extremes ----------

def test_extremes_normal_day(normal_day):
    ext = normal_day.temperature_extremes(TODAY_START, TODAY_START + timedelta(days=1))
    assert ext["count"] == 4
    assert ext["min_c"] == 11.4 and ext["min_at"] == sast(11, 5, 40).isoformat()
    assert ext["max_c"] == 27.9 and ext["max_at"] == sast(11, 14, 15).isoformat()


def test_extremes_empty(db):
    assert db.temperature_extremes(TODAY_START, NOW) == {
        "count": 0, "min_c": None, "min_at": None, "max_c": None, "max_at": None,
    }


def test_extremes_skip_sentinels_and_tie_goes_to_earliest(db):
    for hh, t in [(1, 85.0), (2, 20.0), (3, -127.0), (4, 12.0), (5, 12.0), (6, 85.0)]:
        db.insert_temperature(sast(11, hh), t)
    ext = db.temperature_extremes(TODAY_START, NOW)
    assert ext["count"] == 3
    assert (ext["min_c"], ext["min_at"]) == (12.0, sast(11, 4).isoformat())
    assert (ext["max_c"], ext["max_at"]) == (20.0, sast(11, 2).isoformat())


def test_extremes_only_sentinels_is_empty(db):
    db.insert_temperature(sast(11, 1), 85.0)
    db.insert_temperature(sast(11, 2), -127.0)
    assert db.temperature_extremes(TODAY_START, NOW)["count"] == 0


def test_midnight_sast_not_midnight_utc(db):
    # 23:59 SAST yesterday is 21:59Z, 00:00 SAST today is exactly 22:00Z (start included),
    # 01:30 SAST today is 23:30Z: still "yesterday" in UTC, but today here.
    db.insert_temperature(sast(10, 23, 59), 40.0)
    db.insert_temperature(TODAY_START, 18.0)
    db.insert_temperature(sast(11, 1, 30), 16.0)
    ext = db.temperature_extremes(TODAY_START, TODAY_START + timedelta(days=1))
    assert ext["count"] == 2
    assert ext["max_c"] == 18.0 and ext["max_at"] == "2026-12-10T22:00:00+00:00"
    assert ext["min_c"] == 16.0


def test_v1_timestamp_format_rows(db):
    # v1 wrote datetime.now(timezone.utc).isoformat(): microseconds and "+00:00", and no
    # fraction at all when the microseconds happen to be 0. These strings are from v1's DB
    # format, moved to the test day.
    raw_insert(db, [
        ("2026-12-10T21:59:59.999999+00:00", 50.0),  # 23:59:59.999999 SAST yesterday
        ("2026-12-10T22:00:00+00:00", 14.649799999999999),  # zero microseconds, at midnight
        ("2026-12-11T03:40:15.345819+00:00", 11.937),
        ("2026-12-11T12:00:00.000001+00:00", 30.0),  # 14:00 SAST
    ])
    ext = db.temperature_extremes(TODAY_START, TODAY_START + timedelta(days=1))
    assert ext["count"] == 3
    assert ext["min_at"] == "2026-12-11T03:40:15.345819+00:00"
    assert ext["max_c"] == 30.0


# ---------- DB: per-day extremes ----------

def test_daily_extremes_groups_by_local_day(normal_day):
    windows = day_windows(date(2026, 12, 9), date(2026, 12, 11), SAST)
    assert windows[2] == ("2026-12-11", TODAY_START, TODAY_START + timedelta(days=1))
    rows = normal_day.daily_temperature_extremes(windows)
    assert rows == [  # the 9th has no readings: left out
        {"date": "2026-12-10", "count": 3, "min_c": 6.0, "max_c": 33.3},
        {"date": "2026-12-11", "count": 4, "min_c": 11.4, "max_c": 27.9},
    ]


def test_daily_extremes_skip_sentinels(db):
    db.insert_temperature(sast(11, 1), 85.0)
    db.insert_temperature(sast(11, 2), 19.0)
    db.insert_temperature(sast(11, 3), -127.0)
    (row,) = db.daily_temperature_extremes(day_windows(date(2026, 12, 11), date(2026, 12, 11),
                                                       SAST))
    assert (row["count"], row["min_c"], row["max_c"]) == (1, 19.0, 19.0)


def test_daily_extremes_many_days_batched(db):
    start = date(2025, 1, 1)
    for i in range(700):  # more than one batch of days
        db.insert_temperature(datetime(2025, 1, 1, 10, tzinfo=UTC) + timedelta(days=i), i % 30)
    rows = db.daily_temperature_extremes(day_windows(start, start + timedelta(days=699), SAST))
    assert len(rows) == 700
    assert rows[0]["date"] == "2025-01-01"
    assert rows[-1]["date"] == (start + timedelta(days=699)).isoformat()


def test_daily_extremes_use_the_timestamp_index(db):
    # Days must be the outer loop with an index range on timestamp, not a full scan per day.
    conn = sqlite3.connect(db.path)
    plan = " ".join(r[-1] for r in conn.execute(
        "EXPLAIN QUERY PLAN WITH days(day, day_start, day_end) AS (VALUES ('d', 'a', 'b')) "
        "SELECT d.day, MIN(t.temp_c) FROM days AS d CROSS JOIN temperature_readings AS t "
        "WHERE t.timestamp >= d.day_start AND t.timestamp < d.day_end GROUP BY d.day"
    ))
    conn.close()
    assert "idx_temp_timestamp" in plan


def test_day_windows_follow_dst():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        london = zoneinfo.ZoneInfo("Europe/London")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database here (pip install tzdata)")
    (_, start, end), = day_windows(date(2026, 3, 29), date(2026, 3, 29), london)
    assert end - start == timedelta(hours=23)  # clocks go forward that night


# ---------- API: /api/current "today" ----------

def test_current_today_normal_day(normal_day):
    today = client_for(normal_day).get("/api/current").json()["today"]
    assert today == {
        "date": "2026-12-11",
        "start": "2026-12-10T22:00:00+00:00",
        "end": "2026-12-11T22:00:00+00:00",
        "count": 4,
        "min_c": 11.4, "min_at": sast(11, 5, 40).isoformat(), "min_time": "05:40",
        "max_c": 27.9, "max_at": sast(11, 14, 15).isoformat(), "max_time": "14:15",
        "range_c": 16.5,
    }


def test_current_today_empty_is_null_not_zero(db):
    today = client_for(db).get("/api/current").json()["today"]
    assert today["count"] == 0
    assert today["min_c"] is None and today["max_c"] is None and today["range_c"] is None
    assert today["min_time"] is None and today["max_time"] is None


def test_current_today_single_reading_range_zero(db):
    db.insert_temperature(sast(11, 7, 5), 13.26)
    today = client_for(db).get("/api/current").json()["today"]
    assert (today["min_c"], today["max_c"], today["range_c"]) == (13.3, 13.3, 0.0)
    assert today["min_time"] == today["max_time"] == "07:05"


def test_current_today_range_is_difference_of_shown_values(db):
    # 27.94 -> 27.9 and 11.46 -> 11.5: the raw range 16.48 would show as 16.5,
    # but the page shows Max 27.9 and Min 11.5, so the Range must read 16.4.
    db.insert_temperature(sast(11, 5), 11.46)
    db.insert_temperature(sast(11, 14), 27.94)
    today = client_for(db).get("/api/current").json()["today"]
    assert (today["min_c"], today["max_c"], today["range_c"]) == (11.5, 27.9, 16.4)


def test_current_today_ignores_sentinels(db):
    for hh, t in [(1, -127.0), (2, 17.0), (3, 85.0), (4, 21.0)]:
        db.insert_temperature(sast(11, hh), t)
    today = client_for(db).get("/api/current").json()["today"]
    assert (today["count"], today["min_c"], today["max_c"]) == (2, 17.0, 21.0)


def test_current_today_with_sensor_offline(normal_day, monkeypatch):
    # The probe is gone now, but today's earlier readings still count.
    monkeypatch.setattr(hw.FAKE_TEMP, "present", False)
    data = client_for(normal_day, temp_present=None).get("/api/current").json()
    assert data["temp_present"] is False
    assert data["today"]["min_c"] == 11.4 and data["today"]["max_c"] == 27.9


def test_current_day_rolls_over_at_midnight_sast_not_utc(db):
    db.insert_temperature(sast(11, 23, 0), 22.0)  # 21:00Z on the 11th
    at = sast(12, 0, 30)  # 22:30Z on the 11th: still the 11th in UTC, the 12th in SAST
    today = client_for(db, clock=lambda: at).get("/api/current").json()["today"]
    assert today["date"] == "2026-12-12" and today["count"] == 0


@pytest.mark.parametrize("synced", [True, False])
def test_current_reports_clock_synced(db, synced):
    data = client_for(db, clock_synced=lambda: synced).get("/api/current").json()
    assert data["clock_synced"] is synced


def test_clock_synced_default_reads_timesyncd_flag(db, tmp_path, monkeypatch):
    from weatherpi import paths

    flag = tmp_path / "run/systemd/timesync/synchronized"
    monkeypatch.setattr(paths, "TIMESYNC_SYNCED_FILE", flag)
    app = create_app(make_config(), db, clock=lambda: NOW, tz=SAST)
    assert TestClient(app).get("/api/current").json()["clock_synced"] is False
    flag.parent.mkdir(parents=True)
    flag.touch()
    assert TestClient(app).get("/api/current").json()["clock_synced"] is True


def test_today_cache_is_per_date(db):
    now = [sast(11, 23, 58)]
    client = client_for(db, make_config(cache_ttl=300), clock=lambda: now[0])
    db.insert_temperature(sast(11, 23, 0), 22.0)
    assert client.get("/api/current").json()["today"]["date"] == "2026-12-11"
    now[0] = sast(12, 0, 1)  # 3 minutes later, within the TTL, but a new day
    today = client.get("/api/current").json()["today"]
    assert today["date"] == "2026-12-12" and today["count"] == 0


# ---------- API: /api/history "days" ----------

def test_history_24h_has_yesterday_and_today(normal_day):
    data = client_for(normal_day).get("/api/history?range=24h").json()
    days = data["days"]
    assert [d["date"] for d in days] == ["2026-12-10", "2026-12-11"]
    # Yesterday is the whole local day, not just the part inside the 24 h window.
    assert (days[0]["min_c"], days[0]["max_c"], days[0]["range_c"]) == (6.0, 33.3, 27.3)
    assert days[0]["start"] == "2026-12-09T22:00:00+00:00"
    assert days[0]["end"] == "2026-12-10T22:00:00+00:00"


def test_history_today_step_matches_today_row(normal_day):
    client = client_for(normal_day)
    today = client.get("/api/current").json()["today"]
    last = client.get("/api/history?range=24h").json()["days"][-1]
    assert last == {k: today[k] for k in last}
    assert set(last) == {"date", "start", "end", "count", "min_c", "max_c", "range_c"}


def test_history_today_stays_in_step_when_cached_at_different_times(db):
    # The history for a range can be cached earlier than "today" was last refreshed;
    # today's step must still match the Today row.
    now = [NOW]
    client = client_for(db, make_config(cache_ttl=300), clock=lambda: now[0])
    db.insert_temperature(sast(11, 9), 20.0)
    client.get("/api/current")  # today cached until +300 s
    now[0] = NOW + timedelta(seconds=200)
    client.get("/api/history?range=7d")  # 7d cached until +500 s
    now[0] = NOW + timedelta(seconds=301)  # today expires; 7d doesn't
    db.insert_temperature(sast(11, 14, 3), 25.0)
    today = client.get("/api/current").json()["today"]
    last = client.get("/api/history?range=7d").json()["days"][-1]
    assert today["max_c"] == last["max_c"] == 25.0


def test_history_days_skip_empty_days_and_today_without_data(db):
    db.insert_temperature(sast(7, 12), 20.0)
    db.insert_temperature(sast(9, 12), 22.0)
    days = client_for(db).get("/api/history?range=7d").json()["days"]
    assert [d["date"] for d in days] == ["2026-12-07", "2026-12-09"]


def test_history_all_days_from_first_reading(normal_day):
    normal_day.insert_temperature(sast(1, 12), 19.0)
    days = client_for(normal_day).get("/api/history?range=all").json()["days"]
    assert days[0]["date"] == "2026-12-01" and days[-1]["date"] == "2026-12-11"


def test_history_still_has_its_old_keys(normal_day):
    data = client_for(normal_day).get("/api/history?range=24h").json()
    assert {"temps", "rains", "range", "start", "end", "days", "mm_per_tip"} == set(data)


# ---------- daily summary CSV ----------

def read_csv(resp) -> list[list[str]]:
    return list(csv.reader(io.StringIO(resp.text)))


def test_daily_csv_format(normal_day):
    resp = client_for(normal_day).get("/api/daily.csv?range=7d")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert 'filename="weatherpi_daily_7d_' in resp.headers["content-disposition"]
    assert read_csv(resp) == [
        ["date", "min_c", "max_c", "range_c"],
        ["2026-12-10", "6.0", "33.3", "27.3"],
        ["2026-12-11", "11.4", "27.9", "16.5"],
    ]


def test_daily_csv_all_and_unknown_range(normal_day):
    normal_day.insert_temperature(sast(2, 12), 19.0)
    for rng in ("all", "bogus"):
        resp = client_for(normal_day).get(f"/api/daily.csv?range={rng}")
        rows = read_csv(resp)
        assert rows[1] == ["2026-12-02", "19.0", "19.0", "0.0"]
        assert len(rows) == 4
        assert "weatherpi_daily_all_" in resp.headers["content-disposition"]


def test_daily_csv_empty_db(db):
    assert read_csv(client_for(db).get("/api/daily.csv")) == [
        ["date", "min_c", "max_c", "range_c"]
    ]


def test_chart_and_current_leave_out_sentinel_rows(normal_day):
    normal_day.insert_temperature(sast(11, 10), 85.0)
    normal_day.insert_temperature(sast(11, 13), -127.0)
    client = client_for(normal_day)
    temps = [t["temp_c"] for t in client.get("/api/history?range=24h").json()["temps"]]
    assert 85.0 not in temps and -127.0 not in temps and 27.9 in temps
    normal_day.insert_temperature(sast(11, 14, 30), 85.0)  # the newest row is a sentinel
    assert client.get("/api/current").json()["temp_c"] == 27.9


def test_raw_export_unchanged_by_stats(normal_day):
    rows = read_csv(client_for(normal_day).get("/api/export.csv?range=24h"))
    assert rows[0] == ["time", "temp_c", "rain_tip", "timestamp_utc"]
    normal_day.insert_temperature(sast(11, 10), 85.0)  # the raw export keeps every stored row
    rows2 = read_csv(client_for(normal_day).get("/api/export.csv?range=24h"))
    assert len(rows2) == len(rows) + 1


# ---------- page ----------

def test_dashboard_has_today_row_lines_and_notice(db):
    html = client_for(db).get("/").text
    for needle in ['id="todayMin"', 'id="todayMax"', 'id="todayRange"', 'id="clockNotice"',
                   'id="dailyCsvDownload"', "dayLabels", "borderDash", "/api/daily.csv?range="]:
        assert needle in html
    assert "cdn" not in html.lower()  # still works offline


# ---------- spike query (read-only diagnostic) ----------

def run_spikes(db_path) -> list[tuple]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(SPIKES_SQL.read_text(encoding="utf-8")).fetchall()
    finally:
        conn.close()


def test_spike_query_finds_averaged_in_sentinels(db):
    base = datetime(2026, 8, 12, 10, 0, tzinfo=UTC)
    temps = [18.0, 18.2, 18.4, 18.5 + (85 - 18.5) / 10, 18.6, 18.7, 18.9,
             19.0 + (-127 - 19.0) / 10, 19.1, 19.2]
    for i, t in enumerate(temps):
        db.insert_temperature(base + timedelta(minutes=5 * i), t)
    rows = run_spikes(db.path)
    assert [(r[1], r[-1]) for r in rows] == [
        ((base + timedelta(minutes=15)).isoformat(), "high: 85 C poll?"),
        ((base + timedelta(minutes=35)).isoformat(), "low: -127 C poll?"),
    ]
    assert rows[0][5] == pytest.approx(6.65, abs=0.01)


def test_spike_query_ignores_real_changes_and_gaps(db):
    base = datetime(2026, 8, 12, 10, 0, tzinfo=UTC)
    # A fast but steady warm-up (each step 5 °C, neighbours disagree): not a spike.
    for i, t in enumerate([10.0, 15.0, 20.0, 25.0]):
        db.insert_temperature(base + timedelta(minutes=5 * i), t)
    # An isolated reading between two logging gaps: nothing to compare against.
    db.insert_temperature(base + timedelta(hours=3), 25.0)
    db.insert_temperature(base + timedelta(hours=6), 12.0)
    db.insert_temperature(base + timedelta(hours=9), 25.2)
    assert run_spikes(db.path) == []


def test_spike_query_changes_nothing(db):
    db.insert_temperature(NOW, 20.0)
    before = Path(db.path).read_bytes()
    run_spikes(db.path)
    assert Path(db.path).read_bytes() == before
