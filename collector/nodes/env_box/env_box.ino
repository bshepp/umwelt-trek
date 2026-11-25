// env_box - ESP32 temperature / humidity / barometric pressure node (owner, 2026-11-20: "a tiny humidity,
// temperature, and barometric pressure box ... an important measurement that shouldnt wait until its built
// as a 2ndary to another box").
//
// Sensors, all 3.3 V, no level shifting, no mux:
//   -- Bus 0 (Wire,  SDA=21 SCL=22) --
//   BMP280  0x76 (or 0x77)  pressure + temperature
//   SHT85   0x44            humidity + temperature            -> "sht0"
//   -- Bus 1 (Wire1, SDA=25 SCL=26), optional --
//   SHT85   0x44            a second humidity + temperature   -> "sht1"
// The SHT85 has one fixed address, so a second one needs the second bus (same reason as in optical_box).
// Blocks are named by BUS, not by place: where each sensor sits (in the air path, beside the ESP32, on a
// lead outside) is a fact about the build and belongs in the box's record, not in the firmware.
//
// Same fleet contract as optical_box: USB serial 115200, "ID?" -> "ID <node> env_box <version>", one JSON
// line a second, only the sensors that are present appear, a missing or lost one is retried every 5 s and
// reported on a '#' line. So: flash once, then watch each sensor appear as it is wired.
//   {"seq":12,"ms":13456,"bmp":{"p_pa":101320.4,"t_c":21.38},
//    "sht0":{"t_raw":25310,"rh_raw":28900,"t_c":22.56,"rh":44.1},"loop_ms":31,"rst":1}
// Ground truth: SHT85 raw 16-bit ticks (t_c and rh are the datasheet conversion of them); for the BMP280 its
// compensated P/T (the compensation is the chip's own factory calibration).
// Commands: "ID?", "BUS?" (line check: each I2C pin floating / pulled up), "SHT?" (serial number + status).
//
// Self-heating: the ESP32 and its regulator run warm. A sensor in the same still air reads high in
// temperature and low in humidity. Keep the sensors on leads, below or upwind of the board, WiFi unused
// (this sketch never starts the radio). The BMP280's own t_c against the SHT85's is a first check.
//
// Build: arduino-cli compile --fqbn esp32:esp32:esp32 nodes/env_box
// Libs:  Adafruit BMP280, SHT85 (Rob Tillaart) (+ Adafruit Unified Sensor, BusIO).

#include <Wire.h>
#include <Adafruit_Sensor.h>
#include <Adafruit_BMP280.h>
#include "SHT85.h"
#include "esp_task_wdt.h"
#include "esp_system.h"

// ---- identity ----------------------------------------------------------------
// Set NODE_NAME to the board this is flashed on. The CP2102 on these devkits has the same
// USB serial ("0001") on every board, so the ID reply is the only identity software can trust; the
// collector's plugin looks for it on every CP2102 port (usb_id 10c4:ea60).
#define NODE_NAME  "node-23"
#define FW_NAME    "env_box"
#define FW_VERSION "2026-11-20a"
#define PERIOD_MS  1000

#define PIN_SDA0 21
#define PIN_SCL0 22
#define PIN_SDA1 25
#define PIN_SCL1 26
#define WDT_TIMEOUT_MS 15000

Adafruit_BMP280 bmp(&Wire);
bool bmpHave = false;
uint8_t bmpAddr = 0x76;
SHT85 sht0(0x44, &Wire);
SHT85 sht1(0x44, &Wire1);
bool sht0Have = false, sht1Have = false, sht1Seen = false;   // sht1Seen: bus 1 had a sensor once, so retry it if lost

int rstReason = 0;                                // esp_reset_reason() at boot; 1 power-on, 3 software, 5 task watchdog
uint32_t seq = 0, nextAt = 0, lastScan = 0;
String cmd;

void scanBus(TwoWire &bus, const __FlashStringHelper *label) {
  Serial.print(F("# i2c")); Serial.print(label); Serial.print(':');
  uint8_t n = 0;
  bus.setClock(100000);                           // scan slowly: a bare sensor on weak pull-ups still ACKs
  for (uint8_t a = 8; a < 120; a++) {
    bus.beginTransmission(a);
    if (bus.endTransmission() == 0) { Serial.print(F(" 0x")); Serial.print(a, HEX); n++; }
  }
  if (!n) Serial.print(F(" nothing answered"));
  Serial.println();
  bus.setClock(400000);
}

// Each I2C pin read as a plain input, then with the ESP32's weak pull-up, after discharging the line.
// 1/1 = pulled high by the sensor board (powered, pull-ups present); 0/1 = floating (nothing wired or no
// power); 0/0 = held low (short to ground or a stuck device).
void lineCheck() {
  Wire.end(); Wire1.end();
  const uint8_t pins[4] = {PIN_SDA0, PIN_SCL0, PIN_SDA1, PIN_SCL1};
  const char *names[4] = {"sda0", "scl0", "sda1", "scl1"};
  Serial.print(F("# lines float/pullup (1=high):"));
  for (int i = 0; i < 4; i++) {
    pinMode(pins[i], OUTPUT); digitalWrite(pins[i], LOW); delay(2);
    pinMode(pins[i], INPUT);        delayMicroseconds(300); int f = digitalRead(pins[i]);
    pinMode(pins[i], INPUT_PULLUP); delayMicroseconds(300); int u = digitalRead(pins[i]);
    pinMode(pins[i], INPUT);
    Serial.printf(" %s=%d/%d", names[i], f, u);
  }
  Serial.println();
  Wire.begin(PIN_SDA0, PIN_SCL0);  Wire.setClock(400000);
  Wire1.begin(PIN_SDA1, PIN_SCL1); Wire1.setClock(400000);
}

// Nine clock pulses and a STOP: frees a bus a sensor is holding after a cut transfer.
void busRecover(TwoWire &bus, uint8_t sda, uint8_t scl) {
  bus.end();
  pinMode(sda, INPUT_PULLUP); pinMode(scl, OUTPUT); digitalWrite(scl, HIGH); delayMicroseconds(5);
  for (uint8_t i = 0; i < 9 && !digitalRead(sda); i++) {
    digitalWrite(scl, LOW); delayMicroseconds(5); digitalWrite(scl, HIGH); delayMicroseconds(5);
  }
  pinMode(sda, OUTPUT); digitalWrite(sda, LOW); delayMicroseconds(5);
  digitalWrite(scl, HIGH); delayMicroseconds(5); digitalWrite(sda, HIGH); delayMicroseconds(5);
  pinMode(sda, INPUT_PULLUP); pinMode(scl, INPUT_PULLUP);
  bus.begin(sda, scl); bus.setClock(400000);
}

void tryAll() {
  lastScan = millis();
  scanBus(Wire, F("0")); scanBus(Wire1, F("1"));
  if (!bmpHave) {
    if (bmp.begin(0x76)) { bmpHave = true; bmpAddr = 0x76; }
    else if (bmp.begin(0x77)) { bmpHave = true; bmpAddr = 0x77; }
    if (bmpHave) {
      // x16 pressure with the IIR filter: about 1.3 Pa rms (11 cm of height); one fresh value well inside a second
      bmp.setSampling(Adafruit_BMP280::MODE_NORMAL, Adafruit_BMP280::SAMPLING_X2, Adafruit_BMP280::SAMPLING_X16,
                      Adafruit_BMP280::FILTER_X4, Adafruit_BMP280::STANDBY_MS_250);
      Serial.print(F("# bmp280 found 0x")); Serial.println(bmpAddr, HEX);
    } else Serial.println(F("# bmp280 NOT found (0x76/0x77 bus0)"));
  }
  if (!sht0Have) { if (sht0.begin()) { sht0Have = true; Serial.println(F("# sht85 found on bus0")); } else Serial.println(F("# sht85 NOT found (0x44 bus0)")); }
  if (!sht1Have) { if (sht1.begin()) { sht1Have = sht1Seen = true; Serial.println(F("# sht85 found on bus1")); } else if (sht1Seen) Serial.println(F("# sht85 NOT found (0x44 bus1)")); }   // optional: silent if never present
}

void setup() {
  Serial.begin(115200);
  delay(50);
  pinMode(PIN_SDA0, INPUT_PULLUP); pinMode(PIN_SCL0, INPUT_PULLUP); pinMode(PIN_SDA1, INPUT_PULLUP); pinMode(PIN_SCL1, INPUT_PULLUP);
  Wire.begin(PIN_SDA0, PIN_SCL0);  Wire.setClock(400000);
  Wire1.begin(PIN_SDA1, PIN_SCL1); Wire1.setClock(400000);
  Serial.println(F("# " NODE_NAME " " FW_NAME " " FW_VERSION));
  rstReason = (int)esp_reset_reason();
  esp_task_wdt_config_t wdt = { .timeout_ms = WDT_TIMEOUT_MS, .idle_core_mask = 0, .trigger_panic = true };
  esp_task_wdt_reconfigure(&wdt);
  enableLoopWDT();                                // fed once per loop() pass; a hang costs a restart, not a night
  Serial.print(F("# reset reason ")); Serial.print(rstReason); Serial.println(F(" (5 = task watchdog)"));
  lineCheck();
  tryAll();
}

void shtReport(SHT85 &s, const char *name) {
  uint32_t sn = 0; bool snok = s.getSerialNumber(sn, false);
  uint16_t st = s.readStatus();
  Serial.printf("# sht85 %s: serial=%lu(ok %d) status=0x%04X\n", name, (unsigned long)sn, snok, st);
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      cmd.trim();
      if (cmd == "ID?") Serial.println(F("ID " NODE_NAME " " FW_NAME " " FW_VERSION));
      else if (cmd == "BUS?") lineCheck();
      else if (cmd == "SHT?") { if (sht0Have) shtReport(sht0, "bus0"); if (sht1Have) shtReport(sht1, "bus1"); }
      cmd = "";
    } else if (cmd.length() < 16) cmd += c;
  }
}

// One SHT85 block. false = the read failed: the caller ends the line and marks the sensor lost.
bool shtBlock(SHT85 &s, const __FlashStringHelper *key) {
  if (!s.read()) return false;
  Serial.print(F(",\"")); Serial.print(key); Serial.print(F("\":{\"t_raw\":")); Serial.print(s.getRawTemperature());
  Serial.print(F(",\"rh_raw\":")); Serial.print(s.getRawHumidity());
  Serial.print(F(",\"t_c\":")); Serial.print(s.getTemperature(), 2);
  Serial.print(F(",\"rh\":")); Serial.print(s.getHumidity(), 1);
  Serial.print(F("}"));
  return true;
}

void loop() {
  handleSerial();
  uint32_t now = millis();
  bool any = bmpHave || sht0Have || sht1Have;

  if (!any) {
    if (now - lastScan > 5000) {
      Serial.print(F("{\"seq\":")); Serial.print(seq++);
      Serial.print(F(",\"ms\":")); Serial.print(now);
      Serial.println(F(",\"error\":\"no sensors\"}"));
      tryAll();
    }
    return;
  }
  if ((!(bmpHave && sht0Have) || (sht1Seen && !sht1Have)) && now - lastScan > 5000) tryAll();   // retry the missing ones (bus 1 is optional)
  if ((int32_t)(now - nextAt) < 0) return;
  nextAt = now + PERIOD_MS;

  uint32_t tRec = millis();
  Serial.print(F("{\"seq\":")); Serial.print(seq++);
  Serial.print(F(",\"ms\":")); Serial.print(tRec);

  if (bmpHave) {
    float p = bmp.readPressure();        // Pa
    float t = bmp.readTemperature();     // C
    if (isnan(p) || p <= 0) { bmpHave = false; Serial.println(F("}")); Serial.println(F("# bmp280 lost")); busRecover(Wire, PIN_SDA0, PIN_SCL0); return; }
    Serial.print(F(",\"bmp\":{\"p_pa\":")); Serial.print(p, 1);
    Serial.print(F(",\"t_c\":")); Serial.print(t, 2);
    Serial.print(F("}"));
  }
  if (sht0Have && !shtBlock(sht0, F("sht0"))) { sht0Have = false; Serial.println(F("}")); Serial.println(F("# sht85 bus0 lost")); busRecover(Wire, PIN_SDA0, PIN_SCL0); return; }
  if (sht1Have && !shtBlock(sht1, F("sht1"))) { sht1Have = false; Serial.println(F("}")); Serial.println(F("# sht85 bus1 lost")); busRecover(Wire1, PIN_SDA1, PIN_SCL1); return; }

  Serial.print(F(",\"loop_ms\":")); Serial.print(millis() - tRec);
  Serial.print(F(",\"rst\":")); Serial.print(rstReason);
  Serial.println(F("}"));
}
