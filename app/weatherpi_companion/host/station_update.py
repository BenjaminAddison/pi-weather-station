"""Update the station's software from its SD card (D32, D33): the core of the app's flow.

1. Find the update: the highest published ``pi-v*`` GitHub release (``releases.py``; never
   "latest") with ``WeatherPi-update-<version>.zip`` and its ``.sha256``. Or a package file the
   owner picks (for dry-run packages, or no internet).
2. Download it (sha256 checked), unpack it, and check every file against ``SHA256SUMS``.
3. Find the WeatherPi's card: a drive with ``cmdline.txt`` and a ``config.txt`` that has the
   WeatherPi's sensor overlay (``dtoverlay=w1-gpio,gpiopin=9``).
4. Copy ``weatherpi-update/`` onto it, check the copy, and arm ``cmdline.txt`` with the shared
   rules (``cardupdate.py``, a verbatim copy of ``pi/weatherpi/cardupdate.py``).
5. Later, with the card back in the PC: read ``STATE`` and ``weatherpi-update-log.txt``.

Every write to the card is temp file -> flush -> rename with write-through (``write_atomic``):
a card pulled out mid-write leaves the old file or the new one, never a truncated
``cmdline.txt``. Downloaded files are written by the app, so Windows doesn't mark them as
"from the internet" and nothing on the owner's side shows a security warning. Nothing here
imports Qt.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from ..releases import (
    PI_TAG_PREFIX,
    RELEASES_API_URL,
    ReleaseListError,
    candidates,
    fetch_releases,
    tag_version,
)
from . import cardupdate
from .cardupdate import (
    BACKUP_NAME,
    LOG_NAME,
    UPDATE_DIR,
    CmdlineError,
    is_armed,
    read_manifest,
    read_state,
    verify_sums,
)

PACKAGE_RE = re.compile(r"^WeatherPi-update-(?P<version>\d+(?:\.\d+)*)\.zip$")
WEATHERPI_OVERLAY_RE = re.compile(r"(?m)^\s*dtoverlay=w1-gpio,gpiopin=9\b")
TMP_SUFFIX = ".weatherpi-tmp"
#: the signature next to manifest.env in signed packages (D35)
SIG_NAME = "manifest.env.sig"
READ_CHUNK = 256 * 1024

#: (phase, done, total or None); phases: download, unpack, copy, check
ProgressFn = Callable[[str, int, int | None], None]


def _noop(_phase: str, _done: int, _total: int | None) -> None:
    pass


class StationUpdateError(Exception):
    """``code`` picks the owner-facing text in the UI; the message is the technical detail."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- safe writes


def write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` on the card: temp file, flush to the card, rename over it.

    On Windows the rename is ``MoveFileEx(REPLACE_EXISTING | WRITE_THROUGH)``, which returns
    only once the change is on the card. FAT has no journal, but the rename only rewrites the
    target's directory entry: after a cut the target is the old file or the new one.
    """
    path = Path(path)
    tmp = path.with_name(path.name + TMP_SUFFIX)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if sys.platform == "win32":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if not k32.MoveFileExW(str(tmp), str(path), 0x1 | 0x8):
            raise OSError(ctypes.get_last_error(), f"couldn't replace {path}")
    else:
        os.replace(tmp, path)
        try:
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


# --------------------------------------------------------------------------- the release


@dataclass(frozen=True)
class PiRelease:
    """The station update package attached to the newest ``pi-v*`` release."""

    tag: str
    version: str
    name: str  # WeatherPi-update-<version>.zip
    url: str
    size: int
    sha_url: str
    page_url: str = ""
    published_at: str = ""


def parse_pi_release(data: dict) -> PiRelease:
    assets = {a.get("name"): a for a in data.get("assets") or [] if isinstance(a, dict)}
    for name, a in assets.items():
        m = PACKAGE_RE.match(name) if isinstance(name, str) else None
        if m and f"{name}.sha256" in assets:
            return PiRelease(
                tag=str(data.get("tag_name") or ""),
                version=m.group("version"),
                name=name,
                url=str(a.get("browser_download_url") or ""),
                size=int(a.get("size") or 0),
                sha_url=str(assets[f"{name}.sha256"].get("browser_download_url") or ""),
                page_url=str(data.get("html_url") or ""),
                published_at=str(data.get("published_at") or ""),
            )
    raise StationUpdateError("no_package", f"release {data.get('tag_name')!r} has no "
                             "WeatherPi-update-<version>.zip + .sha256")


def latest_pi_release(client: httpx.Client | None = None,
                      url: str = RELEASES_API_URL) -> PiRelease:
    """The package from the highest published ``pi-v*`` release that has one."""
    try:
        releases = fetch_releases(client, url)
    except ReleaseListError as exc:
        raise StationUpdateError("offline" if exc.code == "offline" else "github",
                                 str(exc)) from exc
    for data in candidates(releases, PI_TAG_PREFIX):
        try:
            return parse_pi_release(data)
        except StationUpdateError:
            continue
    raise StationUpdateError("no_package", "no published pi-v* release with an update package")


def is_newer(release_version: str, station_version: str | None) -> bool | None:
    """Whether ``release_version`` is newer than the station's (None: station's unknown)."""
    new = tag_version(release_version, "")
    cur = tag_version(station_version or "", "")
    if new is None or cur is None:
        return None
    return new > cur


def station_update_state(online: bool, station_version: str | None,
                         release_version: str | None) -> str:
    """What the home screen says about the WeatherPi's software (D33).

    * ``offline``: the WeatherPi can't be reached, so no update is offered (the flow starts
      with a backup over the network, and the version isn't known);
    * ``unknown``: no ``pi-v*`` release found (yet, or this PC is offline);
    * ``update``: older than the newest release. A WeatherPi that answers but doesn't report
      ``software_version`` is older than 2.1.0 (agent < 2.3.0), so it counts as older;
    * ``current``: it has the newest release (or a newer one).
    """
    if not online:
        return "offline"
    if not release_version:
        return "unknown"
    if not station_version:
        return "update"
    return "update" if is_newer(release_version, station_version) else "current"


def _sha_from_text(text: str, name: str) -> str:
    for line in text.splitlines():
        parts = line.split()
        if (parts and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0])
                and (len(parts) == 1 or parts[-1].lstrip("*") == name)):
            return parts[0].lower()
    raise StationUpdateError("download_failed", f"no sha256 for {name} in its .sha256 file")


def download_package(release: PiRelease, cache_dir: Path, *,
                     client: httpx.Client | None = None, progress: ProgressFn = _noop,
                     cancel: threading.Event | None = None) -> Path:
    """Download the package into ``cache_dir`` (sha256 checked; a cached good copy is reused)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    final = cache_dir / release.name
    part = cache_dir / (release.name + ".part")
    c = client or httpx.Client(timeout=httpx.Timeout(30.0, read=60.0), follow_redirects=True,
                               headers={"User-Agent": "WeatherPi-Companion"})
    try:
        try:
            r = c.get(release.sha_url)
        except httpx.HTTPError as exc:
            raise StationUpdateError("offline", f"checksum: {exc}") from exc
        if r.status_code != 200:
            raise StationUpdateError("download_failed", f"checksum: HTTP {r.status_code}")
        expected = _sha_from_text(r.text, release.name)
        if final.is_file() and sha256_file(final) == expected:
            return final
        total = release.size or None
        done = 0
        try:
            with c.stream("GET", release.url) as resp:
                if resp.status_code != 200:
                    raise StationUpdateError("download_failed",
                                             f"package: HTTP {resp.status_code}")
                with open(part, "wb") as f:
                    progress("download", 0, total)
                    for buf in resp.iter_bytes(READ_CHUNK):
                        if cancel is not None and cancel.is_set():
                            raise StationUpdateError("cancelled", "download cancelled")
                        f.write(buf)
                        done += len(buf)
                        progress("download", done, total)
        except httpx.HTTPError as exc:
            raise StationUpdateError("offline", f"package: {exc}") from exc
    finally:
        if client is None:
            c.close()
    got = sha256_file(part)
    if got != expected:
        part.unlink(missing_ok=True)
        raise StationUpdateError("download_failed",
                                 f"{release.name}: sha256 {got}, expected {expected}")
    part.replace(final)
    for old in cache_dir.glob("WeatherPi-update-*.zip"):
        if old != final:
            old.unlink(missing_ok=True)
    return final


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(READ_CHUNK), b""):
            h.update(buf)
    return h.hexdigest()


# --------------------------------------------------------------------------- the package


@dataclass(frozen=True)
class UpdatePackage:
    zip_path: Path
    folder: Path  # the unpacked weatherpi-update/ (what goes on the card)
    version: str
    update_id: str
    #: set only in dry-run packages (make-update.ps1 -TestFailAt); never send one
    test_fail: str = ""
    commit: str = ""

    @property
    def is_test(self) -> bool:
        return bool(self.test_fail)

    @property
    def signed(self) -> bool:
        """Signed with the update key (``manifest.env.sig``): only such a package can be sent
        over the network (D35); the station checks the signature itself."""
        return (self.folder / SIG_NAME).is_file()


def open_package(zip_path: Path, work_dir: Path) -> UpdatePackage:
    """Unpack the package (the same zip the fallback ``.bat`` uses) and check every file."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise StationUpdateError("bad_package", f"{zip_path.name}: {exc}") from exc
    dest = work_dir / sha256_file(zip_path)[:16]
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    root = dest.resolve()
    with zf:
        for info in zf.infolist():
            if "\\" in info.orig_filename:
                raise StationUpdateError(
                    "bad_package",
                    f"backslash in zip path {info.orig_filename!r} (built wrongly)",
                )
            target = (dest / info.filename).resolve()
            if root not in target.parents and target != root:  # no "../" tricks
                raise StationUpdateError("bad_package", f"unsafe path {info.filename!r}")
        zf.extractall(dest)
    found = [m.parent for m in dest.rglob("manifest.env")
             if m.parent.name == UPDATE_DIR and m.parent.parent.name == "files"]
    if len(found) != 1:
        raise StationUpdateError("bad_package", "not a WeatherPi update package "
                                 "(no files/weatherpi-update/manifest.env)")
    folder = found[0]
    manifest = read_manifest(folder)
    version = manifest.get("WEATHERPI_UPDATE_VERSION", "")
    update_id = manifest.get("WEATHERPI_UPDATE_ID", "")
    if not version or not update_id:
        raise StationUpdateError("bad_package", "manifest.env is incomplete")
    bad = verify_sums(folder)
    if bad:
        raise StationUpdateError("bad_package", f"damaged files: {', '.join(bad[:5])}")
    return UpdatePackage(zip_path=zip_path, folder=folder, version=version,
                         update_id=update_id,
                         test_fail=manifest.get("WEATHERPI_UPDATE_TEST_FAIL", ""),
                         commit=manifest.get("WEATHERPI_UPDATE_COMMIT", ""))


# --------------------------------------------------------------------------- the card


@dataclass(frozen=True)
class Card:
    root: Path
    weatherpi: bool  # False: a Raspberry Pi card, but not a WeatherPi one

    @property
    def drive(self) -> str:
        return str(self.root).rstrip("\\/")


def drive_roots() -> list[Path]:
    """Removable and fixed drives (not network or CD), e.g. ``E:\\``. Windows only."""
    if sys.platform != "win32":
        return []
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mask = k32.GetLogicalDrives()
    roots = []
    for i in range(26):
        if mask & (1 << i):
            root = f"{chr(65 + i)}:\\"
            if k32.GetDriveTypeW(root) in (2, 3):  # DRIVE_REMOVABLE, DRIVE_FIXED
                roots.append(Path(root))
    return roots


def _quiet_errors() -> Callable[[], None]:
    """No "There is no disk in the drive" dialogs while probing empty card-reader slots."""
    if sys.platform != "win32":
        return lambda: None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    old = ctypes.c_uint(0)
    k32.SetThreadErrorMode(0x0001, ctypes.byref(old))  # SEM_FAILCRITICALERRORS
    return lambda: k32.SetThreadErrorMode(old.value, None)


def find_cards(roots: list[Path] | None = None) -> list[Card]:
    """Raspberry Pi boot partitions among ``roots`` (default: this PC's drives)."""
    restore = _quiet_errors()
    try:
        cards = []
        for root in drive_roots() if roots is None else roots:
            try:
                if not ((root / "cmdline.txt").is_file() and (root / "config.txt").is_file()):
                    continue
                cfg = (root / "config.txt").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            cards.append(Card(root=root, weatherpi=bool(WEATHERPI_OVERLAY_RE.search(cfg))))
        return cards
    finally:
        restore()


@dataclass(frozen=True)
class CardStatus:
    """What the card says about updates."""

    #: armed | started | done | failed | cancelled, or None (no update folder or no STATE)
    state: str | None
    update_id: str = ""
    version: str = ""
    armed: bool = False  # cmdline.txt is set for the update start
    log: str | None = None  # weatherpi-update-log.txt
    #: from the log: "ok", "failed", or "" (no log, or it didn't finish)
    result: str = ""
    result_line: str = ""


#: as the Pi's (agent/update.py): update.sh writes "== RESULT: ... ==", and its time limit
#: writes a plain "RESULT: FAILED (took longer than ...)" line
_RESULT_RE = re.compile(r"^(?:== )?RESULT: (OK|FAILED.*?)(?: ==)?\s*$", re.MULTILINE)


def parse_result(log: str) -> tuple[str, str]:
    m = None
    for m in _RESULT_RE.finditer(log or ""):
        pass
    if m is None:
        return "", ""
    return ("ok" if m.group(1) == "OK" else "failed"), f"RESULT: {m.group(1)}"


def card_status(root: Path) -> CardStatus:
    update_dir = root / UPDATE_DIR
    state = read_state(update_dir)
    version = ""
    try:
        version = read_manifest(update_dir).get("WEATHERPI_UPDATE_VERSION", "")
    except OSError:
        pass
    try:
        armed = is_armed((root / "cmdline.txt").read_bytes())
    except OSError:
        armed = False
    try:
        log = (root / LOG_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        log = None
    result, line = parse_result(log or "")
    return CardStatus(state=state[0] if state else None, update_id=state[1] if state else "",
                      version=version, armed=armed, log=log, result=result, result_line=line)


def apply_package(pkg: UpdatePackage, root: Path, *, progress: ProgressFn = _noop) -> str:
    """Copy the update onto the card, check the copy, then arm ``cmdline.txt``.

    Nothing on the card changes until the copy has been checked; ``cmdline.txt`` is changed
    last. Returns ``"armed"``.

    If the card is already armed (applying again), ``cmdline.txt`` is put back first: while
    the old folder is being replaced, an armed card that's pulled out would boot into a
    ``systemd.run=`` script that isn't there, fail, reboot, and do that forever.
    """
    files = [p for p in pkg.folder.rglob("*") if p.is_file()]
    need = sum(p.stat().st_size for p in files) + 1024 * 1024
    if shutil.disk_usage(root).free < 2 * need:
        raise StationUpdateError("card_full", f"{root}: less than {2 * need} bytes free")
    try:
        cardupdate.cmdline_args((root / "cmdline.txt").read_bytes())
    except (OSError, CmdlineError) as exc:
        raise StationUpdateError("bad_card", f"cmdline.txt: {exc}") from exc
    new = root / (UPDATE_DIR + ".new")
    try:
        shutil.rmtree(new, ignore_errors=True)
        for i, src in enumerate(files):
            dst = new / src.relative_to(pkg.folder)
            dst.parent.mkdir(parents=True, exist_ok=True)
            with open(src, "rb") as fin, open(dst, "wb") as fout:
                shutil.copyfileobj(fin, fout, READ_CHUNK)
                fout.flush()
                os.fsync(fout.fileno())  # on the card before cmdline.txt points at it
            progress("copy", i + 1, len(files))
        progress("check", 0, None)
        bad = verify_sums(new)
        if bad:
            raise StationUpdateError("copy_failed", f"on the card: {', '.join(bad[:5])}")
        old = root / UPDATE_DIR
        if is_armed((root / "cmdline.txt").read_bytes()):
            try:
                cardupdate.undo(root, write_atomic)
            except CmdlineError as exc:
                raise StationUpdateError("bad_card", f"cmdline.txt: {exc}") from exc
        if old.exists():
            shutil.rmtree(old)
        new.rename(old)
    except OSError as exc:
        shutil.rmtree(new, ignore_errors=True)
        raise StationUpdateError("copy_failed", str(exc)) from exc
    try:
        return cardupdate.arm(root, pkg.update_id, write_atomic)
    except (OSError, CmdlineError) as exc:
        raise StationUpdateError("arm_failed", str(exc)) from exc


def rearm(root: Path) -> str:
    """Prepare the update already on the card again (after a cut or a failure)."""
    update_dir = root / UPDATE_DIR
    try:
        update_id = read_manifest(update_dir).get("WEATHERPI_UPDATE_ID", "")
        if not update_id:
            raise CmdlineError("manifest.env has no WEATHERPI_UPDATE_ID")
        return cardupdate.arm(root, update_id, write_atomic)
    except (OSError, CmdlineError) as exc:
        raise StationUpdateError("arm_failed", str(exc)) from exc


def undo(root: Path) -> str:
    """Put ``cmdline.txt`` back exactly as it was; the update is marked cancelled."""
    try:
        return cardupdate.undo(root, write_atomic)
    except (OSError, CmdlineError) as exc:
        raise StationUpdateError("undo_failed", str(exc)) from exc


def has_backup(root: Path) -> bool:
    return (root / BACKUP_NAME).is_file()


# --------------------------------------------------------------------------- pending update


PENDING_NAME = "pending.json"
#: how long "Continue update" is offered after the backup and shutdown
PENDING_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class PendingUpdate:
    """Saved once the backup is verified and the WeatherPi has shut down, so an app that was
    closed meanwhile offers "Continue update" instead of "offline" (D33)."""

    serial: str
    backup_path: str
    backup_summary: str
    zip_path: str
    version: str
    update_id: str
    saved_at: str  # ISO 8601 UTC


def save_pending(cache_dir: Path, pending: PendingUpdate) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / PENDING_NAME
    tmp = path.with_name(path.name + TMP_SUFFIX)
    tmp.write_text(json.dumps(asdict(pending), indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_pending(cache_dir: Path, serial: str, now: datetime | None = None
                 ) -> PendingUpdate | None:
    """The saved pending update for this station, if it is still usable: under
    ``PENDING_MAX_AGE`` old and both its backup and its package still on this PC."""
    try:
        data = json.loads((cache_dir / PENDING_NAME).read_text(encoding="utf-8"))
        pending = PendingUpdate(**{k: str(data[k]) for k in PendingUpdate.__dataclass_fields__})
        saved = datetime.fromisoformat(pending.saved_at)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if saved.tzinfo is None:
        saved = saved.replace(tzinfo=UTC)
    age = (now or datetime.now(UTC)) - saved
    if not serial or pending.serial != serial or not timedelta(0) <= age <= PENDING_MAX_AGE:
        return None
    if not (Path(pending.backup_path).is_file() and Path(pending.zip_path).is_file()):
        return None
    return pending


def clear_pending(cache_dir: Path) -> None:
    (cache_dir / PENDING_NAME).unlink(missing_ok=True)


# --------------------------------------------------------------------------- for the UI


class StationUpdateService:
    """What the "Update station from SD card" dialog calls (tests pass a fake with the same
    methods). ``home`` is the app data folder: downloads go to ``station-updates/``."""

    def __init__(self, home: Path, client: httpx.Client | None = None,
                 releases_url: str = RELEASES_API_URL) -> None:
        self.cache_dir = home / "station-updates"
        self.work_dir = self.cache_dir / "unpacked"
        self.client = client
        self.releases_url = releases_url

    def latest_release(self) -> PiRelease:
        return latest_pi_release(self.client, self.releases_url)

    def download(self, release: PiRelease, progress: ProgressFn = _noop,
                 cancel: threading.Event | None = None) -> UpdatePackage:
        zip_path = download_package(release, self.cache_dir, client=self.client,
                                    progress=progress, cancel=cancel)
        return self.open(zip_path)

    def open(self, zip_path: Path) -> UpdatePackage:
        return open_package(Path(zip_path), self.work_dir)

    def find_cards(self) -> list[Card]:
        return find_cards()

    def status(self, root: Path) -> CardStatus:
        return card_status(root)

    def apply(self, pkg: UpdatePackage, root: Path, progress: ProgressFn = _noop) -> str:
        return apply_package(pkg, root, progress=progress)

    def rearm(self, root: Path) -> str:
        return rearm(root)

    def undo(self, root: Path) -> str:
        return undo(root)

    def save_pending(self, pending: PendingUpdate) -> None:
        save_pending(self.cache_dir, pending)

    def load_pending(self, serial: str) -> PendingUpdate | None:
        return load_pending(self.cache_dir, serial)

    def clear_pending(self) -> None:
        clear_pending(self.cache_dir)
