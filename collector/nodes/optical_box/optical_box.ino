// optical_box - ESP32 optical + window-environment sensor node (dawn project / scene-colour work).
//
// Successor to light_tsl2591 (node-6 Uno). Sensors on TWO I2C buses (the ESP32 has two hardware
// controllers), no mux:
//   -- Bus 0 (Wire,  SDA=21 SCL=22) --
//   TSL2591  0x29  broadband lux + IR share        (the dawn ground truth, unchanged role)
//   AS7341   0x39  11-channel visible spectral      (8 bands + clear + NIR; the "retina")
//   LTR390   0x53  UV-A + ambient                   (UV tracks sun elevation / sky clarity)
//   BMP280   0x76  pressure + temperature           (feature-set-A physics signal; baro)
//   SHT85    0x44  humidity + temperature, INTERNAL (box interior - instrument/self-heat temp)
//   -- Bus 1 (Wire1, SDA=25 SCL=26) --
//   SHT85    0x44  humidity + temperature, EXTERNAL (shielded probe, PTFE membrane; true ambient)
//
// Why two buses: the two SHT85 share the fixed address 0x44, so they cannot sit on one bus. The
// second hardware I2C bus separates them with zero extra parts (no PCA9548A). The internal/external
// PAIR is deliberate: ext = true ambient, int = box interior; (int - ext) IS the self-heating
// offset, which also corrects the optical sensors' die temperature.
//
// Brain is an ESP32 (3.3 V native): every sensor here is 3.3 V, so no level shifting. Still a
// USB-serial node with the fleet protocol (ID? -> one JSON line/cycle, ~1/s, 115200). Only sensors
// that are present appear in the line; a missing/lost one is retried and reported on a '#' line, so
// you flash once and watch each sensor appear as you wire it. RAW values are the ground truth:
// optical raw counts + the gain/integration they were taken at; SHT85 raw 16-bit ticks. The baro's
// compensated P/T are the ground truth for it (its compensation is intrinsic calibration, not a
// ranging choice we make). Example (all present):
//   {"seq":12,"ms":13456,
//    "tsl":{"full":1234,"ir":310,"gain":25,"it_ms":100,"lux":18.431},
//    "as7341":{"raw":[120,145,210,330,410,290,180,95],"clear":1500,"nir":80,"gain":64,"astep":599,"atime":29},
//    "ltr":{"uv":220,"als":5400,"gain":9,"res":18,"uvi":0.21,"lux":44.2},
//    "bmp":{"p_pa":101320.4,"t_c":21.38},
//    "sht_in":{"t_raw":25310,"rh_raw":28900,"t_c":22.56,"rh":44.1},
//    "sht_ex":{"t_raw":24980,"rh_raw":30120,"t_c":21.68,"rh":45.9}}
// Flags: "sat":1 a channel block railed; "settle":1 first line after a range change.
// Serial commands: "ID?" -> "ID <node> optical_box <version>"; "LED 1" / "LED 0" -> AS7341 white LED (self-test).
//
// Build: arduino-cli compile --fqbn esp32:esp32:esp32 nodes/optical_box
// Libs:  Adafruit TSL2591, Adafruit AS7341, Adafruit LTR390, Adafruit BMP280, SHT85 (Rob Tillaart)
//        (+ Adafruit Unified Sensor, BusIO).
// Baro: BMP280 by default (x10 on hand). For a BMP390 swap to Adafruit BMP3XX (different API).

#include <Wire.h>
#include <Adafruit_Sensor.h>
#include <Adafruit_TSL2591.h>
#include <Adafruit_AS7341.h>
#include <Adafruit_LTR390.h>
#include <Adafruit_BMP280.h>
#include "SHT85.h"
#include "esp_task_wdt.h"
#include "esp_system.h"

// ---- identity ----------------------------------------------------------------
// node-21: ESP32-D0WD-V3 devkit (assigned 2026-10-29).
// The plugin's expect_id must be "node-21 optical_box". The CP2102's USB serial ("0001") is shared
// with its siblings node-22/23, so the ID reply is the only identity software can trust.
#define NODE_NAME  "node-21"
#define FW_NAME    "optical_box"
#define FW_VERSION "2026-11-23a"
#define PERIOD_MS  1000
// Bus speed. 400 kHz until 2026-11-23. Lowered while chasing AS7341 timeouts and a vanishing TSL2591 that night;
// the cause turned out to be an SDA jumper that did not seat on its pin (owner replaced it), not the speed.
// Kept at 100 kHz: more margin on jumper leads, and the loop still finishes in ~0.5 s.
#define I2C_HZ     100000

// ---- I2C pins (ESP32; change here if the carrier routes elsewhere) ------------
#define PIN_SDA0 21
#define PIN_SCL0 22
#define PIN_SDA1 25
#define PIN_SCL1 26

// ============================== TSL2591 (lux + IR) ============================
Adafruit_TSL2591 tsl = Adafruit_TSL2591(2591);
bool tslHave = false, tslSettle = false;
const tsl2591Gain_t TSL_GAINS[] = { TSL2591_GAIN_LOW, TSL2591_GAIN_MED, TSL2591_GAIN_HIGH, TSL2591_GAIN_MAX };
const uint16_t TSL_GAIN_X[] = { 1, 25, 428, 9876 };
const tsl2591IntegrationTime_t TSL_ITS[] = {
  TSL2591_INTEGRATIONTIME_100MS, TSL2591_INTEGRATIONTIME_200MS, TSL2591_INTEGRATIONTIME_300MS,
  TSL2591_INTEGRATIONTIME_400MS, TSL2591_INTEGRATIONTIME_500MS, TSL2591_INTEGRATIONTIME_600MS };
int8_t tslGi = 1, tslIi = 0;
void tslApply() { tsl.setGain(TSL_GAINS[tslGi]); tsl.setTiming(TSL_ITS[tslIi]); tslSettle = true; }

// ============================== AS7341 (spectral) ============================
Adafruit_AS7341 as7341;
bool asHave = false, asSettle = false;
const uint16_t AS_GAIN_X[] = { 0, 1, 2, 4, 8, 16, 32, 64, 128, 256, 512 };  // code 0 == 0.5x (report 0)
int8_t asGi = 7;                                  // 64x
uint16_t AS_ATIME = 29, AS_ASTEP = 599;           // ~50 ms integration
// ADC full scale is (ATIME+1)*(ASTEP+1), capped at 65535: 18,000 at these settings. The ranging below
// used to test for 65,000 and so never stepped down (2026-11-05: every band pinned at 18,000 from 07:30 PST).
uint32_t asFull() { uint32_t f = (uint32_t)(AS_ATIME + 1) * (AS_ASTEP + 1); return f > 65535 ? 65535 : f; }
void asApply() { as7341.setATIME(AS_ATIME); as7341.setASTEP(AS_ASTEP); as7341.setGain((as7341_gain_t)asGi); asSettle = true; }

// ---- bounded waits + a watchdog (2026-11-07a) --------------------------------------------------------------
// Twice (2026-11-04 23:58 PST and 2026-11-06 17:35 PST) the node went silent at the night floor, within a
// second of the TSL2591 stepping from 400 to 500 ms integration with every sensor at maximum gain, and only
// a power cycle brought it back: no reset, no bytes, for hours. The one unbounded wait in the read path is
// the Adafruit AS7341 readAllChannels(), which polls for data "for all time"; with the loop task not on the
// task watchdog a stuck bus is a dead node. Now: the AS7341 read is bounded (600 ms; the integration is
// ~50 ms x2), a timeout marks the sensor lost, clocks the bus free (nine SCL pulses + STOP) and lets tryAll()
// re-probe it in 5 s; and loop() is on the task watchdog (15 s, panic -> reboot), so whatever else hangs costs
// a restart (the plugin sees node_restart and "rst" in every line) instead of a night.
#define WDT_TIMEOUT_MS      15000
#define AS_READ_TIMEOUT_MS  600
int rstReason = 0;                                // esp_reset_reason() at boot; 1 power-on, 3 software, 5 task-WDT ...
uint32_t asTimeouts = 0;

void busRecover(TwoWire &bus, uint8_t sda, uint8_t scl) {
  bus.end();
  pinMode(sda, INPUT_PULLUP); pinMode(scl, OUTPUT); digitalWrite(scl, HIGH); delayMicroseconds(5);
  for (uint8_t i = 0; i < 9 && !digitalRead(sda); i++) {            // clock until the slave lets go of SDA
    digitalWrite(scl, LOW); delayMicroseconds(5); digitalWrite(scl, HIGH); delayMicroseconds(5);
  }
  pinMode(sda, OUTPUT); digitalWrite(sda, LOW); delayMicroseconds(5);  // STOP: SDA low -> high while SCL high
  digitalWrite(scl, HIGH); delayMicroseconds(5); digitalWrite(sda, HIGH); delayMicroseconds(5);
  pinMode(sda, INPUT_PULLUP); pinMode(scl, INPUT_PULLUP);
  bus.begin(sda, scl); bus.setClock(I2C_HZ);
}

// The library's non-blocking state machine, polled with a deadline. false = timed out (r untouched).
bool asReadBounded(uint16_t *r, uint32_t &took) {
  uint32_t t0 = millis();
  as7341.startReading();
  while (!as7341.checkReadingProgress()) {
    if (millis() - t0 > AS_READ_TIMEOUT_MS) { took = millis() - t0; return false; }
    delay(1);
  }
  as7341.getAllChannels(r); took = millis() - t0; return true;
}

// ============================== LTR390 (UV + ALS) ============================
Adafruit_LTR390 ltr;
bool ltrHave = false, ltrSettle = false;
const uint8_t LTR_GAIN_X[] = { 1, 3, 6, 9, 18 };
const uint8_t LTR_RES_BITS[] = { 20, 19, 18, 17, 16, 13 };
int8_t ltrGi = 3;                                 // 9x
int8_t ltrRi = 2;                                 // 18-bit (~100 ms)

// ============================== BMP280 (pressure + temp) =====================
Adafruit_BMP280 bmp(&Wire);
bool bmpHave = false;
uint8_t bmpAddr = 0x76;

// ============================== SHT85 x2 (RH + temp) =========================
SHT85 shtIn(0x44, &Wire);                          // box interior
SHT85 shtEx(0x44, &Wire1);                         // external shielded probe
bool shtInHave = false, shtExHave = false;

// ---- shared ------------------------------------------------------------------
uint32_t seq = 0, nextAt = 0, lastScan = 0;
String cmd;

void scanBus(TwoWire &bus, const __FlashStringHelper *label) {
  Serial.print(F("# i2c")); Serial.print(label); Serial.print(':');
  uint8_t n = 0;
  bus.setClock(100000);                       // scan slowly: a bare sensor on the ESP32's weak internal pull-ups still ACKs
  for (uint8_t a = 8; a < 120; a++) {
    bus.beginTransmission(a);
    if (bus.endTransmission() == 0) { Serial.print(F(" 0x")); Serial.print(a, HEX); n++; }
  }
  if (!n) Serial.print(F(" nothing answered"));
  Serial.println();
  bus.setClock(I2C_HZ);
}

// Line-level check (BUS?, and once at boot): each I2C pin read as a plain input, then with the ESP32's weak pull-up.
// Each line is discharged first. 1/1 = pulled high by the plate (powered, pull-ups present); 0/1 = floating (no plate, no power, or not wired to this
// pin); 0/0 = held low (short to ground or a stuck device). Buses are stopped for the test and restarted after.
void lineCheck() {
  Wire.end(); Wire1.end();
  const uint8_t pins[4] = {PIN_SDA0, PIN_SCL0, PIN_SDA1, PIN_SCL1};
  const char *names[4] = {"sda0", "scl0", "sda1", "scl1"};
  Serial.print(F("# lines float/pullup (1=high):"));
  for (int i = 0; i < 4; i++) {
    pinMode(pins[i], OUTPUT); digitalWrite(pins[i], LOW); delay(2);   // discharge the line first, so a floating pin reads 0
    pinMode(pins[i], INPUT);        delayMicroseconds(300); int f = digitalRead(pins[i]);
    pinMode(pins[i], INPUT_PULLUP); delayMicroseconds(300); int u = digitalRead(pins[i]);
    pinMode(pins[i], INPUT);
    Serial.printf(" %s=%d/%d", names[i], f, u);
  }
  Serial.println();
  Wire.begin(PIN_SDA0, PIN_SCL0);  Wire.setClock(I2C_HZ);
  Wire1.begin(PIN_SDA1, PIN_SCL1); Wire1.setClock(I2C_HZ);
}

// If bus 0 is silent, try it with SDA/SCL swapped once (a wiring check), then put the pins back.
void swapCheck() {
  Wire.end(); Wire.begin(PIN_SCL0, PIN_SDA0); Wire.setClock(100000);
  uint8_t n = 0;
  Serial.print(F("# i2c0 with sda/scl swapped:"));
  for (uint8_t a = 8; a < 120; a++) { Wire.beginTransmission(a); if (Wire.endTransmission() == 0) { Serial.print(F(" 0x")); Serial.print(a, HEX); n++; } }
  Serial.println(n ? F("  <- SDA and SCL are crossed at the ESP32") : F(" nothing answered"));
  Wire.end(); Wire.begin(PIN_SDA0, PIN_SCL0); Wire.setClock(I2C_HZ);
}

// FIND?: sweep every ordered pair of safe GPIOs as SDA/SCL at 100 kHz and probe the known addresses, to locate a
// sensor that is wired to the wrong pins. Skips strapping pins (0, 2, 12, 15), flash (6-11) and input-only (34-39).
void findSensors() {
  const uint8_t pins[] = {4, 5, 13, 14, 16, 17, 18, 19, 21, 22, 23, 25, 26, 27, 32, 33};
  const uint8_t addrs[] = {0x29, 0x39, 0x44, 0x53, 0x76, 0x77};
  const char *names[] = {"tsl2591", "as7341", "sht85", "ltr390", "bmp280", "bmp280"};
  Wire.end(); Wire1.end();
  uint16_t hits = 0;
  Serial.println(F("# find: sweeping 16 pins as sda/scl pairs"));
  for (uint8_t i = 0; i < sizeof(pins); i++) for (uint8_t j = 0; j < sizeof(pins); j++) {
    if (i == j) continue;
    pinMode(pins[i], INPUT_PULLUP); pinMode(pins[j], INPUT_PULLUP);
    Wire.begin(pins[i], pins[j]); Wire.setClock(100000);
    for (uint8_t k = 0; k < sizeof(addrs); k++) {
      Wire.beginTransmission(addrs[k]);
      if (Wire.endTransmission() == 0) { Serial.printf("# find: %s 0x%02X answers with sda=D%d scl=D%d\n", names[k], addrs[k], pins[i], pins[j]); hits++; }
    }
    Wire.end();
  }
  if (!hits) Serial.println(F("# find: nothing answered on any pair"));
  pinMode(PIN_SDA0, INPUT_PULLUP); pinMode(PIN_SCL0, INPUT_PULLUP); pinMode(PIN_SDA1, INPUT_PULLUP); pinMode(PIN_SCL1, INPUT_PULLUP);
  Wire.begin(PIN_SDA0, PIN_SCL0);  Wire.setClock(I2C_HZ);
  Wire1.begin(PIN_SDA1, PIN_SCL1); Wire1.setClock(I2C_HZ);
}

void tryAll() {
  lastScan = millis();
  scanBus(Wire, F("0")); scanBus(Wire1, F("1"));
  if (!tslHave && !asHave && !ltrHave && !bmpHave && !shtInHave) swapCheck();
  if (!tslHave) { if (tsl.begin()) { tslHave = true; tslApply(); Serial.println(F("# tsl2591 found")); } else Serial.println(F("# tsl2591 NOT found (0x29 bus0)")); }
  // AS7341: the breakout's white LED (on the chip's LDR pin) is forced off; this is a dark box.
  if (!asHave)  { if (as7341.begin()) { asHave = true; as7341.enableLED(false); asApply(); Serial.println(F("# as7341 found")); } else Serial.println(F("# as7341 NOT found (0x39 bus0)")); }
  if (!ltrHave) { if (ltr.begin()) { ltrHave = true; ltr.setGain((ltr390_gain_t)ltrGi); ltr.setResolution((ltr390_resolution_t)ltrRi); ltrSettle = true; Serial.println(F("# ltr390 found")); } else Serial.println(F("# ltr390 NOT found (0x53 bus0)")); }
  if (!bmpHave) {
    if (bmp.begin(0x76)) { bmpHave = true; bmpAddr = 0x76; }
    else if (bmp.begin(0x77)) { bmpHave = true; bmpAddr = 0x77; }
    if (bmpHave) { bmp.setSampling(Adafruit_BMP280::MODE_NORMAL, Adafruit_BMP280::SAMPLING_X2,
                                   Adafruit_BMP280::SAMPLING_X16, Adafruit_BMP280::FILTER_X4,
                                   Adafruit_BMP280::STANDBY_MS_250);
                   Serial.print(F("# bmp280 found 0x")); Serial.println(bmpAddr, HEX); }
    else Serial.println(F("# bmp280 NOT found (0x76/0x77 bus0)"));
  }
  if (!shtInHave) { if (shtIn.begin()) { shtInHave = true; Serial.println(F("# sht85 internal found (bus0)")); } else Serial.println(F("# sht85 internal NOT found (0x44 bus0)")); }
  if (!shtExHave) { if (shtEx.begin()) { shtExHave = true; Serial.println(F("# sht85 external found (bus1)")); } else Serial.println(F("# sht85 external NOT found (0x44 bus1)")); }
}

void setup() {
  Serial.begin(115200);
  delay(50);
  pinMode(PIN_SDA0, INPUT_PULLUP); pinMode(PIN_SCL0, INPUT_PULLUP); pinMode(PIN_SDA1, INPUT_PULLUP); pinMode(PIN_SCL1, INPUT_PULLUP);
  Wire.begin(PIN_SDA0, PIN_SCL0);  Wire.setClock(I2C_HZ);
  Wire1.begin(PIN_SDA1, PIN_SCL1); Wire1.setClock(I2C_HZ);
  Serial.println(F("# " NODE_NAME " " FW_NAME " " FW_VERSION));
  rstReason = (int)esp_reset_reason();
  esp_task_wdt_config_t wdt = { .timeout_ms = WDT_TIMEOUT_MS, .idle_core_mask = 0, .trigger_panic = true };
  esp_task_wdt_reconfigure(&wdt);
  enableLoopWDT();                                // the core feeds it once per loop() pass
  Serial.print(F("# reset reason ")); Serial.print(rstReason); Serial.print(F(" (5 = task watchdog); loop watchdog ")); Serial.print(WDT_TIMEOUT_MS / 1000); Serial.println(F(" s"));
  lineCheck();
  tryAll();
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      cmd.trim();
      if (cmd == "ID?") Serial.println(F("ID " NODE_NAME " " FW_NAME " " FW_VERSION));
      else if (cmd == "BUS?") lineCheck();
      else if (cmd == "FIND?") findSensors();
      else if (cmd == "SHT?") {                                  // SHT85 health: serial, status register, reset, slow+fast reads
        SHT85 *sh[2] = {&shtIn, &shtEx}; const char *nm[2] = {"in", "ex"};
        for (int i = 0; i < 2; i++) {
          if (!(i == 0 ? shtInHave : shtExHave)) continue;
          uint32_t sn = 0; bool snok = sh[i]->getSerialNumber(sn, false);
          uint16_t st = sh[i]->readStatus();
          bool rs = sh[i]->reset(); delay(5);
          bool ok1 = sh[i]->read(false); uint16_t t1 = sh[i]->getRawTemperature(), h1 = sh[i]->getRawHumidity(); int e1 = sh[i]->getError();
          bool ok2 = sh[i]->read(true);  uint16_t t2 = sh[i]->getRawTemperature(), h2 = sh[i]->getRawHumidity(); int e2 = sh[i]->getError();
          Serial.printf("# sht85 %s: serial=%lu(ok %d) status=0x%04X reset=%d slow ok=%d t=%u rh=%u err=%d | fast ok=%d t=%u rh=%u err=%d\n",
                        nm[i], (unsigned long)sn, snok, st, rs, ok1, t1, h1, e1, ok2, t2, h2, e2);
        }
      }
      else if (cmd == "LED 1" || cmd == "LED 0") {               // AS7341 white illumination LED (self-test lamp)
        bool on = cmd.endsWith("1");
        if (asHave) { as7341.setLEDCurrent(on ? 20 : 4); as7341.enableLED(on); }
        Serial.print(F("# as7341 led ")); Serial.println(asHave ? (on ? F("on 20 mA") : F("off")) : F("n/a (no as7341)"));
      }
      cmd = "";
    } else if (cmd.length() < 16) cmd += c;
  }
}

uint32_t ltrRead(ltr390_mode_t mode) {
  ltr.setMode(mode);
  // MAIN_STATUS bit 3 is one data-ready flag for both modes and is cleared on read. Right after a mode switch it
  // still says "new data" for the conversion the OTHER mode just finished, so the old code read the UVS registers
  // a few ms after entering UVS mode and switched back before a single UV conversion had run: UV was 0 for every
  // row while ALS tracked daylight to full scale (2026-11-04..08). Read the stale flag away, then wait for a
  // conversion made in this mode (100 ms at 18 bit, 400 ms at 20 bit).
  (void)ltr.newDataAvailable();
  uint32_t t0 = millis();
  while (!ltr.newDataAvailable()) { if (millis() - t0 > 500) return 0; }
  return (mode == LTR390_MODE_UVS) ? ltr.readUVS() : ltr.readALS();
}

void loop() {
  handleSerial();
  uint32_t now = millis();
  bool any = tslHave || asHave || ltrHave || bmpHave || shtInHave || shtExHave;
  bool all = tslHave && asHave && ltrHave && bmpHave && shtInHave && shtExHave;

  if (!any) {
    if (now - lastScan > 5000) {
      Serial.print(F("{\"seq\":")); Serial.print(seq++);
      Serial.print(F(",\"ms\":")); Serial.print(now);
      Serial.println(F(",\"error\":\"no sensors\"}"));
      tryAll();
    }
    return;
  }
  if (!all && now - lastScan > 5000) tryAll();   // retry the missing ones
  if ((int32_t)(now - nextAt) < 0) return;
  nextAt = now + PERIOD_MS;

  uint32_t tRec = millis();
  Serial.print(F("{\"seq\":")); Serial.print(seq++);
  Serial.print(F(",\"ms\":")); Serial.print(tRec);

  // ---- TSL2591 ----
  if (tslHave) {
    uint32_t lum = tsl.getFullLuminosity();
    uint16_t ir = lum >> 16, full = lum & 0xFFFF;
    if (full == 0xFFFF && ir == 0xFFFF && !tsl.begin()) { tslHave = false; Serial.println(F("}")); Serial.println(F("# tsl2591 lost")); return; }
    uint16_t top = (tslIi == 0) ? 36000 : 60000;
    bool sat = full >= top || ir >= top;
    Serial.print(F(",\"tsl\":{\"full\":")); Serial.print(full);
    Serial.print(F(",\"ir\":")); Serial.print(ir);
    Serial.print(F(",\"gain\":")); Serial.print(TSL_GAIN_X[tslGi]);
    Serial.print(F(",\"it_ms\":")); Serial.print((tslIi + 1) * 100);
    Serial.print(F(",\"lux\":")); Serial.print(tsl.calculateLux(full, ir), 4);
    if (sat) Serial.print(F(",\"sat\":1"));
    if (tslSettle) { Serial.print(F(",\"settle\":1")); tslSettle = false; }
    Serial.print(F("}"));
    if (sat) { if (tslIi > 0) { tslIi = 0; tslApply(); } else if (tslGi > 0) { tslGi--; tslApply(); } }
    else if (full < 400) { if (tslGi < 3) { tslGi++; tslApply(); } else if (tslIi < 5) { tslIi++; tslApply(); } }
    else if (full < 4000 && tslGi == 3 && tslIi < 5) { tslIi++; tslApply(); }
  }

  // ---- AS7341 ----
  if (asHave) {
    uint16_t r[12];
    uint32_t took = 0;
    if (!asReadBounded(r, took)) {
      asHave = false; asTimeouts++;
      Serial.print(F(",\"as7341\":null")); Serial.println(F("}"));
      Serial.print(F("# as7341 read timed out after ")); Serial.print(took); Serial.println(F(" ms: bus0 clocked free, re-probe in 5 s"));
      busRecover(Wire, PIN_SDA0, PIN_SCL0);
      return;
    }
    const uint8_t B[8] = { 0, 1, 2, 3, 6, 7, 8, 9 };   // F1-F8; 4,5 are duplicate ADCs, dropped
    uint16_t clear = r[10], nir = r[11];
    const uint32_t full = asFull(), hi = full - full / 20;      // >= 95 % of full scale: clipped
    bool sat = (clear >= hi);
    for (uint8_t k = 0; k < 8; k++) if (r[B[k]] >= hi) sat = true;
    Serial.print(F(",\"as7341\":{\"raw\":["));
    for (uint8_t k = 0; k < 8; k++) { if (k) Serial.print(','); Serial.print(r[B[k]]); }
    Serial.print(F("],\"clear\":")); Serial.print(clear);
    Serial.print(F(",\"nir\":")); Serial.print(nir);
    Serial.print(F(",\"gain\":")); if (asGi == 0) Serial.print(F("0.5")); else Serial.print(AS_GAIN_X[asGi]);
    Serial.print(F(",\"astep\":")); Serial.print(AS_ASTEP);
    Serial.print(F(",\"atime\":")); Serial.print(AS_ATIME);
    if (sat) Serial.print(F(",\"sat\":1"));
    if (asSettle) { Serial.print(F(",\"settle\":1")); asSettle = false; }
    Serial.print(F("}"));
    // one gain step (2x) per cycle; step down when clipped, up when the brightest band is under 10 % of full
    // scale, so a step lands between 20 % and 95 %: no hunting. Night floor to daylight is ~10 cycles.
    uint16_t peak = clear;
    for (uint8_t k = 0; k < 8; k++) if (r[B[k]] > peak) peak = r[B[k]];
    if (sat) { if (asGi > 0) { asGi--; asApply(); } }
    else if (peak < full / 10) { if (asGi < 10) { asGi++; asApply(); } }
  }

  // ---- LTR390 (UV then ALS; one mode at a time) ----
  if (ltrHave) {
    uint32_t uv = ltrRead(LTR390_MODE_UVS);
    uint32_t als = ltrRead(LTR390_MODE_ALS);
    uint32_t fullc = (1UL << LTR_RES_BITS[ltrRi]) - 1;
    bool sat = (uv >= fullc * 95 / 100) || (als >= fullc * 95 / 100);
    float uvi = (float)uv / (2300.0 * (LTR_GAIN_X[ltrGi] / 18.0) * ((float)(1UL << LTR_RES_BITS[ltrRi]) / 1048576.0));
    float lux = ((float)als * 0.6) / (LTR_GAIN_X[ltrGi] * ((float)(1UL << LTR_RES_BITS[ltrRi]) / 262144.0));   // 0.6 * ALS / (gain * t_int/100 ms); 18 bit = 100 ms = 1.0
    Serial.print(F(",\"ltr\":{\"uv\":")); Serial.print(uv);
    Serial.print(F(",\"als\":")); Serial.print(als);
    Serial.print(F(",\"gain\":")); Serial.print(LTR_GAIN_X[ltrGi]);
    Serial.print(F(",\"res\":")); Serial.print(LTR_RES_BITS[ltrRi]);
    Serial.print(F(",\"uvi\":")); Serial.print(uvi, 4);
    Serial.print(F(",\"lux\":")); Serial.print(lux, 3);
    if (sat) Serial.print(F(",\"sat\":1"));
    if (ltrSettle) { Serial.print(F(",\"settle\":1")); ltrSettle = false; }
    Serial.print(F("}"));
    if (sat) { if (ltrGi > 0) { ltrGi--; ltr.setGain((ltr390_gain_t)ltrGi); ltrSettle = true; } }
    else if (uv < 50 && als < 50) { if (ltrGi < 4) { ltrGi++; ltr.setGain((ltr390_gain_t)ltrGi); ltrSettle = true; } }
  }

  // ---- BMP280 (compensated P/T) ----
  if (bmpHave) {
    float p = bmp.readPressure();        // Pa
    float t = bmp.readTemperature();     // C
    if (isnan(p) || p <= 0) { bmpHave = false; Serial.println(F("}")); Serial.println(F("# bmp280 lost")); return; }
    Serial.print(F(",\"bmp\":{\"p_pa\":")); Serial.print(p, 1);
    Serial.print(F(",\"t_c\":")); Serial.print(t, 2);
    Serial.print(F("}"));
  }

  // ---- SHT85 internal (raw ticks + converted) ----
  if (shtInHave) {
    if (!shtIn.read()) { shtInHave = false; Serial.println(F("}")); Serial.println(F("# sht85 internal lost")); return; }
    Serial.print(F(",\"sht_in\":{\"t_raw\":")); Serial.print(shtIn.getRawTemperature());
    Serial.print(F(",\"rh_raw\":")); Serial.print(shtIn.getRawHumidity());
    Serial.print(F(",\"t_c\":")); Serial.print(shtIn.getTemperature(), 2);
    Serial.print(F(",\"rh\":")); Serial.print(shtIn.getHumidity(), 1);
    Serial.print(F("}"));
  }

  // ---- SHT85 external (raw ticks + converted) ----
  if (shtExHave) {
    if (!shtEx.read()) { shtExHave = false; Serial.println(F("}")); Serial.println(F("# sht85 external lost")); return; }
    Serial.print(F(",\"sht_ex\":{\"t_raw\":")); Serial.print(shtEx.getRawTemperature());
    Serial.print(F(",\"rh_raw\":")); Serial.print(shtEx.getRawHumidity());
    Serial.print(F(",\"t_c\":")); Serial.print(shtEx.getTemperature(), 2);
    Serial.print(F(",\"rh\":")); Serial.print(shtEx.getHumidity(), 1);
    Serial.print(F("}"));
  }

  Serial.print(F(",\"loop_ms\":")); Serial.print(millis() - tRec);   // how long this record took; the watchdog bites at 15 s
  Serial.print(F(",\"rst\":")); Serial.print(rstReason);
  if (asTimeouts) { Serial.print(F(",\"as_timeouts\":")); Serial.print(asTimeouts); }
  Serial.println(F("}"));
}
