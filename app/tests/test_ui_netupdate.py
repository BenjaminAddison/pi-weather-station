"""D35: the update dialog installs over the network when the WeatherPi and the package allow
it, and falls back to the SD card otherwise. The station is a fake with the monitor's
methods; the package and the service are real (temp folders)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from weatherpi_companion.agent_client import AgentError, UpdateStatus
from weatherpi_companion.station import UpdateOutcome
from weatherpi_companion.ui.widgets.stationupdate import ERRORS, StationUpdateDialog

from .fakes import FakeAgent
from .test_station_update import make_package
from .test_ui_fakes import wait_idle
from .test_ui_stationupdate import FakeStation, TmpService, make_home


class NetStation(FakeStation):
    def __init__(self, wireless=True, refuse: AgentError | None = None,
                 outcome: UpdateOutcome | None = None, status_error=False) -> None:
        super().__init__()
        self.wireless, self.refuse, self.status_error = wireless, refuse, status_error
        self.outcome = outcome or UpdateOutcome("done", "2.2.0", "OK", "== RESULT: OK ==")
        self.sent: list[tuple[Path, str]] = []

    def update_status(self):
        self.calls.append("update_status")
        if self.status_error:
            raise AgentError("unreachable", "no answer")
        if self.wireless is None:
            return None  # agent before 2.4.0
        return UpdateStatus("2.1.0", self.wireless)

    def send_update(self, zip_path, version):
        self.calls.append("send")
        if self.refuse:
            raise self.refuse
        self.sent.append((zip_path, version))
        return {"rebooting": True}

    def wait_for_update(self, update_id, version, *, progress=None, cancelled=None, **_kw):
        self.calls.append("wait")
        if progress:
            progress("installing", 125.0)
        return self.outcome


@pytest.fixture
def svc(tmp_path):
    def make(signed=True):
        zip_path = make_package(tmp_path, version="2.2.0", signed=signed)
        return TmpService(tmp_path / "home", zip_path, [])
    return make


def dialog(qtbot, svc, station):
    dlg = StationUpdateDialog(svc, "2.1.0", station=station, serial="0000000012345678")
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.ask_save_path = lambda _name: ""
    return dlg


def get_package(qtbot, dlg):
    dlg.download()
    qtbot.waitUntil(lambda: dlg.current in ("net", "safe"), timeout=5000)
    wait_idle()


def test_signed_package_and_able_station_go_over_the_network(qtbot, svc):
    station = NetStation()
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    assert dlg.current == "net" and dlg.route == "net"
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.current == "net_done", timeout=5000)
    assert station.calls == ["update_status", "backup", "send", "wait"]
    assert station.sent[0][1] == "2.2.0" and station.sent[0][0].name.endswith(".zip")
    assert dlg.titles["net_done"].text() == "The update is installed"
    assert "2.2.0" in dlg.net_done_text.text()
    assert dlg.net_log.isHidden() and dlg.net_retry_button.isHidden()
    assert "shutdown" not in station.calls  # nothing to unplug


@pytest.mark.parametrize("station_kw,signed", [
    ({"wireless": False}, True),       # no update key on the station
    ({"wireless": None}, True),        # agent before 2.4.0
    ({"status_error": True}, True),    # couldn't ask
    ({}, False),                       # an unsigned (SD-card-only) package
])
def test_otherwise_the_sd_card(qtbot, svc, station_kw, signed):
    station = NetStation(**station_kw)
    dlg = dialog(qtbot, svc(signed), station)
    get_package(qtbot, dlg)
    assert dlg.current == "safe" and dlg.route == "card"


def test_owner_can_choose_the_sd_card(qtbot, svc):
    dlg = dialog(qtbot, svc(), NetStation())
    get_package(qtbot, dlg)
    dlg.card_route_button.click()
    assert dlg.current == "safe" and dlg.route == "card"


def test_refusal_says_nothing_changed_and_stays(qtbot, svc):
    station = NetStation(refuse=AgentError("bad_signature", "not trusted", 403))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.message.text() == ERRORS["net_bad_signature"], timeout=5000)
    assert dlg.current == "net" and dlg.net_button.isEnabled()
    assert "wait" not in station.calls


def test_unknown_refusal_shows_the_station_message(qtbot, svc):
    station = NetStation(refuse=AgentError("something_new", "The moon is wrong.", 409))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: "The moon is wrong." in dlg.message.text(), timeout=5000)
    assert "Nothing was changed" in dlg.message.text()


def test_unreachable_before_sending_stops_without_waiting(qtbot, svc):
    station = NetStation(refuse=AgentError("not_sent", "not reachable", 0))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: "wasn't sent" in dlg.message.text(), timeout=5000)
    assert "wait" not in station.calls


def test_lost_answer_still_follows_the_update(qtbot, svc):
    station = NetStation(refuse=AgentError("unreachable", "reset", 0))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.current == "net_done", timeout=5000)
    assert station.calls[-1] == "wait"


def test_failed_install_shows_the_log_to_save(qtbot, svc, tmp_path):
    log = "update 2.2.0\n== RESULT: FAILED at install ==\n"
    station = NetStation(outcome=UpdateOutcome("failed", "2.1.0", "FAILED at install", log))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.current == "net_done", timeout=5000)
    assert dlg.titles["net_done"].text() == "The update didn't install"
    assert "still on software 2.1.0" in dlg.net_done_text.text()
    assert not dlg.net_log.isHidden() and dlg.net_log.toPlainText() == log
    target = tmp_path / "report.txt"
    dlg.ask_save_path = lambda _name: str(target)
    dlg.net_save_button.click()
    assert target.read_text(encoding="utf-8") == log


def test_failed_after_installing_doesnt_claim_it_went_back(qtbot, svc):
    """No rollback yet: a failure after the code swap leaves the new version running."""
    log = "update 2.2.0\n== RESULT: FAILED (the installed code isn't version 2.2.0) ==\n"
    station = NetStation(outcome=UpdateOutcome("failed", "2.2.0", "FAILED (...)", log))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.current == "net_done", timeout=5000)
    assert dlg.titles["net_done"].text() == "The update didn't finish properly"
    assert "works as before" not in dlg.net_done_text.text()
    assert "2.2.0" in dlg.net_done_text.text()
    assert not dlg.net_log.isHidden()


def test_not_received_offers_try_again_without_a_second_backup(qtbot, svc):
    station = NetStation(outcome=UpdateOutcome("not_received", "2.1.0"))
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.current == "net_done", timeout=5000)
    assert not dlg.net_retry_button.isHidden()
    station.outcome = UpdateOutcome("done", "2.2.0", "OK")
    dlg.net_retry_button.click()
    qtbot.waitUntil(lambda: dlg.titles["net_done"].text() == "The update is installed",
                    timeout=5000)
    assert station.calls.count("backup") == 1 and station.calls.count("send") == 2


def test_failed_backup_sends_nothing(qtbot, svc):
    station = NetStation()
    station.backup_ok = False
    dlg = dialog(qtbot, svc(), station)
    get_package(qtbot, dlg)
    dlg.net_button.click()
    qtbot.waitUntil(lambda: dlg.message.text() == ERRORS["backup_failed"], timeout=5000)
    assert "send" not in station.calls


def test_home_says_installing_instead_of_unplug_it(qtbot, app_data):
    """While a sent update installs, the station doesn't answer: the home screen must not
    send the owner to unplug it for the USB cable."""
    agent = FakeAgent(agent_version="2.4.0", software_version="2.1.0", has_update=True)
    agent.down = True
    store = app_data.station(agent.serial)
    sec, _ = make_home(qtbot, app_data, agent)
    store.update_profile(update_sent_at=datetime.now(UTC).isoformat(timespec="seconds"),
                         update_sent_version="2.2.0")
    sec.refresh()
    wait_idle()
    assert sec.status_line.text() == "Your WeatherPi is installing a software update."
    codes = [c.code for c in sec.problems.checks]
    assert codes == ["updating"] and "try_usb" not in codes
    # back with the new version: an ordinary online station again
    agent.down = False
    agent.software_version = "2.2.0"
    sec.refresh()
    wait_idle()
    assert "online" in sec.status_line.text()
    assert store.load_profile().update_sent_at is None
