"""Boot-partition updates (D32), shell side: update.sh and weatherpi-bootupdate.sh.

Run under bash against a scratch boot partition and root, with stubs for the commands that
only exist on the Pi (sqlite3 goes through Python's sqlite3, read-only, so the database
checks are real). Each case ends like the dry-run checklist requires: cmdline.txt is the
normal one again and the database file is byte-for-byte unchanged.
"""

import hashlib
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from systest_helpers import PI_DIR, run_bash

from weatherpi.bootupdate import armed_cmdline
from weatherpi.db import Database

REPO = PI_DIR.parent
ORIGINAL = b"overlayroot=tmpfs:recurse=0 console=tty1 root=PARTUUID=4e639091-02 rootwait\n"
VERSION = "9.9.9"
UPDATE_ID = "0123456789abcdef"

SQLITE_STUB = r'''
import re, sqlite3, sys
from pathlib import Path
args = sys.argv[1:]
header = "-header" in args
rest = [a for a in args if not a.startswith("-")]
db, sql = rest[0], (rest[1] if len(rest) > 1 else sys.stdin.read())
if "-readonly" not in args:
    sys.exit("stub: only -readonly is allowed")
conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
m = re.fullmatch(r"\s*\.backup '([^']+)'\s*", sql)
if m:
    dest = sqlite3.connect(m.group(1))
    conn.backup(dest)
    dest.close()
    sys.exit(0)
def run(stmt):
    cur = conn.execute(stmt)
    if cur.description and header:
        print("|".join(d[0] for d in cur.description))
    for row in cur:
        print("|".join("" if v is None else str(v) for v in row))
buf = ""
for line in sql.splitlines(keepends=True):
    buf += line
    if sqlite3.complete_statement(buf):
        run(buf)
        buf = ""
if buf.strip() and not buf.strip().startswith("--"):
    run(buf)  # like the sqlite3 shell: the last statement needs no ";"
'''


def stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)  # Linux/macOS ignore a non-executable stub on PATH


@pytest.fixture
def pi(tmp_path):
    """A scratch Pi: boot partition, root with a database, stub commands."""
    boot, root, bin_dir, calls = (tmp_path / n for n in ("boot", "root", "bin", "calls"))
    for d in (boot, root, bin_dir, calls):
        d.mkdir()
    py = Path(sys.executable).as_posix()
    (tmp_path / "sqlite_stub.py").write_text(SQLITE_STUB, encoding="utf-8")
    stub(bin_dir, "sqlite3", f'exec "{py}" "{(tmp_path / "sqlite_stub.py").as_posix()}" "$@"')
    stub(bin_dir, "python3", f'exec "{py}" "$@"')
    stub(bin_dir, "findmnt", 'echo "${FAKE_FSTYPE:-ext4}"')
    stub(bin_dir, "mountpoint", '[ "${FAKE_DATA_MOUNTED:-1}" = 1 ]')
    stub(bin_dir, "systemctl", f'echo "$*" >> "{(calls / "systemctl").as_posix()}"\n'
         'case "$1" in is-enabled) echo enabled ;; esac')
    stub(bin_dir, "timedatectl",
         'if [ "${1:-}" = show ]; then echo "${FAKE_TZ:-Africa/Johannesburg}"; else\n'
         'echo "               Local time: Thu 2026-12-10 10:00:00 SAST"\n'
         'echo "System clock synchronized: no"; fi')

    db = Database(root / "var/lib/weatherpi/db/weatherpi.db")
    t0 = datetime(2025, 3, 1, 8, 0, tzinfo=UTC)
    for i, temp in enumerate([20.0, 20.2, 20.1, 26.4, 20.3, 20.2, 20.4]):
        db.insert_temperature(t0 + timedelta(minutes=5 * i), temp)  # row 4: an averaged-in 85
    db.insert_rain(t0)
    db._local.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db._local.conn.close()
    (root / "data").mkdir()
    (root / "opt/weatherpi").mkdir(parents=True)
    (root / "usr/share/zoneinfo/Africa").mkdir(parents=True)
    (root / "usr/share/zoneinfo/Africa/Johannesburg").write_bytes(b"TZif")

    class Pi:
        pass

    p = Pi()
    p.boot, p.root, p.calls, p.bin = boot, root, calls, bin_dir
    p.db = root / "var/lib/weatherpi/db/weatherpi.db"
    return p


def db_hash(pi) -> str:
    return hashlib.sha256(pi.db.read_bytes()).hexdigest()


def make_bundle(pi, install_sh: str | None = None, tz_if_utc: str = "Africa/Johannesburg",
                extra: str = ""):
    """The weatherpi-update/ folder as make-update.ps1 builds it, and an armed cmdline.txt."""
    upd = pi.boot / "weatherpi-update"
    shutil.rmtree(upd, ignore_errors=True)
    shutil.copytree(PI_DIR, upd / "payload" / "pi", ignore=shutil.ignore_patterns(
        "tests", "__pycache__", ".pytest_cache", "conftest.py", "requirements-dev.txt"))
    init = upd / "payload/pi/weatherpi/__init__.py"
    init.write_text(f'__version__ = "{VERSION}"\n', encoding="utf-8", newline="\n")
    if install_sh is not None:
        (upd / "payload/pi/install.sh").write_text(install_sh, encoding="utf-8", newline="\n")
    for name in ("update.sh", "start.sh"):
        shutil.copy(PI_DIR / "bootupdate" / name, upd / name)
    files = sorted(p for p in upd.rglob("*") if p.is_file())
    sums = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  "
                   f"{p.relative_to(upd).as_posix()}\n" for p in files)
    (upd / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")
    (upd / "manifest.env").write_text(
        f"WEATHERPI_UPDATE_VERSION={VERSION}\nWEATHERPI_UPDATE_ID={UPDATE_ID}\n"
        f"WEATHERPI_UPDATE_TZ_IF_UTC={tz_if_utc}\n{extra}", encoding="utf-8", newline="\n")
    (pi.boot / "cmdline.txt.weatherpi-backup").write_bytes(ORIGINAL)
    (pi.boot / "cmdline.txt").write_bytes(armed_cmdline(ORIGINAL))
    return upd


def stub_path(pi) -> str:
    """PATH with the stubs first. Git Bash puts its own dirs before a C:/ style PATH, so
    the stub dir goes in its own /c/... form there."""
    d = pi.bin.as_posix()
    if os.name == "nt" and d[1:3] == ":/":
        d = "/" + d[0].lower() + d[2:]
    return d + ":/usr/bin:/bin"


def run_update(bash, pi, entry: str = "start.sh", **env):
    """Run the update boot from its real entry point (start.sh, via systemd.run=)."""
    full = {
        "PATH": stub_path(pi),
        "WEATHERPI_BOOT": pi.boot.as_posix(),
        "WEATHERPI_UPDATE_ROOT": pi.root.as_posix(),
        "WEATHERPI_PROC_CMDLINE": (pi.boot / "cmdline.txt.weatherpi-backup").as_posix(),
        "WEATHERPI_INSTALL_FAKE": "1",
        "WEATHERPI_UPDATE_GUARD_S": "300",
        "MSYS": "winsymlinks:sys",  # Git Bash: symlinks to targets that only exist on a Pi
        **env,
    }
    result = run_bash(bash, (pi.boot / "weatherpi-update" / entry).as_posix(), env=full)
    log = (pi.boot / "weatherpi-update-log.txt").read_text(encoding="utf-8")
    state = (pi.boot / "weatherpi-update/STATE").read_text(encoding="utf-8").split()
    return result, log, state


def assert_safe(pi, before_hash):
    """Every case: the next start is a normal one, and the database file is untouched."""
    assert (pi.boot / "cmdline.txt").read_bytes() == ORIGINAL
    assert db_hash(pi) == before_hash


def test_normal_update(bash, pi):
    make_bundle(pi)
    before = db_hash(pi)
    result, log, state = run_update(bash, pi)
    assert result.returncode == 0, log + result.stderr
    assert_safe(pi, before)
    assert "RESULT: OK" in log and "FAILED" not in log
    assert state[:2] == ["done", UPDATE_ID]
    assert "put back from cmdline.txt.weatherpi-backup" in log
    assert f"installed code: {VERSION}" in log and "database unchanged" in log
    assert "rain.mm_per_tip: 0.3537" in log and "rain.glitch_filter: 0.005" in log
    assert (pi.root / "opt/weatherpi/weatherpi/bootupdate.py").is_file()
    assert (pi.root / "etc/systemd/system/weatherpi-bootupdate.service").is_file()
    backups = list((pi.root / "var/backups/weatherpi").glob(f"pre-update-{VERSION}-*.db"))
    assert len(backups) == 1 and backups[0].stat().st_size > 0
    # what the owner emails: timedatectl, the first 3 timestamps, the spike query
    assert "System clock synchronized: no" in log
    first3 = log.split("--- first 3 temperature readings")[1].split("--- last 3")[0]
    assert "1|2025-03-01T08:00:00+00:00|20.0" in first3
    assert "3|2025-03-01T08:10:00+00:00|20.1" in first3 and "|20.2\n4|" not in first3
    spikes = log.split("find-temp-spikes.sql)")[1].split("(end of spike list)")[0]
    assert "2025-03-01T08:15:00+00:00" in spikes and "85 C poll?" in spikes
    calls = (pi.calls / "systemctl").read_text()
    assert "enable" in calls and "weatherpi-bootupdate.service" in calls
    assert "restart" not in calls and "start " not in calls  # --no-restart


def test_restores_cmdline_before_anything_else_and_survives_a_failing_install(bash, pi):
    # "a script that fails partway": the install snapshots cmdline.txt, changes a file, fails
    snap = pi.root / "cmdline-during-install.txt"
    make_bundle(pi, install_sh=(
        "#!/bin/bash\n"
        f'cp "{(pi.boot / "cmdline.txt").as_posix()}" "{snap.as_posix()}"\n'
        "echo 'half way'\nexit 3\n"))
    before = db_hash(pi)
    result, log, state = run_update(bash, pi)
    assert result.returncode != 0
    assert_safe(pi, before)
    assert snap.read_bytes() == ORIGINAL  # already normal while the install ran
    assert "RESULT: FAILED (install.sh failed" in log and "half way" in log
    assert state[:2] == ["failed", UPDATE_ID]
    assert "System clock synchronized" in log and "(end of spike list)" in log  # always


def test_damaged_update_files_install_nothing(bash, pi):
    upd = make_bundle(pi)
    (upd / "payload/pi/weatherpi/logger.py").write_text("broken\n", encoding="utf-8")
    before = db_hash(pi)
    result, log, state = run_update(bash, pi)
    assert result.returncode != 0
    assert_safe(pi, before)
    assert "RESULT: FAILED (update files are damaged or missing)" in log
    assert not (pi.root / "opt/weatherpi/weatherpi").exists()
    assert state[0] == "failed"


def test_missing_backup_rebuilds_a_normal_cmdline(bash, pi):
    make_bundle(pi)
    (pi.boot / "cmdline.txt.weatherpi-backup").unlink()
    (pi.root / "etc").mkdir(exist_ok=True)
    (pi.root / "etc/overlayroot.conf").write_text('overlayroot=""\n')
    (pi.boot / "cmdline.txt").write_bytes(armed_cmdline(b"console=tty1 root=PARTUUID=4e639091-02 "
                                                        b"rootwait quiet\r\n"))
    before = db_hash(pi)
    result, log, _ = run_update(bash, pi)
    assert result.returncode == 0, log
    assert (pi.boot / "cmdline.txt").read_bytes() == (
        b"overlayroot=tmpfs:recurse=0 console=tty1 root=PARTUUID=4e639091-02 rootwait quiet\n")
    assert db_hash(pi) == before
    assert "rebuilt (no usable backup)" in log


def test_extra_args_and_crlf_come_back_exactly(bash, pi):
    original = (b"overlayroot=tmpfs:recurse=0 dwc_otg.lpm_enable=0 console=serial0,115200 "
                b"root=PARTUUID=4e639091-02 rootwait quiet splash\r\n")
    make_bundle(pi)
    (pi.boot / "cmdline.txt.weatherpi-backup").write_bytes(original)
    (pi.boot / "cmdline.txt").write_bytes(armed_cmdline(original))
    result, log, _ = run_update(bash, pi)
    assert result.returncode == 0, log
    assert (pi.boot / "cmdline.txt").read_bytes() == original


@pytest.mark.parametrize(("env", "why"), [
    ({"FAKE_FSTYPE": "overlay"}, "the root is read-only"),
    ({"FAKE_DATA_MOUNTED": "0"}, "/data is not mounted"),
])
def test_refuses_without_a_writable_root_or_data(bash, pi, env, why):
    make_bundle(pi)
    before = db_hash(pi)
    result, log, _ = run_update(bash, pi, **env)
    assert result.returncode != 0
    assert_safe(pi, before)
    assert f"RESULT: FAILED ({why}" in log
    assert not (pi.root / "opt/weatherpi/weatherpi").exists()


def test_utc_time_zone_is_changed_only_when_asked(bash, pi):
    make_bundle(pi)
    (pi.root / "etc").mkdir(exist_ok=True)
    result, log, _ = run_update(bash, pi, FAKE_TZ="Etc/UTC")
    assert result.returncode == 0, log
    assert (pi.root / "etc/timezone").read_text() == "Africa/Johannesburg\n"
    assert "changed to Africa/Johannesburg" in log
    link = run_bash(bash, "-c", f'readlink "{(pi.root / "etc/localtime").as_posix()}"')
    assert link.stdout.strip() == "/usr/share/zoneinfo/Africa/Johannesburg"

    (pi.root / "etc/timezone").unlink()
    make_bundle(pi, tz_if_utc="")
    result, log, _ = run_update(bash, pi, FAKE_TZ="Etc/UTC")
    assert result.returncode == 0 and "left as Etc/UTC" in log
    assert not (pi.root / "etc/timezone").exists()


def test_utc_time_zone_without_dbus_ignores_stale_etc_timezone(bash, pi):
    # In kernel-command-line.target D-Bus isn't running, so timedatectl fails; and on Trixie
    # timedatectl set-timezone updates /etc/localtime without touching /etc/timezone
    # (left at stock Europe/London). update.sh must read the /etc/localtime symlink first.
    stub(pi.bin, "timedatectl", 'echo "Failed to connect to system scope bus" >&2\nexit 1')
    (pi.root / "etc").mkdir(exist_ok=True)
    (pi.root / "etc/timezone").write_text("Europe/London\n")
    run_bash(bash, "-c",
             f'ln -sfn ../usr/share/zoneinfo/Etc/UTC "{(pi.root / "etc/localtime").as_posix()}"',
             env={"MSYS": "winsymlinks:sys"})
    make_bundle(pi)
    result, log, _ = run_update(bash, pi)
    assert result.returncode == 0, log
    assert "time zone: Etc/UTC" in log
    assert "changed to Africa/Johannesburg" in log
    assert (pi.root / "etc/timezone").read_text() == "Africa/Johannesburg\n"
    link = run_bash(bash, "-c", f'readlink "{(pi.root / "etc/localtime").as_posix()}"',
                    env={"MSYS": "winsymlinks:sys"})
    assert link.stdout.strip() == "/usr/share/zoneinfo/Africa/Johannesburg"


def test_guard_restarts_a_hung_update(bash, pi):
    make_bundle(pi, install_sh="#!/bin/bash\nsleep 6\n")
    before = db_hash(pi)
    _, log, _ = run_update(bash, pi, WEATHERPI_UPDATE_GUARD_S="2")
    assert "took longer than 2s" in log
    assert "--force reboot" in (pi.calls / "systemctl").read_text()
    assert_safe(pi, before)


def test_previous_log_is_kept(bash, pi):
    make_bundle(pi)
    (pi.boot / "weatherpi-update-log.txt").write_text("old run\n")
    run_update(bash, pi)
    assert (pi.boot / "weatherpi-update-log.previous.txt").read_text() == "old run\n"


# ---------- weatherpi-bootupdate.sh: copy-only updates from 2.1.0 on ----------

def run_arming(bash, pi):
    env = {
        "PATH": stub_path(pi),
        "PYTHONPATH": str(PI_DIR),
        "WEATHERPI_BOOT": pi.boot.as_posix(),
        "WEATHERPI_BOOTUPDATE_NO_REBOOT": "1",
    }
    return run_bash(bash, (PI_DIR / "scripts/weatherpi-bootupdate.sh").as_posix(), env=env)


def copied_bundle(pi):
    """A later update copied onto the card: the folder only, cmdline.txt untouched."""
    make_bundle(pi)
    (pi.boot / "cmdline.txt").write_bytes(ORIGINAL)
    (pi.boot / "cmdline.txt.weatherpi-backup").unlink()


def test_arming_a_copied_update(bash, pi):
    copied_bundle(pi)
    result = run_arming(bash, pi)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "armed" in result.stdout
    assert (pi.boot / "cmdline.txt").read_bytes() == armed_cmdline(ORIGINAL)
    assert (pi.boot / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL
    assert (pi.boot / "weatherpi-update/STATE").read_text().startswith(f"armed {UPDATE_ID} ")

    # then the update boot runs it, and the next normal start leaves it alone (no loop)
    result, log, state = run_update(bash, pi)
    assert result.returncode == 0, log
    assert state[0] == "done"
    again = run_arming(bash, pi)
    assert again.returncode == 0 and "already done" in again.stdout
    assert (pi.boot / "cmdline.txt").read_bytes() == ORIGINAL


def test_a_failed_update_is_not_retried_by_itself(bash, pi):
    copied_bundle(pi)
    (pi.boot / "weatherpi-update/STATE").write_text(f"failed {UPDATE_ID} 2026-12-11T10:00:00Z\n")
    result = run_arming(bash, pi)
    assert result.returncode == 0 and "already failed" in result.stdout
    assert (pi.boot / "cmdline.txt").read_bytes() == ORIGINAL


def test_damaged_copy_is_not_armed_and_the_pi_starts_normally(bash, pi):
    copied_bundle(pi)
    (pi.boot / "weatherpi-update/update.sh").write_text("#!/bin/bash\nrm -rf /\n")
    result = run_arming(bash, pi)
    assert result.returncode == 0
    assert "couldn't arm" in result.stdout
    assert (pi.boot / "cmdline.txt").read_bytes() == ORIGINAL
    assert not (pi.boot / "cmdline.txt.weatherpi-backup").exists()


def test_no_update_folder(bash, pi):
    result = run_arming(bash, pi)
    assert result.returncode == 0 and "no update" in result.stdout


@pytest.mark.parametrize("step", ["checks", "install", "verify"])
def test_dry_run_package_fails_on_purpose_and_still_ends_safe(bash, pi, step):
    # make-update.ps1 -TestFailAt <step>: the "script fails partway" case of the dry run
    make_bundle(pi, extra=f"WEATHERPI_UPDATE_TEST_FAIL={step}\n")
    before = db_hash(pi)
    result, log, state = run_update(bash, pi)
    assert result.returncode != 0
    assert_safe(pi, before)
    assert f"RESULT: FAILED (test failure at '{step}'" in log and "DRY-RUN PACKAGE" in log
    assert state[0] == "failed"
    installed = (pi.root / "opt/weatherpi/weatherpi/bootupdate.py").is_file()
    assert installed == (step != "checks")


def test_start_sh_restores_even_without_update_sh(bash, pi):
    # dry-run case 6: start.sh puts cmdline.txt back, then exec fails; systemd reboots normally
    make_bundle(pi)
    (pi.boot / "weatherpi-update/update.sh").unlink()
    env = {"PATH": stub_path(pi), "WEATHERPI_BOOT": pi.boot.as_posix()}
    result = run_bash(bash, (pi.boot / "weatherpi-update/start.sh").as_posix(), env=env)
    assert result.returncode != 0
    assert (pi.boot / "cmdline.txt").read_bytes() == ORIGINAL
    assert not list(pi.boot.glob("*.weatherpi-tmp"))


def test_start_sh_leaves_a_bad_backup_alone(bash, pi):
    make_bundle(pi)
    armed = (pi.boot / "cmdline.txt").read_bytes()
    (pi.boot / "cmdline.txt.weatherpi-backup").write_bytes(b"")  # truncated backup
    (pi.boot / "weatherpi-update/update.sh").unlink()
    env = {"PATH": stub_path(pi), "WEATHERPI_BOOT": pi.boot.as_posix()}
    run_bash(bash, (pi.boot / "weatherpi-update/start.sh").as_posix(), env=env)
    assert (pi.boot / "cmdline.txt").read_bytes() == armed  # never replaced with an empty file


def test_update_sh_restores_by_itself_if_start_sh_did_not(bash, pi):
    make_bundle(pi)
    before = db_hash(pi)
    result, log, _ = run_update(bash, pi, entry="update.sh")
    assert result.returncode == 0, log
    assert_safe(pi, before)
    assert "cmdline.txt: put back from cmdline.txt.weatherpi-backup\n" in log  # not "by start.sh"
    assert not list(pi.boot.glob("*.weatherpi-tmp"))


def test_update_sh_writes_cmdline_only_by_rename():
    text = (PI_DIR / "bootupdate/update.sh").read_text(encoding="utf-8")
    assert '> "$CMDLINE"' not in text  # never truncated in place
    assert 'mv -f "$CMDLINE.weatherpi-tmp" "$CMDLINE"' in text


def test_code_that_cant_be_imported_is_rolled_back(bash, pi):
    """A package whose Python code doesn't import would leave a station that doesn't log;
    update.sh puts the previous code back (install.sh keeps it as weatherpi.prev)."""
    old = pi.root / "opt/weatherpi/weatherpi"
    shutil.copytree(PI_DIR / "weatherpi", old, ignore=shutil.ignore_patterns("__pycache__"))
    (old / "__init__.py").write_text('__version__ = "2.0.9"\n', encoding="utf-8")
    upd = make_bundle(pi)
    (upd / "payload/pi/weatherpi/logger.py").write_text("this is not python\n", encoding="utf-8")
    files = sorted(p for p in upd.rglob("*") if p.is_file() and p.name not in
                   ("SHA256SUMS", "manifest.env"))
    (upd / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(upd).as_posix()}\n"
        for p in files), encoding="utf-8", newline="\n")
    before = db_hash(pi)
    _result, log, state = run_update(bash, pi)
    assert_safe(pi, before)
    assert "RESULT: FAILED (the installed code isn't version" in log
    assert "rolled the code back to the previous version: 2.0.9" in log
    assert (old / "__init__.py").read_text(encoding="utf-8") == '__version__ = "2.0.9"\n'
    assert state[0] == "failed"
