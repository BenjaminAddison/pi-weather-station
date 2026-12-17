"""Power-cut simulator for SQLite writers (a small ALICE/CrashMonkey-style checker).

Runs a workload under ``strace``, records every pwrite64/ftruncate/fsync/fdatasync on the files
in a directory, and rebuilds what the SD card could hold if the power failed right after a
given syscall, in the worst case the page cache allows: everything written to a file since its
last fsync/fdatasync is gone. (The -shm file is shared memory that SQLite rebuilds; it is
dropped.) The workload prints ``ACK <n>`` on stdout after each write it considers committed;
:func:`check` then verifies that at every ACK the rebuilt database opens, passes
``PRAGMA integrity_check`` and holds at least that many committed rows.

Linux only; needs strace. Used by tests/test_db_durability.py and report.md.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

LINE = re.compile(r"^(?:\[pid\s+)?(?:\d+\]?\s+)?(?P<name>\w+)\((?P<args>.*)\)\s+=\s+(?P<ret>-?\d+)")
FD_PATH = re.compile(r"^(?P<fd>\d+)<(?P<path>[^>]*)>")


def _unhex(s: str) -> bytes:
    # strace -xx prints every byte as \xNN inside the quotes
    body = s[1:s.rindex('"')]
    return bytes.fromhex(body.replace("\\x", ""))


def _unescape_path(p: str) -> str:
    # with -xx strace also hex-escapes the path shown by -y
    return re.sub(r"\\x([0-9a-f]{2})", lambda m: chr(int(m[1], 16)), p)


@dataclass
class FileImage:
    current: bytearray = field(default_factory=bytearray)
    durable: bytearray = field(default_factory=bytearray)

    def pwrite(self, data: bytes, offset: int) -> None:
        end = offset + len(data)
        if len(self.current) < end:
            self.current.extend(b"\0" * (end - len(self.current)))
        self.current[offset:end] = data

    def truncate(self, size: int) -> None:
        del self.current[size:]
        if len(self.current) < size:
            self.current.extend(b"\0" * (size - len(self.current)))

    def sync(self) -> None:
        self.durable = bytearray(self.current)


@dataclass
class Event:
    kind: str  # "ack" or "op"
    ack: int | None = None


def run(workload: list[str], directory: Path, trace_file: Path, env=None) -> None:
    subprocess.run(
        ["strace", "-f", "-qq", "-y", "-xx", "-s", "100000000", "-o", str(trace_file),
         "-e", "trace=pwrite64,ftruncate,fsync,fdatasync,write",
         *workload],
        check=True, stdout=subprocess.DEVNULL, env=env,
    )


NAMES = ("weatherpi.db", "weatherpi.db-wal")


def snapshot(directory: Path, names=NAMES) -> dict[str, bytes]:
    """The files as they are on disk before the workload (call os.sync() first)."""
    return {n: (directory / n).read_bytes() if (directory / n).exists() else b"" for n in names}


def simulate(workload: list[str], directory: Path, work: Path,
             count_sql="SELECT COUNT(*) FROM rain_events", env=None) -> list[dict]:
    import os

    os.sync()
    before = snapshot(directory)
    trace = work / "trace.txt"
    run(workload, directory, trace, env)
    return check(directory, trace, work / "rebuilt", before, count_sql)


def check(directory: Path, trace_file: Path, out: Path, before: dict[str, bytes],
          count_sql="SELECT COUNT(*) FROM rain_events") -> list[dict]:
    """Returns one dict per ACK: {"ack", "rows", "integrity"}; rebuilt files go under ``out``."""
    files = {n: FileImage(bytearray(b), bytearray(b)) for n, b in before.items()}
    results = []
    for raw in trace_file.read_text(errors="replace").splitlines():
        m = LINE.match(raw.strip())
        if not m:
            continue
        name, args = m["name"], m["args"]
        fdm = FD_PATH.match(args)
        if not fdm:
            continue
        path = Path(_unescape_path(fdm["path"]))
        rest = args[fdm.end():].lstrip(", ")
        if name == "write" and fdm["fd"] == "1":
            text = _unhex(rest[:rest.rindex('"') + 1]).decode()
            for tok in text.split("\n"):
                if tok.startswith("ACK "):
                    results.append(_snapshot(files, out, int(tok[4:]), count_sql))
            continue
        if path.parent != directory or path.name not in files:
            continue
        img = files[path.name]
        if name == "pwrite64":
            q = rest.rindex('"')
            data = _unhex(rest[:q + 1])
            offset = int(rest[q + 1:].split(",")[-1])
            img.pwrite(data, offset)
        elif name == "write":
            raise RuntimeError(f"plain write() to {path}: offset unknown, extend the simulator")
        elif name == "ftruncate":
            img.truncate(int(rest))
        elif name in ("fsync", "fdatasync"):
            img.sync()
    return results


def _snapshot(files: dict[str, FileImage], out: Path, ack: int, count_sql: str) -> dict:
    d = out / f"ack-{ack:04d}"
    d.mkdir(parents=True, exist_ok=True)
    for name, img in files.items():
        if img.durable or name.endswith(".db"):
            (d / name).write_bytes(bytes(img.durable))
    db = d / "weatherpi.db"
    try:
        conn = sqlite3.connect(db)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            rows = conn.execute(count_sql).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        integrity, rows = f"error: {exc}", -1
    shutil.rmtree(d, ignore_errors=True)
    return {"ack": ack, "rows": rows, "integrity": integrity}


if __name__ == "__main__":  # python -m tests.crashsim.crashsim <dir> <workdir> <cmd...>
    for r in simulate(sys.argv[3:], Path(sys.argv[1]), Path(sys.argv[2])):
        print(r)
