"""Software updates over the network (agent 2.4.0, D35, pi-agent-api.md "Software updates").

The package is built here the way tools/boot-update/make-update.ps1 builds it: a top folder
holding files/weatherpi-update/{start.sh, update.sh, README.txt, payload/..., SHA256SUMS,
manifest.env, manifest.env.sig}. FakeOS's ssh-keygen checks fake_sign() signatures; the last
tests use the real ssh-keygen with a throwaway key.
"""

import hashlib
import io
import shutil
import stat
import subprocess
import time
import zipfile
from pathlib import Path

import pytest
from agent_helpers import agent_of

import weatherpi
from weatherpi import paths
from weatherpi.agent import update as upd
from weatherpi.agent.fakes import fake_sign, fake_signer_line
from weatherpi.agent.oscmd import RealRunner
from weatherpi.cardupdate import BACKUP_NAME, armed_cmdline, is_armed

ORIGINAL = (b"console=serial0,115200 console=tty1 root=PARTUUID=0a1b2c3d-02 rootfstype=ext4 "
            b"fsck.repair=yes rootwait overlayroot=tmpfs:recurse=0 quiet\n")
OTHER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOTHERkeyNOTtrusted000000000000000000000"


def build(version="2.2.0", *, layout="published", sign=True, key=None, payload=None,
          extra=None, after_sign=None, sums_extra=b"") -> bytes:
    """An update zip. ``after_sign(files)`` may change the files after signing (tampering)."""
    files = {
        "start.sh": b"#!/bin/bash\nexec /bin/bash update.sh\n",
        "update.sh": b"#!/bin/bash\necho update\n",
        "README.txt": b"WeatherPi update\n",
        "payload/pi/weatherpi/__init__.py": f'__version__ = "{version}"\n'.encode(),
        **(payload or {}),
    }
    sums = "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n"
                   for n, b in sorted(files.items())).encode() + sums_extra
    files["SHA256SUMS"] = sums
    full = hashlib.sha256(sums).hexdigest()
    files["manifest.env"] = (
        f"WEATHERPI_UPDATE_VERSION={version}\nWEATHERPI_UPDATE_ID={full[:16]}\n"
        f"WEATHERPI_UPDATE_BUILT=2026-12-14T10:00:00Z\nWEATHERPI_UPDATE_COMMIT=abc1234\n"
        f"WEATHERPI_UPDATE_TZ_IF_UTC=Africa/Johannesburg\nWEATHERPI_UPDATE_SUMS_SHA256={full}\n"
    ).encode()
    if sign:
        files["manifest.env.sig"] = (fake_sign(files["manifest.env"], key) if key
                                     else fake_sign(files["manifest.env"]))
    files.update(extra or {})
    if after_sign:
        after_sign(files)
    prefix = {"published": f"WeatherPi update {version}/files/weatherpi-update/",
              "top": "weatherpi-update/"}[layout]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"WeatherPi update {version}/Install WeatherPi update.bat", b"@echo off\r\n")
        for name, data in files.items():
            zf.writestr(prefix + name, data)
    return buf.getvalue()


@pytest.fixture
def boot(root) -> Path:
    b = paths.BOOT_DIR
    b.mkdir(parents=True, exist_ok=True)
    (b / "cmdline.txt").write_bytes(ORIGINAL)
    return b


@pytest.fixture
def station(claimed, boot, tmp_path):
    """(client, headers, agent, fake) with the fake signing key trusted."""
    client, headers, _ = claimed
    agent = agent_of(client)
    signers = tmp_path / "update-signers"
    signers.write_text("# trusted\n" + fake_signer_line(), encoding="utf-8")
    agent.update.signers = signers
    return client, headers, agent


def send(client, headers, data: bytes):
    return client.post("/v1/system/update", headers=headers,
                       files={"package": ("WeatherPi-update.zip", data, "application/zip")})


def wait_for_power(agent, verb="reboot", timeout=2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if verb in agent.runner.power:
            return True
        time.sleep(0.01)
    return False


def nothing_changed(boot: Path) -> None:
    assert (boot / "cmdline.txt").read_bytes() == ORIGINAL
    assert not (boot / "weatherpi-update").exists()
    assert not (boot / "weatherpi-update.new").exists()
    assert not (boot / BACKUP_NAME).exists()


# ---------- the good path ----------

@pytest.mark.parametrize("layout", ["published", "top"])
def test_update_is_written_armed_and_rebooted(station, boot, layout):
    client, headers, agent = station
    r = send(client, headers, build(layout=layout))
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["version"] == "2.2.0" and body["rebooting"] is True
    folder = boot / "weatherpi-update"
    assert (folder / "payload/pi/weatherpi/__init__.py").read_text() == '__version__ = "2.2.0"\n'
    assert (folder / "manifest.env.sig").is_file()
    assert not (folder / "Install WeatherPi update.bat").exists()  # only the update folder
    assert (boot / BACKUP_NAME).read_bytes() == ORIGINAL
    assert (boot / "cmdline.txt").read_bytes() == armed_cmdline(ORIGINAL)
    assert (folder / "STATE").read_text().startswith(f"armed {body['id']} ")
    assert not (boot / "weatherpi-update.new").exists()
    assert wait_for_power(agent)
    st = client.get("/v1/system/update", headers=headers).json()
    assert st["update"] == {"state": "armed", "id": body["id"], "version": "2.2.0"}


def test_works_over_tailscale(make_client, claimed, boot, tmp_path):
    _, headers, _ = claimed
    client = make_client(via="tailscale")
    signers = tmp_path / "signers"
    signers.write_text(fake_signer_line(), encoding="utf-8")
    agent_of(client).update.signers = signers
    assert send(client, headers, build()).status_code == 202


def test_replaces_a_finished_update_and_reports_the_last_result(station, boot):
    client, headers, _ = station
    old = boot / "weatherpi-update"
    (old / "payload").mkdir(parents=True)
    (old / "manifest.env").write_text("WEATHERPI_UPDATE_VERSION=2.1.0\n"
                                      "WEATHERPI_UPDATE_ID=0ld1d\n")
    (old / "STATE").write_text("done 0ld1d 2026-12-10T10:00:00Z\n")
    (old / "payload" / "stale.py").write_text("x = 1\n")
    (boot / "weatherpi-update-log.txt").write_text(
        "== WeatherPi update 2.1.0 (id 0ld1d) ==\n...\n\n== RESULT: OK ==\n"
        "WeatherPi software 2.1.0 is installed.\n")
    st = client.get("/v1/system/update", headers=headers).json()
    assert st["update"] == {"state": "done", "id": "0ld1d", "version": "2.1.0"}
    assert st["result"] == "OK" and "WeatherPi update 2.1.0" in st["log"]
    assert send(client, headers, build()).status_code == 202
    assert not (old / "payload" / "stale.py").exists()  # the old folder was swapped out
    assert not (boot / "weatherpi-update.old").exists()
    assert client.get("/v1/system/update", headers=headers).json()["update"]["state"] == "armed"


def test_a_folder_left_armed_under_a_normal_cmdline_doesnt_block(station, boot):
    # An update boot that ended before update.sh began (power cut in its first second, or a
    # missing update.sh): start.sh put cmdline.txt back but STATE still says "armed". Found on
    # the test Pi: every update, restore and maintenance change answered 409 update_pending,
    # and restarting didn't clear it.
    client, headers, agent = station
    old = boot / "weatherpi-update"
    old.mkdir()
    (old / "manifest.env").write_text("WEATHERPI_UPDATE_VERSION=2.1.0\n"
                                      "WEATHERPI_UPDATE_ID=0ld1d\n")
    (old / "STATE").write_text("armed 0ld1d 2026-12-18T10:20:47Z\n")
    st = client.get("/v1/system/update", headers=headers).json()
    assert st["update"]["state"] == "armed"  # reported as it is on the card
    assert agent.update.blocking() is None  # restore and maintenance aren't refused
    r = send(client, headers, build())
    assert r.status_code == 202, r.text
    assert (boot / "cmdline.txt").read_bytes() == armed_cmdline(ORIGINAL)
    assert (old / "STATE").read_text().startswith(f"armed {r.json()['id']} ")


def test_an_armed_cmdline_still_blocks(station, boot):
    client, headers, _ = station
    assert send(client, headers, build()).status_code == 202
    r = send(client, headers, build("2.3.0"))
    assert r.status_code == 409 and r.json()["error"] == "update_pending", r.text
    assert agent_of(client).update.blocking().code == "update_pending"


def test_status_when_there_is_nothing(station):
    client, headers, _ = station
    st = client.get("/v1/system/update", headers=headers).json()
    assert st == {"software_version": weatherpi.__version__, "wireless": True,
                  "receiving": False, "update": None,
                  "result": None, "log": None}


def test_status_reads_a_failed_or_timed_out_result(station, boot):
    client, headers, _ = station
    log = boot / "weatherpi-update-log.txt"
    log.write_text("== RESULT: FAILED (install.sh failed) ==\nThe WeatherPi starts normally.\n")
    assert client.get("/v1/system/update", headers=headers).json()["result"] == (
        "FAILED (install.sh failed)")
    log.write_text("== 4/6 Install ==\n\nRESULT: FAILED (took longer than 1500s; restarting)\n")
    assert client.get("/v1/system/update", headers=headers).json()["result"] == (
        "FAILED (took longer than 1500s; restarting)")


def test_same_version_is_allowed_to_repair(station):
    client, headers, _ = station
    assert send(client, headers, build(weatherpi.__version__)).status_code == 202


# ---------- trust ----------

def test_the_shipped_key_file_has_no_key_until_one_is_added(claimed, boot):
    client, headers, _ = claimed  # the real update-signers next to update.py
    if upd.trusted_keys(upd.SIGNERS_FILE):
        pytest.skip("a release key is installed in update-signers")
    st = client.get("/v1/system/update", headers=headers).json()
    assert st["wireless"] is False
    r = send(client, headers, build())
    assert r.status_code == 409 and r.json()["error"] == "updates_not_enabled"
    nothing_changed(boot)


def test_shipped_key_file_format(tmp_path):
    for line in upd.trusted_keys(upd.SIGNERS_FILE):  # any real key line must be usable
        parts = line.split()
        assert parts[0] == upd.PRINCIPAL and f'namespaces="{upd.NAMESPACE}"' in parts
        assert parts[2] == "ssh-ed25519"


@pytest.mark.parametrize("how", ["unsigned", "other_key", "manifest_changed", "garbage_sig"])
def test_refuses_what_a_trusted_key_did_not_sign(station, boot, how):
    client, headers, _ = station

    def change_manifest(files):
        files["manifest.env"] += b"WEATHERPI_UPDATE_TZ_IF_UTC=Etc/Evil\n"

    data = {
        "unsigned": lambda: build(sign=False),
        "other_key": lambda: build(key=OTHER_KEY),
        "manifest_changed": lambda: build(after_sign=change_manifest),
        "garbage_sig": lambda: build(sign=False, extra={"manifest.env.sig": b"\x00\xff junk"}),
    }[how]()
    r = send(client, headers, data)
    assert r.status_code == 403 and r.json()["error"] == "bad_signature", r.text
    nothing_changed(boot)


# ---------- contents ----------

def _replace(name, data):
    def f(files):
        files[name] = data
    return f


@pytest.mark.parametrize("make, message", [
    (lambda: build(after_sign=_replace("payload/pi/weatherpi/__init__.py", b"evil = 1\n")),
     "damaged"),
    (lambda: build(extra={"payload/pi/weatherpi/evil.py": b"import os\n"}), "doesn't list"),
    (lambda: build(after_sign=_replace("SHA256SUMS", b"")), "doesn't match"),
    (lambda: build(after_sign=lambda f: f.pop("update.sh")), "missing"),
    (lambda: build(extra={"STATE": b"done x\n"}), "doesn't list"),
], ids=["changed_file", "unlisted_file", "sums_changed", "missing_file", "state_file"])
def test_refuses_changed_or_extra_files(station, boot, make, message):
    client, headers, _ = station
    r = send(client, headers, make())
    assert r.status_code == 400 and r.json()["error"] == "bad_package", r.text
    assert message in r.json()["message"]
    nothing_changed(boot)


def _zip(entries: dict[str, bytes], link: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/shadow")
    return buf.getvalue()


@pytest.mark.parametrize("data", [
    b"not a zip at all",
    _zip({"readme.txt": b"hi"}),
    _zip({"a/weatherpi-update/manifest.env": b"x", "b/weatherpi-update/manifest.env": b"y"}),
    _zip({"weatherpi-update/manifest.env": b"x", "weatherpi-update/../../etc/passwd": b"y"}),
    _zip({"weatherpi-update/manifest.env": b"x"}, link="weatherpi-update/payload/link"),
], ids=["not_zip", "no_folder", "two_folders", "dotdot", "symlink"])
def test_refuses_bad_zips(station, boot, data):
    client, headers, _ = station
    r = send(client, headers, data)
    assert r.status_code == 400 and r.json()["error"] == "bad_package", r.text
    nothing_changed(boot)


def _damaged(how: str) -> bytes:
    """A zip that can't be unpacked: corrupt deflate data, or a version zipfile refuses."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("weatherpi-update/manifest.env", b"VERSION=2.2.0\n" * 40)
    data = bytearray(buf.getvalue())
    if how == "deflate":
        start = 30 + len("weatherpi-update/manifest.env")  # local header + name
        data[start:start + 8] = b"\xff" * 8
    else:  # "needs zip version 16.4 to extract" in the central directory
        at = data.find(b"PK\x01\x02")
        data[at + 6:at + 8] = (164).to_bytes(2, "little")
    return bytes(data)


@pytest.mark.parametrize("how", ["deflate", "version"])
def test_a_damaged_zip_is_a_400_not_a_500(station, boot, how):
    """zipfile raises zlib.error, NotImplementedError, LZMAError, ValueError ... for a
    damaged zip; each used to escape read_zip as a 500. Found by mutation fuzzing."""
    client, headers, _ = station
    r = send(client, headers, _damaged(how))
    assert r.status_code == 400 and r.json()["error"] == "bad_package", r.text
    nothing_changed(boot)


def test_refuses_an_oversized_upload(station, boot, monkeypatch):
    client, headers, _ = station
    monkeypatch.setattr(upd, "MAX_UPLOAD", 100)
    r = send(client, headers, build())
    assert r.status_code == 400 and "too big" in r.json()["message"]
    nothing_changed(boot)


# ---------- state ----------

def test_refuses_an_older_version(station, boot):
    client, headers, _ = station
    r = send(client, headers, build("2.0.9"))
    assert r.status_code == 409
    assert r.json() | {"message": ""} == {"error": "older_version", "message": "",
                                          "current": weatherpi.__version__, "offered": "2.0.9"}
    nothing_changed(boot)


def test_refuses_while_an_update_is_pending(station, boot):
    client, headers, _ = station
    assert send(client, headers, build("2.2.0")).status_code == 202
    armed = (boot / "cmdline.txt").read_bytes()
    r = send(client, headers, build("2.3.0"))
    assert r.status_code == 409 and r.json()["error"] == "update_pending"
    assert (boot / "cmdline.txt").read_bytes() == armed
    assert "2.2.0" in (boot / "weatherpi-update/manifest.env").read_text()


def test_refuses_while_wifi_or_tailscale_is_busy(station, boot):
    client, headers, agent = station
    agent.update.busy = lambda: True
    r = send(client, headers, build())
    assert r.status_code == 409 and r.json()["error"] == "busy"
    nothing_changed(boot)


def test_waits_for_a_backup_or_restore(station, boot):
    client, headers, agent = station
    with agent.station.lock:  # a backup or restore is running
        r = send(client, headers, build())
    assert r.status_code == 409 and r.json()["error"] == "busy"
    nothing_changed(boot)


def test_restore_and_maintenance_wait_for_the_update(station, boot):
    client, headers, _ = station
    assert send(client, headers, build()).status_code == 202
    r = client.post("/v1/restore", headers=headers,
                    files={"backup": ("b.tar.gz", b"x", "application/gzip")})
    assert r.status_code == 409 and r.json()["error"] == "update_pending"
    r = client.post("/v1/system/maintenance", headers=headers, json={"enabled": True})
    assert r.status_code == 409 and r.json()["error"] == "update_pending"
    assert is_armed((boot / "cmdline.txt").read_bytes())  # still armed for the update


def test_restore_waits_while_an_update_is_received(station, boot):
    client, headers, agent = station
    assert client.get("/v1/system/update", headers=headers).json()["receiving"] is False
    with agent.update._lock:  # an upload is being checked
        assert client.get("/v1/system/update", headers=headers).json()["receiving"] is True
        r = client.post("/v1/restore", headers=headers,
                        files={"backup": ("b.tar.gz", b"x", "application/gzip")})
        assert r.status_code == 409 and r.json()["error"] == "busy"
        assert send(client, headers, build()).json()["error"] == "busy"


def test_without_ssh_keygen_it_says_so(station, boot, monkeypatch):
    client, headers, agent = station
    monkeypatch.setattr(agent.runner, "_cmd_ssh_keygen", None)  # "command not found"
    r = send(client, headers, build())
    assert r.status_code == 409 and r.json()["error"] == "updates_not_enabled"
    assert "ssh-keygen" in r.json()["message"]
    nothing_changed(boot)


def test_refuses_without_room(station, boot, monkeypatch):
    client, headers, _ = station
    monkeypatch.setattr(upd.shutil, "disk_usage",
                        lambda p: shutil._ntuple_diskusage(100, 100, 0))
    r = send(client, headers, build())
    assert r.status_code == 409 and r.json()["error"] == "no_space"
    nothing_changed(boot)


def test_a_failed_arm_leaves_nothing_armed(station, boot):
    client, headers, agent = station
    (boot / "cmdline.txt").write_bytes(b"console=tty1 quiet\n")  # no root=: arm refuses
    r = send(client, headers, build())
    assert r.status_code == 500 and r.json()["error"] == "internal"
    assert (boot / "cmdline.txt").read_bytes() == b"console=tty1 quiet\n"
    assert not (boot / "weatherpi-update").exists()
    assert not wait_for_power(agent, timeout=0.2)


def test_a_failed_write_leaves_nothing(station, boot, monkeypatch):
    client, headers, agent = station
    monkeypatch.setattr(upd, "verify_sums", lambda d: ["payload/pi/weatherpi/__init__.py"])
    r = send(client, headers, build())
    assert r.status_code == 500
    nothing_changed(boot)
    assert not wait_for_power(agent, timeout=0.2)


def test_needs_the_token(station):
    client, _, _ = station
    assert send(client, {}, build()).status_code == 401
    assert client.get("/v1/system/update").status_code == 401


def test_version_parsing():
    p = upd.parse_version
    assert p("2.1.0") == p("2.1") == (2, 1) and p("2.10.0") > p("2.9.9")
    assert p("2.1.0-dev") is None and p("") is None


# ---------- the real ssh-keygen (what runs on the Pi) ----------

SSH_KEYGEN = shutil.which("ssh-keygen")


@pytest.mark.skipif(SSH_KEYGEN is None, reason="ssh-keygen isn't installed")
def test_real_ssh_keygen_signature(tmp_path):
    key = tmp_path / "signing"
    subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "test",
                    "-f", str(key)], check=True, capture_output=True)
    manifest = tmp_path / "manifest.env"
    manifest.write_bytes(b"WEATHERPI_UPDATE_VERSION=2.2.0\nWEATHERPI_UPDATE_ID=abc\n")
    res = subprocess.run([SSH_KEYGEN, "-Y", "sign", "-f", str(key), "-n", upd.NAMESPACE,
                          str(manifest)], check=False, capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip(f"ssh-keygen -Y sign isn't usable here: {res.stderr.strip()[:200]}")
    sig = (tmp_path / "manifest.env.sig").read_bytes()
    pub = (tmp_path / "signing.pub").read_text().strip()
    signers = tmp_path / "update-signers"
    signers.write_text(f'{upd.PRINCIPAL} namespaces="{upd.NAMESPACE}" {pub}\n')
    mgr = upd.UpdateManager(RealRunner(), reboot=dict, signers=signers)
    assert mgr.verify_signature(manifest.read_bytes(), sig)
    assert not mgr.verify_signature(manifest.read_bytes() + b"X=1\n", sig)
    signers.write_text(f'{upd.PRINCIPAL} namespaces="{upd.NAMESPACE}" {OTHER_KEY}\n')
    assert not mgr.verify_signature(manifest.read_bytes(), sig)


REPO = Path(__file__).resolve().parents[3]
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")


@pytest.mark.skipif(SSH_KEYGEN is None or POWERSHELL is None or shutil.which("git") is None,
                    reason="needs ssh-keygen, PowerShell and git")
def test_make_update_package_installs_over_the_network(tmp_path, root):
    """The real builder (make-update.ps1) with a throwaway key -> the agent's checks with the
    real ssh-keygen: the published artifact itself is what's accepted."""
    key = tmp_path / "signing"
    subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)],
                   check=True, capture_output=True)
    signers = tmp_path / "update-signers"
    signers.write_text(f'{upd.PRINCIPAL} namespaces="{upd.NAMESPACE}" '
                       f'{(tmp_path / "signing.pub").read_text().strip()}\n')
    out = tmp_path / "dist"
    res = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(REPO / "tools/boot-update/make-update.ps1"), "-OutDir", "dist",
         "-SigningKey", str(key), "-Signers", str(signers)],
        cwd=tmp_path, check=False, capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-2000:]
    assert "signed:" in res.stdout
    data = next(out.glob("WeatherPi-update-*.zip")).read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        bad = [i.orig_filename for i in zf.infolist() if "\\" in i.orig_filename]
    assert not bad, f"backslash in zip entry names (breaks Linux): {bad[:3]}"
    files = upd.read_zip(data)
    mgr = upd.UpdateManager(RealRunner(), reboot=dict, signers=signers)
    assert mgr.verify_signature(files["manifest.env"], files["manifest.env.sig"])
    pkg = upd.check_contents(files)
    assert pkg.version == weatherpi.__version__
    assert "payload/pi/weatherpi/agent/update-signers" in pkg.files  # the key ships to the Pi
    assert "payload/pi/weatherpi/agent/update.py" in pkg.files


def test_is_armed_helper_is_shared():
    assert is_armed(armed_cmdline(ORIGINAL)) and not is_armed(ORIGINAL)
