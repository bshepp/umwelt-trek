#!/usr/bin/env python3
"""
collector_v3 behaviour with fake sensors (no hardware):

  venv/bin/python test_collector_v3.py      -> ALL GOOD

Checks: a slow sensor no longer delays a fast one; sensors sharing a named
device never overlap; a hung collect() is timed out and skipped while in
flight; repeated failures quarantine; the work-mode policy blocks, discards
results that finish inside, and discards the first result after leaving;
seq is unique and increasing and every line is valid JSON; shutdown writes
session_stop.
"""
import json, logging, os, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from collector_v3 import ThreadedCollector
from scheduler import ResourceScheduler

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


class Fake:
    """A sensor whose collect() sleeps `dur` seconds and records when it ran."""
    def __init__(self, dur=0.0, valid=True, hang=False, shared_log=None, name=''):
        self.dur, self.valid, self.hang, self.log, self.name = dur, valid, hang, shared_log, name
        self.calls = []

    def collect(self):
        t0 = time.time()
        if self.log is not None:
            self.log.append(('start', self.name, t0))
        if self.hang:
            time.sleep(3600)
        time.sleep(self.dur)
        if self.log is not None:
            self.log.append(('end', self.name, time.time()))
        self.calls.append(t0)
        return {'valid': self.valid, 'data': {'x': 1}} if self.valid else {'valid': False, 'errors': ['boom']}

    def cleanup(self):
        pass


class FakePolicy:
    def __init__(self):
        self.blocked, self.flush, self.observed = set(), set(), 0

    def blocks(self, s):
        return s in self.blocked

    def discard_after_resume(self, s):
        if s in self.flush:
            self.flush.discard(s)
            return True
        return False

    def observe(self, results, loaded):
        self.observed += 1

    def tick(self):
        pass

    def start(self):
        pass


def make(sensors, tmp):
    """A ThreadedCollector wired to fake sensors, bypassing config and hardware discovery."""
    c = ThreadedCollector.__new__(ThreadedCollector)
    c._write_lock, c._policy_lock = threading.RLock(), threading.RLock()
    c._stop, c._workers, c._events, c._stream_last = threading.Event(), {}, 0, {}
    c.config = {'session': {'rotation': 'hourly'}, 'scheduler': {}}
    c.config_path = 'test'
    c.logger = logging.getLogger('test'); logging.basicConfig(level=logging.CRITICAL)
    c.session_name, c.session_dir = 'session_test', tmp
    c.current_file = c.current_file_handle = None
    c.last_rotation = time.time()
    c._post_sample_hooks, c._seq = [], 0
    c._failure_counts, c._quarantine_until, c._stuck = {}, {}, {}
    c._quarantine_max_failures, c._quarantine_base_seconds = 3, 30
    c.scheduler = ResourceScheduler(10)
    c.policy = FakePolicy()
    c.running = True
    c.sensors = {}
    for name, (sensor, interval, resources) in sensors.items():
        c.sensors[name] = sensor
        c.scheduler.add_task(sensor_name=name, priority=5, interval=interval, resources=resources,
                             exclusive=bool(resources), duration_estimate=1, start_offset=0)
    return c


def run_for(c, seconds):
    t = threading.Thread(target=c.run, daemon=True)
    t.start()
    time.sleep(seconds)
    c.running = False
    c._stop.set()
    t.join(15)
    return not t.is_alive()


def events(tmp):
    out = []
    for f in sorted(os.listdir(tmp)):
        if f.endswith('.jsonl'):
            for line in open(os.path.join(tmp, f)):
                out.append(json.loads(line))
    return out


def main():
    # 1. a slow sensor does not delay a fast one
    tmp = tempfile.mkdtemp(prefix='v3test.')
    fast, slow = Fake(0.0), Fake(2.5)
    c = make({'fast': (fast, 0.5, []), 'slow': (slow, 1.0, []), 'slow2': (Fake(3.8), 1.0, [])}, tmp)
    check('run() returns promptly on stop', run_for(c, 6.2))
    gaps = [b - a for a, b in zip(fast.calls, fast.calls[1:])]
    check('fast sensor keeps its 0.5 s cadence beside 2.5 s and 3.8 s sensors',
          len(fast.calls) >= 11 and max(gaps) < 0.75, f'{len(fast.calls)} calls, max gap {max(gaps or [0]):.2f}')
    ev = events(tmp)
    seqs = [e['seq'] for e in ev]
    check('every line is one JSON event and seq is unique and increasing', seqs == sorted(set(seqs)) and len(seqs) > 10)
    check('session_start first, session_stop last',
          ev[0]['data']['event'] == 'session_start' and ev[-1]['data']['event'] == 'session_stop')
    check('session_start says v3', ev[0]['data'].get('collector') == 'v3-workers')

    # 2. two sensors sharing a named device never overlap
    tmp = tempfile.mkdtemp(prefix='v3test.')
    log = []
    a, b = Fake(0.3, shared_log=log, name='ais'), Fake(0.3, shared_log=log, name='spectrum')
    c = make({'ais': (a, 0.2, ['hackrf']), 'spectrum': (b, 0.2, ['hackrf'])}, tmp)
    run_for(c, 3)
    depth, worst = 0, 0
    for kind, _, _ in sorted(log, key=lambda x: (x[2], x[0] == 'start')):
        depth += 1 if kind == 'start' else -1
        worst = max(worst, depth)
    check('shared "hackrf" lock: never two collects at once', worst == 1, f'max concurrent {worst}')
    check('...and both still get turns', len(a.calls) >= 3 and len(b.calls) >= 3, f'{len(a.calls)}/{len(b.calls)}')

    # 3. a hung collect() times out, is skipped while in flight, and others carry on
    tmp = tempfile.mkdtemp(prefix='v3test.')
    ok = Fake(0.0)
    c = make({'hung': (Fake(hang=True), 1.0, []), 'ok': (ok, 0.5, [])}, tmp)   # watchdog floor 4 s
    run_for(c, 7)
    hev = [e for e in events(tmp) if e.get('sensor') == 'hung']
    errs = [x for e in hev for x in e.get('errors', [])]
    check('hung sensor: timeout event after the 4 s watchdog', any('timeout' in x for x in errs), str(errs))
    check('hung sensor: later cycles skipped while the call is in flight', any('still in flight' in x for x in errs))
    check('other sensors unaffected by the hang', len(ok.calls) >= 12, f'{len(ok.calls)} calls')

    # 4. repeated failures quarantine the sensor
    tmp = tempfile.mkdtemp(prefix='v3test.')
    bad = Fake(0.0, valid=False)
    c = make({'bad': (bad, 0.2, [])}, tmp)
    run_for(c, 2.5)
    ctl = [e['data']['event'] for e in events(tmp) if e.get('sensor') == '_control']
    check('3 consecutive failures -> sensor_quarantined', 'sensor_quarantined' in ctl)
    check('...and it stops being called during the cooldown', len(bad.calls) == 3, f'{len(bad.calls)} calls')

    # 5. work-mode policy: blocked sensors do not run; results finishing inside are discarded;
    #    the first result after leaving is discarded; gps fixes are observed
    tmp = tempfile.mkdtemp(prefix='v3test.')
    wifi, audio, gps = Fake(0.0), Fake(0.6), Fake(0.0)
    c = make({'wifi': (wifi, 0.2, []), 'audio': (audio, 0.2, []), 'gps': (gps, 0.2, [])}, tmp)
    c.policy.blocked = {'wifi'}
    t = threading.Thread(target=c.run, daemon=True); t.start()
    time.sleep(0.3)                       # audio is mid-collect now
    t_enter = time.time()
    c.policy.blocked.add('audio')         # enter the restricted place while audio is collecting
    time.sleep(1.0)
    t_leave = time.time()
    c.policy.blocked.clear(); c.policy.flush = {'audio'}      # leave; audio's first result must go
    time.sleep(1.5)
    c.running = False; c._stop.set(); t.join(15)
    ev = events(tmp)
    check('blocked sensor never runs while blocked (and resumes after leaving)',
          wifi.calls and min(wifi.calls) >= t_leave, f'first call {min(wifi.calls or [0]) - t_leave:+.2f} s vs leaving')
    disc = [e['data']['reason'] for e in ev if e.get('sensor') == '_control' and e['data'].get('event') == 'policy_discarded']
    check('a collect that finished inside the place is discarded',
          'completed inside a restricted place' in disc, str(disc))
    inside = [e for e in ev if e.get('sensor') == 'audio' and t_enter <= e['timestamp_unix'] < t_leave]
    check('no audio result written between entering and leaving', not inside, f'{len(inside)} written')
    check('the first result after leaving is discarded', any('after leaving' in r for r in disc), str(disc))
    check('audio results written again after that', sum(1 for e in ev if e.get('sensor') == 'audio') >= 1)
    check('gps results are fed to the policy', c.policy.observed >= 5, str(c.policy.observed))

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
