#!/bin/bash
# WeatherPi: start an update that was copied to the SD card's boot partition (D32).
# Run at boot by weatherpi-bootupdate.service (root). Installed from Pi software 2.1.0 on, so
# later updates only need the weatherpi-update/ folder copied onto the card.
#
# If /boot/firmware/weatherpi-update/ holds an update this Pi hasn't tried yet (its id isn't
# in weatherpi-update/STATE), arm cmdline.txt for one update boot (python3 -m
# weatherpi.bootupdate arm: checks the files, keeps cmdline.txt.weatherpi-backup) and reboot.
# An update that was armed, started, done or failed is never armed again by this service, so a
# bad update can't cause a reboot loop; copying a new folder (a new id) starts it again.
#
# For tests: WEATHERPI_BOOT (default /boot/firmware), WEATHERPI_BOOTUPDATE_NO_REBOOT=1.
set -euo pipefail

BOOT="${WEATHERPI_BOOT:-/boot/firmware}"
U="$BOOT/weatherpi-update"
log() { echo "bootupdate: $*"; }

if [ ! -f "$U/update.sh" ] || [ ! -f "$U/manifest.env" ]; then
    log "no update on the boot partition"
    exit 0
fi
id="$(sed -n 's/^WEATHERPI_UPDATE_ID=//p' "$U/manifest.env" | tr -d '\r' | head -n 1)"
if [ -z "$id" ]; then
    log "WARNING: $U/manifest.env has no WEATHERPI_UPDATE_ID; ignoring the folder"
    exit 0
fi
if [ -f "$U/STATE" ]; then
    read -r status state_id _ < "$U/STATE" || true
    if [ "${state_id:-}" = "$id" ]; then
        log "update $id is already ${status:-known} here; nothing to do"
        exit 0
    fi
fi

log "new update $id on the boot partition: arming it"
if ! python3 -m weatherpi.bootupdate arm --boot "$BOOT" --id "$id"; then
    log "WARNING: couldn't arm update $id (see above); starting normally"
    exit 0
fi
sync
if [ "${WEATHERPI_BOOTUPDATE_NO_REBOOT:-0}" = 1 ]; then
    log "armed (test mode: no reboot)"
else
    log "restarting into the update"
    systemctl --no-block reboot
fi
