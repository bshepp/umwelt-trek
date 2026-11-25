#!/usr/bin/env python3
"""
IMU box plugin, without hardware: a fake node on a pseudo-terminal.

  venv/bin/python test_imu_box.py      -> ALL GOOD
"""
import json, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from sensors.imu_plugin import ImuSensor

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


HELLO = {"hello": {"node": "node-1", "fw": "imu_box test", "rate_hz": 50, "accel_lsb_per_g": 8192, "gyro_lsb_per_dps": 65.5,
                   "mux": True, "imus": [{"ch": 0, "face": "X", "who": 104, "ok": True}, {"ch": 1, "face": "Y", "who": 104, "ok": True},
                            {"ch": 2, "face": "Z", "who": 0, "ok": False}]}}


class FakeBox:
    def __init__(self, ident='ID node-1 imu_box test'):
        self.master, slave = os.openpty(); self.path = os.ttyname(slave)
        self.ident, self.asked, self.stop = ident, 0, False
        threading.Thread(target=self._rx, daemon=True).start()

    def send(self, line):
        os.write(self.master, (line + '\n').encode())

    def _rx(self):
        buf = b''
        while not self.stop:
            try: buf += os.read(self.master, 256)
            except OSError: return
            while b'\n' in buf:
                l, buf = buf.split(b'\n', 1)
                if l.strip() == b'ID?':
                    self.asked += 1
                    if self.ident: self.send(self.ident)
                if l.strip() == b'INFO?' and self.ident:
                    self.send(json.dumps(HELLO))


def run(node, feed, seconds, bulk=None):
    s = ImuSensor({'enabled': True, 'device': node.path, 'id_timeout_s': 3, 'summary_s': 1.0})
    s.STALL_S = 2.0
    notes = []
    if bulk: s.set_bulk_dir(bulk, notes.append)
    out, err, stop = [], [], threading.Event()
    def target():
        try: s.stream(lambda r, started: out.append((r, started)), stop.is_set)
        except Exception as e: err.append(e)
    t = threading.Thread(target=target, daemon=True); t.start()
    feed(node)
    t.join(seconds); stop.set(); t.join(3)
    return s, out, err, notes


def main():
    tmp = tempfile.mkdtemp(prefix='imutest.'); bulk = os.path.join(tmp, 'bulk')
    n = FakeBox()
    sent = []
    def feed(n):
        while n.asked == 0: time.sleep(0.02)
        time.sleep(0.3)
        seq = 0
        for i in range(130):                      # ~2.6 s at 50 Hz; box at rest: X-face board sees +1 g on x
            if i == 60: seq += 5                  # five ticks never arrive
            line = {"seq": seq, "us": i * 20000,
                    "imu": [[0, 300, 8192, 0, 0, 65, 0, -65, 0], [1, 800, 0, 8192 + (16 if i % 2 else -16), 0, 0, 131, 0, 340], [2, None]],
                    "mag": [[1, 900, 1500, 0, 0], [6, 950, 0, -3000, 0], [4, None]]}
            sent.append(line); n.send(json.dumps(line)); seq += 1; time.sleep(0.02)
    s, out, err, notes = run(n, feed, 5.5, bulk)
    d = [r['data'] for r, _ in out]
    check('identity accepted, hello parsed', s.identity == 'node-1 imu_box test' and s.hello and s.hello['rate_hz'] == 50, (s.identity, s.hello))
    check('one summary per second (2-3 for ~2.6 s), not one record per sample', 2 <= len(d) <= 3, len(d))
    tot = sum(x['ticks'] for x in d)
    check('every sample counted across the summaries', tot == 130, tot)
    check('missed ticks from seq (5)', sum(x['missed'] for x in d) == 5, [x['missed'] for x in d])
    a = d[0]['imus']
    check('scaled to g and deg/s with the hello factors', a['0']['accel_g_mean'] == [1.0, 0.0, 0.0] and abs(a['0']['gyro_dps_mean'][0] - 0.992) < 0.01
          and abs(a['0']['gyro_dps_mean'][2] + 0.992) < 0.01 and a['0']['accel_norm_g'] == 1.0, a['0'])
    check('standard deviation shows the wobble on the Y board (16 counts = 0.002 g)', abs(a['1']['accel_g_std'][1] - 0.002) < 0.0003 and a['0']['accel_g_std'] == [0.0, 0.0, 0.0], a['1'])
    check('temperature converted (raw 340 -> 37.53 C), read offset kept', a['1']['temp_c'] == 37.53 and a['1']['read_offset_us'] == 800 and a['0']['read_offset_us'] == 300)
    check('a sensor that did not answer: n = 0, face kept, who/ok from the hello, record still valid',
          a['2']['face'] == 'Z' and a['2']['n'] == 0 and a['2']['ok'] is False and 'accel_g_mean' not in a['2'] and out[0][0]['valid'] is True, a['2'])
    check('summary carries the mux state and who per channel', d[0].get('mux') is True and a['0'].get('who') == 104, (d[0].get('mux'), a['0'].get('who')))
    check('rate as received ~50 Hz', all(40 <= x['rate_hz'] <= 60 for x in d[:2]), [x['rate_hz'] for x in d])
    files = os.listdir(bulk) if os.path.isdir(bulk) else []
    lines = open(os.path.join(bulk, files[0])).read().splitlines() if files else []
    check('raw bulk file: the hello line first, then every sample line, each with a host timestamp', len(files) == 1 and len(lines) == 131 and
          'hello' in json.loads(lines[0].split(' ', 1)[1]) and json.loads(lines[8].split(' ', 1)[1]) == sent[7] and float(lines[8].split(' ', 1)[0]) > 1e9, (files, len(lines)))
    check('bulk file announced once and named in the summaries', len(notes) == 1 and d[0].get('bulk_file', '').startswith('bulk/imu_node-1_'), (notes, d[0].get('bulk_file')))
    m = out[0][0]['data'].get('mags') or {}
    check('magnetometer samples summarised in gauss per channel; a silent one has n = 0',
          m.get('1', {}).get('mag_gauss_mean') == [0.5, 0.0, 0.0] and m.get('6', {}).get('mag_norm_gauss') == 1.0 and m.get('4', {}).get('n') == 0, m)
    check('metadata carries node identity and the hello', out[0][0]['metadata'].get('node') == 'node-1 imu_box test' and 'hello' in out[0][0]['metadata'])
    check('silence afterwards -> TimeoutError', err and isinstance(err[0], TimeoutError), err)
    n.stop = True

    n2 = FakeBox(ident='ID node-6 light_tsl2591 2026-10-04')
    def feed2(n):
        while n.asked == 0: time.sleep(0.02)
        time.sleep(0.5)
    s2, out2, err2, _ = run(n2, feed2, 3)
    check('a different node on the port is refused, nothing recorded', err2 and 'wrong device' in str(err2[0]) and not out2, (err2, out2))
    n2.stop = True
    # thermal summaries from the same node
    grid = [29315] * 192; grid[7 * 16 + 12] = 29815
    TH = {"th": {"seq": 4, "us": 99, "min": 29015, "max": 31315, "mean": 29320, "hot": [123, 77], "cold": [9, 5], "grid": grid,
                 "frames": 40, "seg_err": 3, "resync": 0}}
    def feed3(n):
        while n.asked == 0: time.sleep(0.02)
        time.sleep(0.3)
        for i in range(40):                       # 0.8 s: IMU ticks with a thermal line every 10th and one full frame
            n.send(json.dumps({"seq": i, "us": i * 20000, "imu": [[0, 300, 8192, 0, 0, 0, 0, 0, 0], [1, None], [2, None]]}))
            if i % 10 == 0: n.send(json.dumps(TH))
            if i == 3: n.send(json.dumps({"adc": {"n": 4000, "frames": 12000, "ok": True, "ch": [[1000, 250, 200, 1800, 990]] + [[0, 1, -2, 2, 0]] * 7}}))
            if i == 4: n.send(json.dumps({"adc": {"n": 0, "frames": 12000, "ok": False, "ch": [None] * 8}}))
            if i == 5: n.send(json.dumps({"thframe": {"w": 160, "h": 120, "hex": "7283" * 100}}))
            time.sleep(0.02)
        n.send(json.dumps({"th": {"seq": 5, "min": 100, "max": 65000, "mean": 500, "hot": [0, 0], "cold": [1, 1], "grid": [500] * 192}}))
        n.send(json.dumps({"th": {"seq": 6, "min": 1}}))
    def run3(**cfg):
        n3 = FakeBox(); tmp3 = os.path.join(tempfile.mkdtemp(prefix='imutest.'), 'bulk')
        s3 = ImuSensor({'enabled': True, 'device': n3.path, 'id_timeout_s': 3, 'summary_s': 1.0, **cfg}); s3.STALL_S = 2.0
        s3.set_bulk_dir(tmp3)
        out3, stop3 = [], threading.Event()
        def target():
            try: s3.stream(lambda r, started: out3.append(r), stop3.is_set)
            except Exception: pass
        t3 = threading.Thread(target=target, daemon=True); t3.start(); feed3(n3); t3.join(1.5); stop3.set(); t3.join(3); n3.stop = True
        files = os.listdir(tmp3) if os.path.isdir(tmp3) else []
        return out3, (open(os.path.join(tmp3, files[0])).read() if files else '')
    out3, bulk3 = run3(thermal=True, thermal_interval_s=0.3)
    th = [r for r in out3 if r.get('instance') == 'thermal']
    good = [r for r in th if r['valid']]
    check('thermal lines become records with instance "thermal"; IMU summaries have none', len(good) >= 2 and any('ticks' in r['data'] and 'instance' not in r for r in out3), [r.get('instance') for r in out3])
    t0 = good[0]['data'] if good else {}
    check('counts of 0.01 K converted to deg C', t0.get('min_c') == 17.0 and t0.get('max_c') == 40.0 and t0.get('mean_c') == 20.05, {k: t0.get(k) for k in ('min_c', 'max_c', 'mean_c')})
    check('hot spot position, grid of 192 cells, hot spot above the grid median', t0.get('hot_xy') == [123, 77] and len(t0.get('grid_c', [])) == 192 and t0['grid_c'][7 * 16 + 12] == 25.0
          and t0.get('grid_median_c') == 20.0 and t0.get('hot_above_median_c') == 20.0, t0.get('hot_above_median_c'))
    check('the node\'s link counters are kept', t0.get('node') == {'seq': 4, 'us': 99, 'frames': 40, 'seg_err': 3, 'resync': 0}, t0.get('node'))
    check('rate limited: 4 lines 0.2 s apart at 0.3 s interval -> 2 records', len(good) == 2, len(good))
    bad = [r for r in th if not r['valid']]
    check('implausible temperatures are recorded as not valid, with the reason', len(bad) == 1 and 'radiometric' in bad[0]['errors'][0], bad)
    check('a full-frame line is recorded nowhere', 'thframe' not in bulk3 and '7283' not in json.dumps(out3) and '"th"' not in bulk3)
    out4, _ = run3()
    adc = [r for r in out3 if r.get('instance') == 'adc']
    check('ADC lines -> one result each, counts and volts per channel, not-ok flagged',
          len(adc) == 2 and adc[0]['valid'] and adc[0]['data']['channels']['0']['ac_rms_counts'] == 250
          and abs(adc[0]['data']['channels']['0']['mean_v'] - 1000 * 1.2 / 2 ** 23) < 1e-9 and not adc[1]['valid'], adc)
    check('thermal off (the default): no thermal records', out4 and not [r for r in out4 if r.get('instance') == 'thermal'], len(out4))

    check('validate(): not attached -> not loaded', ImuSensor({'enabled': True, 'device': '/dev/serial/by-id/usb-Teensyduino_nope*'}).validate()[0] is False)

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
