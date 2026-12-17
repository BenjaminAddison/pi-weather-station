"""Power-cut durability of the station DB (bug: synchronous=NORMAL lost committed rain tips).

The simulator (tests/crashsim) replays the logger's writes under strace and rebuilds the worst
case the page cache allows at each point: anything not fsynced is gone.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.crashsim import crashsim
from weatherpi.db import Database

HERE = Path(__file__).parent


def test_connections_use_full_sync(tmp_path):
    db = Database(tmp_path / "w.db")
    try:
        with db._get_conn() as conn:
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        db.close()


@pytest.mark.skipif(not sys.platform.startswith("linux") or shutil.which("strace") is None,
                    reason="needs Linux and strace")
def test_every_acknowledged_tip_survives_a_power_cut(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    Database(data / "weatherpi.db").close()
    probe = subprocess.run(
        ["strace", "-qq", "-o", os.devnull, "true"], check=False, capture_output=True
    )
    if probe.returncode != 0:
        pytest.skip("strace can't trace here (ptrace not permitted)")
    env = {**os.environ, "PYTHONPATH": str(HERE.parent)}
    results = crashsim.simulate(
        [sys.executable, str(HERE / "crashsim" / "workload_rain.py"),
         str(data / "weatherpi.db"), "25"],
        data, tmp_path, env=env,
    )
    assert len(results) == 25
    for r in results:
        assert r["integrity"] == "ok", r
        assert r["rows"] >= r["ack"], f"power cut after tip {r['ack']} keeps only {r['rows']}"


def test_crashsim_detects_unsynced_writes(tmp_path):
    """Self-test of the simulator's model: a pwrite without fsync is lost, with fsync it stays."""
    trace = tmp_path / "t.txt"
    d = tmp_path
    p = str(d / "weatherpi.db").encode().hex()
    path = "".join(f"\\x{p[i:i + 2]}" for i in range(0, len(p), 2))
    trace.write_text(
        f'1 pwrite64(3<{path}>, "\\x41\\x42", 2, 0) = 2\n'
        f'1 write(1<pipe:[1]>, "\\x41\\x43\\x4b\\x20\\x31\\x0a", 6) = 6\n'
        f'1 fsync(3<{path}>) = 0\n'
        f'1 write(1<pipe:[1]>, "\\x41\\x43\\x4b\\x20\\x32\\x0a", 6) = 6\n'
    )
    seen = []

    def fake_snapshot(files, out, ack, sql):
        seen.append((ack, bytes(files["weatherpi.db"].durable)))
        return {"ack": ack}

    orig = crashsim._snapshot
    crashsim._snapshot = fake_snapshot
    try:
        crashsim.check(d, trace, tmp_path / "o", {"weatherpi.db": b"", "weatherpi.db-wal": b""})
    finally:
        crashsim._snapshot = orig
    assert seen == [(1, b""), (2, b"AB")]
    assert sqlite3.sqlite_version  # keep the import used on platforms that skip the rest
