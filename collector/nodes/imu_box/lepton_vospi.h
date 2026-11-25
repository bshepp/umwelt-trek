// lepton_vospi.h - FLIR Lepton 3.x video-over-SPI: put packets together into frames, and reduce a frame to numbers.
// No Arduino code in here, so the same file is compiled on the laptop by nodes/tests/test_vospi.cpp.
//
// A Lepton 3.x frame is 160 x 120 pixels of 16 bits, sent as 4 segments of 60 packets. A packet is 164 bytes:
//   bytes 0-1  ID: the low 12 bits are the packet number (0..59); if (ID & 0x0F00) == 0x0F00 it is a discard
//              packet (nothing to send yet). In packet 20 only, bits 14-12 hold the segment number 1..4;
//              0 there means "this whole segment is not valid, drop it" (two of every three frames).
//   bytes 2-3  CRC (not checked here)
//   bytes 4..  80 pixels, high byte first. Two packets make one 160-pixel row; a segment is 30 rows.
// A Lepton 3.5 as delivered is radiometric with TLinear on: a pixel is the temperature in units of 0.01 K.
#pragma once
#include <stdint.h>
#include <string.h>

#define TH_W 160
#define TH_H 120
#define TH_PKT 164
#define TH_PKTS 60
#define TH_GW 16          // summary grid: 16 x 12 cells of 10 x 10 pixels
#define TH_GH 12

inline bool thIsDiscard(const uint8_t *p) { return (p[0] & 0x0F) == 0x0F; }
inline uint16_t thNumber(const uint8_t *p) { return (uint16_t)(((p[0] & 0x0F) << 8) | p[1]); }
inline uint8_t thSegmentOf(const uint8_t *p20) { return (p20[0] >> 4) & 0x07; }

enum { TH_NOTHING = 0, TH_SEGMENT = 1, TH_FRAME = 2, TH_ERROR = -1 };

struct Vospi {
  uint16_t frame[TH_H][TH_W];
  uint8_t nextSeg = 1;
  uint32_t framesOk = 0, segErr = 0;

  // One whole segment (60 packets in order). -> TH_FRAME when it completed a frame, TH_SEGMENT when it was stored,
  // TH_NOTHING for a segment the Lepton marked not valid, TH_ERROR for anything out of order.
  int addSegment(const uint8_t seg[TH_PKTS][TH_PKT]) {
    for (uint16_t k = 0; k < TH_PKTS; k++)
      if (thIsDiscard(seg[k]) || thNumber(seg[k]) != k) { segErr++; nextSeg = 1; return TH_ERROR; }
    uint8_t s = thSegmentOf(seg[20]);
    if (s == 0) return TH_NOTHING;
    if (s > 4) { segErr++; nextSeg = 1; return TH_ERROR; }
    if (s != nextSeg) {
      if (s != 1) { segErr++; nextSeg = 1; return TH_ERROR; }   // a frame started without the last one finishing:
      segErr++;                                                  // count it, and start again from this segment 1
    }
    for (uint16_t k = 0; k < TH_PKTS; k++) {
      uint16_t row = (uint16_t)((s - 1) * 30 + k / 2), col = (uint16_t)((k & 1) * 80);
      const uint8_t *q = seg[k] + 4;
      for (uint16_t i = 0; i < 80; i++) frame[row][col + i] = (uint16_t)((q[2 * i] << 8) | q[2 * i + 1]);
    }
    if (s == 4) { nextSeg = 1; framesOk++; return TH_FRAME; }
    nextSeg = (uint8_t)(s + 1);
    return TH_SEGMENT;
  }
};

struct ThStats {
  uint16_t min, max, hotX, hotY, coldX, coldY;
  uint32_t mean;                       // rounded
  uint16_t grid[TH_GH][TH_GW];         // cell means, rounded
};

inline void thStats(const uint16_t frame[TH_H][TH_W], ThStats &s) {
  uint32_t cell[TH_GH][TH_GW];
  memset(cell, 0, sizeof(cell));
  uint64_t sum = 0;
  s.min = 0xFFFF; s.max = 0; s.hotX = s.hotY = s.coldX = s.coldY = 0;
  for (uint16_t y = 0; y < TH_H; y++)
    for (uint16_t x = 0; x < TH_W; x++) {
      uint16_t v = frame[y][x];
      sum += v;
      cell[y / (TH_H / TH_GH)][x / (TH_W / TH_GW)] += v;
      if (v > s.max) { s.max = v; s.hotX = x; s.hotY = y; }
      if (v < s.min) { s.min = v; s.coldX = x; s.coldY = y; }
    }
  const uint32_t per = (TH_H / TH_GH) * (TH_W / TH_GW);
  s.mean = (uint32_t)((sum + (uint64_t)TH_W * TH_H / 2) / ((uint64_t)TH_W * TH_H));
  for (uint16_t gy = 0; gy < TH_GH; gy++)
    for (uint16_t gx = 0; gx < TH_GW; gx++) s.grid[gy][gx] = (uint16_t)((cell[gy][gx] + per / 2) / per);
}
