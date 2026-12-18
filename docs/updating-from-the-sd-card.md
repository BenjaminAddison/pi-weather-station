# Updating the Pi software from the SD card (D32)

How a new version of the Pi software (`pi/`) reaches a WeatherPi that nobody else can reach over
the network: the owner's Companion app backs the station up, shuts it down, and puts the update on
its card in the owner's PC; the Pi installs it in a special boot of its own. Nothing is typed into
a file by hand and nothing is ever run against the owner's Pi from here. From app 0.3.0 (D33) the
app does it; the `.bat` package is the fallback.

**Status:** built and tested on a PC (scripts, the app's flow with fakes, all three arming
implementations, every failure path with stubs). **Not yet run on hardware.** Every package is dry-run on the test Pi Zero W with the
[checklist below](#dry-run-checklist-on-the-test-pi) before it goes to anyone.

## What the owner does

**In the app (0.3.0+, D33).** Owner instructions, including the one-off install of 0.3.0 and the
flasher fallback: [owner/updating-your-weatherpi.md](owner/updating-your-weatherpi.md).

1. The home screen shows **Update your station** when the WeatherPi's `software_version` is older
   than the newest `pi-v*` package (or it answers without one: older than 2.1.0). Offline: no
   update offered.
2. *Download the update* (`WeatherPi-update-<v>.zip` + `.sha256` from the highest published
   `pi-v*` release), or *Use a file on this PC...* (dry-run packages; flagged as TEST).
3. *Back up and shut down*: a backup over the network, verified (opened, integrity check, row
   counts against its manifest). **If it fails, the flow stops**: nothing changed, the WeatherPi
   keeps running. Then `POST /v1/system/shutdown`, and the app waits until the Pi stops answering;
   the owner unplugs it once the green light has been off for 10 s.
4. Card into the PC: the app finds it (a drive with `cmdline.txt` and a `config.txt` with
   `dtoverlay=w1-gpio,gpiopin=9`), copies `weatherpi-update/` to `weatherpi-update.new`, checks
   it on the card, renames it into place, then arms `cmdline.txt` with `host/cardupdate.py` (a
   verbatim copy of `pi/weatherpi/cardupdate.py`) and writes through `MoveFileEx`.
5. Eject, card back, power on, wait about 15 minutes. *Read the update report from the SD card*
   shows `weatherpi-update-log.txt` (works with the station offline), with *Prepare the update
   again* and *Undo*.
6. **If the update fails or the station won't boot:** re-flash with the app's flasher
   (Settings → Set up again → Flash a new SD card), set it up, then Settings → Backups →
   *Restore a backup...* with the backup from step 3.

**Fallback: the `.bat` package.** The package is `WeatherPi-update-<version>.zip`. The owner's
instructions are in it, in
[`tools/boot-update/How to update your WeatherPi.txt`](../tools/boot-update/How%20to%20update%20your%20WeatherPi.txt).
Its step 2 has the owner back up (app 0.3.0: Settings → Backups → *Back up now*) and then shut down (Settings → *Shut down the WeatherPi...*) first:

1. Extract the zip. Unplug the WeatherPi, take its card out, put it in the PC (click *Cancel* if
   Windows offers to format the other partitions).
2. Double-click **`Install WeatherPi update.bat`**. It finds the card, copies and checks the
   update, prepares `cmdline.txt`, and says "Done" in green, or explains in red that nothing was
   changed.
3. Safely eject (File Explorer → This PC → right-click → Eject), put the card back, power on and
   wait about 15 minutes. The ACT LED blinks steadily ("heartbeat") while the update runs.
4. To send the report: card back into the PC, run the same `.bat` again. It sees the update has
   run and copies `weatherpi-update-log.txt` to the Desktop, so it can be emailed.

`Undo WeatherPi update.bat` puts `cmdline.txt` back as it was (only when you ask them to).

## How it works

```
PC (owner)                          SD card, boot partition (FAT)          Pi
-------------------------------     ----------------------------------     ------------------------------
Install WeatherPi update.bat
 -> weatherpi-update-card.ps1
    finds the WeatherPi card        weatherpi-update/  (copied, checked)
    (cmdline.txt + config.txt       cmdline.txt.weatherpi-backup  (exact)
     with w1-gpio,gpiopin=9)        cmdline.txt  (its line edited; temp+rename)
                                                                           boot 1 (update boot):
                                                                             no overlayroot -> writable /
                                                                             systemd.run=start.sh: backup ->
                                                                               cmdline.txt (temp+rename)
                                                                             update.sh: check, back up DB,
                                                                               install, verify, write log
                                                                             reboot (success or failure)
                                    weatherpi-update-log.txt               boot 2: normal, new version
                                    weatherpi-update/STATE = done
```

### The edit to `cmdline.txt`

Done by `weatherpi-update-card.ps1` on Windows and by `python3 -m weatherpi.bootupdate arm` on the
Pi (later updates). Both follow the same rules and are tested against the same cases
(`pi/tests/data/cmdline_cases.json`; the PowerShell output must be byte-identical):

- The original file is saved **byte for byte** as `cmdline.txt.weatherpi-backup` (never
  overwritten while an update is armed, so arming twice keeps the true original).
- Only the **first line** counts (as for the firmware). A UTF-8 BOM and CRs are dropped.
  Arguments are split on whitespace, keeping `"quoted values"` whole.
- Removed: `overlayroot=…` and any old `systemd.run=`, `systemd.run_success_action=`,
  `systemd.run_failure_action=`, `systemd.unit=` (e.g. a leftover Imager `firstrun.sh`).
  Everything else is kept in order: `root=PARTUUID=…`, `console=`, `quiet`, the WiFi regdom, etc.
- Added **at the end of the line**, in the plain form Raspberry Pi Imager uses for its
  `firstrun.sh` (no quoting):

  ```
  systemd.run=/boot/firmware/weatherpi-update/start.sh systemd.run_success_action=reboot systemd.run_failure_action=reboot systemd.unit=kernel-command-line.target
  ```

  `start.sh` (in every package) puts the backup back first, then runs `update.sh`. The boot
  partition keeps Pi OS's stock `vfat defaults` mount, so files on it are executable, which is
  what Imager's `firstrun.sh` relies on too. (An earlier draft used a quoted
  `systemd.run="/bin/sh -c '…'"`; it was dropped before the dry run as the less proven form.)
- Written as **one line, LF, UTF-8 without BOM**, then read back and checked. A file without
  `root=` is refused and nothing is changed.

### Every write to `cmdline.txt`: temp file → rename → sync

A power cut (or a card pulled out of the PC) in the middle of an in-place overwrite can leave
`cmdline.txt` empty or cut short, and then the Pi doesn't boot. So nothing overwrites it in
place: the new content goes to `cmdline.txt.weatherpi-tmp`, is flushed, then renamed over
`cmdline.txt`, and that is flushed. FAT has no journal, so this isn't atomic the way it is on
ext4. The worst leftover is a stray `*.weatherpi-tmp`.

**On the Pi, the renamed file itself must be flushed.** Linux's vfat `rename` frees the old
file's clusters and moves the temp file onto `cmdline.txt`'s directory slot, but the slot's
first cluster and size are only written when the moved inode is written back, seconds later;
fsyncing the folder doesn't write them. The dry run found this (case 19a, 2026-12-18): power
pulled about a second after an update was armed left `cmdline.txt` and its backup pointing at
freed clusters. The firmware still booted from the stale data, then the boot-time fsck
(`fsck.repair=yes`) truncated both files to 0 bytes ("cluster chain length is 0 bytes",
`FSCK0000.REC`), so the *next* start would have failed. `write_atomic` therefore fsyncs the
renamed file (which writes its slot and the FAT) and the folder, then runs `sync`, before
returning, which shrinks the window from seconds to the rename itself.

| Writer | How |
|---|---|
| `weatherpi-update-card.ps1` (`Write-Durable`: `cmdline.txt`, the backup, `STATE`) | `WriteThrough` temp file, `Flush(true)`, `MoveFileEx(REPLACE_EXISTING \| WRITE_THROUGH)` (falls back to `File.Replace` if `Add-Type` is unavailable) |
| `weatherpi.bootupdate arm` (`cmdline.txt`, the backup, `STATE`) | `weatherpi.fsutil.write_atomic`: fsync temp, `os.replace`, fsync the renamed file and the folder, `sync` |
| `start.sh` (the copy-back) | `cp` to the temp file, `sync`, `mv -f`, `sync`; skipped if the backup is empty, has no `root=` or is already in place |
| `update.sh` (restore or rebuild) | same, via `put_cmdline`; skipped if `start.sh` already restored it |
| Maintenance mode (`agent/storage.py`, D14) | `weatherpi.fsutil.write_atomic` (it used to overwrite in place) |

The backup is written before `cmdline.txt` is armed, and the same way, so the copy-back never
reads a half-written backup.

### Findings that shaped it

- **PARTUUID.** Our image does **not** give each card a new PARTUUID on first boot: Raspberry Pi
  OS randomises the disk ID only in its first-boot root resize (the `resize` argument in
  `cmdline.txt`), and `image/build.sh` removes that argument (D14: firstboot grows p3 instead). So all our cards share the build's PARTUUID today. A
  ready-made `cmdline.txt` is still **not** shipped: editing the owner's own line in place is
  correct whatever it holds (a card from another build, a re-flash, a future image that does
  randomise).
- **Maintenance mode** (D14) makes the root writable by removing `overlayroot=` from
  `cmdline.txt` (one LF line; temp file, rename, sync) and rebooting; switching it off puts
  `overlayroot=tmpfs:recurse=0` back. The update boot does the same thing for one boot: it drops
  `overlayroot=` instead of writing "through" the overlay. Restoring the backup brings the overlay
  back (or leaves it off, if the Pi was in maintenance mode before; the app still shows that).
- **Restore first.** `start.sh`, the `systemd.run=` entry, copies the backup over
  `cmdline.txt` before `update.sh` even starts, and `update.sh` checks it again as its first step (rebuilding a
  normal line, with the overlay if `/etc/overlayroot.conf` exists, if the backup is missing). From
  that moment the next start is a normal one, whatever happens: a failed step, a hang (an overall
  25-minute guard reboots), a power cut. The only window where the card is still armed is between
  power-on and that first copy; a power cut there just runs the update again.
- **No services in the update boot.** `systemd.unit=kernel-command-line.target` boots only far
  enough for the mounts (`/boot/firmware`, `/data` and its bind mounts via `local-fs.target`), so
  the logger isn't writing to the database while it is backed up and checked.
- **Zip entry slashes.** Windows PowerShell 5.1's `ZipFile::CreateFromDirectory` (.NET Framework)
  writes zip entry names with backslashes (`WeatherPi update 2.1.0\files\…`). On Windows, Python's
  `zipfile` turns `\` into `/` when reading, so `open_package` and the PC tests passed, whereas on
  Linux `\` stays a literal character in the entry name and the Pi's `read_zip` refused every
  package (`found 0` `weatherpi-update` folders). `make-update.ps1` writes entries with `/`
  explicitly via `ZipArchive` (and resolves `-OutDir` before slicing relative paths), and both
  `open_package` and the package test reject any raw entry name (`orig_filename`) containing `\`.
- **Files on the root filesystem are staged, then committed.** `install.sh` used to write units,
  scripts and `/etc` files with `install` straight onto the target, which deletes the old file
  and creates a new one whose data ext4 writes back lazily. The dry run pulled the power during
  the install step (case 19b, 2026-12-18): every file it had written was 0 bytes afterwards,
  systemd read the empty units as masked, and the station came up with no logger, dashboard or
  agent (only SSH over Tailscale still worked). `put` now writes `DEST.weatherpi-new`, and
  `commit_files` syncs once, renames each into place and syncs again, like the code folder
  (staged, synced, `mv --exchange`). A cut leaves every file the old or the new version.
- **No D-Bus in the update boot.** `kernel-command-line.target` doesn't start `dbus` or
  `systemd-timedated`, so `timedatectl` fails there. And on Debian Trixie `timedatectl set-timezone`
  updates the `/etc/localtime` symlink without touching `/etc/timezone` (which keeps Raspberry Pi
  OS's stock `Europe/London`). `update.sh` therefore reads the `/etc/localtime` symlink target
  (`*/zoneinfo/<zone>`) before falling back to `/etc/timezone`, so a station claimed as `UTC` is
  still recognised and updated to `Africa/Johannesburg`.

### `update.sh` (runs as root in the update boot)

1. Put the normal `cmdline.txt` back (see above); rotate the previous log to
   `weatherpi-update-log.previous.txt`; write `STATE` = `started <id> <time>`; LED heartbeat.
2. **Checks:** the root is writable and not an overlay, `/data` is mounted, the database exists,
   `/opt/weatherpi` is writable, `manifest.env` is complete.
3. **Files:** `sha256sum -c SHA256SUMS` over the whole folder.
4. **Database:** fingerprint (`PRAGMA quick_check`, row counts, max id and timestamp per table)
   and a backup to `/var/backups/weatherpi/pre-update-<version>-<time>.db`, both with
   `sqlite3 -readonly`. The database is never opened for writing.
5. **Install:** `payload/pi/install.sh --no-restart` (enables units, reloads systemd, starts
   nothing). The code directory is swapped with `mv --exchange`, and the code it replaced is kept
   as `/opt/weatherpi/weatherpi.prev`.
6. **Time zone:** if it is UTC and the package sets `WEATHERPI_UPDATE_TZ_IF_UTC` (default
   `Africa/Johannesburg`), `/etc/localtime` and `/etc/timezone` are set to that.
7. **Verify:** the installed code imports and reports the package's version; the WeatherPi units
   and `weatherpi-bootupdate.service` are enabled; the database fingerprint is unchanged.
8. **Diagnostics, always** (also after a failure): `timedatectl`, the first and last 3
   temperature rows, `find-temp-spikes.sql`, the count of exact 85.0/−127.0 rows, model, image
   version, `df -h`.
9. `RESULT: OK` or `RESULT: FAILED (<first failed step>)`, `STATE` = `done`/`failed`, LED back
   to normal, exit. systemd reboots either way.

A step that fails skips the steps after it that change anything, but the diagnostics still run.

### Later updates: copy-only

2.1.0 installs `weatherpi-bootupdate.service` (oneshot, at every boot, before the WeatherPi
services, only if `/boot/firmware/weatherpi-update/update.sh` exists). If the folder's
`WEATHERPI_UPDATE_ID` isn't in its `STATE` yet, it arms `cmdline.txt` exactly as above
(`python3 -m weatherpi.bootupdate arm`, which checks `SHA256SUMS` first) and reboots. An update
that is `armed`, `started`, `done`, `failed` or `cancelled` is never armed again by the service,
so a bad update can't loop; a new folder (new id) can. From then on, copying the
`weatherpi-update` folder onto the card is enough (the `.bat` still works and is still the
easiest way, since it also checks the copy).

### Network updates (D35, agent 2.4.0, Pi software 2.1.0)

From 2.1.0 the station can also take an update **over the network** (USB or Tailscale):
`POST /v1/system/update` with the same `WeatherPi-update-<version>.zip` ([pi-agent-api.md
"Software updates over the network"](pi-agent-api.md)). The agent checks the package's
**signature** and every file in memory, writes the `weatherpi-update/` folder to the boot
partition (`weatherpi-update.new`, checked on disk, then renamed into place), arms `cmdline.txt`
with the same `bootupdate.arm` as above and reboots. Everything after that is this document's
boot update, unchanged: `start.sh` restores `cmdline.txt` first, `update.sh` writes the log and
`STATE`. A failed update starts the old software only if it failed **before** `install.sh`
swapped the code; after that (install, the step 6 checks) the new code stays and the previous
code is in `/opt/weatherpi/weatherpi.prev`. The one automatic rollback: if the new code can't be
imported, `update.sh` swaps `weatherpi.prev` back in (units and scripts stay new), so the
station reports its old version. `GET /v1/system/update` reads the
result and the log back, so nobody needs the card.

The station needs 2.1.0 (with agent 2.4.0 and a key in `update-signers`) **before** it can be
updated this way, so the 2.1.0 update itself goes by card. Card updates don't need a signature;
the network route always does. From app 0.3.0 the update dialog takes this route by itself when
the station can (D35 in architecture.md): verified backup, upload, then it follows the station
through its restarts and shows the result and the log. `tools/send-update.py` runs the same app
code from the dev PC, for the test Pi only.

### The signing key

One Ed25519 key signs every package's `manifest.env` (which carries the SHA-256 of
`SHA256SUMS`, which lists every other file). Its public half is in
`pi/weatherpi/agent/update-signers` and ships with the Pi software; with no key there, a station
refuses network updates (`409 updates_not_enabled`).

- **Create it once**, on the PC that builds releases, with a passphrase:
  `ssh-keygen -t ed25519 -C weatherpi-update -f "$env:USERPROFILE\.ssh\weatherpi-update-signing"`.
  Keep a copy of the private key and its passphrase somewhere safe and offline (a password
  manager). It never goes in git.
- **Trust it:** add one line to `pi/weatherpi/agent/update-signers`:
  `weatherpi-update namespaces="weatherpi-update" ` followed by the whole content of
  `weatherpi-update-signing.pub`. Commit it (it's a public key). It must be in the package that
  goes onto the client's card, or that station can only ever be updated by card.
- **Lost key:** stations still take card updates; a card update with a new key in
  `update-signers` re-enables network updates. **Leaked key:** someone would also need the
  station's API token (only on the owner's PC) and its network; still, send a card or network
  update with a new key and the old one removed. A signed network update can replace
  `update-signers` itself, so a planned key change doesn't need the card.

### Files

| File | Where it ends up |
|---|---|
| `pi/weatherpi/bootupdate.py` | arming rules + `arm` CLI (installed with the code) |
| `pi/scripts/weatherpi-bootupdate.sh`, `pi/systemd/weatherpi-bootupdate.service` | installed by `install.sh` |
| `pi/bootupdate/update.sh` | in each package (`weatherpi-update/update.sh`), not installed |
| `pi/bootupdate/start.sh` | in each package (`weatherpi-update/start.sh`): the update boot's entry point, run by `systemd.run=` |
| `pi/weatherpi/fsutil.py` | `write_atomic`, used for every boot-partition write on the Pi |
| `tools/boot-update/weatherpi-update-card.ps1`, `*.bat`, `How to update your WeatherPi.txt` | in each package, for the owner's PC |
| `tools/boot-update/make-update.ps1` | builds the package (dev only); signs it (D35) |
| `pi/weatherpi/agent/update.py`, `pi/weatherpi/agent/update-signers` | network updates and the trusted key (installed with the code, D35) |
| `tools/send-update.py` | sends a package over the network with this PC's app pairing (dev only, the test Pi) |

## Building a package

```powershell
powershell -ExecutionPolicy Bypass -File tools\boot-update\make-update.ps1
#   -> dist\WeatherPi-update-<version>.zip (+ .sha256)
#   -TzIfUtc ''                      leave a UTC time zone alone
#   -TestFailAt checks|install|verify  dry-run package that fails on purpose at that step
#   -SigningKey <path>               the signing key (default %USERPROFILE%\.ssh\weatherpi-update-signing)
#   -Unsigned                        don't sign (SD card only)
```

It signs `manifest.env` (through `ssh-agent` without prompting if the key is loaded with
`ssh-add`, otherwise asking for the key's passphrase) and checks the signature against
`pi/weatherpi/agent/update-signers`; without the key it warns and builds an **unsigned** package
that only installs from the card. Release packages must be signed.

The version is `pi/weatherpi/__init__.py`'s. The package holds the `pi/` files git tracks or
would add (not `pi/tests`), and refuses a text file with a CR. It warns if `pi/` has uncommitted
changes; build what you send from a commit. `manifest.env` holds the version, the update id (the
first 16 hex digits of the SHA-256 of `SHA256SUMS`' hash, the build time, `-TzIfUtc` and
`-TestFailAt`, so every build, including a dry-run package, has its own id), the full SHA-256 of `SHA256SUMS`
(`WEATHERPI_UPDATE_SUMS_SHA256`, D35), the build time and commit, and the time-zone setting.

## Releasing

Tag Pi software releases `pi-v<version>` (a `v*` tag starts the app's release workflow) and
attach `WeatherPi-update-<version>.zip` and its `.sha256` (never a `-TEST-` package). App 0.3.0
picks the highest published `pi-v*` release by tag (D33), but **never mark one as the latest
release**: the 0.2.x apps' update check (D29) and flasher read GitHub's `releases/latest`, so a
`pi-v*` "latest" hides app updates from them and stops their flasher. Use
`gh release create pi-v2.1.0 --draft --latest=false …` or untick "Set as the latest release".
Draft notes: [releases/pi-2.1.0.md](releases/pi-2.1.0.md).

## Reading the log

`weatherpi-update-log.txt` on the boot partition (and the `.bat` copies it to the Desktop):

- `cmdline.txt: put back from …` — the restore worked. `rebuilt (no usable backup)` or
  `NOT RESTORED` need a look.
- `== RESULT: OK ==` or `== RESULT: FAILED (<why>) ==` near the end.
- `--- timedatectl`: `Time zone` and `System clock synchronized` (it's `no` in the update boot,
  which has no network; the RTC-less clock is the saved one, D31).
- `--- first 3 temperature readings`: the timestamp format of the oldest rows (v1 wrote the same
  aware-UTC ISO format).
- `--- possible 85 / -127 spikes`: the rows D30's open question is waiting for. Empty means none.

## Dry-run checklist on the test Pi

On the test Pi Zero W only. **Never on the client's Pi.** Use the same image the client has
(2.0.0), claimed through the app like theirs, with WiFi and Tailscale set up, and let it log for
at least a few hours so there is data. SSH in (USB or Tailscale) for the checks.

### Before each case

```bash
# on the test Pi: stop writing, then fingerprint the data that must not change
sudo systemctl stop weatherpi-logger
sudo sqlite3 -readonly /var/lib/weatherpi/db/weatherpi.db \
  "PRAGMA quick_check;
   SELECT count(*), max(id), total(temp_c), max(timestamp) FROM temperature_readings;
   SELECT count(*), max(id), max(timestamp) FROM rain_events;" | tee ~/before.txt
cat /proc/cmdline
```

Write down the two `max(id)` values. Then start the logger again (`sudo systemctl start
weatherpi-logger`) and run the case. Where a case says *arm* or *the `.bat`*, use the app's flow
(owner guide Part 2) unless it says otherwise; it backs up and shuts down first, as the owner's
will.

### After each case: the pass criteria

Every case must end with **both**:

1. **The Pi boots normally:** the dashboard loads, the app's home screen connects,
   `cat /proc/cmdline` has `overlayroot=tmpfs:recurse=0` again (unless the case started in
   maintenance mode) and no `systemd.run`, and `findmnt /` shows `overlay`.
2. **The database is untouched:** the same query limited to the rows that existed before gives
   the same answer as `~/before.txt`:

   ```bash
   sudo sqlite3 -readonly /var/lib/weatherpi/db/weatherpi.db \
     "PRAGMA quick_check;
      SELECT count(*), max(id), total(temp_c), max(timestamp) FROM temperature_readings WHERE id <= <temp max id>;
      SELECT count(*), max(id), max(timestamp) FROM rain_events WHERE id <= <rain max id>;"
   ```

   (New rows written after the update are expected; they have higher ids.)

Also check on the card in the PC: `cmdline.txt` matches `cmdline.txt.weatherpi-backup` byte for
byte (`fc /b` in cmd), and read the log.

Once per package (2.1.0, D34): download the CSV from the dashboard and open it in Excel. The
header is `time,temp_c,rain_tip,timestamp_utc`, column A shows dates and times (right-aligned,
not text) matching the dashboard's local time, and `timestamp_utc` is 2 hours earlier for
Africa/Johannesburg (`timedatectl` must show that zone, not UTC).

### Cases

| # | Case | How | Expected |
|---|---|---|---|
| 1 | **Normal update, in the app** (also proves `systemd.run=…/start.sh` runs from the FAT partition, and `MoveFileEx` on a real FAT32 card) | Package from `make-update.ps1`, as a draft `pi-v*` release on a fork or picked with *Use a file on this PC...*; follow the owner guide Part 2 exactly. Before: the Overview shows **Update your station** (the 2.0.0 Pi reports no `software_version`). Then run it once more with the **`.bat` fallback** on a freshly flashed 2.0.0 card | Heartbeat LED, one extra reboot, `RESULT: OK`, `STATE` `done`, dashboard shows the Today row, `/opt/weatherpi/weatherpi.prev` exists, `systemctl is-enabled weatherpi-bootupdate` = `enabled`, `/var/backups/weatherpi/pre-update-2.1.0-*.db` exists. Afterwards the Overview shows `2.1.0` under Software and no *Update your station*; *Read the update report* shows `RESULT: OK` and saves it. (`.bat` run: running it again copies the log to the Desktop and says "updated already".) `journalctl -b -2` on the Pi ends with a clean power-off (the app's shutdown), not a cut. **If the Pi boots into the update but no log appears, or never reboots**, check `journalctl -b -1 -u kernel-command-line.service` |
| 2 | **Power pulled mid-update** | Three runs: pull the power (a) within 5 s of power-on, (b) about 30 s in (heartbeat LED on), (c) about 2–3 min in (during the install). Reflash or re-arm between runs as needed | (a) next start runs the update again, ends `OK`. (b), (c): next start is normal; `STATE` `started`; the `.bat` says "did not finish" and offers to prepare it again; `Y` → the re-run ends `OK`. In (c) check the code is either the old or the new one, never missing (`ls /opt/weatherpi/`), and that the Pi still boots if it's the old one |
| 3 | **CRLF `cmdline.txt`** | Before the `.bat`, convert it on the PC: `$f='E:\cmdline.txt'; [IO.File]::WriteAllText($f, ([IO.File]::ReadAllText($f) -replace "`n","`r`n"))`. First confirm the Pi still boots with it as it is (baseline), then run the `.bat`. Repeat with a BOM (`Set-Content -Encoding UTF8` in Windows PowerShell adds one) | The armed file is one LF line without BOM; the update runs and ends `OK`; the original CRLF/BOM file is restored byte for byte |
| 4 | **Script fails partway** | Three packages: `make-update.ps1 -TestFailAt checks`, `-TestFailAt install` (after the real install has run), `-TestFailAt verify` | `RESULT: FAILED (test failure at '<step>' …)`, `STATE` `failed`, the Pi starts normally (old code for `checks`, new code for `install`/`verify`). `weatherpi-bootupdate.service` (installed in the `install`/`verify` runs) does **not** re-arm it at the next boots. The normal package then installs over it, ending `OK` |
| 5 | **Extra args already in `cmdline.txt`** | Before the `.bat`, add to the line, in the middle and at the end: `dwc_otg.lpm_enable=0 quiet splash plymouth.ignore-serial-consoles` (boot once to confirm the Pi starts with them) | The extra args are kept, in order, in the update boot (the log's `this boot:` line) with the update args at the very end; the original line, extras included, is restored exactly; normal start. (A leftover Imager `systemd.run=/boot/firstrun.sh` would be dropped for the update boot but restored with the original, so it isn't a bootable baseline; the unit tests cover it) |
| 6 | Missing `update.sh` | After the `.bat`, delete `weatherpi-update\update.sh` from the card | `start.sh` restores `cmdline.txt`, its `exec` fails, systemd reboots: normal start, no log, no `cmdline.txt.weatherpi-tmp` left. The `.bat` refuses to arm a folder whose files don't match (`Copying to the card went wrong` / damaged) |
| 7 | Maintenance mode on | Turn maintenance on in the app, then update | Update `OK`; after it, `/proc/cmdline` still has no `overlayroot=` (maintenance still on); the app can switch it off as usual |
| 8 | Undo | `.bat`, then `Undo WeatherPi update.bat`, then boot | `cmdline.txt` identical to before, `STATE` `cancelled`, normal start, nothing installed; the bootupdate service (if present) leaves the `cancelled` id alone |
| 9 | Copy-only update (after 2.1.0) | Bump the version (e.g. `2.1.1-dryrun`), build, copy just the `weatherpi-update` folder onto the card in Explorer (no `.bat`), boot | `weatherpi-bootupdate.service` arms it and reboots by itself; ends `OK`; one boot later it is not armed again |
| 10 | Maintenance mode toggle (its `cmdline.txt` write is now temp file → rename) | After case 1: switch maintenance on in the app, then off; once more pulling the power right after clicking | Each switch reboots into the right mode (`findmnt /`); `cmdline.txt` is one complete LF line every time; no `*.weatherpi-tmp` left on the card |
| 11 | **The client's way, end to end** (last, with the exact package that will be sent) | Get the package **through the real delivery route**: the app's *Download the update* from the published `pi-v*` release (after case 12 put 0.3.0 on this account), not a copy from the dev PC, and never an email attachment (Gmail blocks `.bat` files even inside a zip). Use **a Windows account with no dev tools**: a new standard (non-admin) local user with no Python, Git or VS Code on its PATH, the default execution policy, SmartScreen and Defender on. Put the card in **a cheap USB SD reader**, not a built-in slot. Follow [the owner guide](owner/updating-your-weatherpi.md) Part 2 word for word | Same as case 1. Note every prompt Windows shows (SmartScreen and "Run anyway", offers to format the other partitions, the reader's drive letter) and fix the instructions wherever what you saw differs from what they say. Safe eject works through the reader. Take screenshots for the instructions |
| 12 | **App upgrade, as the client does it** | On the clean Windows account from case 11: install **0.2.1**, set up the test Pi with it, change the reading interval, make a backup. Then follow the owner guide Part 1 (the release link, the browser warning, SmartScreen *More info → Run anyway*, UAC) to install 0.3.0 over it. Repeat from **0.2.2** | Bottom left `Version 0.3.0`; Installed apps shows 0.3.0 once (not two entries). The station is **still paired** (home screen online without the setup steps), the reading interval is unchanged, the backups from before are still in Settings → Backups → *Restore a backup...*'s folder, and **Open the dashboard** opens it. The screens match Part 1 word for word; fix the guide where they don't |
| 13 | **Backup fails: the flow stops** | Start the app flow, then cut the PC off from the Pi before *Back up and shut down* (unplug the USB cable and switch Tailscale off on the PC). (A backup that downloads but fails its check can't be made on demand on a real Pi; the unit tests cover it) | "The backup didn't work, so we've stopped here"; no shutdown request in the Pi's journal; the Pi keeps logging; the card is untouched (nothing new on the boot partition). With the network back, *Back up and shut down* works |
| 14 | **Shut down** | Settings → *Shut down the WeatherPi...*; and the shutdown inside the update flow (case 1). Once more in the flow: after it says shut down, **close the app**, reopen it | Reopened: "Your WeatherPi is shut down for its software update" and **Continue update**, which starts at the card step without a second backup; after the update, once the Pi is online, the button is back to normal. Both ways: the app says it has shut down within about 30 s; the green light goes out and stays out; the next boot's `journalctl -b -1` ends with `Reached target System Power Off` and the next boot has no fsck repair messages for `/data` |
| 15 | **Fallback: re-flash and restore** | After a failed update (a `-TestFailAt checks` package will do) or with the card made unbootable on purpose (rename `kernel.img` and the `kernel*.img` files on the boot partition), follow the owner guide Part 3: Set up again → Flash a new SD card → setup → Settings → Backups → *Restore a backup...* with the backup from the update flow | Restore says how many readings came back; the counts match that backup's manifest and the fingerprint in `~/before.txt` (rows up to the two `max(id)` values); the dashboard shows the old history; the reading interval needs setting again (only the database is restored) |

**Network updates (D35).** These need the test Pi on 2.1.0 first (case 1, with a key in
`update-signers`), then packages built with a higher version (set `__version__` to `2.1.1` on a
scratch branch; a non-numeric version like `2.1.1-dryrun` skips the older-version check) and
sent with
`.venv\Scripts\python.exe tools\send-update.py dist\WeatherPi-update-2.1.1.zip` from the PC that
set the test Pi up. The same pass criteria apply.

| # | Case | How | Expected |
|---|---|---|---|
| 16 | **Normal network update, over Tailscale** (USB unplugged, the Pi on its PSU) | `send-update.py` with a signed 2.1.1 package | Backup made and checked first; `202`; the Pi reboots, LED blinks fast, reboots again; the tool sees `software_version` `2.1.1` and prints `result OK` and the log. On the card afterwards: `cmdline.txt` = the backup byte for byte, `STATE` `done`, no `weatherpi-update.new`/`.old`, no `*.weatherpi-tmp` |
| 17 | **Refused packages** (nothing may change) | Send: an `-Unsigned` package; one signed with a different throwaway key; a signed package with a file edited inside the zip afterwards; an older version (build one with `__version__` `2.0.9`); then the good one twice in a row | `403 bad_signature`, `403 bad_signature`, `400 bad_package`, `409 older_version`; the second good send gets `409 update_pending` (the first is armed). After each refusal: `cat /proc/cmdline` unchanged after a reboot, no new folder on the boot partition, the Pi keeps logging |
| 18 | **Over the USB cable** | As 16 with Tailscale off on the PC and the cable in | Same as 16; the tool reconnects over USB afterwards |
| 19 | **Power pulled during a network update** | As 16; pull the power (a) right after `202`, before the reboot (within ~2 s), (b) during the update boot (heartbeat LED) | (a) next start runs the update (it's armed), ends `OK`. (b) as case 2 (b): normal start, `STATE` `started`; `GET /v1/system/update` shows it; sending the same package again is refused as pending only if still armed, otherwise accepted and ends `OK` |

**The app's network route (D35, app 0.3.0).** On the test Pi at 2.1.1 (case 16), with a
signed 2.1.2 package (published as a draft `pi-v2.1.2` release, or chosen with *Use a file on
this PC...*).

| # | Case | How | Expected |
|---|---|---|---|
| 20 | **The owner's way** | Home → **Update your station** → *Download the update* → *Back up and install*; watch the dialog to the end | The dialog chose *Install the update over the network* by itself; backup made and checked; "Sending...", "restarting...", "installing... (N min so far)", "starting up again..."; then **The update is installed** with 2.1.2. Overview: Software 2.1.2. The SD card was never mentioned |
| 21 | **Closed mid-install** | As 20; close the app during "installing", reopen it within 2 min; refresh a few times until the Pi is back | While it's down the home screen says **"Your WeatherPi is installing a software update"** with the leave-it-plugged-in message, and **no** "unplug it / use the USB cable" message. Once it's back: online, Software 2.1.2, the message gone |
| 22 | **Failure and refusal in the app** | (a) a signed `-TestFailAt install` package; (b) an `-Unsigned` package with *Use a file on this PC...*; (c) the same version again right after it was refused as pending (send twice quickly with `send-update.py`, then the app) | (a) **The update didn't install**, the log is shown and saves to a file; the Pi is online on its old version. (b) the dialog goes straight to the card route (*Back up and shut down*). (c) "An update is already about to be installed...", nothing changed |
| 23 | **Connection lost while sending** | As 20, but switch WiFi off at the Pi's router for 30 s right when "Sending..." shows (or pull the USB cable when sending over USB) | Either the dialog follows the install anyway and ends **installed** (it had arrived), or **The update didn't reach the WeatherPi** with *Try again*, which works without a second backup. Never a station left armed without the app saying so |

Case 11 is the gate, after 12–23: the package goes to the client only after it passes, delivered
by the same route and used on the same kind of setup as theirs. For this round "the same route"
is the app: the client first installs 0.3.0 by hand (case 12), then updates from the app. Record the outcome of each run (date,
package id, result, the two checks) in the PR or issue that sends the update.
