#!/bin/bash
# WeatherPi update: the entry point of the update boot (D32, docs/updating-from-the-sd-card.md).
# Ships in every update folder (/boot/firmware/weatherpi-update/start.sh); not installed.
#
# Armed cmdline.txt ends with the plain form Raspberry Pi Imager uses for firstrun.sh:
#   systemd.run=/boot/firmware/weatherpi-update/start.sh systemd.run_success_action=reboot
#   systemd.run_failure_action=reboot systemd.unit=kernel-command-line.target
# First thing: put the normal cmdline.txt back from the backup, so whatever happens next (no
# update.sh, a failure, a power cut) the next start is a normal one. Then run update.sh.
#
# The copy-back is temp file -> sync -> rename -> sync: on the FAT boot partition a power cut
# then leaves the old (armed) or the restored file, never a truncated one. An armed file left
# behind just runs the update again.
#
# For tests: WEATHERPI_BOOT (default /boot/firmware); update.sh reads the same variable.
B="${WEATHERPI_BOOT:-/boot/firmware}"
backup="$B/cmdline.txt.weatherpi-backup"
tmp="$B/cmdline.txt.weatherpi-tmp"
if [ -s "$backup" ] && grep -q 'root=' "$backup" && ! grep -q 'systemd\.run=' "$backup" &&
    ! cmp -s "$backup" "$B/cmdline.txt"; then
    cp "$backup" "$tmp" && sync && mv -f "$tmp" "$B/cmdline.txt"
fi
sync
exec /bin/bash "$B/weatherpi-update/update.sh"
