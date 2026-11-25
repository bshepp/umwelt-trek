#!/usr/bin/env python3
"""
Control server for collector_v3: a small signed HTTP API for a wrist display
(the ESP8266 watch) - see docs/WATCH_CONTROL.md.

  GET  /status    compact summary for a 128x64 screen: fix quality, CPM, WiFi/BLE
                  counts, battery, work mode. NO coordinates: the watch does not
                  need them, and the link is a phone hotspot.
  POST /command   {"cmd": "mark", "label": "...", "id": "...", "at_unix": N} -> markers.jsonl +
                  a `marker` control event. `at_unix` is when the button was pressed (the watch
                  queues marks while the link is down and sends them later); `time_utc` is that
                  press time when it is plausible, else the receive time with
                  `time_quality: "received (press time unknown)"`. A repeated `id` is answered
                  200 + duplicate and not recorded again (a retry after a lost reply). (pause/resume/work mode come later; emergency
                  mode is a separate design.)

Off unless `control_server.enabled` is true; binds 127.0.0.1 unless `host` says
otherwise (on a hotspot the firewall also needs a rule for the port).

Every request carries `X-Auth: <unix_ts>.<nonce>.<hex>` where hex is
HMAC-SHA256(key, METHOD \\n PATH \\n ts \\n nonce \\n BODY). The timestamp must be
within `max_skew_s`, and a nonce is accepted once. The key is 32 random bytes in
hex in `key_file` (created mode 0600 on first start); the watch gets a copy.

Beacon (for the watch to find the laptop on a phone hotspot, where its IP changes):
every `beacon_every_s` the server broadcasts one UDP datagram to `beacon_port` on
each interface in `beacon_interfaces`:
    DSPONGE1 <http_port> <unix_ts> <hex>   hex = HMAC-SHA256(key, "beacon\n<http_port>\n<ts>")
Outgoing only (no firewall change). Silent while a geofenced place is active, so
nothing is broadcast on a restricted place's network. The watch may also set its
clock from a verified beacon when it has no NTP.

Watch link telemetry (2026-10-02): the watch reports its own link (RSSI, channel,
uptime, WiFi drops, beacon age, outbox) every 20 s - `{"cmd": "telemetry", ...}` over
WiFi, or `@HB {...}` over USB - and each report becomes a `watch_link` record. It is
treated as a sensor for the geofence policy (not on a restricted place's allowed list,
so it is not recorded there). `GET /ping` (signed) is the link-test probe.

USB bridge (`watch_serial: auto`): the watch can also be run wired. The bridge finds
it by USB ID 1a86:7522 plus its answer to `ID?` (fleet convention; the Geiger is 7523
and is never opened), sends `HELLO <unix_ts>` every 5 s (the watch's clock when its
radio is off), and serves the same API as line commands:
    watch -> laptop   @MARK {json}   @GET status   @HB {json}   @LT {json}
    laptop -> watch   ACK <id>       RES {json}    HELLO <ts>
Lines not starting with "@" are the watch's debug output and are ignored. No HMAC on
the wire: it is a physical link. Opening the port resets the ESP8266 once (auto-reset).
Touch `~/.config/data_logger/watch_serial_off` to make the bridge release the port
(for flashing); delete it to resume.

Manual restriction (2026-10-03): `{"cmd": "restrict", "on": true|false, "id": "..."}` pauses every sensor outside
the restricted set (the work set) in place, without a restart, and is persisted so a collector restart cannot
silently resume full collection (geofence_policy.manual_restrict). Idempotent; `on: false` never loosens a
geofence that is active. `/status` reports it as `policy.manual`. From the watch: hold button B.

Rule for later commands: inside a geofenced place a watch command may only make
collection stricter, never looser.
"""
import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULTS = {
    'enabled': False,
    'host': '127.0.0.1',
    'port': 8765,
    'key_file': '~/.config/data_logger/control_key',
    'max_skew_s': 120,
    'max_body': 1024,
    'beacon': True,
    'beacon_port': 8766,
    'beacon_every_s': 5,
    'beacon_interfaces': ['wlp3s0'],     # the Intel card joins the phone hotspot; eno1 is wired home LAN
    'watch_serial': 'auto',              # 'auto' (find the watch by USB ID + ID?), 'off', or a device path
    'dashboard_port': None,              # read-only status page on 127.0.0.1:<port> (dashboard.py); None = off
    'dashboard_adb_serial': None,        # push the page to this one Android device over adb (a display docked on USB)
    'display_api': False,                # signed wireless endpoints /d/* for the display (display_api.py)
    'display_key_file': '~/.config/data_logger/display_key',   # its own key: status + mark only
    'dashboard_adb_setup': None,         # shell commands to run on that device each time it connects
    'dashboard_keys': None,              # its hardware buttons: {getevent key name: action}, e.g. {KEY_VOLUMEDOWN: mark}
}
WATCH_USB = ('1a86', '7522')             # the watch's CH340K
SERIAL_OFF_SWITCH = '~/.config/data_logger/watch_serial_off'
GPS_SAVE_REQUEST = os.path.expanduser('~/.config/data_logger/gps_aid_now')
LINK_FIELDS = ('seq', 'rssi', 'ch', 'up_s', 'wifi_drops', 'beacon_age_s', 'outbox', 'mode', 'heap', 'wifi_up',
               'code', 'rtt_ms', 'kind')
MAX_LABEL = 120
MAX_MARK_AGE_S = 7 * 86400      # a queued mark older than this is implausible: keep it, but as "time unknown"
MAX_MARK_AHEAD_S = 60           # watch clock ahead of the laptop by more than this: same


def load_key(path):
    """The shared key (hex string); created 0600 if missing."""
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(secrets.token_hex(32) + '\n')
    with open(path) as f:
        key = f.read().strip()
    if len(key) < 32:
        raise ValueError(f'{path}: key too short')
    return key.encode()


def sign(key, method, path, ts, nonce, body=b''):
    msg = b'\n'.join([method.encode(), path.encode(), str(ts).encode(), nonce.encode(), body])
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def beacon_payload(key, http_port, ts):
    mac = hmac.new(key, f'beacon\n{http_port}\n{ts}'.encode(), hashlib.sha256).hexdigest()
    return f'DSPONGE1 {http_port} {ts} {mac}'.encode()


def broadcast_addrs(interfaces):
    """IPv4 broadcast address of each listed interface that is up and has one."""
    out = []
    try:
        info = json.loads(subprocess.run(['ip', '-j', '-4', 'addr'], capture_output=True, text=True,
                                         timeout=3).stdout or '[]')
    except (OSError, ValueError, subprocess.SubprocessError):
        return out
    for link in info:
        if link.get('ifname') not in interfaces or 'UP' not in (link.get('flags') or []):
            continue
        for a in link.get('addr_info') or []:
            if a.get('family') == 'inet' and a.get('broadcast'):
                out.append((link['ifname'], a['broadcast']))
    return out


def summarize(latest, now):
    """latest: sensor -> (event, received_unix). Small fields only; no coordinates."""
    out = {}
    for name, (ev, t) in latest.items():
        d = ev.get('data') or {}
        s = {'age_s': round(now - t), 'ok': bool(ev.get('valid'))}
        if name == 'gps':
            s.update(mode=d.get('mode'), sats=d.get('satellites_used'), hdop=d.get('hdop'))
            if ev.get('instance'):
                s['rx'] = 'u-blox' if 'ACM' in ev['instance'] or 'u-blox' in ev['instance'] else \
                          'SiRF' if 'FT232' in ev['instance'] else ev['instance'][-12:]
        elif name == 'radiation':
            s.update(cpm=d.get('cpm'), usv_h=d.get('usv_h'))
        elif name == 'light':
            s['lux'] = d.get('lux')
        elif name == 'wifi':
            s['networks'] = d.get('network_count')
        elif name == 'bluetooth':
            s['devices'] = {sc.get('kind'): sc.get('device_count') for sc in d.get('scans') or []}
        elif name == 'system':
            s.update(battery=None if d.get('battery_percent') is None else round(d['battery_percent']),
                     plugged=d.get('battery_plugged_in'), cpu_temp_c=d.get('cpu_temp_c'))
        out[name] = s
    return out


class ControlServer:
    def __init__(self, collector, cfg):
        self.c = collector
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.key = load_key(self.cfg['key_file'])
        self.latest = {}                 # gps keeps one entry per receiver: 'gps', 'gps#<instance>'
        self.lock = threading.Lock()
        self.nonces = {}                 # nonce -> expiry
        self.mark_ids = self._load_mark_ids()
        self.httpd = None
        self._stop = threading.Event()
        self.beacons_sent = 0
        self.display = None

    def _load_mark_ids(self):
        ids = set()
        try:
            with open(os.path.join(getattr(self.c, 'output_dir', ''), 'markers.jsonl')) as f:
                for line in f:
                    try:
                        mid = json.loads(line).get('id')
                    except ValueError:
                        continue
                    if mid:
                        ids.add(mid)
        except OSError:
            pass
        return ids

    # ----- fed by the collector -----

    def on_event(self, ev):
        name = ev.get('sensor')
        if not name or name.startswith('_'):
            return
        with self.lock:
            self.latest[name] = (ev, time.time())
            if name == 'gps' and ev.get('instance'):
                self.latest[f"gps#{ev['instance']}"] = (ev, time.time())

    # ----- auth -----

    def check(self, method, path, header, body):
        try:
            ts, nonce, sig = (header or '').split('.', 2)
            ts_i = int(ts)
        except ValueError:
            return 'malformed X-Auth'
        now = time.time()
        if abs(now - ts_i) > self.cfg['max_skew_s']:
            return 'stale timestamp'
        if not (8 <= len(nonce) <= 64) or not nonce.isalnum():
            return 'bad nonce'
        if not hmac.compare_digest(sign(self.key, method, path, ts, nonce, body), sig):
            return 'bad signature'
        with self.lock:
            for n, exp in list(self.nonces.items()):
                if exp < now:
                    del self.nonces[n]
            if nonce in self.nonces:
                return 'replayed nonce'
            self.nonces[nonce] = now + 2 * self.cfg['max_skew_s']
        return None

    # ----- endpoints -----

    def status(self):
        now = time.time()
        with self.lock:
            latest = dict(self.latest)
        gps_rx = {k: v for k, v in latest.items() if k.startswith('gps#')}
        main = {k: v for k, v in latest.items() if not k.startswith('gps#')}
        sensors = summarize(main, now)
        if gps_rx:
            sensors['gps_receivers'] = [summarize({'gps': v}, now)['gps'] for v in gps_rx.values()]
        pol = getattr(self.c, 'policy', None)
        lock = getattr(self.c, '_policy_lock', None)
        if pol is not None and lock is not None:
            with lock:
                active = getattr(pol, 'active', None)
                place = active['place'] if active else None
                enabled = getattr(pol, 'enabled', None)
                manual = bool(getattr(pol, 'manual', None))
        else:
            place, enabled, manual = None, None, False
        return {
            'time_utc': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'session': getattr(self.c, 'session_name', None),
            'events': getattr(self.c, '_events', None),
            'policy': {'enabled': enabled, 'place': place, 'manual': manual},
            'sensors': sensors,
        }

    def command(self, body):
        try:
            req = json.loads(body or b'{}')
        except ValueError:
            return 400, {'error': 'body is not JSON'}
        cmd = req.get('cmd') if isinstance(req, dict) else None
        if cmd == 'mark':
            label = ''.join(ch for ch in str(req.get('label') or 'mark') if ch.isprintable()).strip()
            label = label[:MAX_LABEL] or 'mark'
            source = str(req.get('source') or 'watch')[:32]
            mid = req.get('id')
            mid = str(mid)[:40] if mid is not None else None
            if mid is not None and not all(ch.isalnum() or ch in '-_.' for ch in mid):
                return 400, {'error': 'bad id'}
            now = time.time()
            fmt = lambda u: datetime.fromtimestamp(u, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            try:
                at = int(req.get('at_unix') or 0)
            except (TypeError, ValueError):
                at = 0
            rec = {'marker': label, 'source': source}
            if at and now - MAX_MARK_AGE_S <= at <= now + MAX_MARK_AHEAD_S:
                rec['time_utc'], rec['time_quality'] = fmt(at), 'pressed'
                if now - at >= 5:
                    rec['received_utc'] = fmt(now)         # delivered late (queued on the watch)
            else:
                rec['time_utc'], rec['time_quality'] = fmt(now), 'received (press time unknown)'
                if at:
                    rec['claimed_at_unix'] = at
            if mid:
                rec['id'] = mid
            mk = os.path.join(self.c.output_dir, 'markers.jsonl')
            with self.lock:
                if mid and mid in self.mark_ids:
                    return 200, {'ok': True, 'cmd': 'mark', 'duplicate': True, 'id': mid}
                with open(mk, 'a') as f:
                    f.write(json.dumps({'time_utc': rec.pop('time_utc'), **rec}) + '\n')
                if mid:
                    self.mark_ids.add(mid)
            self.c._control('marker', label=label, source=source, id=mid, pressed_unix=at or None,
                            late_s=round(now - at) if at and now - at >= 5 else None)
            return 200, {'ok': True, 'cmd': 'mark', 'id': mid}
        if cmd == 'restrict':
            on = req.get('on')
            if not isinstance(on, bool):
                return 400, {'error': 'restrict needs "on": true or false'}
            pol, lock = getattr(self.c, 'policy', None), getattr(self.c, '_policy_lock', None)
            if pol is None or lock is None or not hasattr(pol, 'manual_restrict'):
                return 400, {'error': 'this collector has no manual restriction'}
            source = str(req.get('source') or 'watch')[:32]
            with lock:
                changed = pol.manual_restrict(on, list(getattr(self.c, 'sensors', {})), source=source)
                active = getattr(pol, 'active', None)
                place = active['place'] if (active and getattr(pol, 'enabled', False)) else None
            return 200, {'ok': True, 'cmd': 'restrict', 'restricted': on, 'changed': changed, 'place': place,
                         'id': req.get('id')}
        if cmd == 'telemetry':
            self.link_record(req, transport='wifi')
            return 200, {'ok': True, 'cmd': 'telemetry'}
        if cmd == 'gps_save':
            # Ask the gps-aid watcher (analysis/gps_aid.py watch) to dump the u-blox's satellite memory now,
            # e.g. just before the receiver is unplugged. Only a request file: this process never touches the
            # receiver. Fine inside a geofence: it changes nothing about what is collected.
            try:
                os.makedirs(os.path.dirname(GPS_SAVE_REQUEST), exist_ok=True)
                with open(GPS_SAVE_REQUEST, 'w') as f:
                    f.write(str(req.get('source') or 'watch')[:32])
            except OSError as e:
                return 500, {'error': f'could not leave the request: {e}'}
            self.c._control('gps_save_requested', source=str(req.get('source') or 'watch')[:32], id=req.get('id'))
            return 200, {'ok': True, 'cmd': 'gps_save', 'id': req.get('id')}
        return 400, {'error': f'unknown command {cmd!r}', 'known': ['mark', 'restrict', 'telemetry', 'gps_save']}

    # ----- watch link telemetry -----

    def display_key(self, action, pressed_unix):
        """A hardware button on the docked display (dashboard.py). Only 'mark' so far."""
        if action != 'mark':
            return False
        code, _ = self.command(json.dumps({'cmd': 'mark', 'label': 'mark', 'source': 'display',
                                           'id': f'w{int(pressed_unix * 10)}', 'at_unix': int(pressed_unix)}).encode())
        return code == 200

    def note_display_wifi(self):
        """The display is being served over WiFi: one record when that starts (and again after a pause)."""
        now = time.time()
        last, self._display_wifi_at = getattr(self, '_display_wifi_at', 0), now
        if now - last > 60:
            self.c._control('display_wifi', up=True, after_s=round(now - last) if last else None)

    def display_key_mark(self, mid, pressed_unix):
        """A mark tapped on the display over WiFi (display_api.py). Same record as its button over USB."""
        code, _ = self.command(json.dumps({'cmd': 'mark', 'label': 'mark', 'source': 'display', 'id': mid,
                                           'at_unix': int(pressed_unix)}).encode())
        return code == 200

    def link_record(self, req, transport, client=None):
        """One `watch_link` record from a watch report; skipped where the geofence policy blocks it."""
        pol, lock = getattr(self.c, 'policy', None), getattr(self.c, '_policy_lock', None)
        if pol is not None and lock is not None:
            with lock:
                if pol.blocks('watch_link'):
                    return False
        data = {'transport': transport}
        for k in LINK_FIELDS:
            v = req.get(k)
            if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 32):
                data[k] = v
        if client:
            data['client'] = client
        self.c._emit('watch_link', {'valid': True, 'data': data, 'metadata': {'device': 'watch'}}, time.time())
        return True

    # ----- USB bridge -----

    @staticmethod
    def _usb_id(port):
        path = os.path.realpath(f'/sys/class/tty/{os.path.basename(os.path.realpath(port))}/device')
        for _ in range(6):
            try:
                with open(os.path.join(path, 'idVendor')) as f:
                    vid = f.read().strip()
                with open(os.path.join(path, 'idProduct')) as f:
                    return vid, f.read().strip()
            except OSError:
                path = os.path.dirname(path)
        return None

    def _serial_candidates(self):
        want = self.cfg['watch_serial']
        if want and want not in ('auto', 'off'):
            return [want] if os.path.exists(want) else []
        import glob as _g
        return [p for p in sorted(_g.glob('/dev/ttyUSB*')) if self._usb_id(p) == WATCH_USB]

    def _serial_paused(self):
        return os.path.exists(os.path.expanduser(SERIAL_OFF_SWITCH))

    def serial_handle(self, line, write):
        """Handle one line from the watch; write(str) sends a line back. Returns a short tag (for tests)."""
        if not line.startswith('@'):
            return 'debug'
        verb, _, rest = line[1:].partition(' ')
        if verb == 'MARK':
            code, r = self.command(rest.encode())
            req = {}
            try:
                req = json.loads(rest)
            except ValueError:
                pass
            if code == 200 and req.get('id'):
                write(f"ACK {req['id']}")
            return f'mark {code}'
        if verb == 'GET' and rest.strip() == 'status':
            write('RES ' + json.dumps(self.status(), separators=(',', ':')))
            return 'status'
        if verb in ('HB', 'LT'):
            try:
                req = json.loads(rest)
            except ValueError:
                return 'bad json'
            if verb == 'LT':
                req['kind'] = 'probe'
            self.link_record(req, transport='serial')
            return verb.lower()
        return 'unknown'

    def _serial_loop(self):
        import serial as pyserial
        bad = set()                                   # ports that did not answer ID? as the watch (until replug)
        while not self._stop.is_set():
            if self._serial_paused():
                self._stop.wait(2)
                continue
            ports = [p for p in self._serial_candidates() if p not in bad]
            if not ports:
                bad &= set(self._serial_candidates())
                self._stop.wait(10)
                continue
            port = ports[0]
            try:
                ser = pyserial.Serial(port, 115200, timeout=0.2, write_timeout=1)
            except Exception:
                self._stop.wait(10)
                continue
            try:
                self._serial_session(ser, port, bad)
            except Exception as e:
                self.c.logger.warning(f'watch serial: {type(e).__name__}: {e}')
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
            if not self._stop.is_set():
                self.c._control('watch_serial_closed', port=port)
                self._stop.wait(5)

    def _serial_session(self, ser, port, bad):
        write = lambda s: (ser.write((s + '\n').encode()), ser.flush())
        # opening reset it: give it time to boot, then ask who it is
        buf, t0, ident = b'', time.time(), None
        asked = 0
        while time.time() - t0 < 12 and not self._stop.is_set():
            if time.time() - asked > 2:
                write('ID?'); asked = time.time()
            buf += ser.read(512)
            for raw in buf.split(b'\n')[:-1]:
                line = raw.decode('utf-8', 'replace').strip()
                if line.startswith('ID '):
                    ident = line
            buf = buf.split(b'\n')[-1]
            if ident:
                break
        if not ident or not ident.startswith('ID watch'):
            bad.add(port)
            self.c._control('watch_serial_rejected', port=port, reply=ident)
            return
        self.c._control('watch_serial_open', port=port, ident=ident)
        last_hello, buf = 0, b''
        while not self._stop.is_set() and not self._serial_paused():
            if time.time() - last_hello >= 5:
                write(f'HELLO {int(time.time())}'); last_hello = time.time()
            chunk = ser.read(1024)
            if not chunk:
                continue
            buf += chunk
            *lines, buf = buf.split(b'\n')
            for raw in lines:
                self.serial_handle(raw.decode('utf-8', 'replace').strip(), write)
            if len(buf) > 8192:
                buf = b''

    # ----- beacon -----

    def geofenced(self):
        pol, lock = getattr(self.c, 'policy', None), getattr(self.c, '_policy_lock', None)
        if pol is None or lock is None:
            return False
        with lock:
            return bool(getattr(pol, 'enabled', False) and getattr(pol, 'active', None))

    def beacon_once(self, port, addrs=None):
        """Send one beacon on each configured interface; returns how many were sent."""
        if self.geofenced():
            return 0
        addrs = broadcast_addrs(self.cfg['beacon_interfaces']) if addrs is None else addrs
        if not addrs:
            return 0
        msg = beacon_payload(self.key, port, int(time.time()))
        sent = 0
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for _ifname, bcast in addrs:
                try:
                    sk.sendto(msg, (bcast, int(self.cfg['beacon_port'])))
                    sent += 1
                except OSError:
                    pass
        self.beacons_sent += sent
        return sent

    def _beacon_loop(self, port):
        while not self._stop.wait(float(self.cfg['beacon_every_s'])):
            try:
                self.beacon_once(port)
            except Exception as e:                       # never let the beacon kill anything
                self.c.logger.error(f'control beacon: {type(e).__name__}: {e}')

    # ----- server -----

    def start(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            server_version = 'data-sponge-control/1'

            def log_message(self, fmt, *args):
                pass                                      # the collector log gets the important bits

            def _reply(self, code, obj, cors=False):
                b = json.dumps(obj, separators=(',', ':')).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                if cors:        # a file:// page may read the answer; reading it is useless without the key
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _handle(self, method):
                n = int(self.headers.get('Content-Length') or 0)
                if n > srv.cfg['max_body']:
                    return self._reply(413, {'error': 'body too large'})
                body = self.rfile.read(n) if n else b''
                path = self.path.split('?', 1)[0]
                if path.startswith('/d/'):                 # the display's own signed endpoints (its own key)
                    if srv.display is None:
                        return self._reply(404, {'error': 'not found'})
                    code, obj = srv.display.handle(method, self.path, body)
                    if code == 401:
                        srv.c.logger.warning(f"display: rejected {method} {path} from {self.client_address[0]}: {obj.get('error')}")
                    elif code == 200 and path == '/d/status':
                        srv.note_display_wifi()
                    return self._reply(code, obj, cors=True)
                err = srv.check(method, path, self.headers.get('X-Auth'), body)
                if err:
                    srv.c.logger.warning(f'control: rejected {method} {path} from {self.client_address[0]}: {err}')
                    return self._reply(401, {'error': err})
                if method == 'GET' and path == '/ping':
                    return self._reply(200, {'t': time.time()})
                if method == 'GET' and path == '/status':
                    return self._reply(200, srv.status())
                if method == 'POST' and path == '/command':
                    code, obj = srv.command(body)
                    return self._reply(code, obj)
                return self._reply(404, {'error': 'not found'})

            def do_GET(self):
                self._handle('GET')

            def do_POST(self):
                self._handle('POST')

        self.display = None
        if self.cfg.get('display_api'):
            from display_api import DisplayAPI
            self.display_secret = load_key(self.cfg['display_key_file'])
            self.display = DisplayAPI(self.display_secret, self.status, lambda mid, ts: self.display_key_mark(mid, ts))
        self.httpd = ThreadingHTTPServer((self.cfg['host'], int(self.cfg['port'])), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name='control-server').start()
        port = self.httpd.server_address[1]
        if self.cfg['beacon']:
            threading.Thread(target=self._beacon_loop, args=(port,), daemon=True, name='control-beacon').start()
        if self.cfg['watch_serial'] != 'off':
            threading.Thread(target=self._serial_loop, daemon=True, name='watch-serial').start()
        self.c._control('control_server_start', host=self.cfg['host'], port=port,
                        beacon=bool(self.cfg['beacon']) and self.cfg['beacon_interfaces'])
        if self.cfg.get('dashboard_port') is not None:
            from dashboard import Dashboard
            try:
                self.dashboard = Dashboard(self.status, self.cfg['dashboard_port'],
                                           adb_serial=self.cfg.get('dashboard_adb_serial'), control=self.c._control,
                                           keys=self.cfg.get('dashboard_keys'), on_key=self.display_key,
                                           display_key=self.display_secret if self.display else None,
                                           api_port=port, hint_interfaces=self.cfg.get('beacon_interfaces'),
                                           adb_setup=self.cfg.get('dashboard_adb_setup'))
                self.dashboard.start()
            except OSError as e:                   # port taken: the collector matters more than the display
                self.dashboard = None
                self.c.logger.warning(f'dashboard not started: {e}')
        return port

    def stop(self):
        self._stop.set()
        if getattr(self, 'dashboard', None):
            self.dashboard.stop()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
