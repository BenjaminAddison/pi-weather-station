"""Software updates over the network (D35, docs/pi-agent-api.md "Software updates").

The app uploads the published update zip (the same one the SD-card route uses, D32/D33). This
module checks it completely in memory, then puts its ``weatherpi-update/`` folder on the boot
partition and arms ``cmdline.txt`` with the shared rules (``weatherpi.bootupdate.arm``); the
caller reboots. From there it's the ordinary boot update (``start.sh`` restores ``cmdline.txt``
first, then ``update.sh``).

Trust: ``manifest.env.sig`` is an SSH signature (``ssh-keygen -Y sign``, namespace
``weatherpi-update``) of ``manifest.env``, which carries the SHA-256 of ``SHA256SUMS``, which
lists every other file. A file that isn't listed is refused, so the signature covers everything
written. The trusted keys are ``update-signers`` next to this module (``ssh-keygen``'s
allowed-signers format, principal ``weatherpi-update``), installed with the Pi software, so
``ssh-keygen`` (already on the image) is all that's needed: no new packages (D10).
"""

from __future__ import annotations

import hashlib
import io
import logging
import lzma
import os
import re
import shutil
import stat
import struct
import tempfile
import threading
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath

import weatherpi
from weatherpi import bootupdate, paths
from weatherpi.agent.errors import ApiError
from weatherpi.agent.oscmd import Runner
from weatherpi.cardupdate import (
    BACKUP_NAME,
    LOG_NAME,
    MANIFEST_NAME,
    SUMS_NAME,
    UPDATE_DIR,
    CmdlineError,
    is_armed,
    read_state,
    verify_sums,
)
from weatherpi.fsutil import write_atomic

log = logging.getLogger("weatherpi.agent")

SIG_NAME = MANIFEST_NAME + ".sig"
NAMESPACE = "weatherpi-update"
PRINCIPAL = "weatherpi-update"
SIGNERS_FILE = Path(__file__).with_name("update-signers")
#: limits: the real package is about 1 MB zipped
MAX_UPLOAD = 32 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024
MAX_FILES = 5000
LOG_TAIL = 64 * 1024
#: files in the folder that SHA256SUMS doesn't (and can't) list
UNLISTED_OK = {SUMS_NAME, MANIFEST_NAME, SIG_NAME}
REQUIRED = ("start.sh", "update.sh")
_RESULT = re.compile(r"^(?:== )?RESULT: (OK|FAILED.*?)(?: ==)?\s*$", re.MULTILINE)


def bad(message: str, **extra) -> ApiError:
    return ApiError(400, "bad_package", message, **extra)


def parse_version(v: str) -> tuple[int, ...] | None:
    parts = v.strip().split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    while len(nums) > 1 and nums[-1] == 0:  # 2.1 == 2.1.0
        nums.pop()
    return tuple(nums)


def parse_manifest(data: bytes) -> dict[str, str]:
    out = {}
    for line in data.decode("utf-8", "replace").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            out[key] = value.strip()
    return out


def trusted_keys(signers: Path) -> list[str]:
    """Key lines in the allowed-signers file (comments and blank lines left out)."""
    try:
        lines = signers.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]


def _is_link(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


class Package:
    """A checked update: the folder's files (relative path -> bytes) and its manifest."""

    def __init__(self, files: dict[str, bytes], manifest: dict[str, str]):
        self.files = files
        self.manifest = manifest

    @property
    def version(self) -> str:
        return self.manifest.get("WEATHERPI_UPDATE_VERSION", "")

    @property
    def id(self) -> str:
        return self.manifest.get("WEATHERPI_UPDATE_ID", "")

    @property
    def size(self) -> int:
        return sum(len(b) for b in self.files.values())


# What zipfile raises for a damaged or odd zip, not only BadZipFile: a bad header gives
# ValueError (negative seek), UnicodeDecodeError or NotImplementedError (zip version);
# a bad payload zlib.error, lzma.LZMAError, EOFError or NotImplementedError (unknown
# compression); an encrypted one RuntimeError. Found by mutation fuzzing; each was a 500.
ZIP_ERRORS = (zipfile.BadZipFile, ValueError, NotImplementedError, EOFError, OSError,
              RuntimeError, OverflowError, zlib.error, lzma.LZMAError, struct.error)


def read_zip(data: bytes) -> dict[str, bytes]:
    """The ``weatherpi-update/`` folder's files from the zip: {relative posix path: bytes}.
    Refuses anything unsafe or oversized; reads nothing outside that folder."""
    if len(data) > MAX_UPLOAD:
        raise bad(f"The update is too big ({len(data)} bytes; at most {MAX_UPLOAD}).")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except ZIP_ERRORS:
        raise bad("That isn't a WeatherPi update (not a zip file).") from None
    with zf:
        infos = zf.infolist()
        manifests = [i.filename for i in infos
                     if re.search(rf"(^|/){UPDATE_DIR}/{MANIFEST_NAME}$", i.filename)]
        if len(manifests) != 1:
            raise bad(f"The zip must hold exactly one {UPDATE_DIR} folder "
                      f"(found {len(manifests)}).")
        prefix = manifests[0][: -len(MANIFEST_NAME)]
        files: dict[str, bytes] = {}
        total = 0
        for info in infos:
            name = info.filename
            if not name.startswith(prefix) or name.endswith("/"):
                continue
            rel = name[len(prefix):]
            parts = PurePosixPath(rel).parts
            if ("\\" in name or rel.startswith("/") or ".." in parts or ":" in rel
                    or not parts):
                raise bad(f"Unsafe file name in the update: {name!r}")
            if _is_link(info):
                raise bad(f"Links aren't allowed in the update: {name!r}")
            total += info.file_size
            if total > MAX_UNPACKED or len(files) >= MAX_FILES:
                raise bad("The update unpacks to too much data.")
            try:
                files[rel] = zf.read(info)
            except ZIP_ERRORS as e:
                raise bad(f"The update zip is damaged ({name}: {e}).") from None
    return files


def check_contents(files: dict[str, bytes]) -> Package:
    """Manifest, SHA256SUMS and every file. Doesn't check the signature."""
    manifest = parse_manifest(files.get(MANIFEST_NAME, b""))
    for key in ("WEATHERPI_UPDATE_VERSION", "WEATHERPI_UPDATE_ID", "WEATHERPI_UPDATE_SUMS_SHA256"):
        if not manifest.get(key):
            raise bad(f"{MANIFEST_NAME} has no {key}.")
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,64}", manifest["WEATHERPI_UPDATE_ID"]):
        raise bad("The update id is malformed.")
    sums = files.get(SUMS_NAME)
    if sums is None:
        raise bad(f"The update has no {SUMS_NAME}.")
    if hashlib.sha256(sums).hexdigest() != manifest["WEATHERPI_UPDATE_SUMS_SHA256"].lower():
        raise bad(f"{SUMS_NAME} doesn't match {MANIFEST_NAME}.")
    listed: dict[str, str] = {}
    for line in sums.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        digest, sep, name = line.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-fA-F]{64}", digest.strip()):
            raise bad(f"{SUMS_NAME} has a malformed line.")
        listed[name] = digest.strip().lower()
    for name, digest in listed.items():
        data = files.get(name)
        if data is None:
            raise bad(f"A file is missing from the update: {name}")
        if hashlib.sha256(data).hexdigest() != digest:
            raise bad(f"A file in the update is damaged: {name}")
    extra = sorted(set(files) - set(listed) - UNLISTED_OK)
    if extra:
        raise bad(f"The update has files {SUMS_NAME} doesn't list: {', '.join(extra[:5])}")
    for name in REQUIRED:
        if name not in listed:
            raise bad(f"The update has no {name}.")
    return Package(files, manifest)


class UpdateManager:
    def __init__(self, runner: Runner, reboot: Callable[[], dict],
                 busy: Callable[[], bool] = lambda: False, signers: Path | None = None):
        self.r = runner
        self.reboot = reboot
        self.busy = busy
        self.signers = signers or SIGNERS_FILE
        self._lock = threading.Lock()

    @property
    def boot(self) -> Path:
        return paths.BOOT_DIR

    @property
    def receiving(self) -> bool:
        """An upload is being checked or written right now."""
        return self._lock.locked()

    def armed(self) -> bool:
        """An update waits for the next start (``cmdline.txt`` armed): the reboot is moments
        away, or the next one installs it.

        Only ``cmdline.txt`` counts. Arming changes it before it writes ``STATE armed``, so a
        folder still ``armed`` under a normal ``cmdline.txt`` is an update boot that ended
        before update.sh began (a power cut in its first second, a missing update.sh):
        start.sh already put the normal start back, so nothing is waiting. Counting it would
        refuse every update, restore and maintenance change from then on."""
        try:
            return is_armed((self.boot / "cmdline.txt").read_bytes())
        except OSError:
            return False

    def blocking(self) -> ApiError | None:
        """For other endpoints that mustn't run now (maintenance mode, restore): the error
        to answer with, or None."""
        if self.receiving:
            return ApiError(409, "busy", "A software update is being received.")
        if self.armed():
            return ApiError(409, "update_pending", "A software update is about to be "
                            "installed; wait until the WeatherPi has restarted.")
        return None

    # ---------- GET ----------

    def status(self) -> dict:
        update = None
        folder = self.boot / UPDATE_DIR
        if (folder / MANIFEST_NAME).is_file():
            try:
                manifest = parse_manifest((folder / MANIFEST_NAME).read_bytes())
            except OSError:
                manifest = {}
            state = read_state(folder)
            update = {"state": state[0] if state else "new",
                      "id": manifest.get("WEATHERPI_UPDATE_ID", ""),
                      "version": manifest.get("WEATHERPI_UPDATE_VERSION", "")}
        text = None
        try:
            raw = (self.boot / LOG_NAME).read_bytes()
            text = raw[-LOG_TAIL:].decode("utf-8", "replace")
        except OSError:
            pass
        results = _RESULT.findall(text or "")
        return {"software_version": weatherpi.__version__,
                "wireless": bool(trusted_keys(self.signers)),
                "receiving": self.receiving,
                "update": update,
                "result": results[-1] if results else None,
                "log": text}

    # ---------- POST ----------

    def verify_signature(self, manifest: bytes, signature: bytes) -> bool:
        with tempfile.TemporaryDirectory(prefix="weatherpi-update-sig-") as tmp:
            sig = Path(tmp) / SIG_NAME
            sig.write_bytes(signature)
            res = self.r.run(["ssh-keygen", "-Y", "verify", "-f", str(self.signers),
                              "-I", PRINCIPAL, "-n", NAMESPACE, "-s", str(sig)],
                             timeout=30, input=manifest.decode("utf-8", "replace"))
        if res.missing:
            raise ApiError(409, "updates_not_enabled", "This WeatherPi can't check update "
                           "signatures (ssh-keygen is missing). Update it from the SD card.")
        if not res.ok:
            log.warning("update signature refused: %s", res.output[-300:])
        return res.ok

    def receive(self, data: bytes) -> dict:
        if not self._lock.acquire(blocking=False):
            raise ApiError(409, "busy", "An update is already being received.")
        try:
            return self._receive(data)
        finally:
            self._lock.release()

    def _receive(self, data: bytes) -> dict:
        if not trusted_keys(self.signers):
            raise ApiError(409, "updates_not_enabled", "This WeatherPi can't be updated over "
                           "the network yet: its software has no update key. Update it from "
                           "the SD card instead.")
        files = read_zip(data)
        signature = files.get(SIG_NAME)
        if not signature:
            raise ApiError(403, "bad_signature", "The update isn't signed, so it can only be "
                           "installed from the SD card.")
        if not self.verify_signature(files.get(MANIFEST_NAME, b""), signature):
            raise ApiError(403, "bad_signature", "The update's signature isn't from a key this "
                           "WeatherPi trusts. Nothing was changed.")
        pkg = check_contents(files)
        current, offered = parse_version(weatherpi.__version__), parse_version(pkg.version)
        if current and offered and offered < current:
            raise ApiError(409, "older_version", f"This WeatherPi already has software "
                           f"{weatherpi.__version__}, newer than {pkg.version}.",
                           current=weatherpi.__version__, offered=pkg.version)
        if self.busy():
            raise ApiError(409, "busy", "Wait for the WiFi or Tailscale change, backup or "
                           "restore to finish, then try again.")
        boot = self.boot
        if not (boot / "cmdline.txt").is_file():
            raise ApiError(500, "internal", "Can't read cmdline.txt on the boot partition.")
        if self.armed():
            raise ApiError(409, "update_pending", "An update is already waiting for the next "
                           "restart.")
        if shutil.disk_usage(boot).free < pkg.size * 2 + 4 * 1024 * 1024:
            raise ApiError(409, "no_space", "There isn't enough room on the SD card's boot "
                           "partition for the update.")
        self._install(pkg)
        log.info("update %s (id %s) received and armed; rebooting", pkg.version, pkg.id)
        self.reboot()
        return {"version": pkg.version, "id": pkg.id, "rebooting": True}

    def _install(self, pkg: Package) -> None:
        """Write the folder as .new, check it on disk, swap it in, arm. On failure nothing is
        left armed and the new folder is gone."""
        boot = self.boot
        new = boot / (UPDATE_DIR + ".new")
        old = boot / (UPDATE_DIR + ".old")
        folder = boot / UPDATE_DIR
        try:
            shutil.rmtree(new, ignore_errors=True)
            for rel, content in pkg.files.items():
                target = new.joinpath(*PurePosixPath(rel).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
            _sync()
            bad_files = verify_sums(new)
            if bad_files:
                raise OSError(f"files differ after writing: {', '.join(bad_files[:5])}")
            shutil.rmtree(old, ignore_errors=True)
            if folder.exists():
                os.replace(folder, old)
            os.replace(new, folder)
            _sync()
            shutil.rmtree(old, ignore_errors=True)
        except OSError as e:
            shutil.rmtree(new, ignore_errors=True)
            log.error("writing the update failed: %s", e)
            raise ApiError(500, "internal", "Couldn't write the update to the SD card. "
                           "Nothing was changed.") from None
        try:
            bootupdate.arm(boot, pkg.id)
        except (OSError, CmdlineError) as e:
            log.error("arming the update failed: %s", e)
            self._disarm(boot)
            shutil.rmtree(folder, ignore_errors=True)
            _sync()
            raise ApiError(500, "internal", "Couldn't prepare the WeatherPi to install the "
                           "update. Nothing was changed.") from None

    @staticmethod
    def _disarm(boot: Path) -> None:
        """After a failed arm: put cmdline.txt back if it got armed (arm writes the backup
        first, so it's there)."""
        try:
            if is_armed((boot / "cmdline.txt").read_bytes()) and (boot / BACKUP_NAME).is_file():
                write_atomic(boot / "cmdline.txt", (boot / BACKUP_NAME).read_bytes())
        except OSError as e:  # pragma: no cover - logged; start.sh would restore it anyway
            log.error("couldn't put cmdline.txt back: %s", e)


def _sync() -> None:
    if hasattr(os, "sync"):
        os.sync()

