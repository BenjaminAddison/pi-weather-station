"""Boot-partition updates (D32): arming cmdline.txt, in Python and in the Windows script.

Every cmdline.txt write is temp file -> rename -> sync (fsutil.write_atomic, the Windows
Write-Durable, start.sh and update.sh), so a power cut can't leave it truncated on FAT.

Both implementations run the same cases (data/cmdline_cases.json) and must give byte-identical
files. The shell side (update.sh, weatherpi-bootupdate.sh) is tested in
system/test_system_bootupdate.py.
"""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from weatherpi import bootupdate
from weatherpi import fsutil as bootupdate_fsutil
from weatherpi.bootupdate import RUN_ARGS, CmdlineError, arm, armed_cmdline, cmdline_args, is_armed

REPO = Path(__file__).resolve().parents[2]
CASES = json.loads((Path(__file__).parent / "data" / "cmdline_cases.json").read_text("utf-8"))
CASES = CASES["cases"]
PS1 = REPO / "tools" / "boot-update" / "weatherpi-update-card.ps1"
BOM = b"\xef\xbb\xbf"


def case_bytes(case: dict) -> bytes:
    return (BOM if case.get("bom") else b"") + case["input"].encode("utf-8")


def expected(case: dict) -> bytes:
    return (" ".join([*case["kept"], *RUN_ARGS]) + "\n").encode("utf-8")


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_python_arming(case):
    data = case_bytes(case)
    if case.get("error"):
        with pytest.raises(CmdlineError):
            armed_cmdline(data)
        return
    out = armed_cmdline(data)
    assert out == expected(case)
    assert out.count(b"\n") == 1 and b"\r" not in out and not out.startswith(BOM)
    assert is_armed(out) and not is_armed(data)
    assert armed_cmdline(out) == out  # arming twice changes nothing


def test_update_args_shape():
    # The plain form Raspberry Pi Imager uses (no quoting), at the end of the line. start.sh
    # restores cmdline.txt before it runs update.sh.
    assert RUN_ARGS == (
        "systemd.run=/boot/firmware/weatherpi-update/start.sh",
        "systemd.run_success_action=reboot",
        "systemd.run_failure_action=reboot",
        "systemd.unit=kernel-command-line.target",
    )
    assert all('"' not in a and "$" not in a and "%" not in a for a in RUN_ARGS)
    line = armed_cmdline(b"overlayroot=tmpfs:recurse=0 root=x rootwait\n")
    assert line.endswith((" ".join(RUN_ARGS) + "\n").encode())  # the hook ends the line
    assert cmdline_args(line)[:2] == ["root=x", "rootwait"]


def test_start_sh_restores_with_temp_file_and_rename():
    start = (REPO / "pi/bootupdate/start.sh").read_text(encoding="utf-8")
    assert 'cp "$backup" "$tmp" && sync && mv -f "$tmp" "$B/cmdline.txt"' in start
    assert "> \"$B/cmdline.txt\"" not in start  # never written in place
    assert start.index("mv -f") < start.index('exec /bin/bash "$B/weatherpi-update/update.sh"')


def test_maintenance_mode_and_arming_drop_the_same_overlay_arg():
    from weatherpi.agent.storage import OVERLAY_ARG

    assert OVERLAY_ARG.startswith(bootupdate.DROP_PREFIXES[0])


# ---------- the Windows script gives the same bytes ----------

def _powershell() -> str | None:
    return shutil.which("powershell.exe") or shutil.which("pwsh")


@pytest.mark.skipif(_powershell() is None, reason="needs PowerShell")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_windows_script_matches_python(case, tmp_path):
    src, out = tmp_path / "cmdline.txt", tmp_path / "armed.txt"
    src.write_bytes(case_bytes(case))
    res = subprocess.run(
        [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1),
         "-TransformFile", str(src), "-TransformOut", str(out)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if case.get("error"):
        assert res.returncode != 0 and not out.exists()
    else:
        assert res.returncode == 0, res.stderr
        assert out.read_bytes() == armed_cmdline(case_bytes(case))


def test_windows_files_are_ascii_and_bat_is_crlf():
    tools = REPO / "tools" / "boot-update"
    for ps in tools.glob("*.ps1"):
        assert all(b < 128 for b in ps.read_bytes()), f"{ps.name}: PowerShell 5.1 needs ASCII"
    for bat in tools.glob("*.bat"):
        data = bat.read_bytes()
        assert all(b < 128 for b in data)
        assert data.count(b"\n") == data.count(b"\r\n"), f"{bat.name}: cmd.exe needs CRLF"
        assert b"weatherpi-update-card.ps1" in data and b"-ExecutionPolicy Bypass" in data


# ---------- arm() on a boot partition ----------

ORIGINAL = b"overlayroot=tmpfs:recurse=0 console=tty1 root=PARTUUID=4e639091-02 rootwait\r\n"


def make_boot(tmp_path: Path, cmdline: bytes = ORIGINAL) -> Path:
    boot = tmp_path / "boot"
    upd = boot / "weatherpi-update"
    (upd / "payload").mkdir(parents=True)
    (boot / "cmdline.txt").write_bytes(cmdline)
    (upd / "update.sh").write_bytes(b"#!/bin/bash\necho update\n")
    (upd / "start.sh").write_bytes(b"#!/bin/bash\necho start\n")
    (upd / "payload" / "x.py").write_bytes(b"print(1)\n")
    sums = "".join(
        f"{hashlib.sha256((upd / rel).read_bytes()).hexdigest()}  {rel}\n"
        for rel in ("payload/x.py", "start.sh", "update.sh")
    )
    (upd / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")
    (upd / "manifest.env").write_text("WEATHERPI_UPDATE_ID=abc123\n", encoding="utf-8")
    return boot


def test_arm_keeps_exact_backup_and_writes_state(tmp_path):
    boot = make_boot(tmp_path)
    assert arm(boot, "abc123") == "armed"
    assert (boot / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL  # CRLF and all
    assert (boot / "cmdline.txt").read_bytes() == armed_cmdline(ORIGINAL)
    assert (boot / "weatherpi-update" / "STATE").read_text().startswith("armed abc123 ")
    assert not list(boot.rglob("*.weatherpi-tmp"))  # every temp file was renamed into place


def test_arm_never_writes_cmdline_in_place(tmp_path, monkeypatch):
    # temp file -> rename: a cut before the rename leaves the original cmdline.txt whole
    boot = make_boot(tmp_path)
    real_replace = bootupdate_fsutil.os.replace
    calls = []

    def replace(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if Path(dst).name == "cmdline.txt":
            assert (boot / "cmdline.txt").read_bytes() == ORIGINAL  # untouched until now
            assert Path(src).read_bytes() == armed_cmdline(ORIGINAL)  # complete before rename
        real_replace(src, dst)

    monkeypatch.setattr(bootupdate_fsutil.os, "replace", replace)
    arm(boot, "abc123")
    assert calls[:2] == [("cmdline.txt.weatherpi-backup.weatherpi-tmp",
                          "cmdline.txt.weatherpi-backup"),
                         ("cmdline.txt.weatherpi-tmp", "cmdline.txt")]  # backup first


def test_write_atomic_flushes_the_renamed_file_before_returning(tmp_path, monkeypatch):
    # On vfat the rename leaves the target's directory slot (first cluster, size) unwritten
    # until the moved inode is written back; fsyncing only the folder doesn't write it. Found
    # on the test Pi: power pulled ~1 s after arming left cmdline.txt pointing at freed
    # clusters, and the boot-time fsck then truncated it to 0 bytes (an unbootable Pi).
    target = tmp_path / "cmdline.txt"
    target.write_bytes(ORIGINAL)
    events = []
    real_replace = bootupdate_fsutil.os.replace
    monkeypatch.setattr(bootupdate_fsutil.os, "replace",
                        lambda s, d: (events.append(("replace", Path(d).name)), real_replace(s, d)))
    monkeypatch.setattr(bootupdate_fsutil, "_fsync_path",
                        lambda p: events.append(("fsync", Path(p).name)))
    monkeypatch.setattr(bootupdate_fsutil.os, "sync", lambda: events.append(("sync",)),
                        raising=False)
    bootupdate_fsutil.write_atomic(target, armed_cmdline(ORIGINAL))
    assert events == [("replace", "cmdline.txt"), ("fsync", "cmdline.txt"),
                      ("fsync", tmp_path.name), ("sync",)]
    assert target.read_bytes() == armed_cmdline(ORIGINAL)


def test_write_atomic_fsyncs_real_files(tmp_path):
    # the real _fsync_path opens the renamed file (works on Windows too; folders are skipped)
    target = tmp_path / "STATE"
    bootupdate_fsutil.write_atomic(target, b"armed abc123 2026-12-18T11:07:08Z\n")
    bootupdate_fsutil.write_atomic(target, b"cancelled abc123 2026-12-18T11:15:03Z\n")
    assert target.read_bytes() == b"cancelled abc123 2026-12-18T11:15:03Z\n"
    assert not list(tmp_path.glob("*.weatherpi-tmp"))


def test_maintenance_mode_writes_cmdline_via_rename():
    src = (REPO / "pi/weatherpi/agent/storage.py").read_text(encoding="utf-8")
    body = src.split("def _write_cmdline", 1)[1].split("\n    def ", 1)[0]
    assert "write_atomic(paths.BOOT_CMDLINE_TXT" in body and "open(" not in body


def test_arm_twice_keeps_the_original_backup(tmp_path):
    boot = make_boot(tmp_path)
    arm(boot, "abc123")
    assert arm(boot, "abc123") == "already armed"
    assert (boot / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL


def test_arm_refuses_damaged_files_and_changes_nothing(tmp_path):
    boot = make_boot(tmp_path)
    (boot / "weatherpi-update" / "payload" / "x.py").write_bytes(b"print(2)\n")
    with pytest.raises(CmdlineError, match="payload/x.py"):
        arm(boot, "abc123")
    assert (boot / "cmdline.txt").read_bytes() == ORIGINAL
    assert not (boot / "cmdline.txt.weatherpi-backup").exists()


def test_arm_refuses_a_bad_cmdline_and_changes_nothing(tmp_path):
    boot = make_boot(tmp_path, b"console=tty1\n")
    with pytest.raises(CmdlineError):
        arm(boot, "abc123")
    assert (boot / "cmdline.txt").read_bytes() == b"console=tty1\n"
    assert not (boot / "cmdline.txt.weatherpi-backup").exists()


def test_cli(tmp_path, capsys):
    boot = make_boot(tmp_path)
    assert bootupdate.main(["arm", "--boot", str(boot), "--id", "abc123"]) == 0
    assert "armed" in capsys.readouterr().out
    (boot / "weatherpi-update" / "update.sh").unlink()
    other = make_boot(tmp_path / "2")
    (other / "weatherpi-update" / "update.sh").unlink()
    assert bootupdate.main(["arm", "--boot", str(other), "--id", "x"]) == 1
