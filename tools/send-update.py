"""Dev tool: send a WeatherPi update over the network (D35) from this PC, exactly as the app does.

    .venv\\Scripts\\python.exe tools\\send-update.py dist\\WeatherPi-update-2.1.1.zip

Uses the Companion app's pairing on this PC (its app data folder and API token, so run it as
the Windows user that set the station up) and the app's own code: ``open_package`` (checks
every file and that the package is signed), ``StationMonitor.backup_now`` (a **verified
backup** first; stops if it fails), ``send_update`` and ``wait_for_update`` (follows the
WeatherPi through its restarts until it reports on this update), then prints the result and
the update log.

For the test Pi's dry run (docs/updating-from-the-sd-card.md, cases 16-23). Never point it at
the client's station: D32's rule stands (we don't reach into the client's Pi); the client's own
app does this from its update dialog.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from weatherpi_companion.agent_client import AgentError
from weatherpi_companion.flows import HostEnv
from weatherpi_companion.host.station_update import StationUpdateError, open_package
from weatherpi_companion.secrets import AppData
from weatherpi_companion.station import StationMonitor


def pick(app: AppData, serial: str | None):
    profiles = app.list_profiles()
    if serial:
        profiles = [p for p in profiles if p.serial == serial]
    done = [p for p in profiles if p.setup_complete] or profiles
    if not done:
        sys.exit("No WeatherPi is paired with this PC (check WEATHERPI_COMPANION_HOME).")
    return done[0]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("package", type=Path, help="WeatherPi-update-<version>.zip")
    ap.add_argument("--serial", help="which station (default: the set-up one)")
    ap.add_argument("--no-backup", action="store_true", help="skip the backup (dry runs only)")
    args = ap.parse_args(argv)

    try:
        pkg = open_package(args.package, Path(tempfile.mkdtemp(prefix="weatherpi-send-")))
    except StationUpdateError as exc:
        sys.exit(f"Not a usable package: {exc}")
    print(f"package {pkg.version} (id {pkg.update_id}), signed: {pkg.signed}")
    if not pkg.signed:
        sys.exit("Unsigned: SD card only. Build it with make-update.ps1 and the signing key.")

    app = AppData()
    mon = StationMonitor(app.station(pick(app, args.serial).serial), HostEnv(app_data=app))
    st = mon.update_status()
    if mon.conn is None:
        sys.exit("Can't reach the WeatherPi over Tailscale or USB.")
    print(f"station via {mon.conn.via}: software {st.software_version if st else 'unknown'}, "
          f"takes network updates: {bool(st and st.wireless)}")
    if st is None or not st.wireless:
        sys.exit("This WeatherPi can't take network updates (agent < 2.4.0 or no key).")

    if not args.no_backup:
        print("backing up and checking the backup ...")
        check = mon.backup_now()
        if not check.ok:
            sys.exit(f"Backup failed, stopping (nothing changed): {'; '.join(check.problems)}")
        print(f"  {check.path}: {check.summary}")

    print(f"sending {args.package.name} ...")
    try:
        print(f"accepted: {mon.send_update(pkg.zip_path, pkg.version)}")
    except AgentError as exc:
        if exc.status or exc.code == "not_sent":
            print(f"refused (nothing changed): {exc.code}: {exc.message}")
            return 1
        print(f"no answer to the upload ({exc}); finding out whether it arrived ...")

    outcome = mon.wait_for_update(
        pkg.update_id, pkg.version,
        progress=lambda phase, elapsed: print(f"  {int(elapsed) // 60:2d} min: {phase}",
                                              flush=True))
    print(f"outcome: {outcome.state}, software {outcome.software_version or '?'}, "
          f"result {outcome.result}")
    print("---- weatherpi-update-log.txt ----")
    print(outcome.log or "(none)")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
