#!/usr/bin/env python3
"""
Control server (watch API) for collector_v3, without hardware:

  venv/bin/python test_control_server.py      -> ALL GOOD
"""
import json, os, secrets, stat, sys, tempfile, threading, time, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import control_server
from control_server import ControlServer, sign, load_key
from test_collector_v3 import make, events, Fake, run_for

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


def call(port, key, method, path, body=b'', ts=None, nonce=None, sig=None, auth=True):
    ts = int(time.time()) if ts is None else ts
    nonce = nonce or secrets.token_hex(8)
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=body if method == 'POST' else None,
                                 method=method)
    if auth:
        req.add_header('X-Auth', f'{ts}.{nonce}.{sig or sign(key, method, path, ts, nonce, body)}')
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


class GPSFake(Fake):
    def collect(self):
        return {'valid': True, 'instance': '/dev/ttyACM0',
                'data': {'mode': 3, 'satellites_used': 7, 'hdop': 1.1, 'lat': 10.987654, 'lon': 20.123456}}


def main():
    tmp = tempfile.mkdtemp(prefix='ctltest.')
    keyf = os.path.join(tmp, 'cfg', 'control_key')
    key = load_key(keyf)
    check('key file created 0600, 64 hex chars', stat.S_IMODE(os.stat(keyf).st_mode) == 0o600 and len(key) == 64)
    check('key file reused on the next start', load_key(keyf) == key)

    sess = os.path.join(tmp, 'session_test'); os.makedirs(sess)
    c = make({'gps': (GPSFake(), 0.3, []), 'radiation': (Fake(), 0.3, [])}, sess)
    c.output_dir = tmp
    c.config['control_server'] = {'enabled': True, 'host': '127.0.0.1', 'port': 0, 'key_file': keyf,
                                  'beacon': False, 'watch_serial': 'off'}   # the test opens no serial port and broadcasts nothing
    t = threading.Thread(target=c.run, daemon=True); t.start()
    for _ in range(50):
        if getattr(c, 'control_server', None) and c.control_server.httpd:
            break
        time.sleep(0.1)
    time.sleep(1.0)
    port = c.control_server.httpd.server_address[1]

    code, st = call(port, key, 'GET', '/status')
    check('signed GET /status works', code == 200 and st['session'] == 'session_test', (code, st))
    check('status has fix quality', st['sensors']['gps']['sats'] == 7 and st['sensors']['gps']['rx'] == 'u-blox', st)
    raw = json.dumps(st)
    check('status carries NO coordinates', '10.9876' not in raw and '20.1234' not in raw and 'lat' not in raw, raw)

    check('no X-Auth -> 401', call(port, key, 'GET', '/status', auth=False)[0] == 401)
    check('wrong key -> 401', call(port, b'0' * 64, 'GET', '/status')[0] == 401)
    check('stale timestamp -> 401', call(port, key, 'GET', '/status', ts=int(time.time()) - 600)[0] == 401)
    n = secrets.token_hex(8)
    first = call(port, key, 'GET', '/status', nonce=n)[0]
    check('replayed nonce -> 401', first == 200 and call(port, key, 'GET', '/status', nonce=n)[0] == 401)
    body = json.dumps({'cmd': 'mark', 'label': 'x'}).encode()
    ts, nn = int(time.time()), secrets.token_hex(8)
    good = sign(key, 'POST', '/command', ts, nn, body)
    check('signature covers the body (tampered body -> 401)',
          call(port, key, 'POST', '/command', body=json.dumps({'cmd': 'mark', 'label': 'y'}).encode(),
               ts=ts, nonce=nn, sig=good)[0] == 401)
    check('signature covers the path', call(port, key, 'GET', '/statuz')[0] == 404 and
          call(port, key, 'GET', '/status', sig=sign(key, 'GET', '/statuz', int(time.time()), 'abcdefgh'),
               nonce='abcdefgh')[0] == 401)

    code, r = call(port, key, 'POST', '/command',
                   body=json.dumps({'cmd': 'mark', 'label': 'BT drop\x07' + 'z' * 300}).encode())
    check('mark accepted', code == 200 and r.get('ok'), (code, r))
    mk = [json.loads(l) for l in open(os.path.join(tmp, 'markers.jsonl'))]
    check('markers.jsonl written (registry format), label cleaned + capped',
          mk and mk[-1]['marker'].startswith('BT drop') and '\x07' not in mk[-1]['marker']
          and len(mk[-1]['marker']) == 120 and mk[-1]['source'] == 'watch' and mk[-1]['time_utc'].endswith('Z'), mk)
    # queued marks: press time kept, late delivery noted, duplicates dropped, implausible times flagged
    t_press = int(time.time()) - 600
    body = json.dumps({'cmd': 'mark', 'label': 'BT drop', 'source': 'watch', 'id': 'b40-1', 'at_unix': t_press}).encode()
    c1 = call(port, key, 'POST', '/command', body=body)
    c2 = call(port, key, 'POST', '/command', body=body)          # retry after a "lost reply": new nonce, same id
    mk = [json.loads(l) for l in open(os.path.join(tmp, 'markers.jsonl'))]
    q = [m for m in mk if m.get('id') == 'b40-1']
    from datetime import datetime as _dt, timezone as _tz
    check('queued mark keeps its press time and notes the late delivery',
          c1[0] == 200 and len(q) == 1 and q[0]['time_utc'] == _dt.fromtimestamp(t_press, _tz.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
          and q[0]['time_quality'] == 'pressed' and 'received_utc' in q[0], (c1, q))
    check('retry with the same id -> 200 duplicate, not recorded twice', c2[0] == 200 and c2[1].get('duplicate'), c2)
    for ident, at in (('b40-2', 0), ('b40-3', int(time.time()) + 3600), ('b40-4', 1000)):
        call(port, key, 'POST', '/command', body=json.dumps({'cmd': 'mark', 'id': ident, 'at_unix': at}).encode())
    mk = {m.get('id'): m for m in (json.loads(l) for l in open(os.path.join(tmp, 'markers.jsonl')))}
    check('unknown / future / ancient press times -> received time, flagged',
          all(mk[i]['time_quality'].startswith('received') for i in ('b40-2', 'b40-3', 'b40-4'))
          and mk['b40-3'].get('claimed_at_unix') and 'claimed_at_unix' not in mk['b40-2'], mk)
    check('bad id -> 400', call(port, key, 'POST', '/command', body=b'{"cmd":"mark","id":"a b/c"}')[0] == 400)
    control_server.GPS_SAVE_REQUEST = os.path.join(tmp, 'gps_aid_now')
    code, r = call(port, key, 'POST', '/command', body=b'{"cmd":"gps_save","source":"watch","id":"b1-9"}')
    check('gps_save leaves a request file for the gps-aid watcher (and touches nothing else)',
          code == 200 and r.get('id') == 'b1-9' and open(control_server.GPS_SAVE_REQUEST).read() == 'watch', (code, r))
    cs2 = ControlServer(c, {'key_file': keyf})
    check('ids already in markers.jsonl are known after a restart', 'b40-1' in cs2.mark_ids)
    code, r = call(port, key, 'POST', '/command', body=b'{"cmd":"full_scan"}')
    check('unknown command -> 400 (nothing else is accepted yet)', code == 400, (code, r))
    code, r = call(port, key, 'POST', '/command', body=b'{' + b' ' * 2000 + b'}')
    check('oversized body -> 413', code == 413, code)

    c.running = False; c._stop.set(); t.join(15)
    ev = events(sess)
    ctl = [e['data']['event'] for e in ev if e['sensor'] == '_control']
    check('control_server_start and marker recorded in the session stream',
          'control_server_start' in ctl and 'marker' in ctl, ctl)
    try:
        call(port, key, 'GET', '/status')
        stopped = False
    except Exception:
        stopped = True
    check('server stops with the collector', stopped)

    # beacon: signed, received on the loopback "broadcast", silent inside a geofence
    import socket as _s, hmac as _h, hashlib as _hl
    from control_server import ControlServer as CS, beacon_payload
    rx = _s.socket(_s.AF_INET, _s.SOCK_DGRAM); rx.bind(('127.0.0.1', 0)); rx.settimeout(2)
    class P: enabled, active = True, None
    host = type('H', (), {})(); host.policy, host._policy_lock = P(), threading.RLock()
    host.logger = c.logger; host._control = lambda *a, **k: None
    cs = CS(host, {'key_file': keyf, 'beacon_port': rx.getsockname()[1]})
    n = cs.beacon_once(8765, addrs=[('lo', '127.0.0.1')])
    msg = rx.recv(200).decode().split()
    expect = _h.new(key, f'beacon\n{msg[1]}\n{msg[2]}'.encode(), _hl.sha256).hexdigest()
    check('beacon sent and signed (DSPONGE1 port ts hmac)', n == 1 and msg[0] == 'DSPONGE1' and msg[1] == '8765'
          and abs(int(msg[2]) - time.time()) < 5 and msg[3] == expect, msg)
    P.active = {'place': 'work'}
    check('no beacon inside a geofenced place', cs.beacon_once(8765, addrs=[('lo', '127.0.0.1')]) == 0)
    P.enabled = False
    check('...but beacons when the policy is disabled', cs.beacon_once(8765, addrs=[('lo', '127.0.0.1')]) == 1)
    rx.close()

    # disabled by default
    sess2 = tempfile.mkdtemp(prefix='ctltest2.')
    c2 = make({'radiation': (Fake(), 0.3, [])}, sess2); c2.output_dir = sess2
    run_for(c2, 1.0)
    check('no control_server section -> no server', c2.control_server is None)

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
