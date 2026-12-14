"""Safe file writes for the FAT boot partition (cmdline.txt and the update files next to it).

``write_atomic``: temp file in the same folder → fsync → rename over the target → fsync the
folder. FAT has no journal, so this isn't atomic the way it is on ext4, but the rename only
rewrites the target's directory entry: after a power cut the target is the old file or the new
one, never empty or half written (overwriting in place could leave a truncated cmdline.txt, and
a Pi that doesn't boot). The worst leftover is a stray ``*.weatherpi-tmp`` file. Used by
maintenance mode (D14) and boot-partition updates (D32).
"""

from __future__ import annotations

import os
from pathlib import Path

TMP_SUFFIX = ".weatherpi-tmp"


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # Windows (tests) can't open a folder; nothing to do there
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_atomic(path: str | Path, data: bytes) -> None:
    """Replace ``path`` with ``data``: temp file → fsync → rename → fsync the folder."""
    path = Path(path)
    tmp = path.with_name(path.name + TMP_SUFFIX)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)
