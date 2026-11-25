// light_tsl2591 - node-6 (Uno R3) light node for the dawn project.
//
// One TSL2591 on I2C (0x29): SDA = A4, SCL = A5 (also the SDA/SCL header pins next to AREF).
// One JSON line per reading at 115200 baud, about once a second:
//   {"seq":12,"ms":13456,"full":1234,"ir":310,"gain":25,"it_ms":100,"lux":18.431}
// - full / ir are the RAW counts of the two photodiodes (ch0 visible+IR, ch1 IR only): the ground truth.
// - gain (1, 25, 428, 9876) and it_ms (100..600) are the settings those counts were taken with.
// - lux is the library's estimate from them (-1 when a channel overflowed).
// - "sat":1 marks a saturated reading; "settle":1 marks the first reading after a range change.
// Auto-ranging: counts near the top of the range -> less gain, then shorter integration; very low counts
// -> more gain, then longer integration. Covers starlight to direct sun (188 ulux .. 88 klux).
// Lines starting with '#' are comments (boot banner, I2C scan, errors).
// Serial command: "ID?" -> "ID node-6 light_tsl2591 <version>" (fleet ID? convention, changes nothing).
//
// Build: arduino-cli compile --fqbn arduino:avr:uno nodes/light_tsl2591   (lib: Adafruit TSL2591 Library)

#include <Wire.h>
#include <Adafruit_Sensor.h>
#include <Adafruit_TSL2591.h>

#define NODE_NAME  "node-6"
#define FW_NAME    "light_tsl2591"
#define FW_VERSION "2026-10-04"
#define PERIOD_MS  1000

Adafruit_TSL2591 tsl = Adafruit_TSL2591(2591);
bool haveSensor = false;
uint32_t seq = 0, nextAt = 0, lastTry = 0;
bool settle = false;
String line;

const tsl2591Gain_t GAINS[] = { TSL2591_GAIN_LOW, TSL2591_GAIN_MED, TSL2591_GAIN_HIGH, TSL2591_GAIN_MAX };
const uint16_t GAIN_X[] = { 1, 25, 428, 9876 };
const tsl2591IntegrationTime_t ITS[] = { TSL2591_INTEGRATIONTIME_100MS, TSL2591_INTEGRATIONTIME_200MS, TSL2591_INTEGRATIONTIME_300MS,
                                         TSL2591_INTEGRATIONTIME_400MS, TSL2591_INTEGRATIONTIME_500MS, TSL2591_INTEGRATIONTIME_600MS };
int8_t gi = 1, ii = 0;       // start: 25x, 100 ms

void applyRange() { tsl.setGain(GAINS[gi]); tsl.setTiming(ITS[ii]); settle = true; }

void scanI2C() {
  Serial.print(F("# i2c:"));
  uint8_t n = 0;
  for (uint8_t a = 8; a < 120; a++) {
    Wire.beginTransmission(a);
    if (Wire.endTransmission() == 0) { Serial.print(F(" 0x")); Serial.print(a, HEX); n++; }
  }
  if (!n) Serial.print(F(" nothing answered"));
  Serial.println();
}

bool trySensor() {
  lastTry = millis();
  scanI2C();
  if (tsl.begin()) { haveSensor = true; applyRange(); Serial.println(F("# tsl2591 found")); }
  else { haveSensor = false; Serial.println(F("# tsl2591 NOT found (check VIN, GND, SDA=A4, SCL=A5)")); }
  return haveSensor;
}

void setup() {
  Serial.begin(115200);
  Wire.begin();
  Serial.println(F("# " NODE_NAME " " FW_NAME " " FW_VERSION));
  trySensor();
}

void handleSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      line.trim();
      if (line == "ID?") Serial.println(F("ID " NODE_NAME " " FW_NAME " " FW_VERSION));
      line = "";
    } else if (line.length() < 16) line += c;
  }
}

void loop() {
  handleSerial();
  uint32_t now = millis();
  if (!haveSensor) {
    if (now - lastTry > 5000) {
      Serial.print(F("{\"seq\":")); Serial.print(seq++); Serial.print(F(",\"ms\":")); Serial.print(now);
      Serial.println(F(",\"error\":\"no tsl2591\"}"));
      trySensor();
    }
    return;
  }
  if ((int32_t)(now - nextAt) < 0) return;
  nextAt = now + PERIOD_MS;

  uint32_t lum = tsl.getFullLuminosity();          // blocks for the integration time
  uint16_t ir = lum >> 16, full = lum & 0xFFFF;
  if (full == 0xFFFF && ir == 0xFFFF && !tsl.begin()) {     // bus gone: both channels all ones and no answer
    haveSensor = false; Serial.println(F("# tsl2591 lost")); return;
  }
  uint16_t top = (ii == 0) ? 36000 : 60000;        // 100 ms integration tops out at 37888 counts
  bool sat = full >= top || ir >= top;
  float lux = tsl.calculateLux(full, ir);

  Serial.print(F("{\"seq\":")); Serial.print(seq++);
  Serial.print(F(",\"ms\":")); Serial.print(millis());
  Serial.print(F(",\"full\":")); Serial.print(full);
  Serial.print(F(",\"ir\":")); Serial.print(ir);
  Serial.print(F(",\"gain\":")); Serial.print(GAIN_X[gi]);
  Serial.print(F(",\"it_ms\":")); Serial.print((ii + 1) * 100);
  Serial.print(F(",\"lux\":")); Serial.print(lux, 4);
  if (sat) Serial.print(F(",\"sat\":1"));
  if (settle) Serial.print(F(",\"settle\":1"));
  Serial.println(F("}"));
  settle = false;

  // auto-range for the NEXT reading
  if (sat) {
    if (ii > 0) { ii = 0; applyRange(); }           // shortest integration first (fast recovery from a flash of light)
    else if (gi > 0) { gi--; applyRange(); }
  } else if (full < 400) {
    if (gi < 3) { gi++; applyRange(); }
    else if (ii < 5) { ii++; applyRange(); }
  } else if (full < 4000 && gi == 3 && ii < 5) { ii++; applyRange(); }   // at max gain, lengthen for the darkest hours
}
