// Host test for nodes/imu_box/lepton_vospi.h (no hardware):
//   g++ -std=c++17 -O1 -o /tmp/test_vospi nodes/tests/test_vospi.cpp && /tmp/test_vospi     -> ALL GOOD
#include "../imu_box/lepton_vospi.h"
#include <cstdio>
#include <vector>

static int fails = 0;
static void check(const char *name, bool ok) { printf("%s %s\n", ok ? "ok  " : "FAIL", name); if (!ok) fails++; }

static uint16_t px(int x, int y) { return (uint16_t)(29000 + x + 3 * y); }      // a known picture

static void makeSegment(uint8_t seg[TH_PKTS][TH_PKT], int s, int labelled) {     // s = 1..4; labelled = number put in packet 20
  for (int k = 0; k < TH_PKTS; k++) {
    seg[k][0] = (uint8_t)((k >> 8) & 0x0F); seg[k][1] = (uint8_t)(k & 0xFF); seg[k][2] = seg[k][3] = 0;
    if (k == 20) seg[k][0] |= (uint8_t)(labelled << 4);
    int row = (s - 1) * 30 + k / 2, col = (k & 1) * 80;
    for (int i = 0; i < 80; i++) { uint16_t v = px(col + i, row); seg[k][4 + 2 * i] = (uint8_t)(v >> 8); seg[k][5 + 2 * i] = (uint8_t)(v & 0xFF); }
  }
}

int main() {
  static Vospi v; static uint8_t seg[TH_PKTS][TH_PKT];
  uint8_t d[4] = {0x0F, 0xFF, 0, 0}, p0[4] = {0x00, 0x00, 0, 0}, p20[4] = {0x30, 0x14, 0, 0}, p59[4] = {0x00, 0x3B, 0, 0};
  check("discard packet recognised", thIsDiscard(d) && !thIsDiscard(p0));
  check("packet number from the low 12 bits", thNumber(p0) == 0 && thNumber(p59) == 59 && thNumber(p20) == 20);
  check("segment number from bits 14-12 of packet 20", thSegmentOf(p20) == 3);

  int r[4];
  for (int s = 1; s <= 4; s++) { makeSegment(seg, s, s); r[s - 1] = v.addSegment(seg); }
  check("segments 1-3 stored, 4 completes the frame", r[0] == TH_SEGMENT && r[1] == TH_SEGMENT && r[2] == TH_SEGMENT && r[3] == TH_FRAME && v.framesOk == 1);
  bool same = true;
  for (int y = 0; y < TH_H; y++) for (int x = 0; x < TH_W; x++) if (v.frame[y][x] != px(x, y)) same = false;
  check("every pixel lands in its place (row = segment and packet, column = packet parity)", same);

  makeSegment(seg, 1, 0);
  check("a segment marked 0 is skipped without an error", v.addSegment(seg) == TH_NOTHING && v.segErr == 0 && v.nextSeg == 1);

  makeSegment(seg, 1, 1); v.addSegment(seg);
  makeSegment(seg, 3, 3);
  check("a skipped segment (1 then 3) is an error and starts over", v.addSegment(seg) == TH_ERROR && v.nextSeg == 1 && v.segErr == 1);
  makeSegment(seg, 2, 2);
  check("segment 2 without a segment 1 is refused", v.addSegment(seg) == TH_ERROR && v.framesOk == 1);

  makeSegment(seg, 1, 1); v.addSegment(seg); makeSegment(seg, 2, 2); v.addSegment(seg);
  uint32_t e = v.segErr;
  makeSegment(seg, 1, 1);
  check("a new segment 1 in the middle of a frame restarts the frame (counted)", v.addSegment(seg) == TH_SEGMENT && v.nextSeg == 2 && v.segErr == e + 1);
  for (int s = 2; s <= 4; s++) { makeSegment(seg, s, s); r[s - 1] = v.addSegment(seg); }
  check("and that frame then completes", r[3] == TH_FRAME && v.framesOk == 2);

  makeSegment(seg, 1, 1); seg[33][1] = 34;
  e = v.segErr;
  check("a packet out of order inside a segment is an error", v.addSegment(seg) == TH_ERROR && v.segErr == e + 1);
  makeSegment(seg, 1, 1); seg[40][0] = 0x0F;
  check("a discard packet inside a segment is an error", v.addSegment(seg) == TH_ERROR);
  makeSegment(seg, 1, 7);
  check("segment number above 4 is an error", v.addSegment(seg) == TH_ERROR);

  static uint16_t f[TH_H][TH_W]; static ThStats st;
  for (int y = 0; y < TH_H; y++) for (int x = 0; x < TH_W; x++) f[y][x] = 29315;
  f[77][123] = 31000; f[5][9] = 27000;
  for (int y = 20; y < 30; y++) for (int x = 40; x < 50; x++) f[y][x] = 29815;      // exactly grid cell (4, 2)
  thStats(f, st);
  check("hottest and coldest pixel and where they are", st.max == 31000 && st.hotX == 123 && st.hotY == 77 && st.min == 27000 && st.coldX == 9 && st.coldY == 5);
  check("mean of the frame", st.mean == 29318);                                     // 29315 + (500*100 + 1685 - 2315)/19200 = 29317.57
  check("grid cell means (10 x 10 pixels each)", st.grid[2][4] == 29815 && st.grid[11][15] == 29315 && st.grid[7][12] == 29332 && st.grid[0][0] == 29292);

  printf(fails ? "\n%d FAILED\n" : "\nALL GOOD\n", fails);
  return fails ? 1 : 0;
}
