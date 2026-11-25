#!/usr/bin/env python3
"""
GPS streaming (gps plugin mode: stream) against a fake gpsd, plus collector_v3
feeding streamed fixes to the work-mode policy. No hardware:

  venv/bin/python test_gps_stream.py      -> ALL GOOD
"""
import json, os, socket, socketserver, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from sensors.gps_plugin import GPSSensor
from test_collector_v3 import make, events

FAILS = []
SIRF, UBLOX = '/dev/serial/by-id/usb-FTDI_fake-sirf', '/dev/serial/by-id/usb-u-blox_fake'
HOTPLUG = '/dev/ttyACM9'                      # appears mid-stream as a DEVICE message (replug under a new name)
EPOCH = 0.1


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


class FakeGpsd(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, notime=False):
        self.notime, self.epochs, self.stopped = notime, 0, False
        super().__init__(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        srv, sock = self.server, self.request
        watch = json.loads(sock.recv(4096).decode().strip()[len('?WATCH='):])
        send = lambda o: sock.sendall((json.dumps(o) + '\n').encode())
        try:
            if watch.get('raw'):
                dev, k = watch['device'], 0
                while not srv.stopped:
                    k += 1
                    tag = {SIRF: 'SIRF', UBLOX: 'UBLX'}.get(dev, 'HOTP')
                    sock.sendall(f'$GPGGA,{tag},{k}*00\r\n$GPGSV,{tag},{k}*00\r\n'.encode())
                    time.sleep(EPOCH)
                return
            send({'class': 'DEVICES', 'devices': [{'path': SIRF}, {'path': UBLOX}]})
            e = 0
            while not srv.stopped:
                e += 1
                t = None if srv.notime else f'2026-09-29T16:00:{e:05.2f}Z'
                for mode in (1, 3, 2):                     # SiRF in NMEA mode: several TPVs per epoch
                    send({'class': 'TPV', 'device': SIRF, 'mode': mode, 'time': t,
                          **({'lat': 10.0, 'lon': 20.0} if mode >= 2 else {})})
                if e % 3 == 1:
                    send({'class': 'SKY', 'device': SIRF, 'satellites': [{'PRN': 5, 'ss': 30, 'used': True}]})
                send({'class': 'SKY', 'device': SIRF, 'uSat': 1})   # bare SKY must not replace the full one
                send({'class': 'TPV', 'device': UBLOX, 'mode': 3, 'time': t, 'lat': 10.0001, 'lon': 20.0001})
                if e == 4:
                    send({'class': 'DEVICE', 'path': HOTPLUG, 'activated': t or '2026-09-29T16:00:00Z'})
                srv.epochs = e
                time.sleep(EPOCH)
        except OSError:
            pass


def plugin(port, bulk=None, notes=None):
    g = GPSSensor({'mode': 'stream', 'raw_nmea': True, 'gpsd_port': port})
    if bulk:
        g.set_bulk_dir(bulk, notes.append if notes is not None else None)
    return g


def main():
    srv = FakeGpsd()
    bulk, notes, got = tempfile.mkdtemp(prefix='gpsbulk.'), [], []
    g = plugin(srv.port, bulk, notes)
    t0 = time.time()
    g.stream(lambda r, t: got.append(r), lambda: time.time() - t0 > 2.0)
    e = srv.epochs
    sirf = [r for r in got if r['instance'] == SIRF]
    ubx = [r for r in got if r['instance'] == UBLOX]
    check('one record per receiver per epoch (SiRF\'s 3 TPVs per epoch merged)',
          abs(len(sirf) - e) <= 2 and abs(len(ubx) - e) <= 2, f'{len(sirf)}/{len(ubx)} records, {e} epochs')
    check('merged epoch keeps the best mode (3)', all(r['data']['mode'] == 3 for r in sirf[1:-1]),
          str([r['data']['mode'] for r in sirf[:6]]))
    check('SiRF records carry the full SKY (bare SKY did not replace it)',
          all(r['data'].get('satellites_full') for r in sirf[2:]))
    check('sky_age_s recorded; u-blox has none (no SKY)',
          all(r['data']['sky_age_s'] is not None for r in sirf[2:]) and all(r['data']['sky_age_s'] is None for r in ubx))
    files = sorted(os.listdir(bulk))
    check('one raw NMEA file per receiver', len(files) == 3 and any('sirf' in f for f in files) and any('u-blox' in f for f in files), str(files))
    hot = [f for f in files if 'ttyACM9' in f]
    check('a receiver hotplugged mid-stream (DEVICE message) gets its own raw file',
          len(hot) == 1 and all('HOTP' in ln for ln in open(os.path.join(bulk, hot[0])).read().splitlines()), str(files))
    lines = {f: open(os.path.join(bulk, f)).read().splitlines() for f in files}
    ok = all(ln.split(' ', 1)[1].startswith('$') and float(ln.split(' ', 1)[0]) > 1e9 for v in lines.values() for ln in v)
    pure = all(all(('SIRF' in ln) == ('sirf' in f) and ('HOTP' in ln) == ('ttyACM9' in f) for ln in v) for f, v in lines.items())
    check('raw lines = receive time + sentence, each file holds only its receiver', ok and pure and min(map(len, lines.values())) > 20)
    check('GSV sentences kept (the u-blox satellite detail gpsd -b drops)', any('$GPGSV' in ln for ln in lines[[f for f in files if 'u-blox' in f][0]]))
    check('each new bulk file announced', len(notes) == 3)
    check('should_stop ends the stream promptly', time.time() - t0 < 3.5)

    g = plugin(srv.port)
    threading.Timer(0.5, g.abort).start()
    t1 = time.time()
    try:
        g.stream(lambda r, t: None, lambda: False); check('abort() ends a running stream', False)
    except (OSError, IOError):
        check('abort() from another thread ends a running stream (raises)', time.time() - t1 < 2)

    srv.stopped = True
    srv.shutdown(); srv.server_close()
    srv2 = FakeGpsd(notime=True)
    got = []
    g = plugin(srv2.port)
    t0 = time.time()
    g.stream(lambda r, t: got.append(r), lambda: time.time() - t0 > 2.5)
    n = len([r for r in got if r['instance'] == SIRF])
    check('TPVs without epoch time are grouped by arrival (~1 per 0.9 s, not 3 per 0.1 s)', 1 <= n <= 5, f'{n} records in 2.5 s')
    srv2.stopped = True
    srv2.shutdown(); srv2.server_close()

    # collector_v3: streamed gps records reach the work-mode policy
    class GpsStreamer:
        def is_streaming(self): return True
        def stream(self, emit, should_stop):
            while not should_stop():
                time.sleep(0.05)
                emit({'valid': True, 'data': {'lat': 37.78, 'lon': -122.4, 'mode': 3}}, time.time())
        def cleanup(self): pass
    tmp = tempfile.mkdtemp(prefix='gpsv3.')
    c = make({'gps': (GpsStreamer(), 1.0, [])}, tmp)
    t = threading.Thread(target=c.run, daemon=True); t.start(); time.sleep(1.0)
    c.running = False; c._stop.set(); t.join(10)
    check('collector feeds streamed gps fixes to the work-mode policy', c.policy.observed >= 10, str(c.policy.observed))

    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
