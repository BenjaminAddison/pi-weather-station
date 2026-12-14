"""Home app (W9 + W10, docs/companion-app.md "Home screen"): once setup is done the window
becomes this, with its own menu (D28): Overview (status), WiFi networks, Measurements (D26)
and Settings (maintenance mode for the read-only root, D14; "Set up again"; updating the
WeatherPi's software from its SD card, D32/D33; this app's updates, D29).

Everything goes through :class:`station.StationMonitor` on worker threads; it reaches the Pi
over Tailscale first and falls back to the USB cable.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ... import RELEASES_URL, __version__, backups
from ...agent_client import AgentError, MaintenanceState, StationSettings
from ...checks import Action, CheckResult
from ...host.station_update import station_update_state
from ...secrets import StationProfile
from ...station import StationMonitor, StationStatus, _ago
from .. import desktop
from ..context import AppContext
from ..style import label, set_role
from ..widgets.checklist import CheckList
from ..widgets.helpdialog import HelpDialog
from ..widgets.stationupdate import StationUpdateDialog
from ..widgets.updatebar import UPDATE_STEPS
from ..worker import run_task
from .setup import SavedNetworksPanel

REFRESH_MS = 30_000
#: the shell's Welcome page ("Flash a new SD card" / "My card is already flashed"); ui/app.py
WELCOME = "welcome"
#: "Check the Pi": with the cable in and this PC's keys it resumes setup at the WiFi step
TESTER = "tester"
#: after a maintenance-mode switch the Pi restarts; look again after this long
AFTER_REBOOT_MS = 75_000
NOTICE_STYLE = ("color: #1e3a8a; background: #eff6ff; border: 1px solid #bfdbfe; "
                "border-radius: 6px; padding: 6px 8px;")


def usb_wifi_notice(status: StationStatus) -> str | None:
    """What to tell the owner when the app reaches the station over the USB cable and its
    WiFi isn't working (moved to a new place, router changed); None when there's nothing to
    say."""
    if not status.online or status.via != "usb":
        return None
    w = status.wifi
    if w is not None and w.state == "connected" and w.internet:
        return None
    if w is not None and w.state == "connected":
        problem = f"It's on {w.ssid or 'WiFi'}, but that network has no internet."
    else:
        problem = "It isn't on WiFi."
    return (f"Connected to your WeatherPi over the USB cable. {problem} Click Set up WiFi to "
            "choose a network and type its password: it takes you to the WiFi step of the "
            "setup. Nothing is erased, and your readings are kept.")


def interval_text(seconds: int) -> str:
    minutes = seconds // 60
    if seconds % 60 or minutes < 1:
        return f"{seconds} seconds"
    if minutes == 60:
        return "hour"
    return "minute" if minutes == 1 else f"{minutes} minutes"


def _card(parent: QWidget, heading: str) -> tuple[QFrame, QVBoxLayout]:
    f = QFrame(parent)
    f.setObjectName("Card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(18, 14, 18, 14)
    lay.setSpacing(8)
    lay.addWidget(label(heading, "SectionHeading"))
    return f, lay


def _row(*widgets: QWidget) -> QHBoxLayout:
    r = QHBoxLayout()
    r.setSpacing(8)
    for w in widgets:
        r.addWidget(w)
    r.addStretch(1)
    return r


def _confirm(parent: QWidget, title: str, text: str) -> bool:
    answer = QMessageBox.question(parent, title, text,
                                  QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                  QMessageBox.StandardButton.No)
    return answer == QMessageBox.StandardButton.Yes


@dataclass
class HomeData:
    status: StationStatus
    settings: StationSettings | None = None
    settings_error: str | None = None
    maintenance: MaintenanceState | None = None
    #: the Pi answered, but has no maintenance mode / settings (too old)
    unsupported: set[str] = field(default_factory=set)


def pick_profile(ctx: AppContext) -> StationProfile | None:
    """The station to show: a finished setup first, else one this PC holds the keys for."""
    app_data = ctx.env.app_data
    profiles = app_data.list_profiles()
    done = [p for p in profiles if p.setup_complete]
    if done:
        return done[0]
    return next((p for p in profiles if app_data.station(p.serial).has_secrets), None)


class WifiNetworksHost(QWidget):
    """Hosts :class:`SavedNetworksPanel` on the home screen (D28): talks to the Pi through
    :class:`StationMonitor` (usually over Tailscale), so the network in use can't be changed
    from here; that needs the USB cable and "Set up again"."""

    def __init__(self, section: HomeSection) -> None:
        super().__init__(section)
        self.section = section
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        frame = QFrame(self)
        frame.setObjectName("Card")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(4, 4, 4, 4)
        self.panel = SavedNetworksPanel(self)
        self.panel.hint.hide()  # the page's intro says it
        fl.addWidget(self.panel)
        lay.addWidget(frame)

    def saved_backend(self) -> Any:
        assert self.section.monitor is not None
        return self.section.monitor.wifi

    @property
    def remote(self) -> bool:
        mon = self.section.monitor
        return mon is None or mon.remote

    def run(self, fn: Callable[[Any], Any], done: Callable[[Any], None],
            on_error: Callable[[BaseException], None] | None = None, **_kw: Any) -> Any:
        return run_task(fn, done, on_error=on_error, owner=self)

    def edit_in_use(self, ssid: str, password: str | None, hidden: bool) -> None:
        self.panel.checks.set_checks([CheckResult(
            False, "wifi_in_use_remote", f"The WeatherPi is using {ssid} right now, so its "
            "details can't be changed from here: a wrong password would take it offline. Plug "
            "the WeatherPi into this computer with the USB cable and choose Set up again "
            "(Settings).")])


class HomeSection(QWidget):
    SECTION_ID = "home"
    TITLE = "Home"
    finished = Signal(str)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        self.ctx = ctx
        #: tests replace this (no modal dialogs offscreen)
        self.confirm: Callable[[QWidget, str, str], bool] = _confirm
        self.profile = pick_profile(ctx)
        self.monitor: StationMonitor | None = None
        if self.profile is not None:
            self.monitor = StationMonitor(ctx.env.app_data.station(self.profile.serial), ctx.env)
        self.data: HomeData | None = None
        self._loading = False
        self._saving = False
        self._pi_checking = False
        self._backing_up = False
        #: tests replace this (the dialog is opened non-modally)
        self.station_dialog_factory: Callable[..., QWidget] = StationUpdateDialog
        self.station_dialog: QWidget | None = None

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        # the home app's own menu (D28); the shell hides setup's step list while this shows
        self.nav = QWidget(self)
        self.nav.setObjectName("Sidebar")
        self.nav.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.nav.setFixedWidth(232)
        nl = QVBoxLayout(self.nav)
        nl.setContentsMargins(0, 22, 0, 14)
        nl.setSpacing(4)
        head = QVBoxLayout()
        head.setContentsMargins(22, 0, 16, 14)
        head.setSpacing(2)
        head.addWidget(label("WeatherPi Companion", "AppName"))
        head.addWidget(label("Your weather station", "Muted"))
        nl.addLayout(head)
        self.nav_buttons: dict[str, QPushButton] = {}
        self._nav_layout = nl
        self.pages = QStackedWidget(self)
        self.pages.setObjectName("Pages")
        self.page_widgets: dict[str, QWidget] = {}
        outer.addWidget(self.nav)
        outer.addWidget(self.pages, 1)
        self.current_page = "overview"

        # -- Overview
        lay, body = self._page("overview", "Overview", "Your WeatherPi")
        self.title = lay.itemAt(1).widget()
        if self.monitor is None:
            self.nav.hide()
            lay.addWidget(label("There's no WeatherPi set up on this computer yet.", "Intro"))
            start = QPushButton("Set up a WeatherPi", self)
            set_role(start, "primary")
            start.clicked.connect(lambda: self.finished.emit(WELCOME))
            lay.addLayout(_row(start))
            lay.addStretch(1)
            self.timer = None
            return

        self.status_card, sl = _card(body, "Status")
        self.status_line = label("Looking for your WeatherPi...", "Intro")
        sl.addWidget(self.status_line)
        self.maint_banner = label("", "Muted")
        self.maint_banner.setStyleSheet("color: #92400e; background: #fffbeb; "
                                        "border: 1px solid #f2dcb5; border-radius: 6px; "
                                        "padding: 6px 8px;")
        self.maint_banner.hide()
        sl.addWidget(self.maint_banner)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        self.values: dict[str, QLabel] = {}
        for i, (key, name) in enumerate([("temp", "Temperature"), ("rain", "Rain today"),
                                         ("seen", "Last heard from"), ("wifi", "WiFi"),
                                         ("link", "Connected over"),
                                         ("software", "Software")]):
            grid.addWidget(label(name, "Muted"), i, 0)
            value = label("–")
            grid.addWidget(value, i, 1)
            self.values[key] = value
        grid.setColumnStretch(1, 1)
        sl.addLayout(grid)
        self.problems = CheckList(body)
        self.problems.action_requested.connect(self._problem_action)
        self.problems.help_requested.connect(self._problem_help)
        self.problems.hide()
        sl.addWidget(self.problems)
        # on the USB cable without working WiFi: say how to fix it (the farm case)
        self.usb_wifi_notice = label("", "Muted")
        self.usb_wifi_notice.setStyleSheet(NOTICE_STYLE)
        self.usb_wifi_notice.hide()
        sl.addWidget(self.usb_wifi_notice)
        self.usb_wifi_button = QPushButton("Set up WiFi...", body)
        set_role(self.usb_wifi_button, "primary")
        self.usb_wifi_button.clicked.connect(self.set_up_wifi)
        self.usb_wifi_button.hide()
        # D33: the WeatherPi's software is older than the newest pi-v* release
        self.station_notice = label("", "Muted")
        self.station_notice.setStyleSheet(NOTICE_STYLE)
        self.station_notice.hide()
        sl.addWidget(self.station_notice)
        self.update_station_button = QPushButton("Update your station", body)
        self.update_station_button.clicked.connect(lambda: self.open_station_update("update"))
        self.update_station_button.hide()
        self.refresh_button = QPushButton("Refresh", body)
        self.refresh_button.clicked.connect(self.refresh)
        self.dashboard_button = QPushButton("Open the dashboard", body)
        set_role(self.dashboard_button, "primary")
        self.dashboard_button.clicked.connect(self._open_dashboard)
        self.dashboard_button.setVisible(bool(self.profile.serve_url))
        sl.addLayout(_row(self.usb_wifi_button, self.dashboard_button,
                          self.update_station_button, self.refresh_button))
        lay.addWidget(self.status_card)
        lay.addStretch(1)

        # -- WiFi networks (D28)
        lay, body = self._page(
            "wifi", "WiFi networks", "WiFi networks",
            "The networks the WeatherPi knows. It joins the highest one on the list that's in "
            "range, by itself. Add the networks it will need later, like a WiFi extender in "
            "the garden, a holiday home or a phone hotspot. This works from anywhere.")
        self.wifi_page = WifiNetworksHost(self)
        lay.addWidget(self.wifi_page)
        lay.addStretch(1)

        # -- Measurements (D26)
        lay, body = self._page("measurements", "Measurements", "Measurements")
        self.measure_card, ml = _card(body, "How often to save a reading")
        self.interval = QComboBox(body)
        self.interval.setAccessibleName("How often to save a temperature reading")
        self.interval.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.interval.setMinimumContentsLength(len("30 minutes") + 1)
        self.save_button = QPushButton("Save", body)
        self.save_button.clicked.connect(self.save_interval)
        self.interval.currentIndexChanged.connect(self._interval_changed)
        ml.addLayout(_row(label("Save a temperature reading every", wrap=False),
                          self.interval, self.save_button))
        ml.addWidget(label("More often gives more detail in the charts; less often keeps the "
                           "database smaller. The temperature is checked every 30 seconds "
                           "either way and averaged, and every tip of the rain gauge is "
                           "counted.", "Muted"))
        self.measure_note = label("", "Muted")
        self.measure_note.hide()
        ml.addWidget(self.measure_note)
        lay.addWidget(self.measure_card)
        lay.addStretch(1)

        # -- Settings: maintenance mode (D14), set up again (D28)
        lay, body = self._page("settings", "Settings", "Settings")
        self.maint_card, al = _card(body, "Maintenance mode")
        al.addWidget(label("Normally the WeatherPi's system files are read-only, so a power cut "
                           "can't damage them and the SD card lasts longer. Maintenance mode "
                           "makes them writable so the WeatherPi can be updated or repaired. "
                           "It restarts the WeatherPi (about a minute). Switch it back off "
                           "when you're done.", "Muted"))
        self.maint_state = label("", "Intro")
        al.addWidget(self.maint_state)
        self.maint_button = QPushButton("Turn on maintenance mode", body)
        self.maint_button.clicked.connect(self.toggle_maintenance)
        al.addLayout(_row(self.maint_button))
        lay.addWidget(self.maint_card)
        self.setup_card, ul = _card(body, "Set up again")
        ul.addWidget(label("Go through the setup steps again, with the USB cable: for example "
                           "after re-flashing the SD card, to change the WiFi network the "
                           "WeatherPi is using, or to set up a replacement. The readings stay "
                           "on the WeatherPi unless you flash its card.", "Muted"))
        self.setup_again_button = QPushButton("Set up again...", body)
        self.setup_again_button.clicked.connect(self.setup_again)
        ul.addLayout(_row(self.setup_again_button))
        lay.addWidget(self.setup_card)
        # D32/D33: the WeatherPi's software, updated from its SD card in this computer
        self.station_update_card, sul = _card(body, "WeatherPi software")
        sul.addWidget(label("Updates for the WeatherPi go onto its SD card, using this "
                            "computer's card reader. It takes about 30 minutes, mostly "
                            "waiting; the readings and settings are kept.", "Muted"))
        self.station_sw = label("", "Intro")
        sul.addWidget(self.station_sw)
        self.station_update_button = QPushButton("Update the WeatherPi from its SD card...",
                                                 body)
        self.station_update_button.clicked.connect(lambda: self.open_station_update("update"))
        self.station_report_button = QPushButton("Read the update report from the SD card...",
                                                 body)
        self.station_report_button.clicked.connect(lambda: self.open_station_update("report"))
        sul.addLayout(_row(self.station_update_button, self.station_report_button))
        lay.addWidget(self.station_update_card)
        # backups: the update's fallback is re-flash + restore (D33)
        self.backups_card, bl = _card(body, "Backups")
        bl.addWidget(label("A backup is a copy of the WeatherPi's recorded readings, saved on "
                           "this computer. Restoring one puts those readings back, for "
                           "example after its card was re-flashed. Readings it took since "
                           "the backup are replaced.", "Muted"))
        self.backup_state = label("", "Intro")
        bl.addWidget(self.backup_state)
        self.backup_now_button = QPushButton("Back up now", body)
        self.backup_now_button.clicked.connect(self.back_up_now)
        self.restore_button = QPushButton("Restore a backup...", body)
        self.restore_button.clicked.connect(self.restore_backup)
        bl.addLayout(_row(self.backup_now_button, self.restore_button))
        lay.addWidget(self.backups_card)
        #: tests replace this (no native file dialog offscreen)
        self.ask_backup_path: Callable[[], str] = self._ask_backup_path
        self.shutdown_card, shl = _card(body, "Shut down")
        shl.addWidget(label("Shut the WeatherPi down properly before you unplug it or take its "
                            "SD card out. To start it again, unplug its power and plug it "
                            "back in.", "Muted"))
        self.shutdown_state = label("", "Intro")
        shl.addWidget(self.shutdown_state)
        self.shutdown_button = QPushButton("Shut down the WeatherPi...", body)
        self.shutdown_button.clicked.connect(self.shut_down)
        shl.addLayout(_row(self.shutdown_button))
        lay.addWidget(self.shutdown_card)
        self._show_station_software()
        # D29: updates for this app (it never updates itself; the owner runs the installer)
        self.update_card, upl = _card(body, "WeatherPi Companion updates")
        self.update_state = label(f"You have version {__version__}.", "Muted")
        upl.addWidget(self.update_state)
        self.update_check_button = QPushButton("Check for updates", body)
        self.update_check_button.clicked.connect(self.check_for_update)
        self.update_download_button = QPushButton("Download update", body)
        set_role(self.update_download_button, "primary")
        self.update_download_button.clicked.connect(self.download_update)
        self.update_download_button.hide()
        upl.addLayout(_row(self.update_download_button, self.update_check_button))
        lay.addWidget(self.update_card)
        lay.addStretch(1)

        nl.addStretch(1)
        ver = label(f"Version {__version__}", "Muted")
        ver.setContentsMargins(22, 0, 0, 0)
        nl.addWidget(ver)
        self._set_controls_enabled(False)
        self.show_page("overview")

        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)

    # ---------------------------------------------------------------- pages

    def _page(self, key: str, nav_text: str, title: str,
              intro: str = "") -> tuple[QVBoxLayout, QWidget]:
        scroll = QScrollArea(self.pages)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        body.setObjectName("Page")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(36, 28, 36, 28)
        lay.setSpacing(14)
        lay.addWidget(label("YOUR WEATHERPI", "PageStep"))
        lay.addWidget(label(title, "PageTitle"))
        if intro:
            lay.addWidget(label(intro, "Intro"))
        scroll.setWidget(body)
        self.pages.addWidget(scroll)
        self.page_widgets[key] = scroll
        b = QPushButton(nav_text, self.nav)
        set_role(b, "nav")
        b.setCheckable(True)
        b.clicked.connect(lambda _=False, k=key: self.show_page(k))
        self._nav_layout.addWidget(b)
        self.nav_buttons[key] = b
        return lay, body

    def show_page(self, key: str) -> None:
        self.current_page = key
        self.pages.setCurrentWidget(self.page_widgets[key])
        for k, b in self.nav_buttons.items():
            b.setChecked(k == key)
        if key == "wifi" and self.monitor is not None and self.isVisible():
            self.wifi_page.panel.reload()
        if key == "settings" and self.ctx.update_info is not None:
            self._show_update(self.ctx.update_info)
        if key == "settings" and self.monitor is not None:
            self.check_station_update()

    # ---------------------------------------------------------------- station software (D32)

    def station_version(self) -> str | None:
        """The WeatherPi's software version, if it has said (agent 2.3.0+)."""
        info = self.data.status.info if self.data is not None else None
        return (info.software_version or None) if info is not None else None

    def check_station_update(self) -> None:
        factory = self.ctx.station_update
        if factory is None or self._pi_checking or self.ctx.pi_release is not None:
            return
        self._pi_checking = True

        def done(rel: Any) -> None:
            self._pi_checking = False
            self.ctx.pi_release = rel
            self._show_station_software()

        def failed(_exc: BaseException) -> None:  # offline etc.: just don't say anything
            self._pi_checking = False

        run_task(lambda _t: factory().latest_release(), done, on_error=failed, owner=self)

    def station_update_state(self) -> str:
        """offline | unknown | update | current (``station_update_state``, D33)."""
        online = self.data is not None and self.data.status.online
        rel = self.ctx.pi_release
        return station_update_state(online, self.station_version(),
                                    rel.version if rel is not None else None)

    def pending_update(self) -> Any:
        """A ``PendingUpdate`` when the WeatherPi is offline because the update flow backed it
        up and shut it down (the app was closed before the card step), else None."""
        factory = self.ctx.station_update
        if (factory is None or self.profile is None or self.data is None
                or self.data.status.online):
            return None
        try:
            return factory().load_pending(self.profile.serial)
        except Exception:  # noqa: BLE001  # a broken record must not break the home screen
            return None

    def _clear_pending(self) -> None:
        factory = self.ctx.station_update
        if factory is not None:
            with contextlib.suppress(OSError):  # only a convenience record
                factory().clear_pending()

    def _show_station_software(self) -> None:
        state = self.station_update_state()
        have = self.station_version()
        rel = self.ctx.pi_release
        pending = self.pending_update() if state == "offline" else None
        if pending is not None:
            text = (f"The WeatherPi was backed up and shut down for the update to "
                    f"{pending.version}. Continue when its SD card is in this computer.")
        elif state == "offline":
            text = ("The WeatherPi is offline, so its software can't be checked or updated "
                    "right now. Updating starts with a backup over the network, so it needs "
                    "the WeatherPi online.")
        else:
            text = (f"Your WeatherPi has software {have}." if have else
                    "Your WeatherPi has software older than 2.1.0.")
            if state == "update":
                text += f" Version {rel.version} is available: update your station."
            elif state == "current":
                text += " That's the newest version."
        self.station_sw.setText(text)
        can = self.ctx.station_update is not None
        self.station_update_button.setEnabled(can and (state != "offline"
                                                        or pending is not None))
        self.station_update_button.setText("Continue the update..." if pending is not None
                                           else "Update the WeatherPi from its SD card...")
        self.station_report_button.setEnabled(can)
        if self.monitor is not None:  # the Overview notice
            show = can and (state == "update" or pending is not None)
            self.update_station_button.setText("Continue update" if pending is not None
                                               else "Update your station")
            if pending is not None:
                self.station_notice.setText(
                    f"Your WeatherPi was backed up ({pending.backup_summary}) and shut down "
                    f"for its update to {pending.version}. Click Continue update and put its "
                    "SD card in this computer.")
            elif show:
                self.station_notice.setText(
                    f"New software for your WeatherPi: version {rel.version} (it has "
                    f"{have or 'an older version'}). The update goes onto its SD card, "
                    "using this computer's card reader.")
            self.station_notice.setVisible(show)
            self.update_station_button.setVisible(show)
        self.shutdown_button.setEnabled(state != "offline")
        self.backup_now_button.setEnabled(state != "offline" and not self._backing_up)
        self.restore_button.setEnabled(state != "offline" and not self._backing_up)

    def open_station_update(self, mode: str = "update") -> None:
        factory = self.ctx.station_update
        if factory is None:
            return
        pending = None
        if mode == "update" and self.station_update_state() == "offline":
            pending = self.pending_update()
            if pending is None:
                return  # D33: no update without a backup over the network first
            mode = "continue"
        if self.station_dialog is not None and self.station_dialog.isVisible():
            self.station_dialog.raise_()
            return
        self.station_dialog = self.station_dialog_factory(
            factory(), self.station_version(), mode=mode, station=self.monitor,
            serial=self.profile.serial if self.profile else "", pending=pending, parent=self)
        self.station_dialog.open()

    # ---------------------------------------------------------------- backups

    def back_up_now(self) -> None:
        mon = self.monitor
        if mon is None:
            return
        self._backup_busy(True, "Backing up (this can take a few minutes)...")

        def done(check: Any) -> None:
            self._backup_busy(False, f"Backup saved and checked: {check.summary}." if check.ok
                              else "The backup was made but didn't pass its check: "
                              + "; ".join(check.problems))

        run_task(lambda _t: mon.backup_now(), done,
                 on_error=lambda e: self._backup_busy(False, f"The backup didn't work: {e}"),
                 owner=self)

    def restore_backup(self) -> None:
        mon = self.monitor
        path = self.ask_backup_path() if mon is not None else ""
        if not path:
            return
        check = backups.verify_backup(path)
        if not check.ok:
            self.backup_state.setText("That backup can't be used: "
                                      + "; ".join(check.problems))
            return
        if not self.confirm(self, "Restore this backup?",
                            f"{check.summary}.\n\nThe WeatherPi's readings are replaced by "
                            "the ones in this backup. Readings it took since then are lost "
                            "(it keeps a copy of its old database, weatherpi.db.pre-restore)."):
            return
        self._backup_busy(True, "Restoring...")

        def done(res: Any) -> None:
            rows = res.rows.get("temperature_readings")
            self._backup_busy(False, "Restored" + (f": {rows} temperature readings." if
                                                   rows is not None else "."))
            self.refresh()

        run_task(lambda _t: mon.restore(Path(path)), done,
                 on_error=lambda e: self._backup_busy(False, f"Restoring didn't work: {e}"),
                 owner=self)

    def _backup_busy(self, on: bool, text: str) -> None:
        self._backing_up = on
        self.backup_state.setText(text)
        self._show_station_software()

    def _ask_backup_path(self) -> str:
        folder = self.ctx.env.app_data.backups_dir
        path, _ = QFileDialog.getOpenFileName(self, "Choose a backup", str(folder),
                                              "WeatherPi backup (weatherpi-backup-*.tar.gz)")
        return path

    # ---------------------------------------------------------------- shut down

    def shut_down(self) -> None:
        if self.monitor is None or not self.confirm(
                self, "Shut down the WeatherPi?",
                "It stops recording until you unplug its power and plug it back in. Use this "
                "before you unplug it or take its SD card out."):
            return
        mon = self.monitor
        self.shutdown_button.setEnabled(False)
        self.shutdown_state.setText("Shutting down...")

        def work(_t):
            mon.shutdown()
            return mon.wait_until_off()

        def done(off: bool) -> None:
            self.shutdown_state.setText(
                "It has shut down. When its green light has been off for 10 seconds, you "
                "can unplug it." if off else
                "It's still answering. Give it another minute and try again.")
            self.shutdown_button.setEnabled(not off)
            if off:
                self.refresh()

        def failed(exc: BaseException) -> None:
            self.shutdown_state.setText(f"Couldn't shut it down: {exc}")
            self.shutdown_button.setEnabled(True)

        run_task(work, done, on_error=failed, owner=self)

    # ---------------------------------------------------------------- app updates (D29)

    def check_for_update(self) -> None:
        checker = self.ctx.update_checker
        if checker is None:
            self.update_state.setText("This copy of the app can't check for updates.")
            return
        self.update_check_button.setEnabled(False)
        self.update_state.setText("Checking for updates...")
        run_task(lambda _t: checker(), self._update_checked, on_error=self._update_failed,
                 owner=self)

    def _update_checked(self, info: Any) -> None:
        self.update_check_button.setEnabled(True)
        self.ctx.update_info = info
        self._show_update(info)

    def _update_failed(self, exc: BaseException) -> None:
        self.update_check_button.setEnabled(True)
        self.update_state.setText(f"Couldn't check for updates. Check this computer's internet "
                                  f"connection and try again. (You have version "
                                  f"{__version__}.)")

    def _show_update(self, info: Any) -> None:
        if info.available:
            self.update_state.setText(f"Version {info.latest} is available. You have "
                                      f"{info.current}.")
            self.update_download_button.show()
        else:
            self.update_state.setText(f"You have the latest version ({info.current}).")
            self.update_download_button.hide()

    def download_update(self) -> None:
        info = self.ctx.update_info
        desktop.open_url(info.url if info is not None else RELEASES_URL)
        self.update_state.setText(UPDATE_STEPS)

    def setup_again(self) -> None:
        if not self.confirm(self, "Set up again?",
                            "This opens the setup steps. You'll need the WeatherPi's USB "
                            "cable. Your WeatherPi keeps recording meanwhile."):
            return
        if self.timer is not None:
            self.timer.stop()
        self.ctx.reset_session()
        self.finished.emit(WELCOME)

    def set_up_wifi(self) -> None:
        """On the USB cable: straight to "Check the Pi", which finds this PC's keys and
        resumes setup at the WiFi step (no confirm: the button says what it does)."""
        if self.timer is not None:
            self.timer.stop()
        self.ctx.reset_session()
        self.finished.emit(TESTER)

    def _problem_action(self, check: CheckResult) -> None:
        """A button on the offline list. Most fixes are "look again"."""
        a = check.action
        if a in (Action.INSTALL_TAILSCALE, Action.OPEN_URL):
            desktop.open_url(check.data.get("url") or "https://tailscale.com/download")
        elif a == Action.OPEN_TAILSCALE_APP and check.data.get("path"):
            desktop.open_path(check.data["path"])
        elif a == Action.RECOVER:
            self.set_up_wifi()  # "Check the Pi" offers the recovery file over the cable
        else:
            self.refresh()

    def _problem_help(self, check: CheckResult) -> HelpDialog | None:
        mon = self.monitor
        if mon is None:
            return None
        checks = self.problems.checks
        dlg = HelpDialog(lambda text: mon.ai_help_pack(text, checks + mon.host_checks()),
                         check.message_for_owner, self)
        dlg.setModal(True)
        dlg.show()
        return dlg

    # ---------------------------------------------------------------- lifecycle

    def on_enter(self) -> None:
        if self.monitor is None:
            return
        self.refresh()
        self.check_station_update()
        if self.timer is not None:
            self.timer.start()
        if self.current_page == "wifi":
            self.wifi_page.panel.reload()

    def hideEvent(self, e) -> None:
        if self.timer is not None:
            self.timer.stop()
        super().hideEvent(e)

    def showEvent(self, e) -> None:
        # Minimising the window hides the section (timer stopped above) and restoring shows it
        # again without on_enter, so pick the refresh back up here or the screen stays frozen.
        super().showEvent(e)
        if self.monitor is not None and self.timer is not None and not self.timer.isActive():
            self.refresh()
            self.timer.start()

    # ---------------------------------------------------------------- loading

    def refresh(self) -> None:
        if self.monitor is None or self._loading:
            return
        self._loading = True
        self.refresh_button.setEnabled(False)
        run_task(lambda _t: self._load(), self._show, on_error=self._load_failed, owner=self)

    def _load(self) -> HomeData:
        mon = self.monitor
        assert mon is not None
        data = HomeData(mon.refresh())
        if not data.status.online:
            return data
        try:
            data.settings = mon.settings()
            if data.settings is None:
                data.unsupported.add("settings")
        except AgentError as exc:
            data.settings_error = str(exc)
        try:
            data.maintenance = mon.maintenance()
            if data.maintenance is None:
                data.unsupported.add("maintenance")
        except AgentError:
            pass
        return data

    def _load_failed(self, exc: BaseException) -> None:
        self._loading = False
        self.refresh_button.setEnabled(True)
        self.status_line.setText(f"Couldn't check the WeatherPi: {exc}")

    def _show(self, data: HomeData) -> None:
        self._loading = False
        self.refresh_button.setEnabled(True)
        self.data = data
        st = data.status
        now = datetime.now(UTC)
        v = self.values
        if st.online:
            self._clear_pending()  # it's running again: a new update starts with a new backup
            via = {"tailscale": "Tailscale", "usb": "the USB cable"}.get(st.via or "", st.via)
            alive = st.sensors is not None and st.sensors.logger.alive
            self.status_line.setText("Your WeatherPi is online and recording." if alive else
                                     "Your WeatherPi is online, but it hasn't recorded "
                                     "anything recently.")
            self.problems.hide()
            s = st.sensors
            if s is not None:
                t = s.temperature
                v["temp"].setText(f"{t.celsius:.1f} °C" if t.present and t.celsius is not None
                                  else "no sensor found")
                v["rain"].setText(f"{s.rain.mm_today:.1f} mm ({s.rain.tips_today} tips)")
                v["seen"].setText(_ago(s.logger.last_heartbeat, now) or "not yet")
            w = st.wifi
            v["wifi"].setText(f"{w.ssid} ({w.signal}%)" if w and w.ssid and w.signal is not None
                              else (w.ssid if w and w.ssid else "not connected"))
            v["link"].setText(via or "–")
            if st.info is not None:
                sw = f"{st.info.software_version}, " if st.info.software_version else ""
                v["software"].setText(f"{sw}image {st.info.image_version or '?'}, "
                                      f"agent {st.info.agent_version or '?'}")
        elif self.pending_update() is not None:  # shut down on purpose for its update (D33)
            self.status_line.setText("Your WeatherPi is shut down for its software update.")
            self.problems.hide()
            v["link"].setText("–")
        elif st.error == "updating":  # installing a network update (D35)
            self.status_line.setText("Your WeatherPi is installing a software update.")
            self.problems.set_checks(st.diagnosis)
            self.problems.show()
            v["link"].setText("–")
        else:
            self.status_line.setText("We can't reach your WeatherPi right now.")
            self.problems.set_checks(st.diagnosis)
            self.problems.setVisible(bool(st.diagnosis))
            for key in ("link",):
                v[key].setText("–")
        notice = usb_wifi_notice(st)
        self.usb_wifi_notice.setText(notice or "")
        self.usb_wifi_notice.setVisible(notice is not None)
        self.usb_wifi_button.setVisible(notice is not None)
        self._show_settings(data)
        self._show_maintenance(data)
        self._show_station_software()

    def _show_settings(self, data: HomeData) -> None:
        online = data.status.online
        st = data.settings
        if st is not None:
            self.interval.blockSignals(True)
            self.interval.clear()
            for c in st.record_interval_choices:
                self.interval.addItem(interval_text(c), c)
            idx = self.interval.findData(st.record_interval_s)
            if idx < 0:  # e.g. set by hand in config.yaml
                self.interval.addItem(interval_text(st.record_interval_s), st.record_interval_s)
                idx = self.interval.count() - 1
            self.interval.setCurrentIndex(idx)
            self.interval.blockSignals(False)
            if not self._saving:
                self._note("")
        elif "settings" in data.unsupported:
            self._note("This WeatherPi's software is too old to change this. "
                                      "Flash its SD card with the latest WeatherPi image to get "
                                      "it.")
        elif data.settings_error:
            self._note(f"Couldn't read the setting: {data.settings_error}")
        elif not online:
            self._note("You can change this when the WeatherPi is online.")
        ok = online and st is not None and not self._saving
        self.interval.setEnabled(ok)
        self.save_button.setEnabled(ok and self._interval_dirty())

    def _show_maintenance(self, data: HomeData) -> None:
        m = data.maintenance
        if m is None:
            self.maint_banner.hide()
            self.maint_button.setEnabled(False)
            if "maintenance" in data.unsupported:
                self.maint_state.setText("This WeatherPi's software doesn't have maintenance "
                                         "mode (its system files are always writable).")
            elif not data.status.online:
                self.maint_state.setText("")
            return
        self.maint_button.setEnabled(True)
        if m.maintenance:
            self.maint_state.setText("Maintenance mode is ON: the system files are writable."
                                     if not m.overlay_active else
                                     "Maintenance mode is ON from the next restart.")
            self.maint_button.setText("Turn off maintenance mode")
            self.maint_banner.setText("Maintenance mode is on. Turn it off when you're done "
                                      "(Settings, Maintenance mode).")
            self.maint_banner.show()
        else:
            self.maint_state.setText("Maintenance mode is off: the system files are read-only."
                                     if m.overlay_active else
                                     "Maintenance mode is off from the next restart.")
            self.maint_button.setText("Turn on maintenance mode")
            self.maint_banner.hide()

    def _note(self, text: str) -> None:
        self.measure_note.setText(text)
        self.measure_note.setVisible(bool(text))

    def _set_controls_enabled(self, on: bool) -> None:
        self.interval.setEnabled(on)
        self.save_button.setEnabled(on)
        self.maint_button.setEnabled(on)

    # ---------------------------------------------------------------- measurements

    def _interval_dirty(self) -> bool:
        st = self.data.settings if self.data else None
        return st is not None and self.interval.currentData() != st.record_interval_s

    def _interval_changed(self, _i: int) -> None:
        self.save_button.setEnabled(self.interval.isEnabled() and self._interval_dirty())

    def save_interval(self) -> None:
        seconds = self.interval.currentData()
        if self.monitor is None or seconds is None or self._saving:
            return
        mon = self.monitor
        self._saving = True
        self.save_button.setEnabled(False)
        self.interval.setEnabled(False)
        self._note("Saving...")
        run_task(lambda _t: mon.set_record_interval(int(seconds)), self._saved,
                 on_error=self._save_failed, owner=self)

    def _saved(self, st: StationSettings) -> None:
        self._saving = False
        if self.data is not None:
            self.data.settings = st
        self._note(f"Saved. The WeatherPi now saves a reading every "
                                  f"{interval_text(st.record_interval_s)}.")
        self.interval.setEnabled(True)
        self.save_button.setEnabled(self._interval_dirty())

    def _save_failed(self, exc: BaseException) -> None:
        self._saving = False
        self._note(f"Couldn't save the setting: {exc}")
        self.interval.setEnabled(True)
        self.save_button.setEnabled(self._interval_dirty())

    # ---------------------------------------------------------------- maintenance

    def toggle_maintenance(self) -> None:
        m = self.data.maintenance if self.data else None
        if self.monitor is None or m is None:
            return
        enable = not m.maintenance
        if enable:
            ok = self.confirm(self, "Turn on maintenance mode?",
                              "The WeatherPi will restart with writable system files, so it "
                              "can be updated or repaired. Remember to turn maintenance mode "
                              "off again afterwards.")
        else:
            ok = self.confirm(self, "Turn off maintenance mode?",
                              "The WeatherPi will restart with read-only system files again.")
        if not ok:
            return
        mon = self.monitor
        self.maint_button.setEnabled(False)
        self.maint_state.setText("Asking the WeatherPi...")
        run_task(lambda _t: mon.set_maintenance(enable), self._maintenance_set,
                 on_error=self._maintenance_failed, owner=self)

    def _maintenance_set(self, m: MaintenanceState) -> None:
        if self.data is not None:
            self.data.maintenance = m
        if m.rebooting:
            self.maint_state.setText("The WeatherPi is restarting. This takes about a minute; "
                                     "this page checks again by itself.")
            self.maint_button.setEnabled(False)
            QTimer.singleShot(AFTER_REBOOT_MS, self.refresh)
        elif self.data is not None:
            self._show_maintenance(self.data)

    def _maintenance_failed(self, exc: BaseException) -> None:
        self.maint_button.setEnabled(True)
        self.maint_state.setText(f"Couldn't change maintenance mode: {exc}")

    # ---------------------------------------------------------------- misc

    def _open_dashboard(self) -> None:
        url = self.profile.serve_url if self.profile else None
        if url:
            desktop.open_url(url)

