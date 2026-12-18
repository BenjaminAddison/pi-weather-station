// Fake WeatherPi sensors on an ESP32-C6: a DS18B20 (1-Wire slave) and a reed-switch rain gauge.
// Control it over the USB serial port (115200): type "help".
#include <Arduino.h>
#include <math.h>
#include "soc/gpio_reg.h"
#include "esp_cpu.h"
#include "driver/gpio.h"

#ifndef RAIN_PIN
#define RAIN_PIN 2  // FireBeetle A1 -> Pi GPIO17 (header pin 11)
#endif
#ifndef OW_PIN
#define OW_PIN 3  // FireBeetle A2 -> Pi GPIO9 (header pin 21), 1-Wire data
#endif

static const float MM_PER_TIP = 0.3537f;  // same as pi config rain.mm_per_tip

// ---------- fast open-drain pin helpers (the 1-Wire timing is tens of microseconds) ----------
static uint32_t CYC_PER_US = 160;
static float measuredCycPerUs = 0;  // shown by "trace"
static inline uint32_t cyc() { return esp_cpu_get_cycle_count(); }
static inline uint32_t elapsedUs(uint32_t t0) { return (cyc() - t0) / CYC_PER_US; }
// Both lines are true open-drain outputs (the pad can only pull low): level 0 pulls the line
// low, level 1 releases it. The earlier version toggled the output enable with the level latch
// at 0, but pinMode(INPUT_PULLUP) left the latch at 1, so "low" drove the line high and the
// Pi never saw a presence pulse.
static inline bool owHigh() { return (REG_READ(GPIO_IN_REG) >> OW_PIN) & 1; }
static inline void owLow() { REG_WRITE(GPIO_OUT_W1TC_REG, 1u << OW_PIN); }
static inline void owRelease() { REG_WRITE(GPIO_OUT_W1TS_REG, 1u << OW_PIN); }
static inline void rainLow() { REG_WRITE(GPIO_OUT_W1TC_REG, 1u << RAIN_PIN); }
static inline void rainRelease() { REG_WRITE(GPIO_OUT_W1TS_REG, 1u << RAIN_PIN); }

static void openDrainInit(int pin, bool pullup) {
  gpio_num_t g = (gpio_num_t)pin;
  gpio_reset_pin(g);
  REG_WRITE(GPIO_OUT_W1TS_REG, 1u << pin);  // released before the driver is switched on
  gpio_set_direction(g, GPIO_MODE_INPUT_OUTPUT_OD);
  gpio_set_pull_mode(g, pullup ? GPIO_PULLUP_ONLY : GPIO_FLOATING);  // weak; the Pi's does the work
  REG_WRITE(GPIO_OUT_W1TS_REG, 1u << pin);
}

// Can this pin really pull its line low? (Reads the pad back while pulling; a few us only.)
static bool pullsLow(int pin) {
  REG_WRITE(GPIO_OUT_W1TC_REG, 1u << pin);
  delayMicroseconds(3);
  bool low = !((REG_READ(GPIO_IN_REG) >> pin) & 1);
  REG_WRITE(GPIO_OUT_W1TS_REG, 1u << pin);
  return low;
}
static bool rainDriveOk = false, owDriveOk = false;

// ---------- DS18B20 state ----------
static uint8_t ROM[8] = {0x28, 0xA1, 0xB2, 0xC3, 0xD4, 0xE5, 0xF6, 0x00};  // last byte = CRC
static uint8_t scratch[9];
static bool present = true;      // "temp off" simulates an unplugged sensor
static bool autoTemp = true;
static float fixedC = 21.5f;
static uint8_t cfgReg = 0x7F;    // 12-bit resolution
static uint8_t thReg = 0x4B, tlReg = 0x46;

static uint8_t crc8(const uint8_t *d, int n) {
  uint8_t crc = 0;
  for (int i = 0; i < n; i++) {
    uint8_t b = d[i];
    for (int j = 0; j < 8; j++) {
      uint8_t mix = (crc ^ b) & 1;
      crc >>= 1;
      if (mix) crc ^= 0x8C;
      b >>= 1;
    }
  }
  return crc;
}

static float currentTempC() {
  if (!autoTemp) return fixedC;
  // 18 C +/- 6 C over a 10 minute cycle so the dashboard visibly moves
  return 18.0f + 6.0f * sinf(2.0f * PI * (millis() / 600000.0f));
}

static void buildScratch(float c) {
  int raw = (int)roundf(c * 16.0f);
  int res = (cfgReg >> 5) & 3;  // 0=9 bit .. 3=12 bit
  raw &= ~((1 << (3 - res)) - 1);
  scratch[0] = raw & 0xFF;
  scratch[1] = (raw >> 8) & 0xFF;
  scratch[2] = thReg;
  scratch[3] = tlReg;
  scratch[4] = cfgReg;
  scratch[5] = 0xFF;
  scratch[6] = 0x0C;
  scratch[7] = 0x10;
  scratch[8] = crc8(scratch, 8);
}

// ---------- 1-Wire slave ----------
enum { RESET = -2, TIMEOUT = -1 };
static const uint32_t IDLE_US = 3000;   // master silent this long => transaction over
static const uint32_t RESET_US = 300;   // a low longer than this is a reset (real one is 480)
// After a reset the Linux w1 core does msleep(1) before the ROM command, and msleep sleeps at
// least one scheduler tick (4-10 ms on a Pi): wait that long for the command's first bit.
static const uint32_t AFTER_RESET_US = 50000;

static volatile uint32_t nReset = 0, nSearch = 0, nConvert = 0, nRead = 0;
static volatile float lastConvC = 0;
static volatile bool eventPending = false;

// Debug trace ("trace" command): per reset, how long the reset looked, the ROM command byte
// decoded after it (or -1 timeout / -2 reset), and each of its 8 bits' low time.
struct OwTrace {
  uint16_t resetUs;
  int16_t rom;
  uint16_t lowUs[8];
};
static const int NTRACE = 8;
static OwTrace traces[NTRACE];
static volatile uint32_t nTrace = 0;
static OwTrace cur;
static int curBit = -1;          // >= 0 while the ROM command byte is being read
static uint32_t lastLowUs = 0;   // low time of the last slot readBit() saw

static bool waitLow(uint32_t timeoutUs) {
  uint32_t t0 = cyc();
  while (owHigh()) {
    if (elapsedUs(t0) > timeoutUs) return false;
  }
  return true;
}

static void waitUntilHigh(uint32_t t0) {
  while (!owHigh()) {
    if (elapsedUs(t0) > 3000) break;
  }
}

static int readBit(uint32_t idleUs = IDLE_US) {  // master -> slave
  if (!waitLow(idleUs)) return TIMEOUT;
  uint32_t t0 = cyc();
  while (elapsedUs(t0) < 24) {}
  int b = owHigh() ? 1 : 0;
  while (!owHigh()) {
    if (elapsedUs(t0) > RESET_US) {
      waitUntilHigh(t0);
      lastLowUs = elapsedUs(t0);
      return RESET;
    }
  }
  lastLowUs = elapsedUs(t0);
  return b;
}

static int writeBit(int bit) {  // slave -> master
  if (!waitLow(IDLE_US)) return TIMEOUT;
  uint32_t t0 = cyc();
  if (!bit) owLow();
  while (elapsedUs(t0) < 35) {}
  owRelease();
  while (elapsedUs(t0) < 45) {}
  if (!owHigh()) {  // master is still holding the line: that's a reset, not a read slot
    waitUntilHigh(t0);
    return RESET;
  }
  return 0;
}

static int readByte(uint32_t firstIdleUs = IDLE_US) {
  int v = 0;
  for (int i = 0; i < 8; i++) {
    int b = readBit(i == 0 ? firstIdleUs : IDLE_US);
    if (curBit >= 0 && curBit < 8) cur.lowUs[curBit++] = (uint16_t)lastLowUs;
    if (b < 0) return b;
    v |= b << i;
  }
  return v;
}

static int writeByte(uint8_t v) {
  for (int i = 0; i < 8; i++) {
    int r = writeBit((v >> i) & 1);
    if (r < 0) return r;
  }
  return 0;
}

static void presence() {
  uint32_t t0 = cyc();
  while (elapsedUs(t0) < 25) {}
  owLow();
  while (elapsedUs(t0) < 145) {}
  owRelease();
}

// Returns RESET if the master reset the bus mid-command (caller answers it), else 0.
static int functionCommands() {
  int cmd = readByte();
  if (cmd < 0) return cmd == RESET ? RESET : 0;
  switch (cmd) {
    case 0x44:  // Convert T: pretend it finishes instantly, then answer "done" to polls
      buildScratch(currentTempC());
      lastConvC = currentTempC();
      nConvert++;
      eventPending = true;
      for (;;) {
        int r = writeBit(1);
        if (r < 0) return r == RESET ? RESET : 0;
      }
    case 0xBE:  // Read Scratchpad
      nRead++;
      for (int i = 0; i < 9; i++) {
        int r = writeByte(scratch[i]);
        if (r < 0) return r == RESET ? RESET : 0;
      }
      return 0;
    case 0x4E: {  // Write Scratchpad: TH, TL, config
      uint8_t v[3];
      for (int i = 0; i < 3; i++) {
        int b = readByte();
        if (b < 0) return b == RESET ? RESET : 0;
        v[i] = b;
      }
      thReg = v[0];
      tlReg = v[1];
      cfgReg = v[2];
      return 0;
    }
    case 0xB4: {  // Read Power Supply: 1 = externally powered
      int r = writeBit(1);
      return r == RESET ? RESET : 0;
    }
    default:  // 0x48 copy, 0xB8 recall, anything else: ignore
      return 0;
  }
}

static int romCommands() {
  curBit = 0;
  int cmd = readByte(AFTER_RESET_US);
  curBit = -1;
  cur.rom = (int16_t)cmd;
  traces[nTrace % NTRACE] = cur;
  nTrace++;
  if (cmd < 0) return cmd == RESET ? RESET : 0;
  switch (cmd) {
    case 0xCC:
      return functionCommands();
    case 0x33:
      for (int i = 0; i < 8; i++) {
        int r = writeByte(ROM[i]);
        if (r < 0) return r == RESET ? RESET : 0;
      }
      return functionCommands();
    case 0x55:
      for (int i = 0; i < 8; i++) {
        int b = readByte();
        if (b < 0) return b == RESET ? RESET : 0;
        if (b != ROM[i]) return 0;  // not for us: ignore until next reset
      }
      return functionCommands();
    case 0xF0:
      nSearch++;
      for (int i = 0; i < 64; i++) {
        int mine = (ROM[i / 8] >> (i % 8)) & 1;
        int r = writeBit(mine);
        if (r < 0) return r == RESET ? RESET : 0;
        r = writeBit(!mine);
        if (r < 0) return r == RESET ? RESET : 0;
        int dir = readBit();
        if (dir < 0) return dir == RESET ? RESET : 0;
        if (dir != mine) return 0;  // master chose another branch; we drop out
      }
      return 0;
    default:  // 0xEC alarm search etc: no alarm
      return 0;
  }
}

// Called when the line has gone low while idle. Interrupts are off for the whole transaction.
static void owTransaction() {
  uint32_t t0 = cyc();
  while (!owHigh()) {
    if (elapsedUs(t0) > 5000) return;  // stuck low: ignore
  }
  if (elapsedUs(t0) < 150) return;  // short pulse, not a reset
  uint32_t resetUs = elapsedUs(t0);
  for (;;) {
    cur = OwTrace{};
    cur.resetUs = (uint16_t)resetUs;
    resetUs = 0;  // later rounds: the reset was seen by readBit/writeBit (lastLowUs)
    nReset++;
    if (present) presence();
    else return;
    if (romCommands() != RESET) return;
    resetUs = lastLowUs;
  }
}

// ---------- rain gauge ----------
// A tipping-bucket reed switch closes only while the magnet sweeps past as the bucket flips:
// a short closure (no published figure for the MISOL / Fine Offset gauge; 20 ms by default),
// with contact bounce, a few sub-millisecond flickers, as the contacts close and again as they
// open. Each tip is played out as a list of timed edges so loop() never blocks.
static int tipsPending = 0;
static uint32_t nextTipMs = 0;
static bool pulsing = false;
static uint32_t autoIntervalMs = 0;  // 0 = off
static uint32_t tipsTotal = 0;
static uint32_t pulseMs = 20;   // first contact to final release per tip ("width")
static uint32_t bounceMs = 1;   // contact bounce window at each end, 0 = clean edges ("bounce")
static uint32_t gapMs = 1000;   // least time from one tip's start to the next ("gap")

static const int MAX_EDGES = 16;
static uint32_t edgeAtUs[MAX_EDGES];  // microseconds after the tip's first contact
static bool edgeLow[MAX_EDGES];       // true = contacts closed (line pulled low)
static int nEdges = 0, edgeIdx = 0;
static uint32_t tipStartUs = 0;

static void addEdge(uint32_t atUs, bool low) {
  if (nEdges < MAX_EDGES) {
    edgeAtUs[nEdges] = atUs;
    edgeLow[nEdges] = low;
    nEdges++;
  }
}

// 1-3 flickers (2-6 edges) at random times in (from, from + span), alternating, starting with
// firstLow. An even count leaves the contacts where they were before the burst.
static void addBounce(uint32_t fromUs, uint32_t spanUs, bool firstLow) {
  if (spanUs < 20) return;
  int n = 2 * (int)random(1, 4);
  uint32_t t[6];
  for (int i = 0; i < n; i++) t[i] = fromUs + 1 + (uint32_t)random(0, (long)spanUs - 1);
  for (int i = 1; i < n; i++)  // insertion sort, n <= 6
    for (int j = i; j > 0 && t[j] < t[j - 1]; j--) {
      uint32_t x = t[j];
      t[j] = t[j - 1];
      t[j - 1] = x;
    }
  for (int i = 0; i < n; i++) addEdge(t[i], (i % 2 == 0) ? firstLow : !firstLow);
}

static void scheduleTip() {
  uint32_t p = pulseMs * 1000UL, b = bounceMs * 1000UL;
  nEdges = edgeIdx = 0;
  addEdge(0, true);                             // contacts meet
  if (b) addBounce(0, b < p / 2 ? b : p / 2, false);  // ...bounce open and shut, end closed
  addEdge(p, false);                            // contacts part
  if (b) addBounce(p, b, true);                 // ...bounce shut and open, end open
}

static void rainTick() {
  uint32_t now = millis();
  if (pulsing) {
    uint32_t t = micros() - tipStartUs;
    while (edgeIdx < nEdges && t >= edgeAtUs[edgeIdx]) {
      if (edgeLow[edgeIdx]) rainLow();
      else rainRelease();
      edgeIdx++;
    }
    if (edgeIdx >= nEdges) pulsing = false;  // the last edge is always a release
  }
  if (autoIntervalMs && (int32_t)(now - nextTipMs) >= 0) {
    tipsPending++;
    nextTipMs = now + autoIntervalMs;
  }
  // tips start at least gapMs apart (1 s by default, well clear of the Pi's lockout)
  static uint32_t lastTip = 0;
  if (!pulsing && tipsPending > 0 && (tipsTotal == 0 || now - lastTip >= gapMs)) {
    scheduleTip();
    tipStartUs = micros();
    pulsing = true;
    tipsPending--;
    tipsTotal++;
    lastTip = now;
    Serial.printf("rain: tip #%u (%.2f mm total), %d edges\n", tipsTotal,
                  tipsTotal * MM_PER_TIP, nEdges);
  }
}

// the switch must be fully open for a while between tips
static uint32_t minGapMs() { return pulseMs + bounceMs + 20; }

// ---------- serial console ----------
static void help() {
  Serial.println(
      "commands:\n"
      "  tip [n]        n bucket tips, <gap> ms apart (default 1)\n"
      "  rain <mm/h>    steady rain at that rate, 0 = stop\n"
      "  width <ms>     how long each tip holds the switch closed (default 20)\n"
      "  bounce <ms>    contact bounce at each end of a closure, 0 = clean (default 1)\n"
      "  gap <ms>       least time between tip starts (default 1000)\n"
      "  temp <C>       fixed temperature (85 = DS18B20 power-on value)\n"
      "  temp auto      slow 12-24 C wave (default)\n"
      "  temp off|on    unplug / replug the sensor\n"
      "  status");
}

static void status() {
  Serial.printf("temp: %s %.2f C, sensor %s\n", autoTemp ? "auto" : "fixed", currentTempC(),
                present ? "present" : "unplugged");
  Serial.printf("1-wire: resets=%u searches=%u converts=%u reads=%u  rom=%02X%02X%02X%02X%02X%02X%02X%02X\n",
                (unsigned)nReset, (unsigned)nSearch, (unsigned)nConvert, (unsigned)nRead, ROM[0],
                ROM[1], ROM[2], ROM[3], ROM[4], ROM[5], ROM[6], ROM[7]);
  Serial.printf("rain: %u tips (%.2f mm), auto every %u ms, width %u ms, bounce %u ms, gap %u ms\n",
                tipsTotal, tipsTotal * MM_PER_TIP, autoIntervalMs, pulseMs, bounceMs, gapMs);
  Serial.printf("pins: rain GPIO%d %s, 1-wire GPIO%d %s (can pull the line low at startup)\n",
                RAIN_PIN, rainDriveOk ? "ok" : "FAILED", OW_PIN, owDriveOk ? "ok" : "FAILED");
}

static void handleLine(String s) {
  s.trim();
  s.toLowerCase();
  if (s == "help" || s == "?") help();
  else if (s == "status") status();
  else if (s == "trace") {
    uint32_t n = nTrace, first = n > NTRACE ? n - NTRACE : 0;
    Serial.printf("cycles/us used %u, measured %.2f; last %u of %u ROM commands "
                  "(reset us, byte, bit low us):\n",
                  CYC_PER_US, (double)measuredCycPerUs, n - first, n);
    for (uint32_t i = first; i < n; i++) {
      const OwTrace &t = traces[i % NTRACE];
      Serial.printf("  reset %4u  rom %4d (0x%02X)  lows", t.resetUs, t.rom, t.rom & 0xFF);
      for (int b = 0; b < 8; b++) Serial.printf(" %u", t.lowUs[b]);
      Serial.println();
    }
  }
  else if (s.startsWith("tip")) {
    int n = s.length() > 3 ? s.substring(3).toInt() : 1;
    tipsPending += max(n, 1);
  } else if (s.startsWith("rain")) {
    float mmh = s.substring(4).toFloat();
    if (mmh <= 0) autoIntervalMs = 0;
    else {
      autoIntervalMs = (uint32_t)(3600000.0f * MM_PER_TIP / mmh);
      if (autoIntervalMs < 1000) autoIntervalMs = 1000;
      nextTipMs = millis();
    }
    Serial.printf("rain interval: %u ms\n", autoIntervalMs);
  } else if (s.startsWith("width")) {
    long ms = s.substring(5).toInt();
    pulseMs = (uint32_t)constrain(ms, 1L, 5000L);
    if (gapMs < minGapMs()) gapMs = minGapMs();
    Serial.printf("tip width: %u ms (gap %u ms)\n", pulseMs, gapMs);
  } else if (s.startsWith("bounce")) {
    long ms = s.substring(6).toInt();
    bounceMs = (uint32_t)constrain(ms, 0L, 20L);
    if (gapMs < minGapMs()) gapMs = minGapMs();
    Serial.printf("contact bounce: %u ms at each end (gap %u ms)\n", bounceMs, gapMs);
  } else if (s.startsWith("gap")) {
    long ms = s.substring(3).toInt();
    gapMs = (uint32_t)constrain(ms, (long)minGapMs(), 60000L);
    Serial.printf("tip gap: %u ms\n", gapMs);
  } else if (s == "temp auto") autoTemp = true;
  else if (s == "temp off") present = false;
  else if (s == "temp on") present = true;
  else if (s.startsWith("temp")) {
    autoTemp = false;
    fixedC = s.substring(4).toFloat();
    Serial.printf("temp fixed at %.2f C\n", fixedC);
  } else if (s.length()) Serial.println("unknown command, try: help");
}

void setup() {
  Serial.begin(115200);
  CYC_PER_US = getCpuFrequencyMhz();
  {  // check the cycle counter's rate against the microsecond timer (busy-wait: the counter
     // stops while the CPU sleeps, e.g. in delay())
    uint32_t c0 = cyc(), m0 = micros();
    while (micros() - m0 < 5000) {}
    uint32_t dc = cyc() - c0, dm = micros() - m0;
    measuredCycPerUs = (float)dc / dm;
  }
  ROM[7] = crc8(ROM, 7);
  buildScratch(85.0f);  // real chips power up reading 85 C until the first conversion
  openDrainInit(OW_PIN, true);
  openDrainInit(RAIN_PIN, false);
  owDriveOk = pullsLow(OW_PIN);
  rainDriveOk = pullsLow(RAIN_PIN);
  delay(1500);
  Serial.printf("WeatherPi fake sensors: rain on GPIO%d, 1-Wire DS18B20 on GPIO%d\n", RAIN_PIN,
                OW_PIN);
  help();
}

void loop() {
  static String line;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      handleLine(line);
      line = "";
    } else if (line.length() < 40) line += c;
  }
  rainTick();

  if (!owHigh()) {
    noInterrupts();
    owTransaction();
    interrupts();
    if (eventPending) {
      eventPending = false;
      Serial.printf("1-wire: Pi converted temperature -> %.2f C\n", (float)lastConvC);
    }
  }
}
