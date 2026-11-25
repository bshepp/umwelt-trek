#!/usr/bin/env python3
"""
Manual restriction (the watch's "restricted" button), without hardware:

  venv/bin/python test_manual_restrict.py      -> ALL GOOD
"""
import json, logging, os, secrets, sys, tempfile, threading, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import geofence_policy as gp
from control_server import sign, load_key
from test_collector_v3 import make, events, Fake, run_for

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


def post(port, key, obj):
    body = json.dumps(obj).encode()
    ts, n = int(time.time()), secrets.token_hex(8)
    req = urllib.request.Request(f'http://127.0.0.1:{port}/command', data=body, method='POST')
    req.add_header('X-Auth', f'{ts}.{n}.{sign(key, "POST", "/command", ts, n, body)}')
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


def status(port, key):
    ts, n = int(time.time()), secrets.token_hex(8)
    req = urllib.request.Request(f'http://127.0.0.1:{port}/status')
    req.add_header('X-Auth', f'{ts}.{n}.{sign(key, "GET", "/status", ts, n)}')
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def real_policy(c, tmp, enabled=False):
    """A real GeofencePolicy (no registry rules) wired to the test collector."""
    p = gp.GeofencePolicy({'enabled': enabled, 'registry_db': os.path.join(tmp, 'none.db')}, c.logger, c._control)
    c.policy = p
    return p


def count(sess, sensor, since):
    return sum(1 for e in events(sess) if e['sensor'] == sensor and e['timestamp_unix'] >= since)


def main():
    tmp = tempfile.mkdtemp(prefix='mrtest.')
    gp.MANUAL_FILE = os.path.join(tmp, 'manual_restrict')
    gp.STATE_FILE = os.path.join(tmp, 'geofence_policy')
    keyf = os.path.join(tmp, 'key'); key = load_key(keyf)

    sess = os.path.join(tmp, 's1'); os.makedirs(sess)
    c = make({'gps': (Fake(), 0.2, []), 'wifi': (Fake(), 0.2, []), 'bluetooth': (Fake(), 0.2, []),
              'radiation': (Fake(), 0.2, [])}, sess)
    c.output_dir = tmp
    pol = real_policy(c, tmp)
    c.config['control_server'] = {'enabled': True, 'port': 0, 'key_file': keyf, 'beacon': False, 'watch_serial': 'off'}
    t = threading.Thread(target=c.run, daemon=True); t.start()
    for _ in range(50):
        if getattr(c, 'control_server', None) and c.control_server.httpd: break
        time.sleep(0.1)
    port = c.control_server.httpd.server_address[1]
    time.sleep(1.0)
    check('before: wifi and bluetooth are recording', count(sess, 'wifi', 0) > 0 and count(sess, 'bluetooth', 0) > 0)
    check('status: not restricted', status(port, key)['policy']['manual'] is False)

    code, r = post(port, key, {'cmd': 'restrict', 'on': True, 'source': 'watch', 'id': 'b43-1'})
    t_on = time.time()
    check('restrict on -> 200, changed', code == 200 and r['restricted'] is True and r['changed'] is True, (code, r))
    time.sleep(0.5); t_chk = time.time(); time.sleep(1.5)
    check('restricted: no wifi or bluetooth records', count(sess, 'wifi', t_chk) == 0 and count(sess, 'bluetooth', t_chk) == 0,
          (count(sess, 'wifi', t_chk), count(sess, 'bluetooth', t_chk)))
    check('restricted: gps and radiation keep recording', count(sess, 'gps', t_chk) > 0 and count(sess, 'radiation', t_chk) > 0)
    check('status reports manual', status(port, key)['policy']['manual'] is True)
    check('state file written', os.path.exists(gp.MANUAL_FILE) and json.load(open(gp.MANUAL_FILE))['source'] == 'watch')
    code, r = post(port, key, {'cmd': 'restrict', 'on': True})
    check('restrict on again -> 200, unchanged (idempotent)', code == 200 and r['changed'] is False, r)
    check('bad argument -> 400', post(port, key, {'cmd': 'restrict', 'on': 'yes'})[0] == 400)

    code, r = post(port, key, {'cmd': 'restrict', 'on': False})
    t_off = time.time()
    check('restrict off -> 200, changed', code == 200 and r['restricted'] is False and r['changed'] is True, r)
    time.sleep(1.5)
    check('after off: wifi and bluetooth resume', count(sess, 'wifi', t_off) > 0 and count(sess, 'bluetooth', t_off) > 0)
    check('state file removed', not os.path.exists(gp.MANUAL_FILE))
    c.running = False; c._stop.set(); t.join(15)
    ctl = [e['data'] for e in events(sess) if e['sensor'] == '_control']
    ev = [d['event'] for d in ctl]
    check('manual enter/exit recorded with what was paused', 'policy_manual_enter' in ev and 'policy_manual_exit' in ev and
          [d for d in ctl if d['event'] == 'policy_manual_enter'][0]['paused'] == ['bluetooth', 'wifi'], ctl)
    check('first result after resuming is discarded (may hold buffered data)',
          sum(1 for d in ctl if d['event'] == 'policy_discarded') >= 2, ev)

    # persistence: restricted, then the collector restarts -> still restricted from the first moment
    sess2 = os.path.join(tmp, 's2'); os.makedirs(sess2)
    with open(gp.MANUAL_FILE, 'w') as f:
        json.dump({'since': '2026-10-03T19:40:00Z', 'source': 'watch'}, f)
    c2 = make({'gps': (Fake(), 0.2, []), 'wifi': (Fake(), 0.2, [])}, sess2); c2.output_dir = tmp
    real_policy(c2, tmp)
    run_for(c2, 1.5)
    check('restart while restricted: no wifi at all', count(sess2, 'wifi', 0) == 0 and count(sess2, 'gps', 0) > 0)
    check('...and the stream says so', any(e['sensor'] == '_control' and e['data']['event'] == 'policy_manual_active'
                                           for e in events(sess2)))
    os.remove(gp.MANUAL_FILE)

    # releasing the manual restriction does not loosen an active place
    p = gp.GeofencePolicy({'enabled': True, 'registry_db': os.path.join(tmp, 'none.db')}, logging.getLogger('t'),
                          lambda *a, **k: None)
    p.active = {'place': 'work', 'allowed': {'gps', 'radiation'}, 'geofence': {}, 'version': 1}
    p.manual_restrict(True, ['gps', 'wifi', 'spectrum'])
    check('manual + place: spectrum (allowed manually, not at the place) is blocked', p.blocks('spectrum') and p.blocks('wifi'))
    p.manual_restrict(False, ['gps', 'wifi', 'spectrum'])
    check('manual off inside a place: the place still blocks wifi', p.blocks('wifi') and not p.blocks('gps'))
    check('...and wifi is not queued for a resume flush', 'wifi' not in p.flush)
    p2 = gp.GeofencePolicy({'enabled': False, 'registry_db': os.path.join(tmp, 'none.db')}, logging.getLogger('t'),
                           lambda *a, **k: None)
    p2.manual_restrict(True, ['wifi'])
    check('manual restriction works with the geofence policy disabled', p2.blocks('wifi') and not p2.blocks('gps'))
    p2.manual_restrict(False, ['wifi'])

    # --- a paused sensor must stop SCANNING, not only stop recording (found 2026-10-03) ---
    class Scanner(Fake):
        """Like the bluetooth plugin: a background thread 'scans' all the time; collect() only drains."""
        def __init__(self):
            super().__init__()
            self.stop_ev = threading.Event(); self.thread = None; self.scan_ticks = []; self.pauses = 0
        def _run(self):
            while not self.stop_ev.is_set():
                self.scan_ticks.append(time.time()); time.sleep(0.05)
        def collect(self):
            if self.thread is None or not self.thread.is_alive():
                self.stop_ev.clear(); self.thread = threading.Thread(target=self._run, daemon=True); self.thread.start()
            return {'valid': True, 'data': {'x': 1}}
        def pause(self):
            self.pauses += 1; self.stop_ev.set()
    sess3 = os.path.join(tmp, 's3'); os.makedirs(sess3)
    sc = Scanner()
    c3 = make({'gps': (Fake(), 0.2, []), 'bluetooth': (sc, 0.3, [])}, sess3); c3.output_dir = tmp
    pol3 = real_policy(c3, tmp)
    t3 = threading.Thread(target=c3.run, daemon=True); t3.start()
    time.sleep(1.2)
    check('scanner thread runs while unrestricted', sc.thread is not None and sc.thread.is_alive() and len(sc.scan_ticks) > 5)
    with c3._policy_lock:
        pol3.manual_restrict(True, list(c3.sensors), source='test')
    t_r = time.time(); time.sleep(2.5)
    late = [x for x in sc.scan_ticks if x > t_r + 1.6]
    check('restricted: the scan thread itself stops within ~1.5 s', not sc.thread.is_alive() and not late and sc.pauses == 1,
          (sc.thread.is_alive(), len(late), sc.pauses))
    with c3._policy_lock:
        pol3.manual_restrict(False, list(c3.sensors), source='test')
    time.sleep(2.5)
    check('released: scanning starts again', sc.thread.is_alive() and sc.scan_ticks[-1] > time.time() - 0.5)
    c3.running = False; c3._stop.set(); t3.join(15)
    ev3 = [e['data']['event'] for e in events(sess3) if e['sensor'] == '_control']
    check('device_paused / device_resumed recorded', 'device_paused' in ev3 and 'device_resumed' in ev3, ev3)

    # the real bluetooth plugin: pause() ends its scan thread and drops the buffer (radio calls replaced)
    import asyncio
    from sensors.bluetooth_plugin import BluetoothSensor
    bt = BluetoothSensor({'classic': False, 'scan_window': 30, 'scan_every': 30})
    state = {'scanning': False}
    async def fake_ble():
        state['scanning'] = True
        end = time.time() + 30
        while time.time() < end and not bt._stop.is_set():
            await asyncio.sleep(0.1)
        state['scanning'] = False
        return {'kind': 'ble', 'device_count': 3}
    bt._scan_ble = fake_ble
    bt.collect(); time.sleep(0.5)
    check('bluetooth plugin: thread scanning', bt._thread.is_alive() and state['scanning'])
    with bt._lock:
        bt._summaries.append({'kind': 'ble', 'device_count': 99})
    t0 = time.time(); bt.pause()
    check('bluetooth plugin: pause() stops the scan thread within 2 s and drops the buffer',
          bt.paused_cleanly(2.0) and not state['scanning'] and time.time() - t0 < 2.0 and bt._summaries in ([], [{'kind': 'ble', 'device_count': 3}]) and
          not any(x.get('device_count') == 99 for x in bt._summaries), (state, bt._summaries))
    r = bt.collect(); time.sleep(0.5)
    check('bluetooth plugin: the next collect() restarts it', bt._thread.is_alive() and state['scanning'])
    bt.cleanup()

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
