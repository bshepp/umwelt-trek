// imu_box - node-1 (Teensy 4.1) reading inertial sensors behind a PCA9548A I2C mux. See docs/IMU_BOX.md.
//
// Stage 1: three GY-521 (MPU-6050) on mux channels 0, 1, 2 (X face, Y face, Z face).
// Wiring: Teensy 3.3V/GND -> mux VIN/GND and each GY-521 VCC/GND; pin 18 SDA, pin 19 SCL -> mux; mux SDn/SCn -> sensor.
//
// Output (USB serial), text for bring-up, one JSON line per tick:
//   {"seq":7,"us":1234567,"imu":[[ch,dt_us,ax,ay,az,gx,gy,gz,temp], ...]}
//   - raw int16 counts straight from the chip; dt_us = microseconds from the tick to that sensor's read
//     (the three reads are sequential over I2C, a few hundred microseconds apart);
//   - a sensor that did not answer is given as [ch,null].
// A "hello" line with the scale factors and what was found on each channel is sent at boot and on "INFO?".
// Lines starting with '#' are comments. Commands: "ID?", "INFO?", "RATE <hz>" (1..200 in text mode).
// DIRECT MODE (bring-up): if no mux answers at 0x70, a single MPU-6050 wired straight to pins 18/19 is read as
// channel 0 and the other channels stay empty. The hello line says "mux":false.
//
// THERMAL (2026-10-07): a FLIR Lepton 3.5 (160 x 120, radiometric) on a plain breakout board.
// Wiring: breakout GND -> GND, VIN -> 3.3V, CS -> pin 10, CLK -> pin 13, MISO -> pin 12 (MOSI unused),
//   SDA -> pin 17, SCL -> pin 16 (the Teensy's second I2C bus, so the IMU mux on 18/19 is left alone).
// The image does not leave the box: each frame is reduced here to numbers, one line every THMS milliseconds:
//   {"th":{"seq":3,"us":1234567,"min":29012,"max":30544,"mean":29390,"hot":[x,y],"cold":[x,y],
//          "grid":[192 cell means, 16 x 12, row by row],"frames":57,"seg_err":2,"resync":0}}
//   values are the Lepton's own counts: 0.01 K on a Lepton 3.5 as delivered (TLinear), so 29315 = 20.00 C.
// Commands: "TH ON", "TH OFF", "THMS <100..60000>", and "THFRAME?" = one full frame as hex, for aiming the
//   camera during bring-up only (the collector never asks for it).
// Timing: a segment is read in one 4 ms burst, so an IMU tick can start up to 4 ms late (its "us" is the true
//   time), and an IMU read can make the Lepton lose a segment: that frame is dropped and the next one used.
//   The counters in each line say how often. After 1.5 s without a good segment the link is re-synchronised.
// Pin 13 is the SPI clock now, so the once-a-second LED blink is gone: the LED glows while frames are read.
// Not yet: binary frames (COLLECTOR_V3 step 3), the GY-271 magnetometers (stage 2), the ICM-20948 (stage 3).
//
// Build: arduino-cli compile --fqbn teensy:avr:teensy41:speed=150 nodes/imu_box
//   (150 MHz, not 600: a fraction of the current, so less RF noise and a smaller magnetic field near the
//   magnetometers, and it runs cool in a closed shielded box. NOT 24 MHz: USB did not come up at
//   that speed on node-1 (2026-10-04) and the board had to be recovered with its program button.)

#include <Wire.h>
#include <SPI.h>
#include "lepton_vospi.h"

#define NODE_NAME  "node-2"     // node-1 retired from this box 2026-10-18 (its 3.3 V rail read 5 V)
#define FW_NAME    "imu_box"
#define FW_VERSION "2026-11-01b"
#define MUX_ADDR   0x70
#define MPU_ADDR   0x68
#define MAG_ADDR   0x0D           // QMC5883L (GY-271 / HW-246 boards), stage 2 (2026-11-01)
bool busSda = false, busScl = false;   // idle levels of SDA/SCL read as inputs before any I2C traffic
bool busIdleHigh();
#define N_IMU      3
uint8_t IMU_CH[N_IMU] = { 0, 5, 7 };          // mux channels as wired 2026-10-18 (owner: SD0/SC0, SD5/SC5, SD7/SC7); "CH a,b,c" changes them
const char *IMU_FACE[N_IMU] = { "X", "Y", "Z" };
// Magnetometers (stage 2, 2026-11-01): three QMC5883L behind the same mux. MUXSCAN? found them on channels 1, 4, 6;
// owner: ch 1 = the board parallel to the aft wall (X), ch 6 = parallel to the port wall (Y), ch 4 = the one parallel
// to the lid, now on the baseplate (Z) - the owner said "6" twice, ch 4 = Z is the reading of that. "MAGCH a,b,c" re-maps.
#define N_MAG      3
uint8_t MAG_CH[N_MAG] = { 1, 6, 4 };
const char *MAG_FACE[N_MAG] = { "X", "Y", "Z" };
bool magOk[N_MAG]; uint8_t magId[N_MAG];
// QMC5883L: continuous mode, ODR 200 Hz, range +-8 G (3000 LSB/G), OSR 512; data regs 0x00..0x05 little-endian X,Y,Z
#define MAG_CTRL1  0x1D

// MPU-6050 settings: gyro +-500 dps (65.5 LSB/dps), accel +-4 g (8192 LSB/g), low-pass 44 Hz, 1 kHz internal rate
#define GYRO_FS_BITS  0x08
#define ACCEL_FS_BITS 0x08
#define DLPF_BITS     0x03

uint16_t rateHz = 50;
uint32_t seq = 0, lastInit = 0;
elapsedMicros sinceTick;
bool ok[N_IMU]; uint8_t who[N_IMU]; uint8_t cfgG[N_IMU], cfgA[N_IMU];   // read-back of GYRO_CONFIG / ACCEL_CONFIG
bool muxPresent = false;
String line;

// ---- ADS131M08 (the sense coil's ADC, 2026-11-01) ----
// Breakout on SPI1: SCLK 27, MOSI 26, MISO 1, CS 0, DRDY 2, RST 3; 5 V from VIN, GND; its 3V3 pin left unconnected.
// The chip streams 8 channels at fCLK/2/OSR = 8.192 MHz / 2 / 1024 = 4 kSPS, 24-bit words, one 30-byte frame per DRDY:
// [status/response][ch0..ch7][crc]. The ISR grabs each frame and accumulates per-channel stats; once a second the loop
// prints {"adc":{...}} (mean, AC rms, min, max in counts per channel, and the frame count = the real rate). Raw
// full-rate streaming is a later step (binary frames, COLLECTOR_V3 step 3). Coil on IN0 (IN0- to AGND), PGA 32 to start.
#define ADC_CS     0
#define ADC_DRDY   2
#define ADC_RST    3
#define ADC_NCH    8
SPISettings adcSpi(8000000, MSBFIRST, SPI_MODE1);
volatile bool adcOk = false; uint16_t adcId = 0, adcStatus = 0;
uint8_t adcGainCode[ADC_NCH] = { 5, 0, 0, 0, 0, 0, 0, 0 };     // gain = 2^code: ch0 = 32
volatile uint32_t adcFrames = 0, adcDrdyMissed = 0;
volatile int64_t adcSum[ADC_NCH]; volatile double adcSq[ADC_NCH]; volatile int32_t adcMin[ADC_NCH], adcMax[ADC_NCH]; volatile uint32_t adcN = 0;
volatile int32_t adcLast[ADC_NCH];
elapsedMillis sinceAdcOut;

// ---- thermal (Lepton 3.5) ----
#define TH_CS      10
#define TH_SPI_HZ  20000000
#define CCI_ADDR   0x2A
SPISettings thSpi(TH_SPI_HZ, MSBFIRST, SPI_MODE3);
DMAMEM Vospi vospi;
DMAMEM uint8_t thSeg[TH_PKTS][TH_PKT];
bool thOn = false, thSeen = false, thPaused = false, thDump = false, cciPresent = false;
uint16_t thPeriodMs = 1000, cciStatus = 0;
uint32_t thSeq = 0, thResync = 0, thPauseUntil = 0;
elapsedMillis sinceThGood, sinceThOut;

void thRead(uint8_t *buf) {
  SPI.beginTransaction(thSpi);
  digitalWriteFast(TH_CS, LOW);
  SPI.transfer(NULL, buf, TH_PKT);
  digitalWriteFast(TH_CS, HIGH);
  SPI.endTransaction();
}
void cciProbe() {                                       // the Lepton's control bus: only "is it there" and its status word
  Wire1.beginTransmission(CCI_ADDR); Wire1.write(0x00); Wire1.write(0x02);
  cciPresent = (Wire1.endTransmission() == 0);
  if (cciPresent && Wire1.requestFrom((uint8_t)CCI_ADDR, (uint8_t)2) == 2) { cciStatus = Wire1.read() << 8; cciStatus |= Wire1.read(); }
}
void thReport() {
  static ThStats st;
  thStats(vospi.frame, st);
  Serial.print(F("{\"th\":{\"seq\":")); Serial.print(thSeq++);
  Serial.print(F(",\"us\":")); Serial.print(micros());
  Serial.print(F(",\"min\":")); Serial.print(st.min);
  Serial.print(F(",\"max\":")); Serial.print(st.max);
  Serial.print(F(",\"mean\":")); Serial.print(st.mean);
  Serial.print(F(",\"hot\":[")); Serial.print(st.hotX); Serial.print(','); Serial.print(st.hotY);
  Serial.print(F("],\"cold\":[")); Serial.print(st.coldX); Serial.print(','); Serial.print(st.coldY);
  Serial.print(F("],\"grid\":["));
  for (uint8_t gy = 0; gy < TH_GH; gy++)
    for (uint8_t gx = 0; gx < TH_GW; gx++) { if (gy || gx) Serial.print(','); Serial.print(st.grid[gy][gx]); }
  Serial.print(F("],\"frames\":")); Serial.print(vospi.framesOk);
  Serial.print(F(",\"seg_err\":")); Serial.print(vospi.segErr);
  Serial.print(F(",\"resync\":")); Serial.print(thResync);
  Serial.println(F("}}"));
}
void thDumpFrame() {
  static const char hx[] = "0123456789abcdef";
  Serial.print(F("{\"thframe\":{\"w\":160,\"h\":120,\"us\":")); Serial.print(micros()); Serial.print(F(",\"hex\":\""));
  char row[TH_W * 4];
  for (uint16_t y = 0; y < TH_H; y++) {
    for (uint16_t x = 0; x < TH_W; x++) {
      uint16_t v = vospi.frame[y][x];
      row[4 * x] = hx[v >> 12]; row[4 * x + 1] = hx[(v >> 8) & 15]; row[4 * x + 2] = hx[(v >> 4) & 15]; row[4 * x + 3] = hx[v & 15];
    }
    Serial.write(row, sizeof(row));
  }
  Serial.println(F("\"}}"));
}
void thPoll() {
  if (!thOn) return;
  if (thPaused) {
    if ((int32_t)(millis() - thPauseUntil) < 0) return;
    thPaused = false; sinceThGood = 0;
  }
  thRead(thSeg[0]);
  if (!thIsDiscard(thSeg[0]) && thNumber(thSeg[0]) == 0) {      // a segment starts: read the other 59 without a pause
    bool whole = true;
    for (uint8_t k = 1; k < TH_PKTS; k++) {
      thRead(thSeg[k]);
      if (thIsDiscard(thSeg[k]) || thNumber(thSeg[k]) != k) { whole = false; break; }
    }
    if (!whole) { vospi.segErr++; vospi.nextSeg = 1; }
    else {
      int r = vospi.addSegment(thSeg);
      if (r != TH_ERROR) sinceThGood = 0;                       // also for a "not valid" segment: the link is in step
      if (r == TH_FRAME) {
        if (!thSeen) { thSeen = true; cciProbe(); hello(); }
        if (thDump) { thDump = false; thDumpFrame(); }
        if (sinceThOut >= thPeriodMs) { sinceThOut = 0; thReport(); }
      }
    }
  }
  if (sinceThGood > 1500) {                                     // out of step (or no Lepton): CS idle for 200 ms restarts it
    thResync++; thPaused = true; thPauseUntil = millis() + 200; vospi.nextSeg = 1;
  }
}

bool muxSelect(uint8_t ch) {
  if (!muxPresent) return ch == IMU_CH[0];             // direct mode: only the first sensor exists, no switching
  Wire.beginTransmission(MUX_ADDR); Wire.write(1 << ch);
  return Wire.endTransmission() == 0;
}
// SCAN?: every address that ACKs on each of the three I2C buses, plus the idle level of the candidate pins read as
// plain inputs (1 = pulled high by something attached and powered, 0 = nothing pulling the line up).
// Answers {"scan":{"Wire":[...],"Wire1":[...],"Wire2":[...],"pins":{"18":1,"19":1,"16":0,"17":0,"24":0,"25":0}}}.
void scanOne(TwoWire &w, const __FlashStringHelper *name) {
  Serial.print(F("\"")); Serial.print(name); Serial.print(F("\":["));
  bool first = true;
  for (uint8_t a = 0x08; a < 0x78; a++) {
    w.beginTransmission(a);
    if (w.endTransmission() == 0) { if (!first) Serial.print(','); Serial.print(a); first = false; }
  }
  Serial.print(']');
}
void scanBus() {
  if (!busIdleHigh()) { Serial.print(F("{\"scan\":{\"held_low\":true,\"sda\":")); Serial.print(busSda); Serial.print(F(",\"scl\":")); Serial.print(busScl); Serial.println(F("}}")); return; }
  Serial.print(F("{\"scan\":{"));
  scanOne(Wire, F("Wire")); Serial.print(','); scanOne(Wire1, F("Wire1")); Serial.print(',');
  Wire2.begin(); scanOne(Wire2, F("Wire2")); Serial.print(F(",\"pins\":{"));
  const uint8_t pins[] = {18, 19, 16, 17, 24, 25};
  for (uint8_t i = 0; i < 6; i++) {
    pinMode(pins[i], INPUT);
    if (i) Serial.print(',');
    Serial.print('"'); Serial.print(pins[i]); Serial.print(F("\":")); Serial.print(digitalRead(pins[i]));
  }
  Serial.println(F("}}}"));
  Wire.begin(); Wire.setClock(100000); Wire1.begin(); Wire1.setClock(100000);   // pinMode(INPUT) took the pins
}
// MUXSCAN?: select each mux channel in turn and list the addresses that answer behind it (the mux itself, 0x70,
// answers on every channel). Answers {"muxscan":{"0":[104],"1":[],...}} or {"muxscan":{"no_mux":true}}.
void muxScan() {
  if (!busIdleHigh()) { Serial.println(F("{\"muxscan\":{\"bus_held_low\":true}}")); return; }
  findMux();
  if (!muxPresent) { Serial.println(F("{\"muxscan\":{\"no_mux\":true}}")); return; }
  Serial.print(F("{\"muxscan\":{"));
  for (uint8_t ch = 0; ch < 8; ch++) {
    Wire.beginTransmission(MUX_ADDR); Wire.write(1 << ch); Wire.endTransmission();
    if (ch) Serial.print(',');
    Serial.print('"'); Serial.print(ch); Serial.print(F("\":["));
    bool first = true;
    for (uint8_t a = 0x08; a < 0x78; a++) {
      if (a == MUX_ADDR) continue;
      Wire.beginTransmission(a);
      if (Wire.endTransmission() == 0) { if (!first) Serial.print(','); Serial.print(a); first = false; }
    }
    Serial.print(']');
  }
  Serial.println(F("}}"));
  Wire.beginTransmission(MUX_ADDR); Wire.write(0); Wire.endTransmission();   // all channels off again
}
// one SPI frame: send 10 words (the command in the first), read 10 words back; returns the first word read
uint16_t adcFrame(uint16_t cmd, int32_t *ch) {
  uint8_t tx[30] = {0}, rx[30];
  tx[0] = cmd >> 8; tx[1] = cmd & 0xFF;
  SPI1.beginTransaction(adcSpi); digitalWriteFast(ADC_CS, LOW); delayNanoseconds(50);
  for (uint8_t i = 0; i < 30; i++) rx[i] = SPI1.transfer(tx[i]);
  digitalWriteFast(ADC_CS, HIGH); SPI1.endTransaction();
  if (ch) for (uint8_t c = 0; c < ADC_NCH; c++) {
    int32_t v = ((int32_t)rx[3 + 3 * c] << 16) | ((int32_t)rx[4 + 3 * c] << 8) | rx[5 + 3 * c];
    if (v & 0x800000) v -= 0x1000000;                    // 24-bit two's complement
    ch[c] = v;
  }
  return ((uint16_t)rx[0] << 8) | rx[1];
}
uint16_t adcReadReg(uint8_t addr) {                       // RREG, response arrives in the next frame
  adcFrame(0xA000 | ((uint16_t)addr << 7), nullptr);
  return adcFrame(0x0000, nullptr);
}
bool adcWriteReg(uint8_t addr, uint16_t val) {           // WREG with one data word, then verify by reading back
  uint8_t tx[30] = {0}, rx[30];
  uint16_t cmd = 0x6000 | ((uint16_t)addr << 7);
  tx[0] = cmd >> 8; tx[1] = cmd & 0xFF; tx[3] = val >> 8; tx[4] = val & 0xFF;
  SPI1.beginTransaction(adcSpi); digitalWriteFast(ADC_CS, LOW); delayNanoseconds(50);
  for (uint8_t i = 0; i < 30; i++) rx[i] = SPI1.transfer(tx[i]);
  digitalWriteFast(ADC_CS, HIGH); SPI1.endTransaction();
  return adcReadReg(addr) == val;
}
void adcResetStats() {
  noInterrupts();
  adcN = 0; for (uint8_t c = 0; c < ADC_NCH; c++) { adcSum[c] = 0; adcSq[c] = 0; adcMin[c] = INT32_MAX; adcMax[c] = INT32_MIN; }
  interrupts();
}
void adcIsr() {
  if (!adcOk) return;
  int32_t ch[ADC_NCH];
  adcFrame(0x0000, ch);
  adcFrames++; adcN++;
  for (uint8_t c = 0; c < ADC_NCH; c++) {
    int32_t v = ch[c]; adcLast[c] = v; adcSum[c] += v; adcSq[c] += (double)v * v;
    if (v < adcMin[c]) adcMin[c] = v; if (v > adcMax[c]) adcMax[c] = v;
  }
}
bool adcInit() {
  detachInterrupt(digitalPinToInterrupt(ADC_DRDY)); adcOk = false;
  pinMode(ADC_CS, OUTPUT); digitalWriteFast(ADC_CS, HIGH);
  pinMode(ADC_RST, OUTPUT); pinMode(ADC_DRDY, INPUT_PULLUP);
  SPI1.setMOSI(26); SPI1.setMISO(1); SPI1.setSCK(27); SPI1.begin();
  digitalWriteFast(ADC_RST, LOW); delay(2); digitalWriteFast(ADC_RST, HIGH); delay(10);
  adcId = adcReadReg(0x00);                               // ID: 0x28xx on an ADS131M08 (channel count 8 in the high byte)
  if ((adcId & 0xFF00) != 0x2800) return false;
  adcStatus = adcReadReg(0x01);
  bool ok = adcWriteReg(0x03, 0xFF0E);                   // CLOCK: all 8 channels on, OSR 1024, high-resolution mode
  uint16_t g1 = 0, g2 = 0;
  for (uint8_t c = 0; c < 4; c++) { g1 |= (uint16_t)(adcGainCode[c] & 7) << (4 * c); g2 |= (uint16_t)(adcGainCode[c + 4] & 7) << (4 * c); }
  ok = adcWriteReg(0x04, g1) && ok; ok = adcWriteReg(0x05, g2) && ok;
  adcResetStats();
  adcOk = ok;
  if (ok) attachInterrupt(digitalPinToInterrupt(ADC_DRDY), adcIsr, FALLING);
  return ok;
}
void adcReport() {                                       // one line a second: per-channel stats in counts
  uint32_t n; int64_t sum[ADC_NCH]; double sq[ADC_NCH]; int32_t mn[ADC_NCH], mx[ADC_NCH], last[ADC_NCH];
  noInterrupts();
  n = adcN; for (uint8_t c = 0; c < ADC_NCH; c++) { sum[c] = adcSum[c]; sq[c] = adcSq[c]; mn[c] = adcMin[c]; mx[c] = adcMax[c]; last[c] = adcLast[c]; }
  interrupts();
  adcResetStats();
  Serial.print(F("{\"adc\":{\"n\":")); Serial.print(n); Serial.print(F(",\"frames\":")); Serial.print(adcFrames);
  Serial.print(F(",\"ok\":")); Serial.print(adcOk ? F("true") : F("false")); Serial.print(F(",\"ch\":["));
  for (uint8_t c = 0; c < ADC_NCH; c++) {
    if (c) Serial.print(',');
    if (!n) { Serial.print(F("null")); continue; }
    double mean = (double)sum[c] / n, rms = sqrt(fabs(sq[c] / n - mean * mean));
    Serial.print('['); Serial.print((long)mean); Serial.print(','); Serial.print((long)rms); Serial.print(',');
    Serial.print(mn[c]); Serial.print(','); Serial.print(mx[c]); Serial.print(','); Serial.print(last[c]); Serial.print(']');
  }
  Serial.println(F("]}}"));
}
void adcRegs() {                                         // ADC?: the registers that matter, for the bench
  Serial.print(F("{\"adcregs\":{\"id\":")); Serial.print(adcReadReg(0x00));
  Serial.print(F(",\"status\":")); Serial.print(adcReadReg(0x01));
  Serial.print(F(",\"mode\":")); Serial.print(adcReadReg(0x02));
  Serial.print(F(",\"clock\":")); Serial.print(adcReadReg(0x03));
  Serial.print(F(",\"gain1\":")); Serial.print(adcReadReg(0x04));
  Serial.print(F(",\"gain2\":")); Serial.print(adcReadReg(0x05));
  Serial.print(F(",\"drdy_pin\":")); Serial.print(digitalRead(ADC_DRDY));
  Serial.print(F(",\"ok\":")); Serial.print(adcOk ? F("true") : F("false"));
  Serial.println(F("}}"));
}
void findMux() { Wire.beginTransmission(MUX_ADDR); muxPresent = (Wire.endTransmission() == 0); }
bool wr(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(MPU_ADDR); Wire.write(reg); Wire.write(val);
  return Wire.endTransmission() == 0;
}
bool rd(uint8_t reg, uint8_t *buf, uint8_t n) {
  Wire.beginTransmission(MPU_ADDR); Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)MPU_ADDR, n) != n) return false;
  for (uint8_t i = 0; i < n; i++) buf[i] = Wire.read();
  return true;
}
bool magWr(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(MAG_ADDR); Wire.write(reg); Wire.write(val);
  return Wire.endTransmission() == 0;
}
bool magRd(uint8_t reg, uint8_t *buf, uint8_t n) {
  Wire.beginTransmission(MAG_ADDR); Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)MAG_ADDR, n) != n) return false;
  for (uint8_t i = 0; i < n; i++) buf[i] = Wire.read();
  return true;
}
bool initMag(uint8_t i) {
  magOk[i] = false; magId[i] = 0;
  if (!muxPresent || !muxSelect(MAG_CH[i])) return false;
  uint8_t id;
  if (!magRd(0x0D, &id, 1)) return false;             // chip id register: 0xFF on a QMC5883L
  magId[i] = id;
  if (!magWr(0x0A, 0x80)) return false;               // soft reset
  delay(5);
  magOk[i] = magWr(0x0B, 0x01) && magWr(0x09, MAG_CTRL1);   // SET/RESET period, then control 1
  uint8_t c = 0; magRd(0x09, &c, 1);
  if (c != MAG_CTRL1) magOk[i] = false;               // read-back, the IMU lesson of 2026-10-18
  return magOk[i];
}
bool initImu(uint8_t i) {
  ok[i] = false; who[i] = 0;
  if (!muxSelect(IMU_CH[i])) return false;
  uint8_t w;
  if (!rd(0x75, &w, 1)) return false;                 // WHO_AM_I: 0x68 on a real MPU-6050; clones differ
  who[i] = w;
  if (!wr(0x6B, 0x01)) return false;                  // wake, clock from the X gyro
  delay(5);
  ok[i] = wr(0x1A, DLPF_BITS) && wr(0x1B, GYRO_FS_BITS) && wr(0x1C, ACCEL_FS_BITS) && wr(0x19, 0x00);
  // read the ranges back: one board (ch 0, 2026-10-18) kept its +-2 g default after an ACKed write
  for (uint8_t tries = 0; tries < 3 && ok[i]; tries++) {
    uint8_t g = 0xFF, a = 0xFF;
    rd(0x1B, &g, 1); rd(0x1C, &a, 1);
    cfgG[i] = g; cfgA[i] = a;
    if (g == GYRO_FS_BITS && a == ACCEL_FS_BITS) break;
    delay(10); wr(0x1B, GYRO_FS_BITS); wr(0x1C, ACCEL_FS_BITS); delay(10);
  }
  return ok[i];
}
// A line held low (short, reversed VCC/GND on a board, wrong pin) hangs the Teensy 4 Wire library for good.
// Read both pins as plain inputs first; with a powered device attached their pull-ups hold them high.
bool busIdleHigh() {
  pinMode(18, INPUT); pinMode(19, INPUT); delayMicroseconds(50);
  busSda = digitalRead(18); busScl = digitalRead(19);
  Wire.begin(); Wire.setClock(100000);                 // give the pins back to the I2C hardware
  return busSda && busScl;
}
void initAll() {
  lastInit = millis();
  if (!busIdleHigh()) { muxPresent = false; for (uint8_t i = 0; i < N_IMU; i++) { ok[i] = false; who[i] = 0; } return; }
  findMux(); for (uint8_t i = 0; i < N_IMU; i++) initImu(i);
  for (uint8_t i = 0; i < N_MAG; i++) initMag(i);
}

void hello() {
  Serial.print(F("{\"hello\":{\"node\":\"" NODE_NAME "\",\"fw\":\"" FW_NAME " " FW_VERSION "\",\"rate_hz\":"));
  Serial.print(rateHz);
  Serial.print(F(",\"accel_lsb_per_g\":8192,\"gyro_lsb_per_dps\":65.5,\"temp\":\"degC = raw/333.87 + 21 (MPU-6500/9250); raw/340 + 36.53 for who 0x68\",\"lowpass_hz\":44,\"mux\":"));
  Serial.print(muxPresent ? F("true") : F("false"));
  Serial.print(F(",\"bus\":{\"sda\":")); Serial.print(busSda); Serial.print(F(",\"scl\":")); Serial.print(busScl); Serial.print('}');
  Serial.print(F(",\"imus\":["));
  for (uint8_t i = 0; i < N_IMU; i++) {
    if (i) Serial.print(',');
    Serial.print(F("{\"ch\":")); Serial.print(IMU_CH[i]);
    Serial.print(F(",\"face\":\"")); Serial.print(IMU_FACE[i]);
    Serial.print(F("\",\"who\":")); Serial.print(who[i]);
    Serial.print(F(",\"cfg\":[")); Serial.print(cfgG[i]); Serial.print(','); Serial.print(cfgA[i]); Serial.print(']');
    Serial.print(F(",\"ok\":")); Serial.print(ok[i] ? F("true") : F("false")); Serial.print('}');
  }
  Serial.print(F("],\"mag_lsb_per_gauss\":3000,\"mags\":["));
  for (uint8_t i = 0; i < N_MAG; i++) {
    if (i) Serial.print(',');
    Serial.print(F("{\"ch\":")); Serial.print(MAG_CH[i]);
    Serial.print(F(",\"face\":\"")); Serial.print(MAG_FACE[i]);
    Serial.print(F("\",\"id\":")); Serial.print(magId[i]);
    Serial.print(F(",\"ok\":")); Serial.print(magOk[i] ? F("true") : F("false")); Serial.print('}');
  }
  Serial.print(F("],\"adc\":{\"chip\":\"ADS131M08\",\"id\":")); Serial.print(adcId);
  Serial.print(F(",\"ok\":")); Serial.print(adcOk ? F("true") : F("false"));
  Serial.print(F(",\"rate_sps\":4000,\"osr\":1024,\"bits\":24,\"gain\":["));
  for (uint8_t c = 0; c < ADC_NCH; c++) { if (c) Serial.print(','); Serial.print(1 << adcGainCode[c]); }
  Serial.print(F("],\"in\":{\"0\":\"sense coil SC-1 (IN0- to AGND)\"}}"));
  Serial.print(F(",\"thermal\":{\"on\":")); Serial.print(thOn ? F("true") : F("false"));
  Serial.print(F(",\"seen\":")); Serial.print(thSeen ? F("true") : F("false"));
  Serial.print(F(",\"w\":160,\"h\":120,\"grid\":[16,12],\"unit\":\"lepton counts (0.01 K with TLinear)\",\"period_ms\":")); Serial.print(thPeriodMs);
  Serial.print(F(",\"cci\":")); Serial.print(cciPresent ? F("true") : F("false"));
  Serial.print(F(",\"cci_status\":")); Serial.print(cciStatus);
  Serial.print(F(",\"frames\":")); Serial.print(vospi.framesOk);
  Serial.print(F(",\"seg_err\":")); Serial.print(vospi.segErr);
  Serial.print(F(",\"resync\":")); Serial.print(thResync);
  Serial.println(F("}}}"));
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      line.trim();
      if (line == "ID?") Serial.println(F("ID " NODE_NAME " " FW_NAME " " FW_VERSION));
      else if (line == "INFO?") hello();
      else if (line == "SCAN?") scanBus();
      else if (line == "MUXSCAN?") muxScan();
      else if (line.startsWith("CH ")) {                 // CH 0,5,7 -> re-map the three IMUs to those mux channels
        int a = line.substring(3).toInt(), c1 = line.indexOf(',', 3), c2 = (c1 > 0) ? line.indexOf(',', c1 + 1) : -1;
        if (c1 > 0 && c2 > 0) {
          int b = line.substring(c1 + 1).toInt(), c = line.substring(c2 + 1).toInt();
          if (a >= 0 && a < 8 && b >= 0 && b < 8 && c >= 0 && c < 8) { IMU_CH[0] = a; IMU_CH[1] = b; IMU_CH[2] = c; initAll(); hello(); }
        }
      }
      else if (line.startsWith("MAGCH ")) {              // MAGCH 1,6,4 -> re-map the three magnetometers
        int a = line.substring(6).toInt(), c1 = line.indexOf(',', 6), c2 = (c1 > 0) ? line.indexOf(',', c1 + 1) : -1;
        if (c1 > 0 && c2 > 0) {
          int b = line.substring(c1 + 1).toInt(), c = line.substring(c2 + 1).toInt();
          if (a >= 0 && a < 8 && b >= 0 && b < 8 && c >= 0 && c < 8) { MAG_CH[0] = a; MAG_CH[1] = b; MAG_CH[2] = c; initAll(); hello(); }
        }
      }
      else if (line == "ADC?") adcRegs();
      else if (line == "ADCINIT") { adcInit(); hello(); }
      else if (line.startsWith("GAIN ")) {               // GAIN <ch> <code 0..7>: PGA 2^code on one channel
        int sp = line.indexOf(' ', 5); int c = line.substring(5).toInt(); int g = (sp > 0) ? line.substring(sp + 1).toInt() : -1;
        if (c >= 0 && c < ADC_NCH && g >= 0 && g <= 7) { adcGainCode[c] = g; adcInit(); hello(); }
      }
      else if (line == "TH ON") { thOn = true; thPaused = false; sinceThGood = 0; hello(); }
      else if (line == "TH OFF") { thOn = false; hello(); }
      else if (line == "THFRAME?") thDump = true;
      else if (line.startsWith("THMS ")) { long m = line.substring(5).toInt(); if (m >= 100 && m <= 60000) { thPeriodMs = m; hello(); } }
      else if (line.startsWith("RATE ")) { int r = line.substring(5).toInt(); if (r >= 1 && r <= 200) { rateHz = r; hello(); } }
      line = "";
    } else if (line.length() < 24) line += c;
  }
}

// Boot markers (2026-10-18d): a stage that hangs leaves its marker as the last line, so a stuck bus is named.
void printPinLevels() {
  const uint8_t pins[] = {18, 19, 16, 17, 24, 25};
  Serial.print(F("# pins idle:"));
  for (uint8_t i = 0; i < 6; i++) { pinMode(pins[i], INPUT); }
  delayMicroseconds(50);
  for (uint8_t i = 0; i < 6; i++) { Serial.print(' '); Serial.print(pins[i]); Serial.print('='); Serial.print(digitalRead(pins[i])); }
  Serial.println();
}
void setup() {
  Serial.begin(115200);
  uint32_t t = millis(); while (!Serial && millis() - t < 2000) {}
  Serial.println(F("# boot " NODE_NAME " " FW_NAME " " FW_VERSION));
  printPinLevels();
  Serial.println(F("# stage wire0")); Wire.begin(); Wire.setClock(100000);
  Serial.println(F("# stage spi")); pinMode(TH_CS, OUTPUT); digitalWriteFast(TH_CS, HIGH); SPI.begin();
  vospi.nextSeg = 1; vospi.framesOk = 0; vospi.segErr = 0;      // DMAMEM is not initialised at boot
  pinMode(16, INPUT); pinMode(17, INPUT); delayMicroseconds(50);
  bool w1ok = digitalRead(16) && digitalRead(17);
  if (w1ok) { Serial.println(F("# stage wire1+cci")); Wire1.begin(); Wire1.setClock(100000); delay(200); cciProbe(); }
  else Serial.println(F("# wire1 skipped: pin 16 or 17 held low"));
  Serial.println(F("# stage adc init")); adcInit(); sinceAdcOut = 0;
  Serial.println(F("# stage imu init"));
  initAll(); hello();
  Serial.println(F("# stage loop"));
}

void loop() {
  handleSerial();
  thPoll();
  if (sinceAdcOut >= 1000) { sinceAdcOut -= 1000; adcReport(); }
  uint32_t period = 1000000UL / rateHz;
  if (sinceTick < period) return;
  sinceTick -= period;
  if (sinceTick > period) sinceTick = 0;               // fell behind: do not burst
  uint32_t t0 = micros();

  bool any = false;
  Serial.print(F("{\"seq\":")); Serial.print(seq++);
  Serial.print(F(",\"us\":")); Serial.print(t0);
  Serial.print(F(",\"imu\":["));
  for (uint8_t i = 0; i < N_IMU; i++) {
    if (i) Serial.print(',');
    uint8_t b[14];
    Serial.print('['); Serial.print(IMU_CH[i]);
    if (ok[i] && muxSelect(IMU_CH[i]) && rd(0x3B, b, 14)) {
      uint32_t dt = micros() - t0;
      int16_t ax = (b[0] << 8) | b[1], ay = (b[2] << 8) | b[3], az = (b[4] << 8) | b[5], tp = (b[6] << 8) | b[7];
      int16_t gx = (b[8] << 8) | b[9], gy = (b[10] << 8) | b[11], gz = (b[12] << 8) | b[13];
      Serial.print(','); Serial.print(dt);
      Serial.print(','); Serial.print(ax); Serial.print(','); Serial.print(ay); Serial.print(','); Serial.print(az);
      Serial.print(','); Serial.print(gx); Serial.print(','); Serial.print(gy); Serial.print(','); Serial.print(gz);
      Serial.print(','); Serial.print(tp);
      any = true;
    } else { ok[i] = false; Serial.print(F(",null")); }
    Serial.print(']');
  }
  Serial.print(F("],\"mag\":["));
  for (uint8_t i = 0; i < N_MAG; i++) {
    if (i) Serial.print(',');
    uint8_t m[6];
    Serial.print('['); Serial.print(MAG_CH[i]);
    if (magOk[i] && muxSelect(MAG_CH[i]) && magRd(0x00, m, 6)) {
      uint32_t dt = micros() - t0;
      int16_t mx = (m[1] << 8) | m[0], my = (m[3] << 8) | m[2], mz = (m[5] << 8) | m[4];
      Serial.print(','); Serial.print(dt);
      Serial.print(','); Serial.print(mx); Serial.print(','); Serial.print(my); Serial.print(','); Serial.print(mz);
    } else { magOk[i] = false; Serial.print(F(",null")); }
    Serial.print(']');
  }
  Serial.println(F("]}"));
  (void)any;
  // retry every 5 s while anything is missing - the mux included: without this a board readable in direct mode
  // (a mux channel left on) kept the firmware in direct mode for good (2026-10-18, mux "false" with all three wired)
  if (millis() - lastInit > 5000 && (!muxPresent || !(ok[0] && ok[1] && ok[2]) || !(magOk[0] && magOk[1] && magOk[2]))) { initAll(); hello(); }
}
