#!/usr/bin/env python3
"""
GMC-300E heartbeat streaming (radiation plugin mode: heartbeat) and
collector_v3's streaming workers, without hardware:

  venv/bin/python test_radiation_heartbeat.py      -> ALL GOOD
"""
import json, logging, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import serial
from sensors.radiation_plugin import RadiationSensor
from test_collector_v3 import make, events, Fake

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


class FakeGMC:
    """A serial port that behaves like a GMC-300E in heartbeat mode, fast-forwarded."""
    def __init__(self, counts, period=0.01, frame=2, status_every=0, stop_after=None):
        self.counts, self.period, self.frame = list(counts), period, frame
        self.status_every, self.stop_after = status_every, stop_after
        self.is_open, self.timeout, self.write_timeout = True, 0.25, 0.25
        self.writes, self.buf, self.lock = [], bytearray(), threading.Lock()
        self.on, self.sent = False, 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while self.is_open:
            time.sleep(self.period)
            with self.lock:
                if self.on and self.counts and (self.stop_after is None or self.sent < self.stop_after):
                    v = self.counts.pop(0)
                    self.sent += 1
                    if self.status_every and self.sent % self.status_every == 0:
                        v |= 0x8000                   # a status bit set: must be masked off
                    self.buf += v.to_bytes(self.frame, 'big')

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.buf)

    def write(self, b):
        if not self.is_open:
            raise serial.SerialException('closed')
        self.writes.append(bytes(b))
        with self.lock:
            if b == b'<HEARTBEAT1>>':
                self.on = True
            elif b == b'<HEARTBEAT0>>':
                self.on = False
            elif b == b'<GETVOLT>>':
                self.buf += bytes([42])              # 4.2 V, one byte in tenths (GQ-RFC1201)

    def flush(self):
        pass

    def reset_input_buffer(self):
        with self.lock:
            self.buf.clear()

    def read(self, n):
        end = time.time() + self.timeout
        while time.time() < end:
            if not self.is_open:
                raise serial.SerialException('port closed')
            with self.lock:
                if self.buf:
                    out = bytes(self.buf[:n]); del self.buf[:n]
                    return out
            time.sleep(0.002)
        return b''

    def close(self):
        self.is_open = False


def plugin_with(fake):
    rs = RadiationSensor({'mode': 'heartbeat', 'device': '/dev/null'})
    rs.port = '/dev/null'

    def opener(timeout):
        rs.serial = fake
        return True
    rs._open_serial = opener
    return rs


def main():
    logging.basicConfig(level=logging.CRITICAL)
    # ---- plugin ----
    counts = [i % 5 for i in range(150)]
    fake = FakeGMC(counts, status_every=7)
    rs = plugin_with(fake)
    got = []
    rs.stream(lambda r, t: got.append(r), lambda: len(got) >= 130)
    d = [g['data'] for g in got]
    check('one record per heartbeat frame, numbered 1..n', [x['heartbeat_n'] for x in d] == list(range(1, len(d) + 1)))
    check('cps decoded and status bits masked off', [x['cps'] for x in d[:20]] == [i % 5 for i in range(20)])
    check('status bits reported (2 when bit 15 set)', any(x.get('status_bits') == 2 for x in d) and all('status_bits' in x for x in d))
    check('no cpm before 60 seconds', all(x['cpm'] is None for x in d[:59]))
    check('cpm = sum of the last 60 seconds', d[59]['cpm'] == sum(i % 5 for i in range(60))
          and d[99]['cpm'] == sum(i % 5 for i in range(40, 100)))
    check('usv_h uses the stored conversion', abs(d[99]['usv_h'] - round(d[99]['cpm'] * 0.0065, 4)) < 1e-9)
    check('heartbeat turned off first (stale state), on, then off at the end',
          fake.writes[0] == b'<HEARTBEAT0>>' and b'<HEARTBEAT1>>' in fake.writes and fake.writes[-1] == b'<HEARTBEAT0>>')
    check('port closed when the stream ends', rs.serial is None)
    check('battery voltage read before the heartbeat and carried in every record',
          fake.writes[:2] == [b'<HEARTBEAT0>>', b'<GETVOLT>>'] and all(x['battery_v'] == 4.2 for x in d))

    fake = FakeGMC([3] * 400)
    rs = plugin_with(fake); rs.config['volt_interval_s'] = 0.25
    got = []
    rs.stream(lambda r, t: got.append(r), lambda: len(got) >= 120)
    w = fake.writes
    pauses = [i for i in range(1, len(w) - 2) if w[i:i + 3] == [b'<HEARTBEAT0>>', b'<GETVOLT>>', b'<HEARTBEAT1>>']]
    check('periodic voltage read pauses and resumes the heartbeat', len(pauses) >= 2 and len(got) >= 120)
    check('frames stay aligned across the pause', all(g['data']['cps'] == 3 for g in got))
    check('poll mode parses an ASCII reply too', RadiationSensor._parse_volt(b'4.2v') == 4.2
          and RadiationSensor._parse_volt(b'') is None)

    fake = FakeGMC([1] * 100, stop_after=5)
    rs = plugin_with(fake); rs.STALL_S = 0.5
    try:
        rs.stream(lambda r, t: None, lambda: False); check('a stalled device raises', False)
    except TimeoutError:
        check('a stalled device raises (TimeoutError) instead of hanging', True)
    check('...and heartbeat is switched off afterwards', fake.writes[-1] == b'<HEARTBEAT0>>' or not fake.is_open)

    fake = FakeGMC([1] * 10000)
    rs = plugin_with(fake)
    threading.Timer(0.3, rs.abort).start()
    t0 = time.time()
    try:
        rs.stream(lambda r, t: None, lambda: False); check('abort() ends a running stream', False)
    except (IOError, serial.SerialException):
        check('abort() from another thread ends a running stream', time.time() - t0 < 2)

    fake = FakeGMC([7] * 50, frame=4)
    rs = plugin_with(fake); rs.config['heartbeat_bytes'] = 4
    got = []
    rs.stream(lambda r, t: got.append(r), lambda: len(got) >= 20)
    check('4-byte frames (newer firmware) decode too', [g['data']['cps'] for g in got[:5]] == [7] * 5)

    # ---- collector_v3 streaming workers ----
    class Streamer:
        """Emits a record every `period` s; can fail, or go silent until abort()."""
        def __init__(self, period=0.05, fail=False, silent_after=None):
            self.period, self.fail, self.silent_after = period, fail, silent_after
            self.n, self.starts, self.aborted = 0, 0, threading.Event()

        def is_streaming(self):
            return True

        def stream(self, emit, should_stop):
            self.starts += 1
            self.aborted.clear()
            if self.fail:
                raise IOError('device gone')
            k = 0
            while not should_stop():
                if self.silent_after is not None and k >= self.silent_after:
                    if self.aborted.wait(0.05):
                        raise IOError('aborted')
                    continue
                time.sleep(self.period)
                self.n += 1; k += 1
                emit({'valid': True, 'data': {'cps': 1, 'heartbeat_n': self.n}}, time.time() - 1)

        def abort(self):
            self.aborted.set()

        def cleanup(self):
            pass

    tmp = tempfile.mkdtemp(prefix='hbtest.')
    st, fast = Streamer(0.05), Fake(0.0)
    c = make({'radiation': (st, 5, []), 'fast': (fast, 0.5, [])}, tmp)
    t = threading.Thread(target=c.run, daemon=True); t.start()
    time.sleep(1.5)
    t_enter = time.time(); c.policy.blocked = {'radiation'}
    time.sleep(1.5)
    t_leave = time.time(); c.policy.blocked = set(); c.policy.flush = {'radiation'}
    time.sleep(1.5)
    c.running = False; c._stop.set(); t.join(15)
    ev = events(tmp)
    rad = [e for e in ev if e.get('sensor') == 'radiation']
    check('stream records are written as they arrive', len(rad) >= 40, str(len(rad)))
    inside = [e for e in rad if t_enter + 0.2 < e['timestamp_unix'] < t_leave]
    check('no stream records while the place blocks the sensor', not inside, f'{len(inside)} written')
    ctl = [(e['data']['event'], e['data'].get('reason')) for e in ev if e.get('sensor') == '_control']
    check('the device stream is stopped (not just unlogged) while blocked', ('stream_end', 'paused by policy') in ctl, str(ctl))
    check('restarted after leaving, first record discarded',
          st.starts >= 2 and any(x == 'policy_discarded' for x, _ in ctl) and any(e['timestamp_unix'] > t_leave for e in rad))
    check('a polled sensor alongside keeps its cadence', len(fast.calls) >= 8, str(len(fast.calls)))

    tmp = tempfile.mkdtemp(prefix='hbtest.')
    bad = Streamer(fail=True)
    c = make({'radiation': (bad, 5, [])}, tmp)
    c.STREAM_BACKOFF_S = 0.2
    t = threading.Thread(target=c.run, daemon=True); t.start(); time.sleep(1.5)
    c.running = False; c._stop.set(); t.join(15)
    ev = events(tmp)
    check('a failing stream is retried with backoff and then quarantined',
          bad.starts == 3 and any(e['data'].get('event') == 'sensor_quarantined' for e in ev if e.get('sensor') == '_control'),
          f'{bad.starts} starts')

    tmp = tempfile.mkdtemp(prefix='hbtest.')
    quiet = Streamer(0.05, silent_after=5)
    c = make({'radiation': (quiet, 5, [])}, tmp)
    c.STREAM_SILENT_S, c.STREAM_BACKOFF_S = 1.0, 0.2
    t = threading.Thread(target=c.run, daemon=True); t.start(); time.sleep(4.5)
    c.running = False; c._stop.set(); t.join(15)
    ev = events(tmp)
    check('a silent stream is detected (stream_stalled), aborted and restarted',
          any(e['data'].get('event') == 'stream_stalled' for e in ev if e.get('sensor') == '_control') and quiet.starts >= 2,
          f'{quiet.starts} starts')

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
