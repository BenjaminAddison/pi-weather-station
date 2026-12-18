"""Safe file writes for the FAT boot partition (cmdline.txt and the update files next to it).

``write_atomic``: temp file in the same folder → fsync → rename over the target → fsync the
renamed file → fsync the folder → sync. FAT has no journal, so this isn't atomic the way it is
on ext4. Overwriting in place could leave a truncated cmdline.txt (and a Pi that doesn't boot),
so the new content goes to a temp file first.

The fsync *after* the rename is what makes it safe on Linux's vfat. ``rename`` frees the old
target's clusters and moves the temp file's inode onto the target's directory slot, but the
slot itself (first cluster, size) is only written when that inode is written back, seconds
later. Fsyncing the folder doesn't write it. Found on the test Pi (dry run, 2026-12-18): power
pulled about a second after an update was armed left ``cmdline.txt`` and its backup pointing at
freed clusters; the firmware still booted from the stale data, then the boot-time fsck
(``fsck.repair=yes``) truncated both to 0 bytes, and the next start would have failed. Fsyncing
the renamed file writes its slot and the FAT at once, and ``sync`` flushes anything else, so the
window shrinks from seconds to the rename itself. The worst leftover is a stray
``*.weatherpi-tmp`` file. Used by maintenance mode (D14) and boot-partition updates (D32).
"""

from __future__ import annotations

import os
from pathlib import Path

TMP_SUFFIX = ".weatherpi-tmp"


def _fsync_path(path: Path) -> None:
    """fsync a file or folder by path; a no-op where that can't be done (folders on Windows)."""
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
    """Replace ``path`` with ``data``: temp file → fsync → rename → fsync the renamed file and
    the folder → sync. Returns once the new content and its directory entry are on the card."""
    path = Path(path)
    tmp = path.with_name(path.name + TMP_SUFFIX)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_path(path)  # vfat: writes the moved inode's directory slot (first cluster, size)
    _fsync_path(path.parent)
    if hasattr(os, "sync"):
        os.sync()
