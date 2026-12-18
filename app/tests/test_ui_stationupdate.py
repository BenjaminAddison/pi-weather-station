"""D32/D33: the "Update the WeatherPi from its SD card" dialog and the home screen around it.

The dialog runs the real ``StationUpdateService`` against temp folders (a fake "card" with a
FAT-like layout and a package built like make-update.ps1's); the WeatherPi side (backup,
shutdown) is a fake station.
"""

from __future__ import annotations

import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from weatherpi_companion.agent_client import AgentError
from weatherpi_companion.backups import BackupCheck
from weatherpi_companion.host import cardupdate
from weatherpi_companion.host import station_update as su
from weatherpi_companion.host.station_update import (
    Card,
    PendingUpdate,
    PiRelease,
    StationUpdateService,
    find_cards,
)
from weatherpi_companion.ui.context import AppContext
from weatherpi_companion.ui.sections import home as home_mod
from weatherpi_companion.ui.widgets.stationupdate import StationUpdateDialog, report_filename

from .fakes import FakeAgent
from .test_station import setup_station
from .test_station_update import ORIGINAL, make_card, make_package
from .test_ui_fakes import record_opened, wait_idle


@pytest.fixture(autouse=True)
def opened(monkeypatch):
    return record_opened(monkeypatch)


RELEASE = PiRelease(tag="pi-v2.1.0", version="2.1.0", name="WeatherPi-update-2.1.0.zip",
                    url="https://dl/x.zip", size=100, sha_url="https://dl/x.zip.sha256")


class TmpService(StationUpdateService):
    """The real service, but the "download" is a local package and the drives are folders."""

    def __init__(self, home: Path, zip_path: Path, roots: list[Path]) -> None:
        super().__init__(home)
        self.zip_path = zip_path
        self.roots = roots
        self.calls: list[str] = []

    def latest_release(self):
        self.calls.append("latest_release")
        return RELEASE

    def download(self, release, progress=None, cancel=None):
        self.calls.append("download")
        if progress:
            progress("download", 50, 100)
        return self.open(self.zip_path)

    def find_cards(self):
        return find_cards(self.roots)


class FakeStation:
    def __init__(self, backup_ok=True, backup_error=None, off=True) -> None:
        self.backup_ok, self.backup_error, self.off = backup_ok, backup_error, off
        self.calls: list[str] = []

    backup_path = Path("weatherpi-backup-x.tar.gz")

    def backup_now(self, folder=None, progress=None):
        self.calls.append("backup")
        if progress:
            progress(10, 20)
        if self.backup_error:
            raise self.backup_error
        return BackupCheck(self.backup_ok, self.backup_path,
                           manifest={"hostname": "weatherpi", "created_at": "2026-12-11",
                                     "rows": {"temperature_readings": 1234}},
                           problems=[] if self.backup_ok else ["weatherpi.db is missing"])

    def shutdown(self):
        self.calls.append("shutdown")

    def wait_until_off(self):
        self.calls.append("wait")
        return self.off

    def mark_updating(self, version):
        self.calls.append(f"updating {version}")

    def clear_updating(self):
        self.calls.append("not updating")


@pytest.fixture
def world(tmp_path):
    zip_path = make_package(tmp_path)
    card_dir = tmp_path / "drives"
    card_dir.mkdir()
    roots: list[Path] = []
    svc = TmpService(tmp_path / "home", zip_path, roots)
    return svc, roots, card_dir


def make_dialog(qtbot, svc, station=None, mode="update", version="2.0.0", serial="",
                pending=None):
    dlg = StationUpdateDialog(svc, version, mode=mode, station=station, serial=serial,
                              pending=pending)
    qtbot.addWidget(dlg)
    dlg.show()
    return dlg


HTML_TAG = re.compile(r"</?(b|i|ol|ul|li|p|br|span|a)\b")


def assert_html_labels_render(dlg) -> None:
    """Labels showing HTML must be rich text, or the owner sees raw <ol><li><b> tags (found in
    the 2026-12-18 real-path test: the card page and the done page showed the markup)."""
    plain_html = [lab.text()[:60] for lab in dlg.findChildren(QLabel)
                  if HTML_TAG.search(lab.text())
                  and lab.textFormat() != Qt.TextFormat.RichText]
    assert not plain_html, f"labels showing raw HTML: {plain_html}"


def test_full_update(qtbot, world):
    svc, roots, card_dir = world
    station = FakeStation()
    dlg = make_dialog(qtbot, svc, station)
    assert dlg.current == "get"
    dlg.download_button.click()
    wait_idle()
    assert svc.calls == ["latest_release", "download"] and dlg.pkg.version == "2.1.0"
    assert dlg.current == "safe"  # back up and shut down before the card comes out
    dlg.safe_button.click()
    wait_idle()
    assert station.calls == ["backup", "shutdown", "wait"]
    assert "1234 temperature readings" in dlg.safe_state.text()
    assert dlg.current == "card" and "shut down" in dlg.card_intro.text()
    assert_html_labels_render(dlg)
    assert not dlg.put_button.isEnabled()  # no card yet
    other = make_card(card_dir, "other", config="[all]\n")
    roots.append(other)
    dlg.look_for_cards()
    wait_idle()
    assert "not the WeatherPi's" in dlg.card_state.text()
    card = make_card(card_dir, "ours")
    roots.append(card)
    dlg.look_for_cards()
    wait_idle()
    assert dlg.card == Card(card, True) and dlg.put_button.isEnabled()
    dlg.put_button.click()
    wait_idle()
    assert dlg.current == "done" and "Eject" in dlg.done_steps.text()
    assert "Set up again" in dlg.done_steps.text()  # the fallback: re-flash + restore
    assert_html_labels_render(dlg)
    assert (card / "cmdline.txt").read_bytes() == cardupdate.armed_cmdline(ORIGINAL)
    assert (card / "cmdline.txt.weatherpi-backup").read_bytes() == ORIGINAL
    assert (other / "cmdline.txt").read_bytes() == ORIGINAL  # the other card: untouched
    dlg.undo_button.click()
    wait_idle()
    assert (card / "cmdline.txt").read_bytes() == ORIGINAL
    assert dlg.titles["done"].text() == "The card is back as it was"
    dlg.close()
    assert not dlg.timer.isActive()


@pytest.mark.parametrize("station", [
    FakeStation(backup_ok=False),
    FakeStation(backup_error=AgentError("unreachable", "no route")),
])
def test_failed_backup_stops_before_the_card(qtbot, world, station):
    svc, roots, card_dir = world
    roots.append(make_card(card_dir))
    dlg = make_dialog(qtbot, svc, station)
    dlg.download_button.click()
    wait_idle()
    dlg.safe_button.click()
    wait_idle()
    assert station.calls == ["backup"]  # never shut down without a good backup
    assert dlg.current == "safe" and "don't take its card out" in dlg.message.text()
    assert dlg.safe_button.isEnabled()  # can try again
    assert (roots[0] / "cmdline.txt").read_bytes() == ORIGINAL


def test_shutdown_not_confirmed_retries_only_the_shutdown(qtbot, world):
    svc, _roots, _ = world
    station = FakeStation(off=False)
    dlg = make_dialog(qtbot, svc, station)
    dlg.download_button.click()
    wait_idle()
    dlg.safe_button.click()
    wait_idle()
    assert dlg.current == "safe" and "still answering" in dlg.message.text()
    assert dlg.safe_button.text() == "Shut down"
    station.off = True
    dlg.safe_button.click()
    wait_idle()
    assert station.calls == ["backup", "shutdown", "wait", "shutdown", "wait"]
    assert dlg.current == "card"


def test_use_a_file_and_test_packages_are_flagged(qtbot, world, tmp_path):
    svc, _roots, _ = world
    test_zip = make_package(tmp_path, test_fail="install",
                            name="WeatherPi-update-2.1.0-TEST-fail-install.zip")
    dlg = make_dialog(qtbot, svc, FakeStation())
    dlg.ask_open_path = lambda: str(test_zip)
    dlg.file_button.click()
    wait_idle()
    assert dlg.pkg.is_test and "TEST package" in dlg.test_warning.text()
    assert "latest_release" not in svc.calls


def test_bad_file_says_so(qtbot, world, tmp_path):
    svc, _roots, _ = world
    bad = tmp_path / "WeatherPi-update-9.zip"
    bad.write_bytes(b"not a zip")
    dlg = make_dialog(qtbot, svc, FakeStation())
    dlg.ask_open_path = lambda: str(bad)
    dlg.file_button.click()
    wait_idle()
    assert dlg.current == "get" and "isn't a WeatherPi station update" in dlg.message.text()


def test_report_mode_reads_saves_and_rearms(qtbot, world, tmp_path):
    svc, roots, card_dir = world
    card = make_card(card_dir)
    roots.append(card)
    svc.apply(svc.open(svc.zip_path), card)
    # what the WeatherPi leaves after a failed update: cmdline.txt back, a report
    (card / "cmdline.txt").write_bytes(ORIGINAL)
    (card / "weatherpi-update" / "STATE").write_text("failed 0123456789abcdef x\n")
    (card / "weatherpi-update-log.txt").write_text(
        "== RESULT: FAILED (install step) ==\nPlease email this file\n", encoding="utf-8")
    dlg = make_dialog(qtbot, svc, mode="report")
    wait_idle()
    assert dlg.current == "report"
    assert "didn't work" in dlg.report_headline.text()
    assert "FAILED (install step)" in dlg.report.toPlainText()
    assert_html_labels_render(dlg)
    out = tmp_path / report_filename()
    dlg.ask_save_path = lambda name: str(out)
    dlg.save_button.click()
    assert "RESULT: FAILED" in out.read_text(encoding="utf-8")
    assert dlg.rearm_button.isVisibleTo(dlg) and not dlg.report_undo_button.isVisibleTo(dlg)
    dlg.rearm_button.click()
    wait_idle()
    assert dlg.current == "done" and cardupdate.is_armed((card / "cmdline.txt").read_bytes())


# --------------------------------------------------------------------------- home screen


class FakeService:
    """Release lookup faked; the pending-update record is the real one, in ``cache_dir``."""

    def __init__(self, release=RELEASE, cache_dir: Path | None = None) -> None:
        self.release = release
        self.cache_dir = cache_dir or Path(tempfile.mkdtemp(prefix="wp-pending-"))

    def save_pending(self, pending):
        su.save_pending(self.cache_dir, pending)

    def load_pending(self, serial):
        return su.load_pending(self.cache_dir, serial)

    def clear_pending(self):
        su.clear_pending(self.cache_dir)

    def latest_release(self):
        if isinstance(self.release, BaseException):
            raise self.release
        return self.release


def make_home(qtbot, app_data, agent, service=None):
    mon, _ = setup_station(app_data, agent)
    svc = service or FakeService()
    ctx = AppContext(home=app_data.home, env=mon.env, station_update=lambda: svc)
    sec = home_mod.HomeSection(ctx)
    opened = []

    def factory(service, version, *, mode, station, serial="", pending=None, parent=None):
        opened.append((mode, version, station))
        dlg = StationUpdateDialog(service, version, mode=mode, station=station, serial=serial,
                                  pending=pending)
        qtbot.addWidget(dlg)
        return dlg

    sec.station_dialog_factory = factory
    qtbot.addWidget(sec)
    sec.show()
    sec.on_enter()
    wait_idle()
    return sec, opened


def test_old_station_without_version_is_offered_the_update(qtbot, app_data):
    sec, opened = make_home(qtbot, app_data, FakeAgent())  # answers, reports no version
    assert sec.station_update_state() == "update"
    assert sec.update_station_button.isVisibleTo(sec)
    assert "2.1.0" in sec.station_notice.text() and "older" in sec.station_notice.text()
    assert "older than 2.1.0" in sec.station_sw.text()
    sec.update_station_button.click()
    assert opened[0][0] == "update" and opened[0][2] is sec.monitor


def test_current_station_is_not_offered_the_update(qtbot, app_data):
    sec, _ = make_home(qtbot, app_data, FakeAgent(software_version="2.1.0"))
    assert sec.station_update_state() == "current"
    assert not sec.update_station_button.isVisibleTo(sec)
    assert "newest version" in sec.station_sw.text()
    assert "2.1.0, image" in sec.values["software"].text()


def test_older_station_version_is_offered_the_update(qtbot, app_data):
    sec, _ = make_home(qtbot, app_data, FakeAgent(software_version="2.0.9"))
    assert sec.station_update_state() == "update"
    assert sec.update_station_button.isVisibleTo(sec)


def test_offline_station_is_shown_offline_and_not_offered(qtbot, app_data):
    agent = FakeAgent()
    agent.down = True
    sec, opened = make_home(qtbot, app_data, agent)
    assert sec.station_update_state() == "offline"
    assert not sec.update_station_button.isVisibleTo(sec)
    assert not sec.station_update_button.isEnabled()
    assert "offline" in sec.station_sw.text()
    sec.open_station_update("update")
    assert opened == []
    assert sec.station_report_button.isEnabled()  # reading a card works offline
    sec.station_report_button.click()
    assert opened[0][0] == "report"


def test_no_release_found_offers_nothing(qtbot, app_data):
    sec, _ = make_home(qtbot, app_data, FakeAgent(),
                       service=FakeService(release=RuntimeError("no internet")))
    assert sec.station_update_state() == "unknown"
    assert not sec.update_station_button.isVisibleTo(sec)
    assert sec.station_update_button.isEnabled()  # a package file still works


def test_shut_down_button(qtbot, app_data):
    agent = FakeAgent()
    sec, _ = make_home(qtbot, app_data, agent)
    sec.confirm = lambda *_a: False
    sec.shutdown_button.click()
    assert not agent.shutdown_called
    sec.confirm = lambda *_a: True
    sec.monitor.env.sleep = lambda _s: None
    sec.shutdown_button.click()
    wait_idle()
    assert agent.shutdown_called and "green light" in sec.shutdown_state.text()
    assert not sec.shutdown_button.isEnabled()


def test_back_up_now_and_restore_from_settings(qtbot, app_data, tmp_path):
    agent = FakeAgent()
    sec, _ = make_home(qtbot, app_data, agent)
    sec.backup_now_button.click()
    wait_idle()
    assert "Backup saved and checked" in sec.backup_state.text()
    saved = sorted(app_data.backups_dir.glob("weatherpi-backup-*.tar.gz"))
    assert len(saved) == 1
    sec.ask_backup_path = lambda: str(saved[0])
    sec.confirm = lambda *_a: False
    sec.restore_button.click()
    assert not getattr(agent, "restored", False)
    sec.confirm = lambda *_a: True
    sec.restore_button.click()
    wait_idle()
    assert agent.restored and "Restored: 3 temperature readings" in sec.backup_state.text()


def test_restore_refuses_a_bad_file_before_asking(qtbot, app_data, tmp_path):
    agent = FakeAgent()
    sec, _ = make_home(qtbot, app_data, agent)
    bad = tmp_path / "weatherpi-backup-x.tar.gz"
    bad.write_bytes(b"not a backup")
    asked = []
    sec.ask_backup_path = lambda: str(bad)
    sec.confirm = lambda *a: asked.append(a) or True
    sec.restore_button.click()
    assert asked == [] and "can't be used" in sec.backup_state.text()
    assert not getattr(agent, "restored", False)


def test_backup_and_restore_need_the_station_online(qtbot, app_data):
    agent = FakeAgent()
    agent.down = True
    sec, _ = make_home(qtbot, app_data, agent)
    assert not sec.backup_now_button.isEnabled() and not sec.restore_button.isEnabled()
    assert not sec.shutdown_button.isEnabled()


# --------------------------------------------------------------------------- closed after shutdown


def pending_for(serial, backup: Path, zip_path: Path, age=timedelta(minutes=5)):
    return PendingUpdate(serial=serial, backup_path=str(backup),
                         backup_summary="weatherpi, 1234 temperature readings",
                         zip_path=str(zip_path), version="2.1.0", update_id="0123456789abcdef",
                         saved_at=(datetime.now(UTC) - age).isoformat(timespec="seconds"))


def test_shutdown_saves_the_pending_record_for_this_station(qtbot, world, tmp_path):
    svc, _roots, _ = world
    station = FakeStation()
    station.backup_path = tmp_path / "weatherpi-backup-x.tar.gz"
    station.backup_path.write_bytes(b"verified earlier")
    dlg = make_dialog(qtbot, svc, station, serial="00000000abcd1234")
    dlg.download_button.click()
    wait_idle()
    dlg.safe_button.click()
    wait_idle()
    pending = svc.load_pending("00000000abcd1234")
    assert pending is not None and pending.version == "2.1.0"
    assert pending.backup_path == str(station.backup_path)
    assert svc.load_pending("someone-else") is None


def test_prepared_card_says_installing_instead_of_put_the_card_in(qtbot, world, tmp_path):
    """Once the card is prepared, "Continue update: put its SD card in this computer" would
    have the owner pull the card out mid-install; the home screen says "installing" instead."""
    svc, roots, card_dir = world
    station = FakeStation()
    station.backup_path = tmp_path / "weatherpi-backup-x.tar.gz"
    station.backup_path.write_bytes(b"verified earlier")
    dlg = make_dialog(qtbot, svc, station, serial="00000000abcd1234")
    dlg.download_button.click()
    wait_idle()
    dlg.safe_button.click()
    wait_idle()
    assert svc.load_pending("00000000abcd1234") is not None
    roots.append(make_card(card_dir, "ours"))
    dlg.look_for_cards()
    wait_idle()
    dlg.put_button.click()
    wait_idle()
    assert dlg.current == "done"
    assert svc.load_pending("00000000abcd1234") is None
    assert station.calls[-1] == "updating 2.1.0"
    dlg.undo_button.click()
    wait_idle()
    assert station.calls[-1] == "not updating"


def test_failed_backup_saves_no_pending_record(qtbot, world):
    svc, _roots, _ = world
    dlg = make_dialog(qtbot, svc, FakeStation(backup_ok=False), serial="00000000abcd1234")
    dlg.download_button.click()
    wait_idle()
    dlg.safe_button.click()
    wait_idle()
    assert svc.load_pending("00000000abcd1234") is None


def test_pending_record_expires_or_needs_its_files(tmp_path):
    backup = tmp_path / "b.tar.gz"
    zip_path = tmp_path / "p.zip"
    backup.write_bytes(b"x")
    zip_path.write_bytes(b"x")
    su.save_pending(tmp_path, pending_for("s1", backup, zip_path))
    assert su.load_pending(tmp_path, "s1") is not None
    su.save_pending(tmp_path, pending_for("s1", backup, zip_path, age=timedelta(hours=25)))
    assert su.load_pending(tmp_path, "s1") is None
    su.save_pending(tmp_path, pending_for("s1", backup, zip_path))
    backup.unlink()
    assert su.load_pending(tmp_path, "s1") is None
    (tmp_path / su.PENDING_NAME).write_text("{broken", encoding="utf-8")
    assert su.load_pending(tmp_path, "s1") is None
    su.clear_pending(tmp_path)
    assert not (tmp_path / su.PENDING_NAME).exists()


def test_continue_mode_starts_at_the_card(qtbot, world, tmp_path):
    svc, roots, card_dir = world
    backup = tmp_path / "b.tar.gz"
    backup.write_bytes(b"x")
    pending = pending_for("s1", backup, svc.zip_path)
    card = make_card(card_dir)
    roots.append(card)
    station = FakeStation()
    dlg = make_dialog(qtbot, svc, station, mode="continue", pending=pending)
    wait_idle()
    assert dlg.current == "card" and "backed up and shut down earlier" in dlg.card_intro.text()
    assert dlg.pkg.version == "2.1.0" and station.calls == []  # no second backup or shutdown
    dlg.put_button.click()
    wait_idle()
    assert dlg.current == "done" and cardupdate.is_armed((card / "cmdline.txt").read_bytes())


def test_reopened_app_offers_continue_instead_of_offline(qtbot, app_data, tmp_path):
    agent = FakeAgent()
    agent.down = True  # shut down by the update flow, then the app was closed
    svc = FakeService(cache_dir=tmp_path / "pending")
    backup = tmp_path / "b.tar.gz"
    backup.write_bytes(b"x")
    zip_path = make_package(tmp_path)
    svc.save_pending(pending_for(agent.serial, backup, zip_path))
    sec, opened = make_home(qtbot, app_data, agent, service=svc)
    assert sec.status_line.text() == "Your WeatherPi is shut down for its software update."
    assert sec.problems.isHidden()
    assert sec.update_station_button.isVisibleTo(sec)
    assert sec.update_station_button.text() == "Continue update"
    assert "1234 temperature readings" in sec.station_notice.text()
    assert sec.station_update_button.isEnabled()
    sec.update_station_button.click()
    assert opened[0][0] == "continue"


def test_pending_for_another_station_or_too_old_shows_offline(qtbot, app_data, tmp_path):
    agent = FakeAgent()
    agent.down = True
    svc = FakeService(cache_dir=tmp_path / "pending")
    backup = tmp_path / "b.tar.gz"
    backup.write_bytes(b"x")
    zip_path = make_package(tmp_path)
    svc.save_pending(pending_for(agent.serial, backup, zip_path, age=timedelta(days=2)))
    sec, opened = make_home(qtbot, app_data, agent, service=svc)
    assert "can't reach" in sec.status_line.text()
    assert not sec.update_station_button.isVisibleTo(sec)
    sec.open_station_update("update")
    assert opened == []


def test_station_back_online_clears_the_pending_record(qtbot, app_data, tmp_path):
    agent = FakeAgent()
    svc = FakeService(cache_dir=tmp_path / "pending")
    backup = tmp_path / "b.tar.gz"
    backup.write_bytes(b"x")
    svc.save_pending(pending_for(agent.serial, backup, make_package(tmp_path)))
    sec, _ = make_home(qtbot, app_data, agent, service=svc)  # online
    assert not (svc.cache_dir / su.PENDING_NAME).exists()
    assert sec.update_station_button.text() == "Update your station"
