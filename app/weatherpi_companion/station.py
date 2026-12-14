"""Home-screen helpers: connect to a set-up station (Tailscale first, USB fallback; D23),
fetch its status, explain why it's offline, and build the AI help pack.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import aihelp, backups
from .agent_client import (
    USB_BASE_URL,
    AgentClient,
    AgentError,
    AgentInfo,
    MaintenanceState,
    RestoreResult,
    SensorsLive,
    StationSettings,
    UpdateStatus,
    WifiStatus,
    parse_time,
)
from .checks import Action, CheckResult
from .flows import HostEnv, SavedNetworks
from .host import tailscale as host_ts
from .host import usb as host_usb
from .secrets import StationProfile, StationSecrets, StationStore

PROBE_TIMEOUT = 4.0
#: how often the home screen may try to start Tailscale on this PC (seconds)
TAILSCALE_START_EVERY = 120.0
#: how long to wait for the WeatherPi to stop answering after "shut down"
SHUTDOWN_WAIT_S = 90.0
#: after sending an update over the network (D35): how long it may take to restart, install
#: (about 15 minutes on a Pi Zero W), restart again and answer
UPDATE_WAIT_S = 40 * 60.0
#: how often to look for it meanwhile
UPDATE_POLL_S = 15.0
UPDATING_MESSAGE = (
    "The WeatherPi is installing a software update and restarting. Leave it plugged in: "
    "don't unplug it or take its card out. It's back in about 20 minutes.")

log = logging.getLogger(__name__)


@dataclass
class Connection:
    client: AgentClient
    via: str  # "tailscale" | "usb"
    info: AgentInfo


@dataclass
class UpdateOutcome:
    """How a network update ended, as far as the app could tell (D35).

    ``state``: "done" (installed: ``software_version`` is the new one), "failed" (it
    didn't finish; ``result`` and ``log`` say why. ``software_version`` tells whether the old
    software still runs, or the new code stayed in place after failing its checks: there is no
    rollback yet), "cancelled"
    (the station skipped it), "not_received" (it answers, and the update never reached it:
    nothing changed), "timeout" (not back, or not finished, within UPDATE_WAIT_S),
    "stopped" (the owner closed the window; the station carries on by itself)."""

    state: str
    software_version: str = ""
    result: str | None = None
    log: str | None = None

    @property
    def ok(self) -> bool:
        return self.state == "done"


def update_outcome(status: UpdateStatus, update_id: str, version: str
                   ) -> UpdateOutcome | None:
    """The outcome once the station reports on *this* update (matched by id), else None
    (still to come: it hasn't restarted yet, or is installing)."""
    if (status.update_id != update_id
            or status.state not in ("done", "failed", "cancelled", "started")):
        return None
    if status.state == "started":
        # Only the update boot writes "started", and it runs no network services: a station
        # that answers with it is back in a normal start, so the update stopped part way (its
        # time limit, or a power cut) and won't finish by itself.
        return UpdateOutcome("failed", status.software_version,
                             status.result or "FAILED (it stopped part way: perhaps the "
                             "power went off)", status.log)
    if status.state == "done" and status.software_version != version:
        # finished, but it isn't running the new version: count it as failed
        return UpdateOutcome("failed", status.software_version,
                             status.result or "finished but still on the old version",
                             status.log)
    return UpdateOutcome(status.state, status.software_version, status.result, status.log)


def _same_report(status: UpdateStatus, before: UpdateStatus | None) -> bool:
    """``status`` is still the finished report from before the send: a package that arrives is
    armed first (state "armed"), so an unchanged final report means it never arrived."""
    if before is None or before.state not in ("done", "failed", "cancelled"):
        return False
    key = ("state", "update_id", "version", "result", "log")
    return all(getattr(status, k) == getattr(before, k) for k in key)


@dataclass
class StationStatus:
    online: bool
    via: str | None = None
    info: AgentInfo | None = None
    sensors: SensorsLive | None = None
    wifi: WifiStatus | None = None
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    error: str | None = None
    #: filled when offline: what's wrong and what to do
    diagnosis: list[CheckResult] = field(default_factory=list)

    @property
    def last_heartbeat(self) -> datetime | None:
        return parse_time(self.sensors.logger.last_heartbeat) if self.sensors else None


def candidate_urls(profile: StationProfile) -> list[tuple[str, str]]:
    """(base_url, via) in the order to try: MagicDNS name, tailnet IP, then USB."""
    out: list[tuple[str, str]] = []
    for host in (profile.dns_name, profile.tailnet_ip):
        if host:
            url = f"http://{host.rstrip('.')}:8765"
            if (url, "tailscale") not in out:
                out.append((url, "tailscale"))
    out.append((USB_BASE_URL, "usb"))
    return out


def connect(
    profile: StationProfile,
    token: str | None,
    client_factory: Callable[[str, str | None, str], AgentClient],
    *,
    allow_usb: bool = True,
) -> Connection | None:
    """First agent that answers ``/v1/info`` with the right serial."""
    for url, via in candidate_urls(profile):
        if via == "usb" and not allow_usb:
            continue
        client = client_factory(url, token, via)
        try:
            info = client.info()
        except AgentError:
            client.close()
            continue
        if info.serial and profile.serial and info.serial != profile.serial:
            client.close()
            continue
        return Connection(client, info.via or via, info)
    return None


def diagnose_offline(
    profile: StationProfile,
    env: HostEnv,
    now: datetime | None = None,
) -> list[CheckResult]:
    """Work out why the station can't be reached and what the owner should do next."""
    now = now or datetime.now(UTC)
    out: list[CheckResult] = []
    ts = env.tailscale
    assert ts is not None
    try:
        usb = env.detect_usb()
    except Exception:  # noqa: BLE001
        usb = None
    plugged = usb is not None and usb.state not in (host_usb.UsbState.NOT_PLUGGED_IN,)
    if not ts.installed():
        out.append(CheckResult(False, "host_tailscale_missing", "Tailscale isn't installed on "
                               "this computer, so the app can't reach your WeatherPi from "
                               "here.", action=Action.INSTALL_TAILSCALE))
    else:
        try:
            st = ts.status()
        except host_ts.TailscaleError as exc:
            st = None
            out.append(CheckResult(False, "host_tailscale_not_running", "Tailscale isn't "
                                   "running on this computer. Start it from the Start menu.",
                                   str(exc), Action.OPEN_TAILSCALE_APP))
        if st is not None and not st.running:
            out.append(CheckResult(False, "host_tailscale_off", "Tailscale is off or signed out "
                                   "on this computer. Switch it on (Tailscale icon near the "
                                   "clock).", st.backend_state, Action.HOST_TAILSCALE_LOGIN))
        elif st is not None:
            peer = None
            for target in (profile.tailnet_ip, profile.dns_name):
                if target:
                    peer = host_ts.find_peer(st, target)
                    if peer:
                        break
            if peer is None:
                out.append(CheckResult(False, "pi_not_in_tailnet", "Your WeatherPi isn't in "
                                       "your Tailscale network any more. It may have been "
                                       "removed, or this computer is signed in to a different "
                                       "account. Plug in the USB cable to set Tailscale up "
                                       "again.", st.tailnet_name or "", Action.PLUG_IN))
            elif not peer.online:
                ago = _ago(peer.last_seen, now)
                out.append(CheckResult(False, "pi_offline", "Your WeatherPi is offline"
                                       + (f" (last seen {ago})" if ago else "")
                                       + ". Check it has power. If it has moved or its WiFi "
                                       "has changed, it needs the USB cable to get back onto "
                                       "WiFi.",
                                       peer.last_seen or "", Action.PLUG_IN,
                                       {"last_seen": peer.last_seen}))
            else:
                out.append(CheckResult(False, "agent_not_answering", "Your WeatherPi is online "
                                       "but its service isn't answering. Try again in a "
                                       "minute; if it keeps happening, restart it (unplug "
                                       "its power, wait 10 s, plug back in).", peer.dns_name,
                                       Action.RETRY))
    if plugged and usb is not None:
        if usb.connected:
            out.append(CheckResult(True, "usb_connected", "The WeatherPi is connected by USB "
                                   "cable. Click Refresh to connect to it."))
        else:
            out.append(CheckResult(False, f"usb_{usb.state.value}", "The WeatherPi seems to be "
                                   "plugged in by USB but isn't answering yet.", usb.detail,
                                   Action.WAIT))
    else:
        # the cable always works: no internet or Tailscale needed on either side (D23)
        out.append(CheckResult(False, "try_usb", TRY_USB_MESSAGE, action=Action.PLUG_IN))
    return out


#: shown whenever the station can't be reached and the cable isn't plugged in
TRY_USB_MESSAGE = (
    "Can't get it back online from here? Connect it to this computer with its USB cable: "
    "first unplug its power supply from the port marked PWR, then plug the cable into the "
    "port marked USB (the cable powers it). This app finds it over the cable in about a "
    "minute, even without internet, and you can then set up its WiFi.")


def _ago(iso: str | None, now: datetime) -> str | None:
    t = parse_time(iso)
    if t is None or t.year < 2000:
        return None
    s = int((now - t).total_seconds())
    if s < 120:
        return "just now"
    if s < 7200:
        return f"{s // 60} minutes ago"
    if s < 172800:
        return f"{s // 3600} hours ago"
    return f"{s // 86400} days ago"


class StationMonitor:
    """Keeps a connection to one station for the home screen. Call ``refresh()`` every
    30 s from a worker thread."""

    def __init__(self, store: StationStore, env: HostEnv | None = None) -> None:
        self.store = store
        self.env = env or HostEnv(app_data=store.app)
        self.conn: Connection | None = None
        self._secrets: StationSecrets | None = None
        #: saved WiFi networks (D28); never removes the one in use (it may carry the link)
        self.wifi = SavedNetworks(self._require_client, allow_forget_in_use=False)
        self._ts_tried_at: float | None = None
        #: the station's update report just before the last send_update (see wait_for_update)
        self._update_before: UpdateStatus | None = None
        #: last result of ensure_tailscale(), for tests and the log
        self.tailscale_start: str | None = None

    @property
    def profile(self) -> StationProfile:
        return self.store.load_profile() or StationProfile(serial=self.store.serial)

    @property
    def secrets(self) -> StationSecrets | None:
        if self._secrets is None:
            self._secrets = self.store.load_secrets()
        return self._secrets

    def known_secrets(self) -> list[str]:
        return self.secrets.known_values() if self.secrets else []

    def client(self, allow_usb: bool = True) -> AgentClient | None:
        """Current client, connecting (or reconnecting) if needed."""
        if self.conn is None:
            token = self.secrets.api_token if self.secrets else None
            self.conn = connect(self.profile, token, self.env.client_factory,
                                allow_usb=allow_usb)
        return self.conn.client if self.conn else None

    def drop(self) -> None:
        conn, self.conn = self.conn, None  # one read: another thread may drop it too
        if conn is not None:
            conn.client.close()

    def ensure_tailscale(self) -> str | None:
        """Start Tailscale on this PC if it didn't start by itself (it sometimes doesn't
        with Windows). Only when we aren't already talking to the Pi over Tailscale, and at
        most every TAILSCALE_START_EVERY seconds. None when it wasn't checked."""
        if self.conn is not None and self.conn.via != "usb":
            return None
        now = self.env.clock()
        if self._ts_tried_at is not None and now - self._ts_tried_at < TAILSCALE_START_EVERY:
            return None
        self._ts_tried_at = now
        try:
            result = self.env.ensure_tailscale()
        except Exception as exc:  # noqa: BLE001  # never let this break the home screen
            log.warning("couldn't start Tailscale on this computer: %s", exc)
            return None
        self.tailscale_start = result
        if result in ("started", "not_started"):
            log.info("Tailscale on this computer wasn't on; tried to start it: %s", result)
        if result == "started" and self.conn is not None:
            self.drop()  # on USB: reconnect, now preferring Tailscale
        return result

    def refresh(self) -> StationStatus:
        self.ensure_tailscale()
        for attempt in range(2):
            client = self.client()
            if client is None:
                break
            try:
                info = client.info()
                sensors = client.sensors_live()
                try:
                    wifi = client.wifi_status()
                except AgentError:
                    wifi = None
                via = info.via or (self.conn.via if self.conn else None)
                self._remember(info)
                sent = self.profile.update_sent_version
                if sent and info.software_version == sent:
                    self._clear_updating()  # back with the new version
                return StationStatus(True, via, info, sensors, wifi)
            except AgentError as exc:
                self.drop()
                if exc.status == 401:
                    return StationStatus(False, error="unauthorized", diagnosis=[CheckResult(
                        False, "token_rejected", "The WeatherPi doesn't recognise this "
                        "computer any more. Plug in the USB cable and use your recovery file "
                        "to reconnect.", str(exc), Action.RECOVER)])
                if attempt == 1:
                    break
        if self.updating():
            return StationStatus(False, error="updating", diagnosis=[CheckResult(
                False, "updating", UPDATING_MESSAGE)])
        return StationStatus(False, error="unreachable",
                             diagnosis=diagnose_offline(self.profile, self.env))

    def _remember(self, info: AgentInfo) -> None:
        prof = self.profile
        if (prof.image_version, prof.agent_version) != (info.image_version, info.agent_version):
            self.store.update_profile(image_version=info.image_version,
                                      agent_version=info.agent_version)

    # -- actions the home screen needs (all raise AgentError on failure)

    def backup_now(self, folder: Path | None = None,
                   progress: Callable[[int, int | None], None] | None = None
                   ) -> backups.BackupCheck:
        # its own connection, like send_update: a backup takes minutes on a Pi Zero, and the
        # home screen's refresh closes self.conn whenever one of its requests fails
        conn = self._own_connection()
        if conn is None:
            raise AgentError("unreachable", "The WeatherPi isn't reachable")
        try:
            check = backups.download_and_verify(conn.client,
                                                folder or self.env.app_data.backups_dir,
                                                self.profile.hostname, progress)
        finally:
            conn.client.close()
        if check.ok:
            self.store.update_profile(last_backup_at=check.manifest.get("created_at"))
        return check

    def restore(self, path: Path) -> RestoreResult:
        """Put a backup's readings back (``POST /v1/restore``) after checking the file here
        first: e.g. after re-flashing the card. Raises ``backups.RestoreRefused`` or
        AgentError. Only the database comes back; settings come from setup."""
        return backups.restore_backup(self._require_client(), path)

    def shutdown(self) -> None:
        """Ask the WeatherPi to shut down cleanly (``POST /v1/system/shutdown``; every agent
        version has it). It answers first, then powers off a few seconds later."""
        self._require_client().shutdown()

    def wait_until_off(self, timeout: float = SHUTDOWN_WAIT_S,
                       every: float = 3.0) -> bool:
        """After :meth:`shutdown`: True once the WeatherPi stops answering, False if it still
        answers after ``timeout`` seconds. Its network goes down a few seconds before the
        power does, so the owner is still told to wait for the green light to go out."""
        sleep = self.env.sleep or time.sleep
        end = self.env.clock() + timeout
        while True:
            sleep(every)
            client = self.conn.client if self.conn is not None else None
            if client is None:
                return True
            try:
                client.info()
            except AgentError:
                self.drop()
                return True
            if self.env.clock() >= end:
                return False

    # -- software updates over the network (D35)

    def update_status(self) -> UpdateStatus | None:
        """None when the WeatherPi's software can't take updates over the network (agent
        before 2.4.0: no such endpoint)."""
        try:
            return self._require_client().update_status()
        except AgentError as exc:
            if exc.status == 404:
                return None
            raise

    def _own_connection(self) -> Connection | None:
        """A connection of its own, not ``self.conn``: the home screen's refresh closes that
        one when a request fails, which would cut an upload off half way."""
        token = self.secrets.api_token if self.secrets else None
        return connect(self.profile, token, self.env.client_factory)

    def send_update(self, zip_path: Path, version: str) -> dict[str, Any]:
        """Upload the package (``POST /v1/system/update``). Raises AgentError when the station
        refuses it; then nothing was changed on it. On success it restarts by itself.
        ``status`` 0 means the answer was lost and it may have arrived (wait_for_update finds
        out), except code ``not_sent``: no connection could be opened, so nothing was sent."""
        conn = self._own_connection()
        if conn is None:
            raise AgentError("not_sent", "The WeatherPi isn't reachable, so the update wasn't "
                             "sent. Nothing was changed.")
        try:
            try:
                self._update_before = conn.client.update_status()
            except AgentError:
                self._update_before = None
            result = conn.client.send_update(zip_path)
        except AgentError as exc:
            if exc.status == 0:  # cut off: it may have arrived; wait_for_update finds out
                self._mark_updating(version)
            raise
        finally:
            conn.client.close()
            self.drop()  # it restarts: the home screen reconnects afterwards
        self._mark_updating(version)
        return result

    def mark_updating(self, version: str) -> None:
        """The WeatherPi is about to install an update by itself (its SD card was just prepared,
        D33): the home screen says "installing, leave it plugged in" for UPDATE_WAIT_S instead
        of the offline checks, which suggest unplugging it."""
        self._mark_updating(version)

    def clear_updating(self) -> None:
        self._clear_updating()

    def _mark_updating(self, version: str) -> None:
        self.store.update_profile(update_sent_at=datetime.now(UTC).isoformat(timespec="seconds"),
                                  update_sent_version=version)

    def _clear_updating(self) -> None:
        if self.profile.update_sent_at is not None:
            self.store.update_profile(update_sent_at=None, update_sent_version=None)

    def updating(self, now: datetime | None = None) -> bool:
        """A network update was sent less than UPDATE_WAIT_S ago and hasn't been seen to
        finish: the WeatherPi may be installing it (and not answering), so don't send the
        owner to unplug it."""
        sent = parse_time(self.profile.update_sent_at)
        if sent is None:
            return False
        age = ((now or datetime.now(UTC)) - sent).total_seconds()
        return 0 <= age < UPDATE_WAIT_S

    def wait_for_update(self, update_id: str, version: str, *,
                        timeout: float = UPDATE_WAIT_S, every: float = UPDATE_POLL_S,
                        progress: Callable[[str, float], None] | None = None,
                        cancelled: Callable[[], bool] | None = None) -> UpdateOutcome:
        """After :meth:`send_update`: follow the station through its restarts until it
        reports on the update. ``progress(phase, elapsed)``: "restarting" (still answering
        before its restart), "installing" (not answering) or "checking" (answering again,
        not finished yet). Never raises for a station that doesn't answer."""
        sleep = self.env.sleep or time.sleep
        start = self.env.clock()
        conn: Connection | None = None
        before = self._update_before
        try:
            while True:
                elapsed = self.env.clock() - start
                if cancelled is not None and cancelled():
                    return UpdateOutcome("stopped")
                if elapsed >= timeout:
                    return UpdateOutcome("timeout")
                phase = "installing"
                try:
                    if conn is None:
                        conn = self._own_connection()
                    if conn is not None:
                        status = conn.client.update_status()
                        # the same package sent again (same id) after it had finished: the
                        # unchanged old report is not this send's outcome
                        stale = _same_report(status, before)
                        if not stale:
                            before = None  # it acted on this send: later reports are new
                        outcome = None if stale else update_outcome(status, update_id, version)
                        if outcome is not None:
                            self._remember(conn.client.info())
                            self._clear_updating()
                            return outcome
                        if (status.update_id != update_id or stale) and not status.receiving:
                            # it arms the update before it answers the upload, so its folder
                            # would be ours by now: the upload never arrived whole
                            self._clear_updating()
                            return UpdateOutcome("not_received", status.software_version)
                        phase = "restarting" if status.state == "armed" else "checking"
                    else:
                        before = None  # not answering: restarting for this send
                except AgentError as exc:
                    if conn is not None:
                        conn.client.close()
                        conn = None
                    before = None  # not answering: restarting for this send
                    if exc.status == 401:  # shouldn't happen: the token lives on /data
                        raise
                if progress is not None:
                    progress(phase, elapsed)
                sleep(every)
        finally:
            if conn is not None:
                conn.client.close()

    def _require_client(self) -> AgentClient:
        client = self.client()
        if client is None:
            raise AgentError("unreachable", "The WeatherPi isn't reachable")
        return client

    def settings(self) -> StationSettings | None:
        """None when the WeatherPi's software is too old for settings (agent < 2.2.0)."""
        try:
            return self._require_client().settings()
        except AgentError as exc:
            if exc.status == 404:
                return None
            raise

    def set_record_interval(self, seconds: int) -> StationSettings:
        return self._require_client().set_record_interval(seconds)

    def maintenance(self) -> MaintenanceState | None:
        """None when the WeatherPi has no read-only root (images before W8)."""
        try:
            return self._require_client().maintenance()
        except AgentError as exc:
            if exc.status == 404:
                return None
            raise

    @property
    def remote(self) -> bool:
        """True unless the current connection is the USB cable (then WiFi isn't the link)."""
        return self.conn is None or self.conn.via != "usb"

    def set_maintenance(self, enabled: bool) -> MaintenanceState:
        state = self._require_client().set_maintenance(enabled)
        if state.rebooting:
            self.drop()  # the Pi restarts; reconnect afterwards
        return state

    def backup_overdue(self, folder: Path | None = None, days: int = 7) -> bool:
        return backups.backup_overdue(folder or self.env.app_data.backups_dir, days)

    def host_checks(self) -> list[CheckResult]:
        """Host-side facts for the AI pack (driver, USB, host Tailscale)."""
        from .flows import SetupSession

        s = SetupSession(self.env)
        out = [s.driver_check()]
        try:
            det = self.env.detect_usb()
            out.append(CheckResult(det.connected, f"usb_{det.state.value}",
                                   "USB cable: " + det.state.value.replace("_", " "),
                                   det.detail, optional=True))
        except Exception as exc:  # noqa: BLE001
            out.append(CheckResult(False, "usb_check_failed", "USB check failed", str(exc),
                                   optional=True))
        out += s.check_host_tailscale()
        s.close()
        return out

    def ai_help_pack(self, owner_description: str = "",
                     host_checks: list[CheckResult] | None = None) -> str:
        diag: dict[str, Any] | None = None
        err = None
        client = self.client()
        if client is not None:
            try:
                diag = client.diagnostics()
            except AgentError as exc:
                err = exc.message or exc.code
        else:
            err = "not reachable over Tailscale or USB"
        prof = self.profile.to_json()
        prof.pop("ssh_host_key", None)
        return aihelp.build_help_pack(
            owner_description=owner_description,
            diagnostics=diag,
            diagnostics_error=err,
            host_checks=host_checks if host_checks is not None else self.host_checks(),
            station=prof,
            app_log_tail=self.env.app_data.log_tail(),
            known_secrets=self.known_secrets(),
        )
