"""Update the station's software (D32, D33, D35), opened from Home.

Over the network (D35) when the WeatherPi can take it (agent 2.4.0+ with an update key) and the
package is signed: get the update -> back up and check the backup -> send it -> follow the
WeatherPi through its restarts -> the result (and its update log). Otherwise, or on request,
from the SD card: get the update (download the newest ``pi-v*`` package, or pick a package file) -> back
up the WeatherPi over the network and check the backup, then shut it down cleanly (if the
backup fails, it stops there and the WeatherPi keeps running) -> find the WeatherPi's card in
this PC -> put the update on it -> how to eject, what happens next, and what to do if it
doesn't come back (re-flash with the flasher and restore that backup).
In "report" mode it finds the card and shows the update report the WeatherPi wrote on it
(save, copy), with "Prepare it again" after a cut or a failure, and "Undo" for a prepared card.

All the work is in ``host/station_update.py`` (through a service object) and the
``StationMonitor`` (``backup_now``, ``shutdown``, ``wait_until_off``); tests pass fakes of both.
This file only shows it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...agent_client import AgentError
from ...host.station_update import (
    Card,
    CardStatus,
    PendingUpdate,
    StationUpdateError,
    UpdatePackage,
    is_newer,
)
from ...station import UpdateOutcome
from ..style import label, set_role
from ..worker import run_task

POLL_MS = 2000

#: owner-facing text per StationUpdateError.code
ERRORS = {
    "offline": "This computer couldn't reach GitHub. Check its internet connection and try "
               "again.",
    "github": "GitHub didn't answer properly. Try again in a few minutes.",
    "no_package": "There's no WeatherPi station update to download at the moment.",
    "download_failed": "The download didn't work (it may have been cut off). Try again.",
    "bad_package": "That file isn't a WeatherPi station update, or it's damaged. Download it "
                   "again.",
    "card_full": "There isn't enough free space on the card. Nothing was changed.",
    "bad_card": "The card's start-up file (cmdline.txt) doesn't look right, so nothing was "
                "changed. Click Get help on the home screen, or contact whoever set up your "
                "WeatherPi.",
    "copy_failed": "Copying to the card didn't work. The WeatherPi will still start normally. "
                   "Try another USB port; the card or the card reader may be failing.",
    "arm_failed": "The update is on the card, but preparing the WeatherPi to install it didn't "
                  "work. The WeatherPi will still start normally.",
    "undo_failed": "Couldn't put the card back as it was.",
    "backup_failed": "The backup didn't work, so we've stopped here. Nothing was changed and "
                     "the WeatherPi is still running: don't take its card out. Check that it's "
                     "online (Overview) and try again.",
    "shutdown_failed": "The backup is safe on this computer, but the WeatherPi didn't accept "
                       "the request to shut down. Check that it's online and try again.",
    "still_on": "The WeatherPi is still answering. Give it another minute, then click Shut "
                "down again.",
    "cancelled": "Cancelled.",
    # the WeatherPi refused a network update (D35): nothing was changed on it
    "net_bad_signature": "The WeatherPi refused the update: it isn't signed by a key it "
                         "trusts. Nothing was changed. Download the update again, or use the "
                         "SD card instead.",
    "net_updates_not_enabled": "This WeatherPi can't take updates over the network. Nothing "
                               "was changed. Use the SD card instead.",
    "net_older_version": "The WeatherPi already has newer software than this update. Nothing "
                         "was changed.",
    "net_update_pending": "An update is already about to be installed on the WeatherPi. Leave "
                          "it plugged in, wait 20 minutes, then look at the Overview.",
    "net_busy": "The WeatherPi is busy (a WiFi or Tailscale change, a backup or another "
                "update). Nothing was changed. Wait a minute and try again.",
    "net_bad_package": "The WeatherPi says the update file is damaged. Nothing was changed. "
                       "Download the update again.",
    "net_no_space": "There isn't enough room on the WeatherPi's card for the update. Nothing "
                    "was changed. Contact whoever looks after your WeatherPi.",
    "net_internal": "The WeatherPi couldn't put the update on its card. Nothing was changed. "
                    "Try again; if it happens again, use the SD card instead.",
    "net_not_sent": "This computer couldn't reach the WeatherPi, so the update wasn't sent and "
                    "nothing was changed. Check that it's plugged in and online, then try "
                    "again.",
    "net_unauthorized": "The WeatherPi doesn't recognise this computer any more. Close this, "
                        "plug in the USB cable and use your recovery file on the home screen.",
}

#: the network update's result page, per UpdateOutcome.state
NET_OUTCOMES = {
    "done": ("The update is installed",
             ("The WeatherPi now has software {new}. Its readings and settings are kept, and "
             "the backup made just now is on this computer.")),
    "failed": ("The update didn't install",
               ("The WeatherPi is still on software {new}, so it works as before. Your "
               "readings are safe, and so is the backup made just now. Please save the update "
               "log below and send it to whoever looks after your WeatherPi.")),
    # failed after the new code was put in place: nothing puts the old code back (no rollback
    # yet), so it runs the new software that didn't pass its checks
    "failed_installed": ("The update didn't finish properly",
                         ("The WeatherPi has the new software ({new}), but the checks after "
                         "installing it didn't pass, so it may not work properly. Your readings "
                         "are safe, and so is the backup made just now. Please save the update "
                         "log below and send it to whoever looks after your WeatherPi as soon "
                         "as you can.")),
    "cancelled": ("The update was skipped",
                  "The WeatherPi didn't install it and works as before."),
    "not_received": ("The update didn't reach the WeatherPi",
                     ("The connection was cut off while sending it, so nothing was changed. "
                     "Click Try again.")),
    "timeout": ("The WeatherPi isn't back yet",
                ("It has been 40 minutes. Leave it plugged in: if it was in the middle of "
                "installing, it finishes by itself. Look at the Overview in half an hour. If it "
                "still isn't back, your readings are safe in the backup made just now; contact "
                "whoever looks after your WeatherPi. The fix is to update it from its SD card "
                "(Update your station, then Use the SD card instead), or to write a fresh "
                "WeatherPi image onto the card with this app and restore that backup.")),
    "stopped": ("Still updating",
                ("The WeatherPi carries on by itself. Leave it plugged in; the Overview shows "
                "the new software version when it's done (about 20 minutes).")),
}

NET_PHASES = {
    "backup": "Backing up the readings and settings...",
    "send": "Sending the update to the WeatherPi (it checks it before changing anything)...",
    "restarting": "The WeatherPi accepted the update and is restarting to install it...",
    "installing": "The WeatherPi is installing the update and restarting. This takes about "
                  "20 minutes; leave it plugged in. (It doesn't answer meanwhile; that's "
                  "normal.)",
    "checking": "The WeatherPi is starting up again...",
}

EJECT_STEPS = (
    "<b>Remove the card safely:</b> open File Explorer, click <i>This PC</i>, right-click "
    "the card's drive ({drive}) and choose <i>Eject</i>. Wait until the drive disappears, "
    "then take the card out."
)
AFTER_STEPS = (
    "<ol>"
    "<li>" + EJECT_STEPS + "</li>"
    "<li>Push the card back into the WeatherPi, the same way round as before, and plug its "
    "power back in.</li>"
    "<li><b>Wait up to 20 minutes and don't unplug it.</b> It installs the update by itself "
    "and restarts once; its green light blinks steadily meanwhile.</li>"
    "<li>Then the Overview shows the new software version. The WeatherPi also writes a short "
    "report on its card: to read it, come back here with the card and choose <i>Read the "
    "update report from the SD card</i>.</li>"
    "</ol>"
    "<p><b>If it isn't back online after 30 minutes</b>, or the report says the update "
    "didn't work: your readings are safe in the backup made just now. Contact whoever looks "
    "after your WeatherPi. The fix is to write a fresh WeatherPi image onto the card with "
    "this app (<i>Set up again</i>) and then restore that backup.</p>"
)


def error_text(exc: BaseException) -> str:
    if isinstance(exc, StationUpdateError):
        if exc.code.startswith("net_") and exc.code not in ERRORS:
            return f"The WeatherPi refused the update: {exc} Nothing was changed."
        return ERRORS.get(exc.code, str(exc))
    return f"Something went wrong: {exc}"


def _minutes(seconds: float) -> str:
    m = int(seconds // 60)
    return f" ({m} min so far)" if m else ""


def report_filename(now: datetime | None = None) -> str:
    return f"WeatherPi update report {(now or datetime.now()):%Y-%m-%d %H-%M}.txt"


class StationUpdateDialog(QDialog):
    def __init__(self, service: Any, station_version: str | None = None, *,
                 mode: str = "update", station: Any = None, serial: str = "",
                 pending: PendingUpdate | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        #: the station's serial: the pending-update record is saved for it once it is off
        self.serial = serial
        #: mode "continue": the backup and shutdown were done earlier (the app was closed)
        self.pending = pending
        #: the StationMonitor (backup_now, shutdown, wait_until_off); needed in "update" mode
        self.station = station
        self.backup: Any = None  # the verified backups.BackupCheck
        self.is_off = False
        self.station_version = station_version
        self.mode = mode
        self.release: Any = None
        self.pkg: UpdatePackage | None = None
        self.cards: list[Card] = []
        self.card: Card | None = None
        self.status: CardStatus | None = None
        self._looking = False
        self._busy = False
        self._seen: tuple | None = None
        self.current = ""
        self.titles: dict[str, Any] = {}
        #: tests replace these (no native file dialogs offscreen)
        self.ask_open_path: Callable[[], str] = self._ask_open_path
        self.ask_save_path: Callable[[str], str] = self._ask_save_path
        self.saved_path: Path | None = None
        #: how the update goes: "net" (over the network, D35) or "card"
        self.route = "card"
        self.outcome: UpdateOutcome | None = None
        self._net_task: Any = None

        self.setWindowTitle("Update the WeatherPi's software")
        self.resize(620, 560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)
        self.pages = QStackedWidget(self)
        lay.addWidget(self.pages, 1)
        self.message = label("", "Muted")
        self.message.hide()
        lay.addWidget(self.message)
        self.progress = QProgressBar(self)
        self.progress.hide()
        lay.addWidget(self.progress)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.close_button = QPushButton("Close", self)
        self.close_button.clicked.connect(self.reject)
        bottom.addWidget(self.close_button)
        lay.addLayout(bottom)

        self._build_get_page()
        self._build_net_page()
        self._build_net_done_page()
        self._build_safe_page()
        self._build_card_page()
        self._build_done_page()
        self._build_report_page()

        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.look_for_cards)
        if mode == "report":
            self.show_card_page()
        elif mode == "continue" and pending is not None:
            self._continue(pending)
        else:
            self.show_page("get")

    # ---------------------------------------------------------------- pages

    def _page(self, key: str, title: str) -> QVBoxLayout:
        page = QWidget(self.pages)
        page.setObjectName(key)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.titles[key] = label(title, "PageTitle")
        lay.addWidget(self.titles[key])
        self.pages.addWidget(page)
        return lay

    def show_page(self, key: str) -> None:
        for i in range(self.pages.count()):
            if self.pages.widget(i).objectName() == key:
                self.pages.setCurrentIndex(i)
        self.current = key

    def _say(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _progress(self, value: Any, _elapsed: float = 0.0) -> None:
        phase, done, total = value
        self.progress.show()
        if total:
            self.progress.setRange(0, int(total))
            self.progress.setValue(int(done))
        else:
            self.progress.setRange(0, 0)  # busy
        self._say({"download": "Downloading the update...", "copy": "Copying to the card...",
                   "check": "Checking the copy on the card...",
                   "backup": "Backing up the readings and settings...",
                   "shutdown": "Shutting the WeatherPi down..."}.get(phase, ""))

    def _net_progress(self, value: Any, _elapsed: float = 0.0) -> None:
        phase, done, total = value
        self.progress.show()
        if phase == "backup" and total:
            self.progress.setRange(0, int(total))
            self.progress.setValue(int(done))
        else:
            self.progress.setRange(0, 0)  # busy
        text = NET_PHASES.get(phase, "")
        if phase in ("restarting", "installing", "checking"):
            text += _minutes(done)
        self._say(text)

    def _stop_progress(self) -> None:
        self.progress.hide()
        self.progress.setRange(0, 1)

    # ---- 1. get the update

    def _build_get_page(self) -> None:
        lay = self._page("get", "Update the WeatherPi's software")
        lay.addWidget(label(
            "The app downloads the update and sends it to the WeatherPi, which installs it by "
            "itself. (WeatherPis with older software get it through their SD card instead; "
            "the app shows you how.) Its readings and settings are kept.", "Intro"))
        have = self.station_version or "older than 2.1.0, or not known"
        self.station_line = label(f"Your WeatherPi has software {have}.", "Muted")
        lay.addWidget(self.station_line)
        row = QHBoxLayout()
        self.download_button = QPushButton("Download the update", self)
        set_role(self.download_button, "primary")
        self.download_button.clicked.connect(self.download)
        self.file_button = QPushButton("Use a file on this PC...", self)
        self.file_button.clicked.connect(self.pick_file)
        row.addWidget(self.download_button)
        row.addWidget(self.file_button)
        row.addStretch(1)
        lay.addLayout(row)
        self.release_line = label("", "Muted")
        self.release_line.hide()
        lay.addWidget(self.release_line)
        self.test_warning = label("", "Muted")
        self.test_warning.setStyleSheet("color: #92400e;")
        self.test_warning.hide()
        lay.addWidget(self.test_warning)
        lay.addStretch(1)

    def download(self) -> None:
        self._set_busy(True)
        self._say("Looking for the newest update...")

        def work(t):
            release = self.service.latest_release()
            t.report(("release", 0, None))
            return release, self.service.download(
                release, progress=lambda *v: t.report(v), cancel=t.cancel_event)

        def progress(value, _e):
            if value[0] != "release":
                self._progress(value)

        run_task(work, self._downloaded, on_error=self._failed, on_progress=progress,
                 owner=self)

    def _downloaded(self, result: tuple[Any, UpdatePackage]) -> None:
        self.release, pkg = result
        self._got_package(pkg)

    def pick_file(self) -> None:
        path = self.ask_open_path()
        if not path:
            return
        self._set_busy(True)
        self._say("Checking the file...")
        run_task(lambda _t: self.service.open(Path(path)), self._got_package,
                 on_error=self._failed, owner=self)

    def _got_package(self, pkg: UpdatePackage) -> None:
        self._set_busy(False)
        self._stop_progress()
        self._say("")
        self.pkg = pkg
        newer = is_newer(pkg.version, self.station_version)
        if newer is False:
            self.release_line.setText(f"Your WeatherPi already has {self.station_version}; "
                                      f"this update is {pkg.version}. You can still put it "
                                      "on the card, for example to repair the software.")
            self.release_line.show()
        if pkg.is_test:
            self.test_warning.setText(f"TEST package: it fails on purpose at "
                                      f"'{pkg.test_fail}'. Only for trying out the update on "
                                      "a test station. Never use it on a real one.")
            self.test_warning.show()
        self._choose_route()

    def _choose_route(self) -> None:
        """Over the network when the WeatherPi can take it and the package is signed (D35);
        otherwise from the SD card."""
        if self.station is None or self.pkg is None or not self.pkg.signed:
            self._use_card_route()
            return
        self._set_busy(True)
        self._say("Checking whether the WeatherPi can take the update over the network...")
        station = self.station
        run_task(lambda _t: station.update_status(), self._route_checked,
                 on_error=lambda _e: self._route_checked(None), owner=self)

    def _route_checked(self, status: Any) -> None:
        self._set_busy(False)
        self._say("")
        if status is not None and status.wireless:
            self.route = "net"
            self.show_page("net")
        else:
            self._use_card_route()

    def _use_card_route(self) -> None:
        self.route = "card"
        self.show_page("safe")

    # ---- 2a. over the network (D35)

    def _build_net_page(self) -> None:
        lay = self._page("net", "Install the update over the network")
        lay.addWidget(label(
            "First the app copies all the readings and settings to this computer and checks "
            "the copy. Then it sends the update to the WeatherPi, which checks it, installs it "
            "and restarts by itself. You don't need to touch the WeatherPi: just leave it "
            "plugged in. It takes about 20 minutes, most of it waiting.", "Intro"))
        self.net_state = label("", "Intro")
        self.net_state.hide()
        lay.addWidget(self.net_state)
        self.net_button = QPushButton("Back up and install", self)
        set_role(self.net_button, "primary")
        self.net_button.clicked.connect(self.install_over_network)
        self.card_route_button = QPushButton("Use the SD card instead", self)
        self.card_route_button.clicked.connect(self._use_card_route)
        lay.addLayout(_buttons(self.net_button, self.card_route_button))
        lay.addStretch(1)

    def install_over_network(self) -> None:
        if self.station is None or self.pkg is None:
            return
        self._back_up(self._send, progress=self._net_progress)

    def _send(self) -> None:
        self._set_busy(True)
        station, pkg = self.station, self.pkg
        assert station is not None and pkg is not None

        def work(t):
            t.report(("send", 0, None))
            try:
                station.send_update(pkg.zip_path, pkg.version)
            except AgentError as exc:
                if exc.status == 0 and exc.code != "not_sent":
                    pass  # cut off: it may or may not have arrived; the wait finds out
                elif exc.status == 401:
                    raise StationUpdateError("net_unauthorized", exc.message) from exc
                else:
                    raise StationUpdateError(f"net_{exc.code}", exc.message or str(exc)) \
                        from exc
            return station.wait_for_update(
                pkg.update_id, pkg.version,
                progress=lambda phase, elapsed: t.report((phase, int(elapsed), None)),
                cancelled=t.cancel_event.is_set)

        self._net_task = run_task(work, self._net_finished, on_error=self._failed,
                                  on_progress=self._net_progress, owner=self)

    def _net_finished(self, outcome: UpdateOutcome) -> None:
        self._net_task = None
        self._set_busy(False)
        self._stop_progress()
        self._say("")
        self.outcome = outcome
        state = outcome.state
        if (state == "failed" and self.pkg is not None
                and outcome.software_version == self.pkg.version):
            state = "failed_installed"  # it runs the new code: it didn't go back
        title, text = NET_OUTCOMES.get(state, NET_OUTCOMES["timeout"])
        self.titles["net_done"].setText(title)
        self.net_done_text.setText(text.format(new=outcome.software_version or "?"))
        log = outcome.log or ""
        self.net_log.setPlainText(log)
        self.net_log.setVisible(bool(log) and not outcome.ok)
        self.net_log_row.setVisible(bool(log) and not outcome.ok)
        self.net_retry_button.setVisible(outcome.state == "not_received")
        self.close_button.setText("Done")
        self.show_page("net_done")

    def _build_net_done_page(self) -> None:
        lay = self._page("net_done", "")
        self.net_done_text = label("", "Intro")
        lay.addWidget(self.net_done_text)
        self.net_log = QPlainTextEdit(self)
        self.net_log.setReadOnly(True)
        self.net_log.hide()
        lay.addWidget(self.net_log, 1)
        self.net_copy_button = QPushButton("Copy the log", self)
        self.net_copy_button.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.net_log.toPlainText()))
        self.net_save_button = QPushButton("Save the log as a file...", self)
        self.net_save_button.clicked.connect(self.save_net_log)
        self.net_log_row = QWidget(self)
        self.net_log_row.setLayout(_buttons(self.net_copy_button, self.net_save_button))
        self.net_log_row.hide()
        lay.addWidget(self.net_log_row)
        self.net_retry_button = QPushButton("Try again", self)
        set_role(self.net_retry_button, "primary")
        self.net_retry_button.clicked.connect(self.install_over_network)
        self.net_retry_button.hide()
        lay.addLayout(_buttons(self.net_retry_button))
        lay.addStretch(1)

    def save_net_log(self) -> None:
        path = self.ask_save_path(report_filename())
        if path:
            Path(path).write_text(self.net_log.toPlainText(), encoding="utf-8")
            self.saved_path = Path(path)
            self.net_save_button.setText("Saved")

    # ---- 2. back up, check the backup, shut down

    def _build_safe_page(self) -> None:
        lay = self._page("safe", "Back up and shut down the WeatherPi")
        lay.addWidget(label(
            "Before its card comes out, the app copies all the readings and settings to this "
            "computer and checks the copy. Then it shuts the WeatherPi down properly, so "
            "nothing is being written to the card when you unplug it. Leave the WeatherPi "
            "plugged in for now.", "Intro"))
        self.safe_state = label("", "Intro")
        self.safe_state.hide()
        lay.addWidget(self.safe_state)
        self.safe_button = QPushButton("Back up and shut down", self)
        set_role(self.safe_button, "primary")
        self.safe_button.clicked.connect(self.back_up_and_shut_down)
        self.safe_button.setEnabled(self.station is not None)
        lay.addLayout(_buttons(self.safe_button))
        lay.addStretch(1)

    def back_up_and_shut_down(self) -> None:
        if self.station is None:
            return
        self._back_up(self._shut_down)

    def _back_up(self, then: Callable[[], None],
                 progress: Callable[..., None] | None = None) -> None:
        """Back up and check the backup (once per dialog), then ``then()``."""
        if self.backup is not None:
            then()
            return
        self._set_busy(True)
        station = self.station

        def work(t):
            t.report(("backup", 0, None))
            try:
                check = station.backup_now(progress=lambda d, n: t.report(("backup", d, n)))
            except AgentError as exc:
                raise StationUpdateError("backup_failed", str(exc)) from exc
            if not check.ok:
                raise StationUpdateError("backup_failed", "; ".join(check.problems))
            return check

        def backed_up(check: Any) -> None:
            self._backed_up(check)
            then()

        run_task(work, backed_up, on_error=self._failed,
                 on_progress=progress or self._progress, owner=self)

    def _backed_up(self, check: Any) -> None:
        self.backup = check
        for state in (self.safe_state, self.net_state):
            state.setText(f"Backup saved and checked: {check.summary}.")
            state.show()

    def _shut_down(self) -> None:
        self._set_busy(True)
        station = self.station

        def work(t):
            t.report(("shutdown", 0, None))
            try:
                station.shutdown()
            except AgentError as exc:
                raise StationUpdateError("shutdown_failed", str(exc)) from exc
            if not station.wait_until_off():
                raise StationUpdateError("still_on", "still answering after shutdown")
            return True

        run_task(work, self._off, on_error=self._shutdown_failed,
                 on_progress=self._progress, owner=self)

    def _shutdown_failed(self, exc: BaseException) -> None:
        self._failed(exc)
        self.safe_button.setText("Shut down")

    def _off(self, _r: Any) -> None:
        self.is_off = True
        self._set_busy(False)
        self._stop_progress()
        self._say("")
        self._save_pending()
        self.show_card_page()

    def _save_pending(self) -> None:
        """So a reopened app offers "Continue update" instead of "offline" (D33)."""
        if not (self.serial and self.pkg is not None and self.backup is not None):
            return
        try:
            self.service.save_pending(PendingUpdate(
                serial=self.serial, backup_path=str(self.backup.path),
                backup_summary=self.backup.summary, zip_path=str(self.pkg.zip_path),
                version=self.pkg.version, update_id=self.pkg.update_id,
                saved_at=datetime.now(UTC).isoformat(timespec="seconds")))
        except OSError:
            pass  # only a convenience; the flow itself goes on

    def _continue(self, pending: PendingUpdate) -> None:
        """Pick up after the backup and shutdown, from the saved record."""
        self.backup = pending
        self.is_off = True
        self.show_page("safe")
        self.safe_state.setText(f"Backup saved and checked earlier: {pending.backup_summary}.")
        self.safe_state.show()
        self._set_busy(True)
        self._say("Getting the update ready...")
        run_task(lambda _t: self.service.open(Path(pending.zip_path)), self._continued,
                 on_error=self._failed, owner=self)

    def _continued(self, pkg: UpdatePackage) -> None:
        self._set_busy(False)
        self._say("")
        self.pkg = pkg
        self.show_card_page()

    # ---- 2. find the card

    def _build_card_page(self) -> None:
        lay = self._page("card", "Put the WeatherPi's SD card in this computer")
        self.card_intro = label("", "Intro")
        lay.addWidget(self.card_intro)
        lay.addWidget(label(
            "<ol>"
            "<li>Wait until the WeatherPi's green light has been off for 10 seconds, then "
            "unplug its power cable.</li>"
            "<li>Gently pull the small memory card out of the WeatherPi.</li>"
            "<li>Put it in this computer's card reader (or a USB card reader).</li>"
            "</ol>"
            "If Windows says <i>You need to format the disk</i> for another drive, click "
            "<b>Cancel</b>. That's normal: Windows can't read the other parts of the card, "
            "and they hold your readings. <b>Never format it.</b>", rich=True))
        self.card_state = label("", "Intro")
        lay.addWidget(self.card_state)
        self.card_combo = QComboBox(self)
        self.card_combo.setAccessibleName("Which card to use")
        self.card_combo.currentIndexChanged.connect(self._card_chosen)
        self.card_combo.hide()
        lay.addWidget(self.card_combo)
        self.last_update = label("", "Muted")
        self.last_update.hide()
        lay.addWidget(self.last_update)
        row = QHBoxLayout()
        self.put_button = QPushButton("Put the update on the card", self)
        set_role(self.put_button, "primary")
        self.put_button.clicked.connect(self.put_on_card)
        self.show_report_button = QPushButton("Show the update report", self)
        self.show_report_button.clicked.connect(self.show_report)
        row.addWidget(self.put_button)
        row.addWidget(self.show_report_button)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)

    def show_card_page(self) -> None:
        if self.mode == "report":
            self.card_intro.setText("The WeatherPi wrote a short report on its SD card when "
                                    "it installed the update. Put the card in this computer "
                                    "to read it.")
            self.put_button.hide()
        else:
            version = self.pkg.version if self.pkg else "?"
            if self.mode == "continue":
                self.card_intro.setText(
                    f"The WeatherPi was backed up and shut down earlier, and the update "
                    f"({version}) is ready. Now its card. (If you plugged its power back in "
                    "since then, it isn't shut down any more: close this, wait until the home "
                    "screen shows it online, and click Update your station again.)")
            else:
                self.card_intro.setText(f"The WeatherPi has shut down, and the update "
                                        f"({version}) is ready. Now its card:")
        self.card_state.setText("Looking for the WeatherPi's card...")
        self.put_button.setEnabled(False)
        self.show_report_button.hide()
        self.last_update.hide()
        self.show_page("card")
        self.look_for_cards()
        self.timer.start()

    def look_for_cards(self) -> None:
        if self._looking or self._busy:
            return
        self._looking = True

        def work(_t):
            cards = self.service.find_cards()
            ours = [c for c in cards if c.weatherpi]
            status = self.service.status(ours[0].root) if len(ours) == 1 else None
            return cards, status

        run_task(work, self._cards_found, on_error=self._look_failed, owner=self)

    def _look_failed(self, exc: BaseException) -> None:
        self._looking = False
        self.card_state.setText(f"Couldn't look at this computer's drives: {exc}")

    def _cards_found(self, result: tuple[list[Card], CardStatus | None]) -> None:
        self._looking = False
        cards, status = result
        ours = [c for c in cards if c.weatherpi]
        seen = (tuple(cards), status)
        if seen == self._seen:
            return  # nothing new since the last look
        self._seen = seen
        self.cards = ours
        self.card_combo.blockSignals(True)
        self.card_combo.clear()
        for c in ours:
            self.card_combo.addItem(f"Drive {c.drive}", c)
        self.card_combo.blockSignals(False)
        self.card_combo.setVisible(len(ours) > 1)
        if not ours:
            self.card = None
            self.status = None
            others = [c.drive for c in cards]
            self.card_state.setText(
                f"The card in {others[0]} is a Raspberry Pi card, but not the WeatherPi's. "
                "Please use the card from the WeatherPi." if others
                else "Looking for the WeatherPi's card...")
            self.put_button.setEnabled(False)
            self.show_report_button.hide()
            self.last_update.hide()
            return
        if len(ours) > 1:
            self.card_state.setText("More than one WeatherPi card is in this computer. Which "
                                    "one?")
            self._card_chosen(self.card_combo.currentIndex())
            return
        self._use_card(ours[0], status)

    def _card_chosen(self, index: int) -> None:
        if 0 <= index < len(self.cards):
            card = self.cards[index]
            run_task(lambda _t: self.service.status(card.root),
                     lambda st, c=card: self._use_card(c, st), on_error=self._look_failed,
                     owner=self)

    def _use_card(self, card: Card, status: CardStatus | None) -> None:
        self.card, self.status = card, status
        if len(self.cards) <= 1:
            self.card_state.setText(f"Found the WeatherPi's card: drive {card.drive}.")
        st = status
        summary = _status_summary(st) if st else ""
        self.last_update.setText(summary)
        self.last_update.setVisible(bool(summary))
        has_report = bool(st and (st.log or st.state in ("armed", "started", "failed", "done")))
        self.show_report_button.setVisible(has_report and self.mode != "report")
        self.put_button.setEnabled(self.pkg is not None and not self._busy)
        if self.mode == "report":
            self.timer.stop()
            self.show_report()

    # ---- 3. put it on the card

    def put_on_card(self) -> None:
        if self.pkg is None or self.card is None:
            return
        self.timer.stop()
        self._set_busy(True)
        pkg, root = self.pkg, self.card.root
        run_task(lambda t: self.service.apply(pkg, root, progress=lambda *v: t.report(v)),
                 lambda _r: self._card_ready("put"), on_error=self._apply_failed,
                 on_progress=self._progress, owner=self)

    def _apply_failed(self, exc: BaseException) -> None:
        self._failed(exc)
        self.timer.start()

    def _build_done_page(self) -> None:
        lay = self._page("done", "The update is on the card")
        self.done_text = label("", "Intro")
        lay.addWidget(self.done_text)
        self.done_steps = label("", rich=True)
        lay.addWidget(self.done_steps)
        row = QHBoxLayout()
        self.undo_button = QPushButton("Undo: put the card back as it was", self)
        self.undo_button.clicked.connect(self.undo)
        row.addWidget(self.undo_button)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)

    def _card_ready(self, what: str) -> None:
        """The card installs the update when the WeatherPi next starts. The pending record
        ("put its SD card in this computer") is done with, and the home screen says it's
        installing and to leave it plugged in, rather than the offline checks."""
        with contextlib.suppress(Exception):  # both are conveniences for the home screen
            self.service.clear_pending()
        version = (self.pkg.version if self.pkg is not None
                   else self.status.version if self.status is not None else "")
        if self.station is not None:
            with contextlib.suppress(Exception):
                self.station.mark_updating(version)
        self._show_done(what)

    def _card_undone(self) -> None:
        if self.station is not None:
            with contextlib.suppress(Exception):
                self.station.clear_updating()  # it starts normally, without the update
        self._show_done("undo")

    def _show_done(self, what: str) -> None:
        self._set_busy(False)
        self._stop_progress()
        self._say("")
        drive = self.card.drive if self.card else "the card"
        title = self.titles["done"]
        if what == "undo":
            title.setText("The card is back as it was")
            self.done_text.setText("The WeatherPi will start normally, without the update.")
            self.done_steps.setText(EJECT_STEPS.format(drive=drive))
            self.undo_button.hide()
        else:
            title.setText("The update is on the card" if what == "put"
                          else "The card is prepared again")
            self.done_text.setText("Nothing more to do on this computer.")
            self.done_steps.setText(AFTER_STEPS.format(drive=drive))
            self.undo_button.show()
        self.close_button.setText("Done")
        self.show_page("done")

    def undo(self) -> None:
        if self.card is None:
            return
        root = self.card.root
        self._set_busy(True)
        run_task(lambda _t: self.service.undo(root), lambda _r: self._card_undone(),
                 on_error=self._failed, owner=self)

    # ---- 4. the report

    def _build_report_page(self) -> None:
        lay = self._page("report", "The update report")
        self.report_headline = label("", "Intro")
        lay.addWidget(self.report_headline)
        self.report = QPlainTextEdit(self)
        self.report.setReadOnly(True)
        self.report.setPlaceholderText("There's no report on this card yet.")
        lay.addWidget(self.report, 1)
        row = QHBoxLayout()
        self.copy_button = QPushButton("Copy", self)
        self.copy_button.clicked.connect(self.copy_report)
        self.save_button = QPushButton("Save as file...", self)
        self.save_button.clicked.connect(self.save_report)
        self.rearm_button = QPushButton("Prepare the update again", self)
        self.rearm_button.clicked.connect(self.rearm)
        self.report_undo_button = QPushButton("Undo: put the card back as it was", self)
        self.report_undo_button.clicked.connect(self.undo)
        for b in (self.copy_button, self.save_button, self.rearm_button,
                  self.report_undo_button):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.report_hint = label("", "Muted", rich=True)
        lay.addWidget(self.report_hint)

    def show_report(self) -> None:
        self.timer.stop()
        st = self.status
        log = (st.log if st else None) or ""
        self.report.setPlainText(log)
        self.report_headline.setText(_status_summary(st) if st else
                                     "There's no update on this card.")
        self.copy_button.setEnabled(bool(log))
        self.save_button.setEnabled(bool(log))
        retry = bool(st and st.state in ("started", "failed") and not st.armed)
        self.rearm_button.setVisible(retry)
        self.report_undo_button.setVisible(bool(st and st.armed))
        drive = self.card.drive if self.card else "the card"
        self.report_hint.setText(
            ("Please save the report and send it to whoever looks after your WeatherPi. "
             if log else "") + EJECT_STEPS.format(drive=drive)
            + " Then put it back in the WeatherPi and plug the power back in.")
        self.show_page("report")

    def copy_report(self) -> None:
        QGuiApplication.clipboard().setText(self.report.toPlainText())
        self.copy_button.setText("Copied")

    def save_report(self) -> None:
        path = self.ask_save_path(report_filename())
        if path:
            Path(path).write_text(self.report.toPlainText(), encoding="utf-8")
            self.saved_path = Path(path)
            self.save_button.setText("Saved")

    def rearm(self) -> None:
        if self.card is None:
            return
        root = self.card.root
        self._set_busy(True)
        run_task(lambda _t: self.service.rearm(root), lambda _r: self._card_ready("rearm"),
                 on_error=self._failed, owner=self)

    # ---------------------------------------------------------------- common

    def _set_busy(self, on: bool) -> None:
        self._busy = on
        for b in (self.download_button, self.file_button, self.put_button, self.undo_button,
                  self.rearm_button, self.report_undo_button, self.safe_button,
                  self.net_button, self.card_route_button, self.net_retry_button):
            b.setEnabled(not on)
        if not on:
            self.safe_button.setEnabled(self.station is not None)
        if on:
            self._say("")
        elif self.current == "card":
            self.put_button.setEnabled(self.pkg is not None and self.card is not None)

    def _failed(self, exc: BaseException) -> None:
        self._set_busy(False)
        self._stop_progress()
        self._say(error_text(exc))

    def _ask_open_path(self) -> str:
        downloads = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation) or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Choose the WeatherPi update", downloads,
                                              "WeatherPi update (WeatherPi-update-*.zip)")
        return path

    def _ask_save_path(self, name: str) -> str:
        docs = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation) or str(Path.home())
        path, _ = QFileDialog.getSaveFileName(self, "Save the update report",
                                              str(Path(docs) / name), "Text (*.txt)")
        return path

    def done(self, result: int) -> None:  # QDialog.done: stop looking for cards first
        self.timer.stop()
        if self._net_task is not None:  # stop following the update; the Pi carries on
            self._net_task.cancel()
        super().done(result)


def _buttons(*widgets: QWidget) -> QHBoxLayout:
    row = QHBoxLayout()
    for w in widgets:
        row.addWidget(w)
    row.addStretch(1)
    return row


def _status_summary(st: CardStatus) -> str:
    v = f" ({st.version})" if st.version else ""
    if st.result == "ok":
        return f"The last update on this card{v} worked."
    if st.result == "failed":
        return (f"The last update on this card{v} didn't work: {st.result_line}. If it "
                "stopped before installing, the WeatherPi has the software it had; if it "
                "stopped after, it has the new software, which didn't pass its checks. Save the "
                "report and send it to whoever looks after your WeatherPi.")
    if st.state == "armed" and st.armed:
        return (f"This card is prepared for an update{v}, but the WeatherPi hasn't "
                "installed it yet.")
    if st.state == "started":
        return (f"The WeatherPi started the update{v} but didn't finish it (perhaps the power "
                "went off). It still starts normally.")
    if st.state == "cancelled":
        return f"An update{v} was prepared on this card and then undone."
    return ""
