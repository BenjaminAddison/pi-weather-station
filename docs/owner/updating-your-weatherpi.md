# Updating your WeatherPi

This guide has three parts. Part 1 is done once. Part 2 is how every WeatherPi update works from
now on. Part 3 is only for when something goes wrong.

You'll need: the computer that has the WeatherPi Companion app, an SD card reader (a slot in the
computer or a cheap USB one; the WeatherPi's card is a *micro*SD card, so a reader for full-size
SD cards needs the small adapter), and about an hour, most of it waiting.

> For whoever sends this out (D33): replace the version numbers if they've moved on, and send the
> link, not the installer file. Before sending, the whole guide has been followed word for word
> on the test Pi (docs/updating-from-the-sd-card.md, dry-run cases 11–14). Check the screens it
> describes against the screenshots taken then.

## Before you start: which version do you have?

Please tell whoever sent you this guide which version of the app you have **before** you change
anything. There are two ways to find it:

- Open **WeatherPi Companion**. The version is written at the **bottom left** of the window, for
  example `Version 0.2.1`.
- Or, without opening the app: click **Start**, then **Settings** → **Apps** → **Installed apps**,
  and type `WeatherPi` in the search box. The version is shown under **WeatherPi Companion**.

If it already says `Version 0.3.0` or higher, skip Part 1.

## Part 1: install the new app (once)

Your current app can't install its own updates, so this one is done by hand. It installs over the
old app: your WeatherPi stays connected, and your settings and backups are kept.

1. **Close WeatherPi Companion** if it's open.
2. Open this link: <https://github.com/BenjaminAddison/pi-weather-station/releases/tag/v0.3.0>
3. Scroll down to **Assets** (click the word *Assets* if the list is folded away) and click
   **`WeatherPi-Companion-Setup-0.3.0.exe`**. Download only that file, and only from that page.
4. Your browser may warn you that the file "isn't commonly downloaded":
   - **Edge:** point at the download in the downloads list, click the **…** (three dots) next to
     it, choose **Keep**, then **Show more** → **Keep anyway**.
   - **Chrome:** in the downloads list, click **Keep** (or the arrow next to the warning, then
     **Keep**).
5. Open the downloaded file (it's in your **Downloads** folder): double-click
   `WeatherPi-Companion-Setup-0.3.0.exe`.
6. A **blue window** titled **"Windows protected your PC"** may appear. It says that Microsoft
   Defender SmartScreen prevented an unrecognised app from starting, and at first the only button
   is **Don't run**, at the bottom right. **Don't click it.** Instead:
   - click the underlined words **More info**, just under that text;
   - the window now shows `App: WeatherPi-Companion-Setup-0.3.0.exe` and
     `Publisher: Unknown publisher`. Check the App name is exactly that;
   - a second button, **Run anyway**, appears to the **left of Don't run**. Click **Run anyway**.

   This warning appears because the app isn't registered with Microsoft (that costs money). It's
   expected for this app, but only for this file from the link above.
7. Windows then asks **"Do you want to allow this app to make changes to your device?"**
   (it also says *Unknown publisher*). Click **Yes**. If your Windows account isn't an
   administrator, it asks for an administrator's password here.
8. In the installer, click **Next** / **Install** and then **Finish**. Leave the options as
   they are.
9. Open **WeatherPi Companion**. The bottom left should now say **`Version 0.3.0`**. On the home
   screen, check that your WeatherPi shows as online, and click **Open the dashboard** to check
   it opens.

If anything looks different from this, stop and tell whoever sent you this guide what you saw (a
photo of the screen with your phone is perfect).

## Part 2: update the WeatherPi

The WeatherPi must be **online** (the home screen says *Your WeatherPi is online*). When an update
is ready, the home screen shows **Update your station**. (It's also in **Settings** → *WeatherPi
software* → **Update the WeatherPi from its SD card...**)

1. Click **Update your station**, then **Download the update**.
2. Click **Back up and shut down**. The app copies all the readings to this computer and checks
   the copy, then shuts the WeatherPi down properly. This takes a few minutes. Leave the
   WeatherPi plugged in while it does this.
   - If it says **the backup didn't work**, it stops there. Nothing has been changed, the
     WeatherPi keeps running, and you shouldn't take its card out. Tell whoever sent you this.
3. When the app says it has shut down, **wait until the WeatherPi's green light has been off for
   10 seconds**, then unplug its power cable.
   - If you close the app from here on (or the computer restarts), just open it again: the home
     screen says the WeatherPi is shut down for its update and offers **Continue update**,
     which carries on from step 4 with the same backup. That's offered for 24 hours.
4. Gently pull the small memory card straight out of the WeatherPi's card slot.
5. Put the card in this computer's card reader. Windows may open a window or two, and it may say
   **"You need to format the disk in drive …"**: click **Cancel**. That's normal (Windows can't
   read the parts of the card that hold your readings). **Never format the card.**
6. The app finds the card by itself. Click **Put the update on the card**. It copies the update,
   checks it, and says **The update is on the card**.
7. **Remove the card safely:** open **File Explorer**, click **This PC**, right-click the card's
   drive (it's usually called **bootfs**) and choose **Eject**. When the drive disappears, take
   the card out.
8. Push the card back into the WeatherPi, the same way round as before, and plug its power back
   in.
9. **Wait about 15 minutes and don't unplug it.** It installs the update by itself and restarts
   once.
10. The home screen then shows the WeatherPi online again, and **Software** on the Overview shows
    the new version. That's it.

The WeatherPi also writes a short report on its card. You only need it if something went wrong or
if you're asked for it: shut the WeatherPi down (**Settings** → **Shut down the WeatherPi...**),
put the card in the computer, choose **Settings** → **Read the update report from the SD card...**,
click **Save as file...**, and send the file to whoever sent you this guide. Then eject the card
and put it back as in steps 7–8.

### Later updates: no card needed

Once your WeatherPi has software **2.1.0** or newer, later updates go over the internet (or the
USB cable), and you don't touch the WeatherPi at all:

1. When the home screen shows **Update your station**, click it, then **Download the update**.
2. The app says **Install the update over the network**. Click **Back up and install**. It backs
   up the readings and checks the backup (if that doesn't work, it stops and nothing changes),
   then sends the update. The WeatherPi checks it, installs it and restarts by itself.
3. **Leave the WeatherPi plugged in** for about 20 minutes. Meanwhile it doesn't answer, and the
   home screen says **Your WeatherPi is installing a software update**: don't unplug it, and
   don't take its card out. You can close the app; the WeatherPi carries on.
4. The app says **The update is installed** with the new version. If it says **The update didn't
   install**, the WeatherPi still has its previous software and works as before. If it says
   **The update didn't finish properly**, it has the new software but that didn't pass its
   checks, so it may not work properly. Either way, click **Save the log as a file...** and send
   the file to whoever looks after your WeatherPi.

The card route above still works (**Use the SD card instead**), and it's the one to use if the
WeatherPi is offline.

## Part 3: if something goes wrong

- **The backup didn't work (Part 2, step 2):** nothing was changed. Leave the WeatherPi running
  and tell whoever sent you this guide.
- **It isn't back online after 30 minutes:** unplug its power, wait 10 seconds and plug it back in
  once. If it's still not back after another 15 minutes, send the update report (see the end of
  Part 2).
- **Only if you're asked to: write a fresh copy of the WeatherPi software onto the card, then put
  your readings back.** Your readings are safe in the backup the app made in Part 2, step 2.
  1. Take the card out of the WeatherPi (unplug it first) and put it in this computer.
  2. In the app: **Settings** → **Set up again...** → **Yes** → **Flash a new SD card**, and
     follow the steps. This erases the card and writes the WeatherPi software to it.
  3. Put the card back in the WeatherPi and go through the setup steps the app shows (you'll need
     the WeatherPi's USB cable, as when it was first set up).
  4. When the home screen shows it online: **Settings** → **Backups** → **Restore a backup...**,
     choose the newest file (the app opens its backups folder), and click **Yes**. The app says
     **Restored** and how many readings came back.
  5. Check **Measurements** (how often it saves a reading): restoring brings back the readings,
     not this setting.
