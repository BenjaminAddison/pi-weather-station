# ESP32-C6 fake sensors (bench tester)

Makes a DFRobot FireBeetle 2 ESP32-C6 pretend to be the WeatherPi's two sensors, so a Pi can be tested without the real board: a DS18B20 temperature sensor (a real 1-Wire slave, so `/sys/bus/w1/devices/28-*` appears) and a reed-switch rain gauge.

## Wiring (3.3 V logic, same as the Pi)

| ESP32-C6 | Pi header | Purpose |
|---|---|---|
| GPIO0 (A0) | GPIO17, pin 11 | rain: pulled low 150 ms per tip |
| GPIO1 (A1) | GPIO9, pin 21 | 1-Wire data |
| GND | GND, pin 6 | common ground (required) |
| (none) | 3V3, pin 1 -> 4.7k -> GPIO9 | 1-Wire pull-up, only if the board under test doesn't have one |

Check the A0/A1 silkscreen on your board, or change `RAIN_PIN` / `OW_PIN` in `platformio.ini`. The ESP32 stays powered from USB; don't connect its 3V3 to the Pi's.

## Build and flash

Run from PowerShell (PlatformIO doesn't work from Git Bash):

```powershell
pio run
esptool --chip esp32c6 --port COM17 write-flash --flash-size 4MB 0x0 .pio\build\firebeetle2_c6\firmware.factory.bin
```

(`pio run -t upload` fails here: PlatformIO's bundled esptool is broken.)

## Console (USB serial, 115200)

`tip [n]`, `rain <mm/h>` (0 stops), `temp <C>`, `temp auto`, `temp 85` (DS18B20 power-on value, exercises D30), `temp off|on` (unplug/replug the sensor), `status`, `help`.
