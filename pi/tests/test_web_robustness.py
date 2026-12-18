"""Regression tests for the dashboard fixes from the Dec 2026 bug hunt.

* A slow database call must not stall other requests (handlers run in the threadpool).
* "Rain today" must not show yesterday's total from the cache just after local midnight.
* The cache must not keep a value for hours when the clock is set back.
* The CSV export is streamed in batches and still produces exactly the same file.
"""

import threading
from datetime import UTC, datetime, timedelta

import anyio
import httpx
from fastapi.responses import JSONResponse

from tests.test_web import NOW, TZ, client_for, db, make_config, seeded  # noqa: F401  (pytest fixtures)
from weatherpi.web.app import TTLCache, create_app


def test_slow_history_does_not_block_health(db):  # noqa: F811
    """With ``async def`` handlers the blocking sqlite call ran on the event loop, so /health
    (and every other page) waited for a year-long history query to finish."""
    health_ran = threading.Event()
    real_range = db.get_temperature_range
    real_heartbeat = db.get_heartbeat

    def slow_range(start, end, **kw):
        health_ran.wait(timeout=5)
        return real_range(start, end, **kw)

    def heartbeat():
        health_ran.set()
        return real_heartbeat()

    db.get_temperature_range = slow_range
    db.get_heartbeat = heartbeat
    app = create_app(make_config(), db, clock=lambda: NOW, tz=TZ, temp_present=lambda: True)
    seen = {}

    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            async def slow():
                seen["history"] = await client.get("/api/history?range=all")
                seen["health_ran_first"] = health_ran.is_set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(slow)
                await anyio.sleep(0.05)
                seen["health"] = await client.get("/health")

    anyio.run(main)
    assert seen["health"].status_code == 200
    assert seen["history"].status_code == 200
    assert seen["health_ran_first"], "/health had to wait for the slow history query"


def test_current_cache_does_not_carry_rain_past_midnight(db):  # noqa: F811
    # TZ is UTC+2, so local midnight is 22:00Z. Cache for 5 minutes.
    before = datetime(2026, 10, 19, 21, 58, tzinfo=UTC)
    db.insert_rain(before - timedelta(minutes=30))
    db.insert_rain(before - timedelta(minutes=20))
    now = [before]
    client = client_for(db, make_config(cache_ttl=300), clock=lambda: now[0])
    assert client.get("/api/current").json()["rain_today"] == 2
    now[0] = before + timedelta(minutes=3)  # 00:01 local, still inside the cache TTL
    body = client.get("/api/current").json()
    assert body["rain_today"] == 0
    assert body["today_start"] == "2026-10-19T22:00:00+00:00"


def test_cache_entry_dropped_when_clock_goes_back():
    now = [NOW]
    cache = TTLCache(300, clock=lambda: now[0])
    cache.set("k", "v")
    assert cache.get("k") == "v"
    now[0] = NOW - timedelta(hours=3)  # e.g. NTP corrected a clock that was 3 h ahead
    assert cache.get("k") is None


def test_cache_still_expires_normally():
    now = [NOW]
    cache = TTLCache(300, clock=lambda: now[0])
    cache.set("k", "v")
    now[0] = NOW + timedelta(seconds=299)
    assert cache.get("k") == "v"
    now[0] = NOW + timedelta(seconds=300)
    assert cache.get("k") is None


def test_export_streams_same_rows_across_batches(db):  # noqa: F811
    start = NOW - timedelta(days=30)
    for i in range(4500):  # more than two of iter_export_range's 2000-row batches
        db.insert_temperature(start + timedelta(minutes=5 * i), round(i * 0.01, 2))
    for i in range(37):
        db.insert_rain(start + timedelta(hours=11 * i, seconds=7))
    expected = db.get_export_range(datetime(2000, 1, 1, tzinfo=UTC), NOW)
    batches = list(db.iter_export_range(datetime(2000, 1, 1, tzinfo=UTC), NOW))
    assert len(batches) == 3
    assert [r for b in batches for r in b] == expected

    resp = client_for(db).get("/api/export.csv?range=all")
    lines = resp.text.splitlines()
    assert lines[0] == "time,temp_c,rain_tip,timestamp_utc"
    assert len(lines) == 1 + len(expected)
    local = (datetime.fromisoformat(expected[0][0]).astimezone(TZ)).strftime("%Y-%m-%d %H:%M:%S")
    assert lines[1] == f"{local},{expected[0][1]},,{expected[0][0]}"
    assert lines[-1].endswith(expected[-1][0])
    assert resp.headers["content-type"].startswith("text/csv")
    assert resp.headers["content-disposition"].startswith('attachment; filename="weatherpi_all_')


def test_export_of_empty_db_is_just_the_header(db):  # noqa: F811
    resp = client_for(db).get("/api/export.csv?range=24h")
    assert resp.text.splitlines() == ["time,temp_c,rain_tip,timestamp_utc"]


def test_history_cached_body_is_identical(seeded):  # noqa: F811
    client = client_for(seeded, make_config(cache_ttl=300))
    first = client.get("/api/history?range=7d")
    second = client.get("/api/history?range=7d")
    assert first.headers["content-type"] == "application/json"
    assert first.content == second.content
    assert first.json()["range"] == "7d"


def test_history_body_is_what_fastapi_would_send(seeded):  # noqa: F811
    """The cached head + fresh days are spliced as bytes; the result must be the same JSON,
    key order included, as returning the dict was."""
    client = client_for(seeded, make_config(cache_ttl=300))
    for rng in ("24h", "7d", "all"):
        resp = client.get(f"/api/history?range={rng}")
        data = resp.json()
        assert list(data) == ["temps", "rains", "range", "start", "end", "days", "mm_per_tip"]
        assert resp.content == JSONResponse(data).body


def test_history_today_entry_is_fresh_while_head_is_cached(seeded):  # noqa: F811
    now = [NOW]
    client = client_for(seeded, make_config(cache_ttl=300), clock=lambda: now[0])
    first = client.get("/api/history?range=24h").json()
    seeded.insert_temperature(NOW + timedelta(seconds=30), -5.0)
    cache = client.app.state.cache
    for key in [k for k in cache._entries if k.startswith("today:")]:
        del cache._entries[key]  # "today" re-reads; the history head stays cached
    second = client.get("/api/history?range=24h").json()
    assert second["temps"] == first["temps"]
    assert second["days"][-1]["min_c"] == -5.0


def test_threadpool_is_small(db):  # noqa: F811
    """Each worker thread keeps its own SQLite connection; keep their number small."""
    import anyio.to_thread

    from weatherpi.web.app import WORKER_THREADS

    app = create_app(make_config(), db, clock=lambda: NOW, tz=TZ, temp_present=lambda: True)

    @app.get("/_tokens")
    async def tokens() -> dict:
        return {"n": anyio.to_thread.current_default_thread_limiter().total_tokens}

    from fastapi.testclient import TestClient

    with TestClient(app) as client:  # runs the lifespan
        assert client.get("/_tokens").json()["n"] == WORKER_THREADS
