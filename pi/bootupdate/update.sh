#!/bin/bash
# WeatherPi update from the SD card's boot partition (D32, docs/updating-from-the-sd-card.md).
#
# Ships inside the update folder (/boot/firmware/weatherpi-update/update.sh); not installed.
# Runs once, as root, in a boot armed by the Windows script or weatherpi-bootupdate: started
# by start.sh (systemd.run= in cmdline.txt), in kernel-command-line.target (no WeatherPi
# services, no network), without overlayroot= (an ordinary writable root, as in maintenance
# mode). systemd reboots when it exits, whatever the result.
#
# 1. Make sure the normal cmdline.txt is back. (start.sh has already done this before starting
#    us; this is the fallback, and it rebuilds the line if the backup is missing.) From here
#    on, a failure or a power cut ends in a normal start.
# 2. Log to /boot/firmware/weatherpi-update-log.txt, which the owner can email.
# 3. Check, back up the database, install (install.sh --no-restart), check the database is
#    unchanged, fix a UTC time zone if the update says so.
# 4. Diagnostics for the log: timedatectl, the first 3 timestamps, the spike query.
# The database is only ever opened read-only (sqlite3 -readonly).
#
# For tests: WEATHERPI_BOOT, WEATHERPI_UPDATE_ROOT (prefix for /opt /var /etc /data /sys),
# WEATHERPI_PROC_CMDLINE, WEATHERPI_UPDATE_GUARD_S (overall time limit, default 1500 s).
set -uo pipefail

BOOT="${WEATHERPI_BOOT:-/boot/firmware}"
R="${WEATHERPI_UPDATE_ROOT:-}"
U="$BOOT/weatherpi-update"
CMDLINE="$BOOT/cmdline.txt"
BACKUP="$BOOT/cmdline.txt.weatherpi-backup"
LOG="$BOOT/weatherpi-update-log.txt"
OVERLAY_ARG="overlayroot=tmpfs:recurse=0"
DB="$R/var/lib/weatherpi/db/weatherpi.db"
BACKUP_DIR="$R/var/backups/weatherpi"
LED="$R/sys/class/leds/ACT/trigger"
GUARD_S="${WEATHERPI_UPDATE_GUARD_S:-1500}"

# ---- 1. the normal cmdline.txt back, before anything else ----------------------------------
# Every write: temp file -> sync -> rename -> sync (a power cut can't truncate it on FAT).
put_cmdline() { # new content on stdin
    cat > "$CMDLINE.weatherpi-tmp" && sync && mv -f "$CMDLINE.weatherpi-tmp" "$CMDLINE" && sync
}
restore_how=""
if [ -s "$BACKUP" ] && grep -q 'root=' "$BACKUP" && ! grep -q 'systemd\.run=' "$BACKUP"; then
    if cmp -s "$BACKUP" "$CMDLINE"; then
        restore_how="put back from cmdline.txt.weatherpi-backup (by start.sh)"
    else
        put_cmdline < "$BACKUP" && restore_how="put back from cmdline.txt.weatherpi-backup"
    fi
fi
if [ -z "$restore_how" ] || grep -q 'systemd\.run=' "$CMDLINE"; then
    # No usable backup: the current line without the update's arguments, plus the overlay if
    # this Pi has the read-only root. Written only if it still looks like a kernel cmdline.
    line="$(head -n 1 "$CMDLINE" | tr -d '\r' | sed -e 's/^\xEF\xBB\xBF//' \
        -e 's/systemd\.run="[^"]*"//g' | tr ' \t' '\n\n' \
        | grep -v -E '^(systemd\.run[^ ]*|systemd\.unit=.*|overlayroot=.*)?$' | paste -sd ' ')"
    [ -e "$R/etc/overlayroot.conf" ] && line="$OVERLAY_ARG $line"
    case " $line " in
        *" root="*)
            printf '%s\n' "$line" | put_cmdline &&
                restore_how="rebuilt (no usable backup): $line" ||
                restore_how="NOT RESTORED: writing cmdline.txt failed" ;;
        *) restore_how="NOT RESTORED: no backup and the current line has no root=" ;;
    esac
fi
sync

# ---- logging -----------------------------------------------------------------------------
[ -f "$LOG" ] && mv -f "$LOG" "$BOOT/weatherpi-update-log.previous.txt"
log() { printf '%s\n' "$*" | tee -a "$LOG"; }
step() { printf '\n== %s ==\n' "$*" | tee -a "$LOG"; }
out() { "$@" 2>&1 | tee -a "$LOG"; return "${PIPESTATUS[0]}"; } # run; show and log the output

manifest() { sed -n "s/^$1=//p" "$U/manifest.env" 2>/dev/null | tr -d '\r' | head -n 1; }
VERSION="$(manifest WEATHERPI_UPDATE_VERSION)"
ID="$(manifest WEATHERPI_UPDATE_ID)"
TZ_IF_UTC="$(manifest WEATHERPI_UPDATE_TZ_IF_UTC)"
TEST_FAIL="$(manifest WEATHERPI_UPDATE_TEST_FAIL)" # dry-run packages only (make-update -TestFailAt)
set_state() {
    printf '%s %s %s\n' "$1" "${ID:-unknown}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$U/STATE"
    sync
}

FAILED=""
fail() {
    [ -n "$FAILED" ] || FAILED="$1"
    log "FAILED: $1"
}
ok() { [ -z "$FAILED" ]; }
test_fail() { [ "$TEST_FAIL" != "$1" ] || fail "test failure at '$1' (dry-run package)"; }

step "WeatherPi update ${VERSION:-?} (id ${ID:-?})"
log "started:     $(date -u '+%Y-%m-%d %H:%M:%S') UTC by the Pi's clock (may be off: no network now)"
log "cmdline.txt: $restore_how"
log "next start:  $(head -n 1 "$CMDLINE")"
log "this boot:   $(cat "${WEATHERPI_PROC_CMDLINE:-/proc/cmdline}" 2>/dev/null)"
set_state started
echo heartbeat > "$LED" 2>/dev/null || true # fast steady blinking while updating

# Never hang in this boot: after GUARD_S, log it and restart (cmdline.txt is already normal).
(
    trap 'kill "$sleeper" 2>/dev/null; exit 0' TERM # stopped at the end: take the sleep along
    sleep "$GUARD_S" &
    sleeper=$!
    wait "$sleeper"
    printf '\nRESULT: FAILED (took longer than %ss; restarting)\n' "$GUARD_S" >> "$LOG"
    sync
    systemctl --force reboot
) > /dev/null 2>&1 &
GUARD_PID=$!

db_fingerprint() {
    timeout 600 sqlite3 -readonly "$DB" \
        "PRAGMA quick_check;
         SELECT 'temperature_readings', count(*), max(id), max(timestamp) FROM temperature_readings;
         SELECT 'rain_events', count(*), max(id), max(timestamp) FROM rain_events;" 2>&1
}

# ---- 2. checks ---------------------------------------------------------------------------
step "1/6 Checks"
case "$restore_how" in NOT*) fail "cmdline.txt couldn't be put back" ;; esac
fstype="$(findmnt -n -o FSTYPE / 2>/dev/null)"
log "root filesystem: ${fstype:-?}"
[ "$fstype" = overlay ] && fail "the root is read-only (overlayroot) in this boot"
if mountpoint -q "$R/data"; then log "/data is mounted"; else fail "/data is not mounted"; fi
if [ -f "$DB" ]; then log "database: $DB"; else fail "no database at $DB"; fi
if touch "$R/opt/weatherpi/.update-write-test" 2>/dev/null; then
    rm -f "$R/opt/weatherpi/.update-write-test"
else
    fail "can't write to /opt/weatherpi"
fi
[ -n "$VERSION" ] && [ -n "$ID" ] || fail "manifest.env is missing or incomplete"
[ -z "$TEST_FAIL" ] || log "DRY-RUN PACKAGE: fails on purpose at '$TEST_FAIL'"
test_fail checks

step "2/6 Update files"
if ok; then
    if (cd "$U" && out sha256sum -c --quiet SHA256SUMS); then
        log "all files match SHA256SUMS"
    else
        fail "update files are damaged or missing"
    fi
fi

step "3/6 Database backup (read-only)"
before=""
if ok; then
    before="$(db_fingerprint)"
    log "$before"
    mkdir -p "$BACKUP_DIR"
    bk="$BACKUP_DIR/pre-update-$VERSION-$(date -u +%Y%m%d-%H%M%S).db"
    if out timeout 900 sqlite3 -readonly "$DB" ".backup '$bk'" && [ -s "$bk" ]; then
        log "backup: $bk"
    else
        fail "couldn't back up the database"
    fi
fi

step "4/6 Install"
if ok; then
    if out bash "$U/payload/pi/install.sh" --no-restart ${R:+--root "$R"}; then
        log "installed"
        test_fail install # after a real install: the hardest place to fail
    else
        fail "install.sh failed (the previous code is kept as /opt/weatherpi/weatherpi.prev)"
    fi
fi

step "5/6 Time zone"
tz_now="$(timeout 30 timedatectl show -p Timezone --value 2>/dev/null)"
if [ -z "$tz_now" ] && [ -L "$R/etc/localtime" ]; then
    # kernel-command-line.target has no D-Bus, and timedatectl set-timezone on Trixie leaves
    # /etc/timezone at Raspberry Pi OS's stock Europe/London while updating /etc/localtime.
    tz_link="$(readlink "$R/etc/localtime" 2>/dev/null)"
    case "$tz_link" in
        *zoneinfo/*) tz_now="${tz_link#*zoneinfo/}" ;;
    esac
fi
[ -n "$tz_now" ] || tz_now="$(cat "$R/etc/timezone" 2>/dev/null)"
log "time zone: ${tz_now:-unknown}"
case "$tz_now" in
    UTC | Etc/UTC | Etc/Universal | Universal | Zulu | Etc/Zulu)
        if ok && [ -n "$TZ_IF_UTC" ] && [ -e "$R/usr/share/zoneinfo/$TZ_IF_UTC" ]; then
            ln -sfn "/usr/share/zoneinfo/$TZ_IF_UTC" "$R/etc/localtime" &&
                printf '%s\n' "$TZ_IF_UTC" > "$R/etc/timezone" &&
                log "changed to $TZ_IF_UTC (it was $tz_now, so 'today' started at the wrong hour)" ||
                fail "couldn't set the time zone to $TZ_IF_UTC"
        else
            log "left as $tz_now"
        fi ;;
    *) log "left as it is" ;;
esac

step "6/6 Checks after the update"
if ok; then
    got="$(PYTHONPATH="$R/opt/weatherpi" timeout 300 python3 -c 'import weatherpi, weatherpi.logger, weatherpi.web.app, weatherpi.agent.app, weatherpi.bootupdate; print(weatherpi.__version__)' 2>&1)"
    log "installed code: $got"
    if [ "$got" != "$VERSION" ]; then
        fail "the installed code isn't version $VERSION"
        # Code that can't even be imported would leave a station that doesn't log at all:
        # put the previous code back (install.sh kept it). Units and scripts stay new.
        code="$R/opt/weatherpi/weatherpi"
        if [ -d "$code.prev" ] && { mv --exchange -T "$code.prev" "$code" 2>/dev/null ||
            { rm -rf "$code.failed" && mv "$code" "$code.failed" && mv "$code.prev" "$code"; }; }
        then
            sync
            got="$(PYTHONPATH="$R/opt/weatherpi" timeout 300 python3 -c 'import weatherpi, weatherpi.logger, weatherpi.web.app, weatherpi.agent.app; print(weatherpi.__version__)' 2>&1)"
            log "rolled the code back to the previous version: $got"
        else
            log "couldn't roll the code back (no weatherpi.prev, or moving it failed)"
        fi
    fi
    # what the station will use (the config is kept if it was edited on this Pi)
    for key in rain.mm_per_tip rain.bounce_time rain.glitch_filter; do
        log "$key: $(PYTHONPATH="$R/opt/weatherpi" WEATHERPI_ROOT="${R:-/}" timeout 60 \
            python3 -m weatherpi.config "$key" 2>&1 | tail -n 1)"
    done
    for unit in weatherpi-logger weatherpi-web weatherpi-agent weatherpi-bootupdate; do
        state="$(systemctl is-enabled "$unit.service" 2>&1)"
        log "$unit: $state"
        [ "$state" = enabled ] || fail "$unit.service isn't enabled"
    done
    test_fail verify
    after="$(db_fingerprint)"
    if [ "$after" = "$before" ]; then
        log "database unchanged"
    else
        log "$after"
        fail "the database fingerprint changed"
    fi
fi

# ---- 4. diagnostics (always) -------------------------------------------------------------
step "Diagnostics"
log "--- timedatectl"
out timeout 30 timedatectl || log "(no D-Bus in update boot; utc=$(date -u +%Y-%m-%dT%H:%M:%SZ), localtime=$(readlink "$R/etc/localtime" 2>/dev/null))"
log "--- first 3 temperature readings (id, timestamp, temp_c)"
out timeout 120 sqlite3 -readonly "$DB" \
    "SELECT id, timestamp, temp_c FROM temperature_readings ORDER BY id LIMIT 3"
log "--- last 3 temperature readings"
out timeout 120 sqlite3 -readonly "$DB" \
    "SELECT id, timestamp, temp_c FROM temperature_readings ORDER BY id DESC LIMIT 3"
log "--- possible 85 / -127 spikes from before 2.1.0 (find-temp-spikes.sql)"
spikes="$U/payload/pi/scripts/find-temp-spikes.sql"
if [ -f "$spikes" ]; then
    out timeout 900 sqlite3 -readonly -header -column "$DB" < "$spikes" || log "(query failed)"
    log "(end of spike list)"
fi
log "--- exact 85.0 / -127.0 rows"
out timeout 120 sqlite3 -readonly "$DB" \
    "SELECT temp_c, count(*) FROM temperature_readings WHERE temp_c IN (85.0, -127.0) GROUP BY temp_c"
log "--- this Pi"
log "model: $(tr -d '\0' < "$R/proc/device-tree/model" 2>/dev/null)"
log "image: $(cat "$R/etc/weatherpi/image-version" 2>/dev/null)"
out df -h "$R/" "$R/data" "$BOOT" 2>/dev/null || true

# ---- result ------------------------------------------------------------------------------
kill "$GUARD_PID" 2>/dev/null
if ok; then
    set_state done
    step "RESULT: OK"
    log "WeatherPi software $VERSION is installed."
else
    set_state failed
    step "RESULT: FAILED ($FAILED)"
    log "The WeatherPi starts normally. Please email this file to whoever sent you the update."
fi
log "finished: $(date -u '+%Y-%m-%d %H:%M:%S') UTC. Restarting normally now."
echo mmc0 > "$LED" 2>/dev/null || true
sync
ok
