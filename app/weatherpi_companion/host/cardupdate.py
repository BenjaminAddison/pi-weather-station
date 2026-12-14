"""The rules for an update on the SD card's boot partition (D32), shared by the Pi and the app.

Standard library only, and no ``weatherpi`` imports: the Companion app carries a **verbatim
copy** as ``app/weatherpi_companion/host/cardupdate.py`` (the app is packaged without ``pi/``),
and ``pi/tests/test_bootupdate.py`` fails if the two differ. Change this file, then copy it.

An update is a ``weatherpi-update/`` folder at the root of the boot partition. It is started by
**arming** ``cmdline.txt`` for one boot:

* the original file is kept byte for byte as ``cmdline.txt.weatherpi-backup``;
* only the first line counts (as for the firmware); a UTF-8 BOM and CRs are dropped;
* ``overlayroot=...`` is removed, exactly as maintenance mode does (D14), so the update boot
  has an ordinary writable root;
* old ``systemd.run*`` / ``systemd.unit=`` arguments are removed and :data:`RUN_ARGS` added at
  the end of the line, in the plain form Raspberry Pi Imager uses for ``firstrun.sh``. systemd
  boots to ``kernel-command-line.target`` (no WeatherPi services) and runs
  ``weatherpi-update/start.sh``, which puts the backup back first, then runs ``update.sh``.

Writing is left to the caller (``write``: temp file -> rename -> sync), because the Pi and
Windows do that differently: ``weatherpi.fsutil.write_atomic`` on the Pi, ``MoveFileEx`` with
write-through in the app. Nothing here writes in place.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

UPDATE_DIR = "weatherpi-update"
BACKUP_NAME = "cmdline.txt.weatherpi-backup"
LOG_NAME = "weatherpi-update-log.txt"
STATE_NAME = "STATE"
MANIFEST_NAME = "manifest.env"
SUMS_NAME = "SHA256SUMS"
#: STATE is "<status> <update id> <time>"; written by arming, update.sh and undo
STATES = ("armed", "started", "done", "failed", "cancelled")

_ON_PI_BOOT = "/boot/firmware"
#: appended (at the end) to cmdline.txt for the update boot: the plain form Imager uses, no
#: quoting. start.sh restores cmdline.txt before anything else, then runs update.sh.
RUN_ARGS = (
    f"systemd.run={_ON_PI_BOOT}/{UPDATE_DIR}/start.sh",
    "systemd.run_success_action=reboot",
    "systemd.run_failure_action=reboot",
    "systemd.unit=kernel-command-line.target",
)
#: arguments removed when arming: the overlay (writable root for the update) and any earlier run
DROP_PREFIXES = (
    "overlayroot=",
    "systemd.run=",
    "systemd.run_success_action=",
    "systemd.run_failure_action=",
    "systemd.unit=",
)
_TOKEN = re.compile(r'(?:[^\s"]+|"[^"]*")+')  # whitespace-separated, "double quotes" kept whole
_BOM = b"\xef\xbb\xbf"

#: write(path, data): replace the file safely (temp file -> rename -> sync), never in place
WriteFn = Callable[[Path, bytes], None]


class CmdlineError(ValueError):
    """cmdline.txt (or the update folder) isn't what it should be; nothing was changed."""


def split_args(line: str) -> list[str]:
    return _TOKEN.findall(line)


def cmdline_args(data: bytes) -> list[str]:
    """The arguments on the first line (the only one used), without a BOM or CR."""
    data = data.removeprefix(_BOM)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise CmdlineError(f"cmdline.txt isn't text: {e}") from None
    args = split_args(text.split("\n", 1)[0].replace("\r", ""))
    if not any(a.startswith("root=") for a in args):
        raise CmdlineError("cmdline.txt has no root= argument")
    return args


def is_armed(data: bytes) -> bool:
    try:
        return RUN_ARGS[0] in cmdline_args(data)
    except CmdlineError:
        return False


def armed_cmdline(data: bytes) -> bytes:
    """``data`` (the normal cmdline.txt) armed for the update boot: one line, LF, no BOM."""
    kept = [a for a in cmdline_args(data) if not a.startswith(DROP_PREFIXES)]
    return (" ".join([*kept, *RUN_ARGS]) + "\n").encode("utf-8")


def read_manifest(update_dir: Path) -> dict[str, str]:
    out = {}
    for line in (update_dir / MANIFEST_NAME).read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            out[key] = value
    return out


def verify_sums(update_dir: Path) -> list[str]:
    """Files in SHA256SUMS that are missing or differ (empty: all good)."""
    sums = update_dir / SUMS_NAME
    if not sums.is_file():
        return [SUMS_NAME]
    bad = []
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        target = update_dir / name
        try:
            ok = hashlib.sha256(target.read_bytes()).hexdigest() == digest.strip().lower()
        except OSError:
            ok = False
        if not ok:
            bad.append(name)
    return bad


def read_state(update_dir: Path) -> tuple[str, str] | None:
    """(status, update id) from ``STATE``, or None if there is none."""
    try:
        parts = (update_dir / STATE_NAME).read_text(encoding="utf-8").split()
    except OSError:
        return None
    if not parts or parts[0] not in STATES:
        return None
    return parts[0], (parts[1] if len(parts) > 1 else "")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def arm(boot: Path, bundle_id: str, write: WriteFn) -> str:
    """Arm the update in ``boot/weatherpi-update`` for the next boot. Returns what was done.

    Checks the folder first (start.sh, update.sh, SHA256SUMS) and refuses a cmdline.txt without
    ``root=``; in both cases nothing is written. The backup is written before cmdline.txt (the
    update boot needs it) and is never replaced while an update is armed, so it always holds
    the true original.
    """
    update_dir = boot / UPDATE_DIR
    cmdline = boot / "cmdline.txt"
    for name in ("start.sh", "update.sh"):
        if not (update_dir / name).is_file():
            raise CmdlineError(f"{UPDATE_DIR}/{name} is missing")
    bad = verify_sums(update_dir)
    if bad:
        raise CmdlineError(f"update files damaged or missing: {', '.join(bad[:5])}")
    current = cmdline.read_bytes()
    if is_armed(current):
        if not (boot / BACKUP_NAME).is_file():
            raise CmdlineError(f"cmdline.txt is armed but {BACKUP_NAME} is missing")
        done = "already armed"
    else:
        armed = armed_cmdline(current)  # validates before anything is written
        write(boot / BACKUP_NAME, current)
        write(cmdline, armed)
        done = "armed"
    write(update_dir / STATE_NAME, f"armed {bundle_id} {_stamp()}\n".encode())
    return done


def undo(boot: Path, write: WriteFn) -> str:
    """Put cmdline.txt back from the backup and mark the update ``cancelled``."""
    cmdline = boot / "cmdline.txt"
    backup = boot / BACKUP_NAME
    if not backup.is_file():
        if is_armed(cmdline.read_bytes()):
            raise CmdlineError(f"cmdline.txt is armed but {BACKUP_NAME} is missing")
        return "not armed"
    original = backup.read_bytes()
    cmdline_args(original)  # raises if the backup isn't a kernel command line
    if is_armed(original):
        raise CmdlineError(f"{BACKUP_NAME} is itself armed")
    if cmdline.read_bytes() != original:
        write(cmdline, original)
    update_dir = boot / UPDATE_DIR
    if update_dir.is_dir():
        update_id = ""
        try:
            update_id = read_manifest(update_dir).get("WEATHERPI_UPDATE_ID", "")
        except OSError:
            pass
        write(update_dir / STATE_NAME, f"cancelled {update_id} {_stamp()}\n".encode())
    return "restored"
