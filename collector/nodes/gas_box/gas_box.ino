// gas_box - ESP32 metal-oxide (MQ) gas-array node for the at-home gas box.
//
// Electronic nose: 9 MQ sensors (one of each type), read as analog voltages through a 2:1 divider
// and a CD74HC4067 mux into an ADS1256 (24-bit SPI). SHT85 + BMP280 on I2C ride along for the
// temperature/humidity compensation MQ sensors need. Design + wiring: docs/GAS_BOX.md.
//
//   MQ AO (0-5V) -> 2:1 divider -> CD74HC4067 ch0..8 -> ADS1256 AIN0 (vs AINCOM) -> ESP32
//   Mux channel -> sensor:  0=MQ2 1=MQ3 2=MQ4 3=MQ5 4=MQ6 5=MQ7 6=MQ8 7=MQ9 8=MQ135
//   MQ-7 (ch5) and MQ-9 (ch7) heaters are CYCLED (CO is read at low heater temp); the other 7 run
//   5V continuous off the heater bus (no GPIO). Cycle = 60 s high (5V) / 90 s low (~1.4/1.5 V via
//   PWM-for-equal-power through a 2N2222). Read Rs at end-of-phase; "valid":1 marks that window.
//
// Raw ADS1256 counts are the ground truth; Rs/R0 + temp/RH compensation are analysis-side (the
// collector never chooses or discards). One JSON line/cycle (~1/s), 115200. Example:
//   {"seq":12,"ms":13456,
//    "mq":{"2":84211,"3":...,"4":...,"5":...,"6":...,"8":...,"135":...},
//    "mq7":{"adc":91233,"phase":"low","valid":1},
//    "mq9":{"adc":77120,"phase":"high","valid":0},
//    "sht":{"t_raw":25310,"rh_raw":28900,"t_c":22.56,"rh":44.1},
//    "bmp":{"p_pa":101320.4,"t_c":21.9}}
// Boot banner carries the constants (div ratio, ADS vref, heater Vcc). '#' lines are comments.
// Serial command: "ID?" -> "ID <node> gas_box <version>".
//
// Build: arduino-cli compile --fqbn esp32:esp32:esp32 nodes/gas_box
// Libs:  Adafruit BMP280, SHT85 (Rob Tillaart) (+ Adafruit Unified Sensor, BusIO). ADS1256 inline.
// Note: ADS1256 timing is compile-verified here; expect a little bench tuning of the SPI
//       clock / settling delays against the actual QYF-0722 board.

#include <Wire.h>
#include <SPI.h>
#include <Adafruit_Sensor.h>
#include <Adafruit_BMP280.h>
#include "SHT85.h"

// ---- identity ----------------------------------------------------------------
// TODO(on arrival): set NODE_NAME to the node-N assigned to this ESP32, and set the plugin's
// expect_id to "<node-N> gas_box".
#define NODE_NAME  "gas-box"
#define FW_NAME    "gas_box"
#define FW_VERSION "2026-10-27"
#define PERIOD_MS  1000

// ---- pins (see docs/GAS_BOX.md pin map) --------------------------------------
#define ADS_SCLK 18
#define ADS_MISO 19          // ADS1256 DOUT
#define ADS_MOSI 23          // ADS1256 DIN
#define ADS_CS    5
#define ADS_DRDY 35          // input-only pin, fine for DRDY
#define MUX_S0   13
#define MUX_S1   27
#define MUX_S2   32
#define MUX_S3   33
#define PIN_SDA  21
#define PIN_SCL  22
#define MQ7_HEAT 16
#define MQ9_HEAT 17

// ---- constants carried in the record -----------------------------------------
#define DIV_RATIO 2.0        // 2:1 external divider on each MQ AO
#define ADS_VREF  2.5        // ADS1256 reference (V) -> full-scale +/-VREF at PGA=1
#define HEAT_VCC  5.0        // heater bus (V)

// ---- MQ channel map ----------------------------------------------------------
const uint8_t MQ_CH[9]   = { 0, 1, 2, 3, 4, 5, 6, 7, 8 };
const char*   MQ_NAME[9] = { "2", "3", "4", "5", "6", "7", "8", "135", "" };  // see note below
// Continuous sensors reported under "mq": MQ-2,3,4,5,6,8,135 (channels 0,1,2,3,4,6,8).
// Cycled sensors reported separately: MQ-7 (ch5), MQ-9 (ch7).
const uint8_t CONT_CH[7]   = { 0, 1, 2, 3, 4, 6, 8 };
const char*   CONT_NAME[7] = { "2", "3", "4", "5", "6", "8", "135" };
#define MQ7_CH 5
#define MQ9_CH 7

// ---- heater cycle (ms) -------------------------------------------------------
#define HIGH_MS 60000UL
#define LOW_MS  90000UL
#define VALID_WIN_MS 1000UL          // end-of-phase read window
#define PWM_FREQ 1000
#define PWM_RES  8                   // 0..255
#define MQ7_LOW_DUTY 20              // ~1.4V equiv power: (1.4/5)^2*255
#define MQ9_LOW_DUTY 23              // ~1.5V equiv power: (1.5/5)^2*255

struct Cycle { uint8_t pin; uint8_t lowDuty; uint32_t t0; bool high; };
Cycle mq7 = { MQ7_HEAT, MQ7_LOW_DUTY, 0, true };
Cycle mq9 = { MQ9_HEAT, MQ9_LOW_DUTY, 0, true };

// ============================== ADS1256 (inline SPI driver) ==================
SPISettings adsSpi(1700000, MSBFIRST, SPI_MODE1);
bool adsHave = false;

void adsCmd(uint8_t c) { SPI.transfer(c); }
uint8_t adsRReg(uint8_t reg) {
  digitalWrite(ADS_CS, LOW);
  SPI.transfer(0x10 | reg); SPI.transfer(0x00);
  delayMicroseconds(10);
  uint8_t v = SPI.transfer(0xFF);
  digitalWrite(ADS_CS, HIGH);
  return v;
}
void adsWReg(uint8_t reg, uint8_t val) {
  digitalWrite(ADS_CS, LOW);
  SPI.transfer(0x50 | reg); SPI.transfer(0x00); SPI.transfer(val);
  digitalWrite(ADS_CS, HIGH);
}
bool adsBegin() {
  SPI.beginTransaction(adsSpi);
  digitalWrite(ADS_CS, LOW); adsCmd(0xFE); digitalWrite(ADS_CS, HIGH);   // RESET
  delay(5);
  digitalWrite(ADS_CS, LOW); adsCmd(0x0F); digitalWrite(ADS_CS, HIGH);   // SDATAC
  delayMicroseconds(10);
  uint8_t status = adsRReg(0x00);                                         // STATUS: id in [7:4]
  adsWReg(0x00, 0x06);   // STATUS: BUFEN=1 (hi-Z input), ACAL=1, ORDER MSB
  adsWReg(0x02, 0x00);   // ADCON: PGA=1, clkout off
  adsWReg(0x03, 0x82);   // DRATE: 100 SPS (plenty for slow gas; quiet)
  digitalWrite(ADS_CS, LOW); adsCmd(0xF0); digitalWrite(ADS_CS, HIGH);   // SELFCAL
  delay(10);
  SPI.endTransaction();
  adsHave = ((status >> 4) == 0x03);   // ADS125x factory id nibble
  return adsHave;
}
// single-ended read of AINx vs AINCOM; returns 24-bit sign-extended count
int32_t adsReadSE(uint8_t ch) {
  SPI.beginTransaction(adsSpi);
  digitalWrite(ADS_CS, LOW);
  SPI.transfer(0x51); SPI.transfer(0x00); SPI.transfer((ch << 4) | 0x08);  // WREG MUX = ch vs AINCOM(8)
  adsCmd(0xFC); adsCmd(0x00);                                              // SYNC + WAKEUP
  digitalWrite(ADS_CS, HIGH);
  uint32_t t0 = millis();
  while (digitalRead(ADS_DRDY) == HIGH) { if (millis() - t0 > 50) { SPI.endTransaction(); return 0x7FFFFFFF; } }
  digitalWrite(ADS_CS, LOW);
  adsCmd(0x01);                                                            // RDATA
  delayMicroseconds(10);
  uint32_t v = ((uint32_t)SPI.transfer(0xFF) << 16) | ((uint32_t)SPI.transfer(0xFF) << 8) | SPI.transfer(0xFF);
  digitalWrite(ADS_CS, HIGH);
  SPI.endTransaction();
  if (v & 0x800000) v |= 0xFF000000;   // sign-extend 24->32
  return (int32_t)v;
}
void muxSelect(uint8_t ch) {
  digitalWrite(MUX_S0, ch & 1); digitalWrite(MUX_S1, (ch >> 1) & 1);
  digitalWrite(MUX_S2, (ch >> 2) & 1); digitalWrite(MUX_S3, (ch >> 3) & 1);
  delayMicroseconds(50);               // mux + source settle
}
int32_t readMux(uint8_t ch) { muxSelect(ch); return adsReadSE(0); }

// ============================== BMP280 + SHT85 ================================
Adafruit_BMP280 bmp(&Wire);
bool bmpHave = false;
SHT85 sht(0x44, &Wire);
bool shtHave = false;

// ---- shared ------------------------------------------------------------------
uint32_t seq = 0, nextAt = 0, lastScan = 0;
String cmd;

void heaterUpdate(Cycle &c, uint32_t now) {
  uint32_t dur = c.high ? HIGH_MS : LOW_MS;
  if (now - c.t0 >= dur) { c.high = !c.high; c.t0 = now; ledcWrite(c.pin, c.high ? 255 : c.lowDuty); }
}
bool inValidWindow(const Cycle &c, uint32_t now) {
  uint32_t dur = c.high ? HIGH_MS : LOW_MS;
  return (now - c.t0) >= (dur - VALID_WIN_MS);
}

void tryAll() {
  lastScan = millis();
  if (!adsHave) { if (adsBegin()) Serial.println(F("# ads1256 found")); else Serial.println(F("# ads1256 NOT found (SPI)")); }
  if (!bmpHave) { if (bmp.begin(0x76) || bmp.begin(0x77)) { bmpHave = true; bmp.setSampling(Adafruit_BMP280::MODE_NORMAL, Adafruit_BMP280::SAMPLING_X2, Adafruit_BMP280::SAMPLING_X16, Adafruit_BMP280::FILTER_X4, Adafruit_BMP280::STANDBY_MS_250); Serial.println(F("# bmp280 found")); } else Serial.println(F("# bmp280 NOT found")); }
  if (!shtHave) { if (sht.begin()) { shtHave = true; Serial.println(F("# sht85 found")); } else Serial.println(F("# sht85 NOT found")); }
}

void setup() {
  Serial.begin(115200);
  delay(50);
  pinMode(ADS_CS, OUTPUT); digitalWrite(ADS_CS, HIGH);
  pinMode(ADS_DRDY, INPUT);
  pinMode(MUX_S0, OUTPUT); pinMode(MUX_S1, OUTPUT); pinMode(MUX_S2, OUTPUT); pinMode(MUX_S3, OUTPUT);
  SPI.begin(ADS_SCLK, ADS_MISO, ADS_MOSI, ADS_CS);
  Wire.begin(PIN_SDA, PIN_SCL); Wire.setClock(400000);
  ledcAttach(MQ7_HEAT, PWM_FREQ, PWM_RES); ledcWrite(MQ7_HEAT, 255);   // start both in high phase
  ledcAttach(MQ9_HEAT, PWM_FREQ, PWM_RES); ledcWrite(MQ9_HEAT, 255);
  mq7.t0 = mq9.t0 = millis();
  Serial.println(F("# " NODE_NAME " " FW_NAME " " FW_VERSION));
  Serial.print(F("# const div=")); Serial.print(DIV_RATIO);
  Serial.print(F(" ads_vref=")); Serial.print(ADS_VREF);
  Serial.print(F(" heat_vcc=")); Serial.println(HEAT_VCC);
  tryAll();
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      cmd.trim();
      if (cmd == "ID?") Serial.println(F("ID " NODE_NAME " " FW_NAME " " FW_VERSION));
      cmd = "";
    } else if (cmd.length() < 16) cmd += c;
  }
}

void loop() {
  handleSerial();
  uint32_t now = millis();
  heaterUpdate(mq7, now);
  heaterUpdate(mq9, now);

  if (!(adsHave || bmpHave || shtHave)) { if (now - lastScan > 5000) { Serial.print(F("{\"seq\":")); Serial.print(seq++); Serial.print(F(",\"ms\":")); Serial.print(now); Serial.println(F(",\"error\":\"no sensors\"}")); tryAll(); } return; }
  if (!(adsHave && bmpHave && shtHave) && now - lastScan > 5000) tryAll();
  if ((int32_t)(now - nextAt) < 0) return;
  nextAt = now + PERIOD_MS;

  Serial.print(F("{\"seq\":")); Serial.print(seq++);
  Serial.print(F(",\"ms\":")); Serial.print(millis());

  // ---- MQ array ----
  if (adsHave) {
    // continuous sensors
    Serial.print(F(",\"mq\":{"));
    for (uint8_t i = 0; i < 7; i++) {
      if (i) Serial.print(',');
      Serial.print('"'); Serial.print(CONT_NAME[i]); Serial.print(F("\":"));
      Serial.print(readMux(CONT_CH[i]));
    }
    Serial.print(F("}"));
    // cycled: MQ-7
    int32_t a7 = readMux(MQ7_CH);
    Serial.print(F(",\"mq7\":{\"adc\":")); Serial.print(a7);
    Serial.print(F(",\"phase\":\"")); Serial.print(mq7.high ? F("high") : F("low")); Serial.print(F("\""));
    Serial.print(F(",\"valid\":")); Serial.print(inValidWindow(mq7, now) ? 1 : 0);
    Serial.print(F("}"));
    // cycled: MQ-9
    int32_t a9 = readMux(MQ9_CH);
    Serial.print(F(",\"mq9\":{\"adc\":")); Serial.print(a9);
    Serial.print(F(",\"phase\":\"")); Serial.print(mq9.high ? F("high") : F("low")); Serial.print(F("\""));
    Serial.print(F(",\"valid\":")); Serial.print(inValidWindow(mq9, now) ? 1 : 0);
    Serial.print(F("}"));
  }

  // ---- SHT85 ----
  if (shtHave) {
    if (!sht.read()) { shtHave = false; Serial.println(F("}")); Serial.println(F("# sht85 lost")); return; }
    Serial.print(F(",\"sht\":{\"t_raw\":")); Serial.print(sht.getRawTemperature());
    Serial.print(F(",\"rh_raw\":")); Serial.print(sht.getRawHumidity());
    Serial.print(F(",\"t_c\":")); Serial.print(sht.getTemperature(), 2);
    Serial.print(F(",\"rh\":")); Serial.print(sht.getHumidity(), 1);
    Serial.print(F("}"));
  }

  // ---- BMP280 ----
  if (bmpHave) {
    float p = bmp.readPressure();
    if (isnan(p) || p <= 0) { bmpHave = false; Serial.println(F("}")); Serial.println(F("# bmp280 lost")); return; }
    Serial.print(F(",\"bmp\":{\"p_pa\":")); Serial.print(p, 1);
    Serial.print(F(",\"t_c\":")); Serial.print(bmp.readTemperature(), 2);
    Serial.print(F("}"));
  }

  Serial.println(F("}"));
}
