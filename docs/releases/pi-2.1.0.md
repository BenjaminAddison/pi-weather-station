<!--
DRAFT release notes for Pi software 2.1.0. Don't publish until the dry-run checklist in
docs/updating-from-the-sd-card.md has passed on the test Pi.

Tag it as pi-v2.1.0, not v2.1.0: v* tags start the Companion app's release workflow, which
requires the tag to match the app's version. NEVER let it become the "latest" release: the
app's update check (D29) and its flasher both read releases/latest, so a pi-v* latest hides app
updates and stops flashing ("no image published"). Untick "Set as the latest release", or:
  gh release create pi-v2.1.0 --draft --latest=false --title "WeatherPi software 2.1.0" ...
Create the release by hand (draft first), attach
dist/WeatherPi-update-2.1.0.zip and its .sha256 from make-update.ps1, built from the tagged
commit (the build warns about uncommitted pi/ changes; its manifest records the commit).
-->

# WeatherPi software 2.1.0

## What's new

- **Today's lowest and highest temperature** on the dashboard, with the times they happened
  and the difference between them, for today in your local time:
  `Min 11.4 °C at 05:40 · Max 27.9 °C at 14:15 · Range 16.5 °C`.
- **Each day's highest and lowest** drawn on the temperature chart as dashed lines, with their
  values written on them.
- **Daily summary download**: one row per day (date, min, max, range) next to the usual CSV
  download, for the same range as the chart.
- **A notice when the clock may be off**: the WeatherPi has no clock battery, so after a power cut
  its clock can be behind until it gets back online. The dashboard now says so while that's the
  case.
- **Fewer false readings**: the temperature sensor sometimes reports 85 °C or −127 °C (or an
  all-zero read) when it isn't really reading. Those values are now thrown away instead of being
  averaged into the saved temperature, and they're left out of the chart and the daily figures.
- **More accurate rain totals and power-cut safety**: each tip of the rain bucket is now counted
  at its measured **0.3537 mm** (and short reed-switch pulses are no longer dropped), every
  recorded tip is flushed straight to storage so a sudden power cut can't lose it, and timestamps
  recorded right after a power cut are adjusted once the clock gets the right time again.
- **No more SD card for later updates**: once this update is in, the WeatherPi can install the
  next ones over the internet, started from **WeatherPi Companion 0.3.0** (the SD card stays as a
  backup route).

- **The CSV download shows your local time** in its first column, as `2026-12-14 13:08:01`,
  so Excel reads it as a date and time straight away. Before, it showed UTC time (2 hours
  behind in South Africa) in a form Excel couldn't use. Temperature and rain are still in
  columns B and C; the original UTC time is kept in the last column.

Your saved readings are kept.

## How to update

1. Install **WeatherPi Companion 0.3.0** first (from the `v0.3.0` release on this page).
2. Open **WeatherPi Companion** and click **Update your station** on the home screen: it
   downloads this update, backs up your readings and checks the backup, shuts the WeatherPi down
   safely, and puts the update on its memory card for you. It takes about 30 minutes, most of it
   waiting, and you'll need an SD card reader on your Windows PC for this one last card update.
   (Fallback without the app: extract `WeatherPi-update-2.1.0.zip` and follow
   **How to update your WeatherPi.txt** inside it.)

## Good to know

- Readings saved before this update may still include a few with one of those false sensor
  values averaged in; they can show up as an odd spike in the daily highest or lowest. The
  update's report lists any it finds.
- The update writes a short report on the SD card. Running the update script again afterwards
  puts it on your Desktop, so you can email it.

SHA-256 of the zip: see `WeatherPi-update-2.1.0.zip.sha256`.
