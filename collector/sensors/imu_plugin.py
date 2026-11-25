#!/usr/bin/env python3
"""
IMU box plugin: a microcontroller reading several inertial sensors, one JSON line per sample tick.

First node: node-1 (Teensy 4.1) + PCA9548A mux + three GY-521 (MPU-6050), sketch `nodes/imu_box/`
(docs/IMU_BOX.md). Node lines:
    {"hello":{"node":..,"rate_hz":50,"accel_lsb_per_g":8192,"gyro_lsb_per_dps":65.5,"imus":[{"ch":0,"face":"X","who":104,"ok":true},..]}}
    {"seq":7,"us":1234567,"imu":[[ch,dt_us,ax,ay,az,gx,gy,gz,temp],[ch,null],..]}      raw int16 counts

Streaming only (collector_v3). Too many samples for one JSONL record each, so, as with raw NMEA:
  - every sample line goes to a BULK file `<session>/bulk/imu_<node>_<hour>.jsonl`, prefixed with the host
    arrival time (the raw data, complete);
  - the session JSONL gets ONE SUMMARY per second: samples, missed ticks (from `seq`), and per sensor the
    mean and standard deviation of acceleration (g) and rotation rate (deg/s), |a|, and temperature.
Thermal (2026-10-07): the same node can carry a FLIR Lepton 3.5. Its image never leaves the node; the node sends
    {"th":{"seq":..,"us":..,"min":..,"max":..,"mean":..,"hot":[x,y],"cold":[x,y],"grid":[16 x 12 cell means],..}}
in the Lepton's counts (0.01 K). With `thermal: true` each becomes a record of this sensor with
`instance: "thermal"` (temperatures in deg C, at most one per `thermal_interval_s`); IMU summaries have no instance.
A full-frame line (`thframe`, the node's bring-up command) is never recorded.
Identity: `ID?` must answer `ID <expect_id> ...` (fleet convention); anything else on the port is refused.
`device` may contain a shell wildcard (the first match is used).
"""
import glob
import json
import math
import os
import threading
import time
from typing import Dict, Tuple

import serial

from .base import BaseSensor


def _stats(rows):
    """rows: list of [x, y, z] -> (mean[3], std[3])"""
    n = len(rows)
    mean = [sum(r[i] for r in rows) / n for i in range(3)]
    std = [math.sqrt(sum((r[i] - mean[i]) ** 2 for r in rows) / n) for i in range(3)]
    return mean, std


class ImuSensor(BaseSensor):
    name = "imu"
    description = "IMU box (several inertial sensors on a microcontroller): per-second summaries + raw bulk file"
    version = "1.5"

    default_config = {
        'enabled': False,
        'mode': 'stream',
        'interval': 1,
        'priority': 5,
        'device': '/dev/serial/by-id/usb-Teensyduino_USB_Serial_SERIAL_HERE-if00',
        'baud_rate': 115200,
        'expect_id': 'node-1 imu_box',
        'id_timeout_s': 8,
        'summary_s': 1.0,
        'accel_lsb_per_g': 8192.0,       # used until the node's hello line says otherwise
        'gyro_lsb_per_dps': 65.5,
        'thermal': False,                # record the node's thermal summaries (instance "thermal")
        'thermal_interval_s': 1.0,
        'thermal_k_per_count': 0.01,     # Lepton 3.5 as delivered (radiometric, TLinear)
    }
    STALL_S = 5.0

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.serial = None
        self.identity = None
        self.hello = None
        self._bulk_dir, self._bulk_note = None, None
        self._lock = threading.Lock()

    def _temp_c(self, ch, raw):
        """MPU-6500/9250 (WHO_AM_I 0x70/0x71/0x73): raw/333.87 + 21; MPU-6050 (0x68) and unknown: raw/340 + 36.53."""
        who = 0
        for im in (self.hello or {}).get('imus', []):
            if im.get('ch') == ch:
                who = im.get('who') or 0
        return raw / 333.87 + 21.0 if who in (0x70, 0x71, 0x73) else raw / 340.0 + 36.53

    def _device(self):
        dev = self.config['device']
        if any(c in dev for c in '*?['):
            m = sorted(glob.glob(dev))
            return m[0] if m else None
        return dev if os.path.exists(dev) else None

    def validate(self) -> Tuple[bool, str]:
        dev = self._device()
        if not dev:
            return False, f"IMU box not attached ({os.path.basename(self.config['device'])})"
        return True, f"IMU box at {os.path.basename(dev)} (identity checked on open)"

    def is_streaming(self) -> bool:
        return True

    def collect(self) -> Dict:
        return self._create_result(valid=False, errors=['IMU box is streaming-only (collector_v3)'])

    def set_bulk_dir(self, path, note=None):
        self._bulk_dir, self._bulk_note = path, note

    def _live(self):
        ser = self.serial
        if ser is None or not ser.is_open:
            raise IOError('serial port closed (aborted)')
        return ser

    def abort(self):
        with self._lock:
            ser, self.serial = self.serial, None
        if ser:
            try:
                ser.close()
            except Exception:
                pass

    def _summary(self, t0, t1, ticks, missed, per, meta, bulk_rel, mper=None):
        ag = float((self.hello or {}).get('accel_lsb_per_g') or self.config['accel_lsb_per_g'])
        gd = float((self.hello or {}).get('gyro_lsb_per_dps') or self.config['gyro_lsb_per_dps'])
        faces = {i.get('ch'): i.get('face') for i in (self.hello or {}).get('imus', [])}
        hinfo = {i.get('ch'): i for i in (self.hello or {}).get('imus', [])}
        imus = {}
        for ch, rows in sorted(per.items()):
            hi = hinfo.get(ch, {})
            if not rows:
                imus[str(ch)] = {'face': faces.get(ch), 'n': 0, 'who': hi.get('who'), 'ok': hi.get('ok')}
                continue
            am, asd = _stats([[r[0] / ag, r[1] / ag, r[2] / ag] for r in rows])
            gm, gsd = _stats([[r[3] / gd, r[4] / gd, r[5] / gd] for r in rows])
            imus[str(ch)] = {
                'face': faces.get(ch), 'n': len(rows), 'who': hi.get('who'), 'cfg': hi.get('cfg'),
                'accel_g_mean': [round(v, 4) for v in am], 'accel_g_std': [round(v, 4) for v in asd],
                'accel_norm_g': round(math.sqrt(sum(v * v for v in am)), 4),
                'gyro_dps_mean': [round(v, 3) for v in gm], 'gyro_dps_std': [round(v, 3) for v in gsd],
                'temp_c': round(self._temp_c(ch, sum(r[6] for r in rows) / len(rows)), 2),
                'read_offset_us': round(sum(r[7] for r in rows) / len(rows)),
            }
        # magnetometers (firmware 2026-11-01a: a 'mag' array of [ch, dt_us, x, y, z] per sample, QMC5883L counts)
        mg = float((self.hello or {}).get('mag_lsb_per_gauss') or 3000.0)
        mfaces = {i.get('ch'): i for i in (self.hello or {}).get('mags', [])}
        mags = {}
        for ch, rows in sorted((mper or {}).items()):
            mi = mfaces.get(ch, {})
            if not rows:
                mags[str(ch)] = {'face': mi.get('face'), 'n': 0, 'id': mi.get('id'), 'ok': mi.get('ok')}
                continue
            mm, msd = _stats([[r[0] / mg, r[1] / mg, r[2] / mg] for r in rows])
            mags[str(ch)] = {
                'face': mi.get('face'), 'n': len(rows), 'id': mi.get('id'),
                'mag_gauss_mean': [round(v, 5) for v in mm], 'mag_gauss_std': [round(v, 5) for v in msd],
                'mag_norm_gauss': round(math.sqrt(sum(v * v for v in mm)), 5),
                'read_offset_us': round(sum(r[3] for r in rows) / len(rows)),
            }
        data = {'ticks': ticks, 'missed': missed, 'seconds': round(t1 - t0, 3),
                'rate_hz': round(ticks / (t1 - t0), 1) if t1 > t0 else None,
                'mux': (self.hello or {}).get('mux'), 'bus': (self.hello or {}).get('bus'), 'imus': imus}
        if mags:
            data['mags'] = mags
        if bulk_rel:
            data['bulk_file'] = bulk_rel
        return self._create_result(valid=any(v.get('n') for v in imus.values()), data=data, metadata=meta)

    def _adc(self, a, meta):
        """One node ADC line (ADS131M08, fw 2026-11-01b): per-channel [mean, ac_rms, min, max, last] in counts -> a result."""
        try:
            n = int(a.get('n') or 0)
            chans = a.get('ch') or []
            hello_adc = (self.hello or {}).get('adc') or {}
            gains = hello_adc.get('gain') or []
            out = {}
            for i, c in enumerate(chans):
                if not isinstance(c, list) or len(c) < 5:
                    continue
                g = float(gains[i]) if i < len(gains) else 1.0
                lsb_v = 1.2 / g / (2 ** 23)                 # 1.2 V reference, 24-bit, PGA gain -> volts per count
                out[str(i)] = {'mean_counts': c[0], 'ac_rms_counts': c[1], 'min_counts': c[2], 'max_counts': c[3],
                               'mean_v': round(c[0] * lsb_v, 9), 'ac_rms_v': round(c[1] * lsb_v, 9), 'gain': g}
            data = {'n': n, 'frames': a.get('frames'), 'ok': bool(a.get('ok')), 'rate_sps_nominal': hello_adc.get('rate_sps'),
                    'chip': hello_adc.get('chip'), 'inputs': hello_adc.get('in'), 'channels': out}
        except (TypeError, ValueError, AttributeError):
            return None
        errors = []
        if not data['ok']:
            errors.append('ADC not initialised on the node')
        elif n == 0:
            errors.append('ADC initialised but no frames in the last second (DRDY not firing?)')
        r = self._create_result(valid=not errors, data=data, metadata=meta, errors=errors or None)
        r['instance'] = 'adc'
        return r

    def _thermal(self, th, meta):
        """One node thermal summary -> a result in deg C, or None if the line is not usable."""
        k = float(self.config['thermal_k_per_count'])
        c = lambda v: round(v * k - 273.15, 2)
        try:
            grid = [c(v) for v in th['grid']]
            data = {'min_c': c(th['min']), 'max_c': c(th['max']), 'mean_c': c(th['mean']),
                    'hot_xy': [int(th['hot'][0]), int(th['hot'][1])], 'cold_xy': [int(th['cold'][0]), int(th['cold'][1])],
                    'grid_c': grid, 'grid_shape': [16, 12], 'frame_shape': [160, 120]}
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        if len(grid) != 192:
            return None
        g = sorted(grid)
        data['grid_median_c'] = g[len(g) // 2]
        data['hot_above_median_c'] = round(data['max_c'] - data['grid_median_c'], 2)
        data['node'] = {key: th.get(key) for key in ('seq', 'us', 'frames', 'seg_err', 'resync')}
        errors = []
        if not (-60.0 <= data['min_c'] and data['max_c'] <= 500.0):
            errors.append('temperatures outside -60..500 C: the Lepton is probably not in its radiometric (0.01 K) mode')
        r = self._create_result(valid=not errors, data=data, metadata=meta, errors=errors or None)
        r['instance'] = 'thermal'
        return r

    def stream(self, emit, should_stop):
        dev, expect = self._device(), self.config['expect_id']
        if not dev:
            raise IOError('IMU box not attached')
        self.serial = serial.Serial(dev, self.config['baud_rate'], timeout=0.2, write_timeout=1)
        meta = {'device': os.path.basename(dev)}
        bulk_fh, bulk_hour, bulk_rel = None, None, None

        def write_bulk(line, now, fh, hour_open, rel):
            hour = time.strftime('%Y-%m-%d_%H', time.gmtime(now))
            if hour != hour_open:
                if fh:
                    fh.close()
                os.makedirs(self._bulk_dir, exist_ok=True)
                node = (self.identity or 'node').split()[0]
                fp = os.path.join(self._bulk_dir, f'imu_{node}_{hour}.jsonl')
                fh, hour_open = open(fp, 'a'), hour
                rel = os.path.join(os.path.basename(self._bulk_dir), os.path.basename(fp))
                if self._bulk_note:
                    self._bulk_note(fp)
            fh.write(f'{now:.4f} {line}\n')
            return fh, hour_open, rel
        try:
            opened, asked, last_rx, last_seq = time.time(), 0.0, time.time(), None
            self.identity, self.hello = None, None
            win_t0, ticks, missed, per, mper = None, 0, 0, {}, {}
            last_th = 0.0
            while not should_stop():
                ser = self._live()
                now = time.time()
                if self.identity is None:
                    if now - opened > float(self.config['id_timeout_s']):
                        raise IOError(f'no "ID {expect}" answer from {os.path.basename(dev)}')
                    if now - opened > 0.5 and now - asked > 1.5:
                        ser.write(b'ID?\nINFO?\n'); asked = now
                raw = ser.readline()
                now = time.time()
                if win_t0 is not None and now - win_t0 >= float(self.config['summary_s']):
                    if ticks:
                        emit(self._summary(win_t0, now, ticks, missed, per, meta, bulk_rel, mper), win_t0)
                    win_t0, ticks, missed, per, mper = now, 0, 0, {}, {}
                if not raw:
                    if now - last_rx > self.STALL_S:
                        raise TimeoutError(f'no line from the IMU box for {now - last_rx:.0f} s')
                    continue
                last_rx = now
                line = raw.decode('utf-8', 'replace').strip()
                if line.startswith('ID '):
                    if not line[3:].startswith(expect):
                        raise IOError(f'wrong device on {os.path.basename(dev)}: "{line}" (expected "ID {expect}")')
                    self.identity = line[3:]
                    meta = {**meta, 'node': self.identity}
                    continue
                if self.identity is None or not line.startswith('{'):
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if 'hello' in d:
                    self.hello = d['hello']
                    meta = {**meta, 'hello': self.hello}
                    if self._bulk_dir:
                        bulk_fh, bulk_hour, bulk_rel = write_bulk(line, now, bulk_fh, bulk_hour, bulk_rel)
                    continue
                if 'adc' in d:
                    if self._bulk_dir:
                        bulk_fh, bulk_hour, bulk_rel = write_bulk(line, now, bulk_fh, bulk_hour, bulk_rel)
                    r = self._adc(d['adc'], meta) if isinstance(d['adc'], dict) else None
                    if r:
                        emit(r, now)
                    continue
                if 'th' in d:
                    if self.config.get('thermal') and now - last_th >= float(self.config['thermal_interval_s']) - 0.05:
                        r = self._thermal(d['th'], meta) if isinstance(d['th'], dict) else None
                        if r:
                            last_th = now
                            emit(r, now)
                    continue
                if 'imu' not in d:
                    continue
                if self._bulk_dir:                      # the raw line, complete, with the host arrival time
                    bulk_fh, bulk_hour, bulk_rel = write_bulk(line, now, bulk_fh, bulk_hour, bulk_rel)
                seq = d.get('seq')
                if isinstance(seq, int) and isinstance(last_seq, int) and seq > last_seq + 1:
                    missed += seq - last_seq - 1
                last_seq = seq if isinstance(seq, int) else last_seq
                if win_t0 is None:
                    win_t0 = now
                ticks += 1
                for item in d['imu']:
                    if not isinstance(item, list) or not item:
                        continue
                    rows = per.setdefault(item[0], [])
                    if len(item) >= 9 and item[1] is not None:
                        rows.append([item[2], item[3], item[4], item[5], item[6], item[7], item[8], item[1]])
                for item in d.get('mag') or []:
                    if not isinstance(item, list) or not item:
                        continue
                    mrows = mper.setdefault(item[0], [])
                    if len(item) >= 5 and item[1] is not None:
                        mrows.append([item[2], item[3], item[4], item[1]])
        finally:
            if bulk_fh:
                bulk_fh.close()
            self.abort()

    def cleanup(self):
        self.abort()

    def get_schema(self) -> Dict:
        return {
            'ticks': 'int - sample ticks in this summary window',
            'missed': 'int - ticks the node sent that did not arrive (from its seq)',
            'rate_hz': 'float - ticks per second as received',
            'imus': '{mux channel: {face, n, accel_g_mean[3], accel_g_std[3], accel_norm_g, gyro_dps_mean[3], '
                    'gyro_dps_std[3], temp_c, read_offset_us}}',
            'bulk_file': 'str - the raw sample lines for this hour, relative to the session directory',
            'instance "thermal"': 'min_c, max_c, mean_c, hot_xy, cold_xy (pixel of 160 x 120), grid_c (16 x 12 cell means, '
                                  'row by row), grid_median_c, hot_above_median_c, node {seq, us, frames, seg_err, resync}',
        }
