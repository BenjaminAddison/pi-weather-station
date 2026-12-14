"""D32/D33: the core of "Update the WeatherPi from its SD card" (host/station_update.py), the
app's copy of the shared cmdline.txt rules, and shutting the WeatherPi down first."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from weatherpi_companion.host import cardupdate
from weatherpi_companion.host import station_update as su
from weatherpi_companion.host.station_update import StationUpdateError

from .fakes import FakeAgent, FakeClock
from .test_station import setup_station

REPO = Path(__file__).resolve().parents[2]
CASES = json.loads((REPO / "pi/tests/data/cmdline_cases.json").read_text("utf-8"))["cases"]
ORIGINAL = (b"overlayroot=tmpfs:recurse=0 console=serial0,115200 console=tty1 "
            b"root=PARTUUID=4e639091-02 rootfstype=ext4 fsck.repair=yes rootwait "
            b"cfg80211.ieee80211_regdom=ZA\r\n")
CONFIG = "[all]\ndtoverlay=dwc2\ndtoverlay=w1-gpio,gpiopin=9\n"


# --------------------------------------------------------------------------- shared rules


def test_app_copy_of_cardupdate_is_identical():
    # PyInstaller only packs app/, so the app carries a verbatim copy of pi/weatherpi's module
    pi = (REPO / "pi/weatherpi/cardupdate.py").read_bytes()
    assert (REPO / "app/weatherpi_companion/host/cardupdate.py").read_bytes() == pi


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_app_copy_arms_the_shared_cases(case):
    data = (b"\xef\xbb\xbf" if case.get("bom") else b"") + case["input"].encode("utf-8")
    if case.get("error"):
        with pytest.raises(cardupdate.CmdlineError):
            cardupdate.armed_cmdline(data)
        return
    want = (" ".join([*case["kept"], *cardupdate.RUN_ARGS]) + "\n").encode("utf-8")
    assert cardupdate.armed_cmdline(data) == want


# --------------------------------------------------------------------------- building blocks


def make_package(tmp: Path, version: str = "2.1.0", update_id: str = "0123456789abcdef",
                 test_fail: str = "", tamper: bool = False, name: str | None = None,
                 signed: bool = False) -> Path:
    stage = tmp / f"stage-{version}-{test_fail}-{tamper}-{signed}"
    upd = stage / f"WeatherPi update {version}" / "files" / "weatherpi-update"
    (upd / "payload" / "pi").mkdir(parents=True)
    (upd / "start.sh").write_bytes(b"#!/bin/bash\nexec update.sh\n")
    (upd / "update.sh").write_bytes(b"#!/bin/bash\necho update\n")
    (upd / "payload" / "pi" / "install.sh").write_bytes(b"#!/bin/bash\necho install\n")
    rels = ["payload/pi/install.sh", "start.sh", "update.sh"]
    sums = "".join(f"{hashlib.sha256((upd / r).read_bytes()).hexdigest()}  {r}\n" for r in rels)
    (upd / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")
    manifest = f"WEATHERPI_UPDATE_VERSION={version}\nWEATHERPI_UPDATE_ID={update_id}\n"
    if test_fail:
        manifest += f"WEATHERPI_UPDATE_TEST_FAIL={test_fail}\n"
    (upd / "manifest.env").write_text(manifest, encoding="utf-8", newline="\n")
    if signed:  # the station checks it; the app only needs it to be there (D35)
        (upd / "manifest.env.sig").write_text(
            "-----BEGIN SSH SIGNATURE-----\nfake\n-----END SSH SIGNATURE-----\n",
            encoding="ascii")
    (upd.parent / "weatherpi-update-card.ps1").write_text("# fallback\n", encoding="ascii")
    if tamper:
        (upd / "update.sh").write_bytes(b"#!/bin/bash\necho changed\n")
    zip_path = tmp / (name or f"WeatherPi-update-{version}.zip")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for f in stage.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(stage).as_posix())
    return zip_path


def make_card(tmp: Path, name: str = "card", config: str = CONFIG,
              cmdline: bytes = ORIGINAL) -> Path:
    root = tmp / name
    root.mkdir()
    (root / "cmdline.txt").write_bytes(cmdline)
    (root / "config.txt").write_text(config, encoding="utf-8")
    return root


def pi_release_json(version="2.1.0", tag=None, extra_assets=()):
    name = f"WeatherPi-update-{version}.zip"
    assets = [{"name": name, "size": 100, "browser_download_url": f"https://dl/{name}"},
              {"name": name + ".sha256", "size": 90,
               "browser_download_url": f"https://dl/{name}.sha256"}, *extra_assets]
    return {"tag_name": tag or f"pi-v{version}", "html_url": f"https://x/pi-v{version}",
            "published_at": "2026-12-01T00:00:00Z", "assets": assets}


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


# --------------------------------------------------------------------------- the release


def test_latest_pi_release_by_tag_skipping_tests_drafts_and_app_releases():
    test_only = pi_release_json("2.3.0")
    test_only["assets"] = [{"name": "WeatherPi-update-2.3.0-TEST-fail-install.zip",
                            "browser_download_url": "https://dl/t"},
                           {"name": "WeatherPi-update-2.3.0-TEST-fail-install.zip.sha256",
                            "browser_download_url": "https://dl/t.sha256"}]
    releases = [
        {"tag_name": "v0.3.0", "assets": []},
        {**pi_release_json("2.4.0"), "draft": True},
        {**pi_release_json("2.2.1"), "prerelease": True},
        test_only,  # only a dry-run package: never offered
        pi_release_json("2.1.0"),
        pi_release_json("2.2.0"),
    ]
    rel = su.latest_pi_release(client_for(lambda r: httpx.Response(200, json=releases)))
    assert (rel.tag, rel.version, rel.name) == ("pi-v2.2.0", "2.2.0", "WeatherPi-update-2.2.0.zip")
    assert rel.sha_url.endswith(".zip.sha256")


def test_latest_pi_release_none_and_offline():
    with pytest.raises(StationUpdateError) as e:
        su.latest_pi_release(client_for(lambda r: httpx.Response(
            200, json=[{"tag_name": "v0.3.0", "assets": []}])))
    assert e.value.code == "no_package"

    def refuse(req):
        raise httpx.ConnectError("no internet", request=req)

    with pytest.raises(StationUpdateError) as e:
        su.latest_pi_release(client_for(refuse))
    assert e.value.code == "offline"


def serve_package(zip_bytes: bytes, sha: str | None = None):
    seen = []

    def handle(req):
        seen.append(req.url.path)
        if req.url.path.endswith(".sha256"):
            digest = sha or hashlib.sha256(zip_bytes).hexdigest()
            return httpx.Response(200, text=f"{digest}  WeatherPi-update-2.1.0.zip\n")
        return httpx.Response(200, content=zip_bytes)

    return handle, seen


def test_download_checks_sha_and_reuses_a_good_copy(tmp_path):
    (tmp_path / "src").mkdir()
    zip_path = make_package(tmp_path / "src")
    rel = su.parse_pi_release(pi_release_json())
    handle, seen = serve_package(zip_path.read_bytes())
    cache = tmp_path / "cache"
    old = cache / "WeatherPi-update-2.0.9.zip"
    cache.mkdir()
    old.write_bytes(b"old")
    got = su.download_package(rel, cache, client=client_for(handle))
    assert got.read_bytes() == zip_path.read_bytes() and not old.exists()
    assert not list(cache.glob("*.part"))
    seen.clear()
    assert su.download_package(rel, cache, client=client_for(handle)) == got
    assert seen == ["/WeatherPi-update-2.1.0.zip.sha256"]  # cached copy: no second download


def test_download_with_a_bad_sha_keeps_nothing(tmp_path):
    (tmp_path / "src").mkdir()
    zip_path = make_package(tmp_path / "src")
    handle, _ = serve_package(zip_path.read_bytes(), sha="0" * 64)
    cache = tmp_path / "cache"
    with pytest.raises(StationUpdateError) as e:
        su.download_package(su.parse_pi_release(pi_release_json()), cache,
                            client=client_for(handle))
    assert e.value.code == "download_failed"
    assert list(cache.iterdir()) == []


# --------------------------------------------------------------------------- the package


def test_open_package(tmp_path):
    pkg = su.open_package(make_package(tmp_path), tmp_path / "work")
    assert (pkg.version, pkg.update_id, pkg.is_test) == ("2.1.0", "0123456789abcdef", False)
    assert (pkg.folder / "start.sh").is_file() and pkg.folder.name == "weatherpi-update"
    test = su.open_package(make_package(tmp_path, test_fail="install",
                                        name="WeatherPi-update-2.1.0-TEST-fail-install.zip"),
                           tmp_path / "work")
    assert test.is_test and test.test_fail == "install"


def test_open_package_refuses_damaged_odd_and_unsafe(tmp_path):
    with pytest.raises(StationUpdateError, match="update.sh"):
        su.open_package(make_package(tmp_path, tamper=True), tmp_path / "w1")
    other = tmp_path / "other.zip"
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("readme.txt", "hello")
    with pytest.raises(StationUpdateError) as e:
        su.open_package(other, tmp_path / "w2")
    assert e.value.code == "bad_package"
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../escaped.txt", "x")
    with pytest.raises(StationUpdateError, match="unsafe"):
        su.open_package(evil, tmp_path / "w3" / "deep")
    assert not (tmp_path / "escaped.txt").exists()
    notzip = tmp_path / "x.zip"
    notzip.write_bytes(b"not a zip")
    with pytest.raises(StationUpdateError):
        su.open_package(notzip, tmp_path / "w4")
    # Windows Python turns "\" into "/" when reading ZipInfo.filename, hiding zips that
    # Linux refuses; open_package checks raw orig_filename too.
    good = make_package(tmp_path, name="good-for-backslash.zip")
    backslash_zip = tmp_path / "backslash.zip"
    with zipfile.ZipFile(good) as src, zipfile.ZipFile(backslash_zip, "w") as dst:
        for info in src.infolist():
            zi = zipfile.ZipInfo("x")
            zi.filename = info.filename.replace("/", "\\")
            dst.writestr(zi, src.read(info))
    with pytest.raises(StationUpdateError, match="backslash") as e:
        su.open_package(backslash_zip, tmp_path / "w5")
    assert e.value.code == "bad_package"


# --------------------------------------------------------------------------- the card


def test_find_cards_tells_weatherpi_cards_apart(tmp_path):
    ours = make_card(tmp_path, "ours")
    other = make_card(tmp_path, "other", config="[all]\ndtoverlay=dwc2\n")
    usb_stick = tmp_path / "stick"
    usb_stick.mkdir()
    cards = su.find_cards([ours, other, usb_stick, tmp_path / "missing"])
    assert [(c.root, c.weatherpi) for c in cards] == [(ours, True), (other, False)]


def test_apply_then_status_then_undo(tmp_path):
    pkg = su.open_package(make_package(tmp_path), tmp_path / "work")
    root = make_card(tmp_path)
    steps = []
    assert su.apply_package(pkg, root, progress=lambda *a: steps.append(a[0])) == "armed"
    assert "copy" in steps and "check" in steps
    assert (root / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL
    assert (root / "cmdline.txt").read_bytes() == cardupdate.armed_cmdline(ORIGINAL)
    assert not cardupdate.verify_sums(root / "weatherpi-update")
    assert not (root / "weatherpi-update.new").exists()
    assert not list(root.rglob("*.weatherpi-tmp"))  # every write was temp file -> rename
    st = su.card_status(root)
    assert (st.state, st.update_id, st.version, st.armed) == (
        "armed", "0123456789abcdef", "2.1.0", True)
    # applying again: armed again, backup still the true original
    assert su.apply_package(pkg, root) == "armed"
    assert (root / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL
    assert (root / "cmdline.txt").read_bytes() == cardupdate.armed_cmdline(ORIGINAL)
    assert su.undo(root) == "restored"
    assert (root / "cmdline.txt").read_bytes() == ORIGINAL
    assert su.card_status(root).state == "cancelled"


def test_applying_again_never_leaves_an_armed_card_without_its_folder(tmp_path, monkeypatch):
    """Card pulled out (here: the rename fails) after the old folder is gone: cmdline.txt
    must not still point at start.sh, or the Pi reboots into a missing script forever."""
    pkg = su.open_package(make_package(tmp_path), tmp_path / "work")
    root = make_card(tmp_path)
    assert su.apply_package(pkg, root) == "armed"
    real_rename = Path.rename

    def pulled_out(self, target):
        if self.name == "weatherpi-update.new":
            raise OSError("The device is not ready")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", pulled_out)
    with pytest.raises(StationUpdateError) as e:
        su.apply_package(pkg, root)
    assert e.value.code == "copy_failed"
    assert not (root / "weatherpi-update").exists()
    assert (root / "cmdline.txt").read_bytes() == ORIGINAL


def test_apply_refuses_a_bad_cmdline_without_touching_the_card(tmp_path):
    pkg = su.open_package(make_package(tmp_path), tmp_path / "work")
    root = make_card(tmp_path, cmdline=b"console=tty1 rootwait\n")  # no root=
    with pytest.raises(StationUpdateError) as e:
        su.apply_package(pkg, root)
    assert e.value.code == "bad_card"
    assert sorted(p.name for p in root.iterdir()) == ["cmdline.txt", "config.txt"]


def test_write_atomic_replaces_and_leaves_no_temp(tmp_path):
    f = tmp_path / "cmdline.txt"
    f.write_bytes(b"old\n")
    su.write_atomic(f, b"new\n")
    assert f.read_bytes() == b"new\n" and not list(tmp_path.glob("*.weatherpi-tmp"))


def test_status_reads_the_report(tmp_path):
    pkg = su.open_package(make_package(tmp_path), tmp_path / "work")
    root = make_card(tmp_path)
    su.apply_package(pkg, root)
    (root / "cmdline.txt").write_bytes(ORIGINAL)  # start.sh put it back
    (root / "weatherpi-update" / "STATE").write_text("failed 0123456789abcdef 2026-12-11\n")
    (root / "weatherpi-update-log.txt").write_text(
        "step 3/6\n== RESULT: FAILED (install step) ==\nPlease email this file\n")
    st = su.card_status(root)
    assert (st.state, st.armed, st.result) == ("failed", False, "failed")
    assert st.result_line == "RESULT: FAILED (install step)"
    assert su.rearm(root) == "armed"
    assert su.card_status(root).armed
    assert su.parse_result("x\n== RESULT: OK ==\n") == ("ok", "RESULT: OK")
    assert su.parse_result("") == ("", "")
    # the update boot's time limit writes a plain line
    plain = "step 4/6\nRESULT: FAILED (took longer than 1500s; restarting)\n"
    assert su.parse_result(plain) == ("failed",
                                      "RESULT: FAILED (took longer than 1500s; restarting)")


# --------------------------------------------------------------------------- version and state


@pytest.mark.parametrize(("online", "have", "latest", "state"), [
    (False, "2.0.0", "2.1.0", "offline"),  # unreachable: offline, never "update"
    (False, None, "2.1.0", "offline"),
    (True, None, "2.1.0", "update"),  # reachable but no version reported = old
    (True, "", "2.1.0", "update"),
    (True, "2.0.9", "2.1.0", "update"),
    (True, "2.1.0", "2.1.0", "current"),
    (True, "2.2.0", "2.1.0", "current"),
    (True, "2.1.0", None, "unknown"),
])
def test_station_update_state(online, have, latest, state):
    assert su.station_update_state(online, have, latest) == state


# --------------------------------------------------------------------------- shut down first


def test_shutdown_then_wait_until_off(app_data):
    agent = FakeAgent()
    mon, _ = setup_station(app_data, agent)
    clock = FakeClock()
    mon.env.clock, mon.env.sleep = clock, clock.sleep
    assert mon.refresh().online
    mon.shutdown()
    assert agent.shutdown_called
    assert mon.wait_until_off() is True
    assert mon.conn is None


def test_wait_until_off_gives_up(app_data):
    agent = FakeAgent()
    mon, _ = setup_station(app_data, agent)
    clock = FakeClock()
    mon.env.clock, mon.env.sleep = clock, clock.sleep
    assert mon.refresh().online  # never shut down: it keeps answering
    assert mon.wait_until_off(timeout=30, every=3) is False
    assert sum(clock.sleeps) >= 30
