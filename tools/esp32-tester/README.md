# ESP32-C6 fake sensors (bench tester)

Makes a DFRobot FireBeetle 2 ESP32-C6 pretend to be the WeatherPi's two sensors, so a Pi can be tested without the real board: a DS18B20 temperature sensor (a real 1-Wire slave, so `/sys/bus/w1/devices/28-*` appears) and a reed-switch rain gauge.

## Wiring (3.3 V logic, same as the Pi)

| ESP32-C6 | Pi header | Purpose |
|---|---|---|
| GPIO2 (silkscreen A1) | GPIO17, pin 11 | rain: pulled low 20 ms per tip (`width`), with contact bounce (`bounce`) |
| GPIO3 (silkscreen A2) | GPIO9, pin 21 | 1-Wire data |
| GND | GND, pin 6 | common ground (required) |
| (none) | 3V3, pin 1 -> 4.7k -> GPIO9 | 1-Wire pull-up, only if the board under test doesn't have one |

The FireBeetle 2 C6 labels its analog pins A1-A4 (GPIO2-GPIO5) and does not break out GPIO0; the board pinout is the reference. To use other pins, change `RAIN_PIN` / `OW_PIN` in `platformio.ini`. The ESP32 stays powered from USB; don't connect its 3V3 to the Pi's.

## Build and flash

Run from PowerShell (PlatformIO doesn't work from Git Bash):

```powershell
pio run
esptool --chip esp32c6 --port COM17 write-flash --flash-size 4MB 0x0 .pio\build\firebeetle2_c6\firmware.factory.bin
```

(`pio run -t upload` fails here: PlatformIO's bundled esptool is broken.)

## Console (USB serial, 115200)

`tip [n]`, `rain <mm/h>` (0 stops), `temp <C>`, `temp auto`, `temp 85` (DS18B20 power-on value, exercises D30), `temp off|on` (unplug/replug the sensor), `width <ms>`, `bounce <ms>`, `gap <ms>`, `status`, `help`.

The gauge is a MISOL tipping bucket (0.3537 mm per tip): its reed switch closes only while the magnet sweeps past as the bucket flips. No closure time is published for it, so the tester defaults to 20 ms with 1 ms of contact bounce (1-3 random flickers as the contacts close and again as they open). To check that the Pi counts every tip, send a known number of tips at each setting and compare with the dashboard:

```
bounce 0
width 10
tip 20
width 30
tip 20
width 300
tip 20
width 20
bounce 5
tip 20
gap 400
tip 20
```

Every run except the last should count exactly 20. `bounce 5` checks that bounce at either end doesn't add tips: flickers shorter than the Pi's `rain.glitch_filter` (5 ms) are ignored, and anything within `rain.bounce_time` of a counted tip is too. Pulses shorter than the glitch filter (`width 4`) are meant to be lost.

`gap` is the time from one tip's start to the next; it's kept at least `width + bounce + 20` ms so the switch opens in between. Tips closer together than the Pi's `rain.bounce_time` (0.5 s) are meant to be dropped, so `gap 400` should lose about half.
