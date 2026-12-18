# Changelog

The Pi software (`pi/`, version in `pi/weatherpi/__init__.py`) and the WeatherPi Companion app
(`app/`, version in `app/weatherpi_companion/__init__.py`) have their own version numbers.
Earlier history is in the git log and the decisions in [docs/architecture.md](docs/architecture.md).

## WeatherPi Companion 0.3.0 (unreleased: awaiting the dry run on the test Pi)

Installed once by hand over 0.2.1 or 0.2.2 (owner guide: docs/owner/updating-your-weatherpi.md).

### Added
- **Update the WeatherPi from its SD card** (D33): the home screen shows **Update your station**
  when the station's software is older than the newest `pi-v*` release (or doesn't report a
  version). The app downloads the update, **backs the station up and checks the backup** (and
  stops if that fails), **shuts it down cleanly**, finds its card in the PC, copies and checks
  the update, and prepares `cmdline.txt` (temp file, then rename with write-through). It also
  reads back the update report the WeatherPi writes on the card (save, copy, prepare again, undo).
- **Update the WeatherPi over the network** (D35): when the station has Pi software 2.1.0+ with
  an update key and the package is signed, the update dialog goes **Back up and install**: a
  verified backup, then the upload (over Tailscale or USB, on a connection of its own), then it
  follows the station through its restarts and shows *installed*, *didn't install* (with the
  update log to copy or save), *didn't reach it* (*Try again*, no second backup) or *not back
  yet*. No card, no unplugging. *Use the SD card instead* keeps D33's route; older stations
  and unsigned packages get it by themselves.
- While a network update installs (up to 40 min), the home screen says **"Your WeatherPi is
  installing a software update"** (leave it plugged in) instead of the offline checks that
  suggest unplugging it for the USB cable, also after the app is closed and reopened.
- **Settings → Shut down the WeatherPi...**, **Back up now** and **Restore a backup...** (the file
  is checked here before anything is sent; only the readings come back).
- The Overview shows the station's software version (agent 2.3.0 / Pi software 2.1.0 and newer).

### Changed
- The update check and the flasher pick releases **by tag**, the highest published `v*` (D33),
  instead of GitHub's "latest", which may be a `pi-v*` station update. Links to "the releases
  page" open the list, not `releases/latest`.
- When more than one WeatherPi has been set up on the PC, the home screen and *Open the dashboard*
  pick the most recently claimed one instead of sorting by serial number.
- `open_package` refuses update zips built with backslash entry names (matching the Linux station),
  and `apply_package` disarms `cmdline.txt` before replacing an already-armed update folder.
- The SD card update's steps ("Put the WeatherPi's SD card in this computer", the steps after
  writing the card, and the report hint) show as formatted lists instead of raw `<ol><li><b>`
  markup, and the wait is given the same way everywhere: "up to 20 minutes".

### Fixed
- The home screen kept refreshing every 30 s only until the window was minimised: after
  restoring it, "Rain today" and the other values stayed frozen until **Refresh** was clicked.
  It now refreshes straight away when the window comes back and keeps going.

## Pi software 2.1.0 (unreleased: awaiting the dry run on the test Pi)

### Added
- **Today's min, max and range** on the dashboard, e.g. `Min 11.4 °C at 05:40 · Max 27.9 °C at
  14:15 · Range 16.5 °C`, for the local calendar day in the station's time zone; "—" before the
  first reading of the day (D30).
- **Daily max and min lines** on the temperature chart: dashed, stepped per day, warm/cool
  colours, labelled with their values and in the legend; today's step matches the Today row (D30).
- **Daily-summary CSV** (`/api/daily.csv?range=`: `date,min_c,max_c,range_c`) next to the raw
  export (D30).
- **"Clock not set" notice** on the dashboard while the Pi hasn't synced its clock since it
  started (no RTC, D31).
- **Updates from the SD card** (D32): `weatherpi-bootupdate.service` installs an update copied
  onto the card's boot partition in one extra boot, so later updates are copy-only.
  `install.sh --no-restart`; the replaced code is kept as `/opt/weatherpi/weatherpi.prev`.
- Agent 2.3.0: `GET /v1/info` reports `software_version` (the Pi software version), so the app
  can offer updates (D33).
- **Updates over the network** (D35, agent 2.4.0): `POST /v1/system/update` takes the published
  update zip over USB or Tailscale, checks its signature (`ssh-keygen -Y verify` against
  `weatherpi/agent/update-signers`) and every file before writing anything, puts it on the boot
  partition, arms it and reboots into the usual boot update; `GET /v1/system/update` reports the
  result and the log. So after this card update, later ones don't need the SD card.
  `make-update.ps1` signs packages (`-SigningKey`); `tools/send-update.py` sends one from the dev
  PC with the app's own code; the app does it from its update dialog (0.3.0). The `202` comes
  only after the update is armed, and `GET` reports `receiving`, so a lost answer can be told
  apart from an upload that never arrived. Restore and maintenance mode answer `409` while an
  update is received or armed, an update waits for a running backup or restore, and a missing
  `ssh-keygen` gives `409 updates_not_enabled` instead of "bad signature".
- `scripts/find-temp-spikes.sql`: read-only query listing stored rows that look like an
  85 °C / −127 °C poll was averaged into them before 2.1.0.

### Changed
- **Rain gauge calibration and counting:** `rain.mm_per_tip` is now `0.3537` mm per tip (the
  Misol tipping bucket's measured volume, updated on already-installed stations by 2.1.0), and
  lgpio's hardware glitch filter (`5 ms`) is separated from the software reed-switch chatter
  window (`bounce_time = 0.5 s`) so valid closures aren't discarded.
- **Database durability and clock recovery:** SQLite uses `synchronous=FULL` so a power cut can't
  lose a committed rain tip, failed rain inserts are retried, and timestamps recorded after a
  power cut before the clock syncs are corrected once the clock jumps forward (via NTP or an
  offline time set from Companion).
- The logger drops DS18B20 error values (85.0 °C, −127.0 °C, all-zero scratchpad reads,
  out-of-range values, missing) **before** averaging; it used to average them in. The current
  reading, the chart and the daily figures leave stored exact 85.0/−127.0 rows out. The raw CSV
  export still has every stored row.
- **Dashboard responsiveness:** database queries run off the event loop in a 4-worker threadpool
  (capped for the Pi Zero's 512 MB RAM), CSV exports stream row by row, and cached "today"
  figures roll over cleanly at local midnight.
- **Boot-update safety:** `update.sh` swaps `/opt/weatherpi/weatherpi.prev` back in if newly
  installed code fails its import check, and reads `/etc/localtime`'s symlink target when
  `timedatectl` has no D-Bus in `kernel-command-line.target` (ignoring Trixie's stale
  `/etc/timezone`).
- **The CSV download opens in Excel in local time** (D34): columns are now
  `time,temp_c,rain_tip,timestamp_utc`. `time` is the station's local time as
  `2026-12-14 13:08:01`, which Excel reads as a date; before, the first column was the stored
  UTC value (`2026-12-14T11:08:01.402061+00:00`), 2 hours behind in South Africa and read by
  Excel as text. Temperature and rain stay in columns B and C; the UTC value is kept last.
- timesyncd saves the clock every 60 s explicitly (`SaveIntervalSec=60`, D31).
- No database schema change; all stored data is kept.
- The agent's command runner passes input to commands as exact UTF-8 bytes (no newline
  translation), so signed data reaches `ssh-keygen` unchanged; damaged update zips and damaged
  backup restores always return HTTP `400`, never `500`.
- An update counts as pending (`409 update_pending`) only while `cmdline.txt` is armed. A folder
  whose `STATE` still said `armed` after an update boot that ended before `update.sh` began (a
  power cut in its first second) used to block every later update, restore and maintenance
  change, and restarting didn't clear it.
- `cmdline.txt` (and the other boot-partition files) survive a power cut right after they're
  written: `write_atomic` now fsyncs the renamed file and runs `sync` before returning. Linux's
  FAT driver writes a renamed file's directory entry seconds late, so a power cut just after an
  update was armed (or maintenance mode switched) could leave `cmdline.txt` pointing at freed
  space; the boot-time disk check then emptied it, and the following start failed.
- A power cut in the middle of an update's install step no longer empties the systemd units,
  scripts and `/etc` files: `install.sh` stages each file as `*.weatherpi-new`, syncs, then
  renames them into place. Before, every unit was left 0 bytes (systemd treats that as masked:
  no logging, no dashboard, no agent to reach it).

### Known limits
- Rows stored before 2.1.0 with a sentinel averaged into them aren't exact 85/−127 values, so
  they still count in the min/max. `find-temp-spikes.sql` lists them (D30).
- After a power cut without internet, times are late by the outage's length until the clock
  syncs; the dashboard says so (D31).
