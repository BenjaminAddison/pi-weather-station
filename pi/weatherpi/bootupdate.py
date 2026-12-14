"""Updates copied to the SD card's boot partition (D32, docs/updating-from-the-sd-card.md).

An update is a ``weatherpi-update/`` folder at the root of the boot partition (FAT32, the only
part of the card Windows shows). It's started by **arming** ``cmdline.txt`` for one boot:

* the original file is kept byte for byte as ``cmdline.txt.weatherpi-backup``;
* ``overlayroot=...`` is removed, exactly as maintenance mode does (D14), so the update boot
  has an ordinary writable root instead of writing past the overlay;
* old ``systemd.run*`` / ``systemd.unit=`` arguments are removed and :data:`RUN_ARGS` added
  at the end of the line, in the plain form Raspberry Pi Imager uses for ``firstrun.sh``:
  systemd boots to ``kernel-command-line.target`` (no WeatherPi services) and runs
  ``weatherpi-update/start.sh``, which first puts the backup back (temp file, rename, sync),
  then runs ``update.sh``. Even if ``update.sh`` is missing or broken, the next start is a
  normal one.

Every write here goes through :func:`weatherpi.fsutil.write_atomic` (temp file, rename, sync),
so a power cut can't leave a truncated ``cmdline.txt`` on the FAT partition.

The rules themselves are in :mod:`weatherpi.cardupdate`, which the Companion app carries as a
verbatim copy (its "Update station from SD card" flow); the fallback Windows script
(``tools/boot-update/weatherpi-update-card.ps1``) follows the same rules. All three are tested
against the same cases (``pi/tests/data/cmdline_cases.json``). This module is the Pi's CLI,
used by ``weatherpi-bootupdate.service`` (installed from 2.1.0 on), so later updates only need
the folder copied onto the card.

CLI (root, on the Pi):  ``python3 -m weatherpi.bootupdate arm --id <bundle id>``
"""

import argparse
import sys
from pathlib import Path

from weatherpi import paths
from weatherpi.cardupdate import (  # noqa: F401 - re-exported for the CLI, the service and tests
    BACKUP_NAME,
    DROP_PREFIXES,
    MANIFEST_NAME,
    RUN_ARGS,
    STATE_NAME,
    SUMS_NAME,
    UPDATE_DIR,
    CmdlineError,
    armed_cmdline,
    cmdline_args,
    is_armed,
    read_manifest,
    split_args,
    verify_sums,
)
from weatherpi.cardupdate import arm as _arm
from weatherpi.fsutil import write_atomic

BOOT_DIR = paths.ROOT / "boot/firmware"


def arm(boot: Path, bundle_id: str) -> str:
    """Arm the update in ``boot/weatherpi-update`` (``cardupdate.arm`` with fsync + rename)."""
    return _arm(boot, bundle_id, write_atomic)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m weatherpi.bootupdate")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("arm", help="arm the update on the boot partition for the next boot")
    a.add_argument("--boot", type=Path, default=BOOT_DIR)
    a.add_argument("--id", required=True, help="the bundle id from manifest.env")
    t = sub.add_parser("transform", help="print the armed form of a cmdline.txt (tests)")
    t.add_argument("file", type=Path)
    args = p.parse_args(argv)
    try:
        if args.cmd == "transform":
            sys.stdout.buffer.write(armed_cmdline(args.file.read_bytes()))
            return 0
        print(f"bootupdate: {arm(args.boot, args.id)}")
        return 0
    except (OSError, CmdlineError) as e:
        print(f"bootupdate: not armed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
