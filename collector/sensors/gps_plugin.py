#!/usr/bin/env python3
"""
GPS Sensor Plugin
Supports multiple GPS sources with automatic fallback:
1. nmea_serial — direct u-blox/SiRF NMEA over serial (optional, configure
   `nmea_serial_port`)
2. gpsd — primary. gpsd may own several receivers (on the laptop: the
   internal SiRF and a u-blox 7). Each receiver's solution is logged under
   `receivers`; the top-level fix comes from `gpsd_primary` (default: the SiRF),
   or from another receiver with a fix if the primary has none
3. ModemManager — fallback (Sierra/Dell EM7355 / 5808e WWAN GPS)

On no-fix the plugin still emits per-source diagnostics (mode, sats
visible, sats used, peak signal dB-Hz) so signal-level evidence isn't
lost — this lets us tell antenna/RF failure apart from sky-view failure
after the fact.

Streaming (config `mode: stream`, collector_v3): instead of opening gpsd per
poll and waiting up to `read_budget` (2.5 s: the u-blox under gpsd -b never
sends SKY, so the wait always ran out, and only one fix per receiver per poll
was kept), stream() keeps ONE gpsd JSON connection and emits every receiver's
epoch as it arrives - about 1 record per receiver per second. TPVs sharing an
epoch time (the SiRF in NMEA mode sends several, some mode 1) are merged,
keeping the best mode, exactly as the poll path did. Each record carries that
receiver's latest SKY and its age (`sky_age_s`). Nothing is filtered: outlier
fixes are recorded as they come.
With `raw_nmea: true` it also opens one raw connection PER RECEIVER (gpsd's
raw lines carry no device tag) and writes every NMEA sentence, prefixed with
the host receive time, to bulk/gps-raw_<device>_<hour>.nmea in the session
directory - the receivers' own unfiltered record, including the u-blox GSV
satellite sentences that gpsd -b never turns into SKY.
"""
import threading
import json
import math
import os
import socket
import subprocess
import re
import shutil
import time
from typing import Dict, Optional, Tuple
from .base import BaseSensor


class GPSSensor(BaseSensor):
    """GPS data collection with automatic source fallback"""

    name = "gps"
    description = "GPS location tracking with multi-source fallback (nmea_serial, gpsd, ModemManager)"
    version = "2.4"

    default_config = {
        'enabled': True,
        'interval': 1.0,
        'priority': 1,
        'sources': ['gpsd', 'modemmanager'],
        'nmea_serial_baud': 9600,
        'fallback': True,
        'timeout': 5,
        # A receiver that claims a fix while reporting no satellites in the
        # solution is fabricating. Measured on the laptop 2026-09-23: the
        # internal SiRF produced 10 such fixes on an 800 m walk, scattered over
        # a 1.9 x 1.5 km box, jumping 1.1 km in 10 s, while the u-blox held
        # 9-10 satellites at the same instants. Solutions below this threshold
        # are not used for the top-level fix. They are still recorded in full
        # under `receivers` -- flagged, never filtered.
        'min_satellites': 4,
        # Two trustworthy receivers disagreeing by more than this are both
        # suspect; the top-level fix is still taken but marked.
        'disagreement_warn_m': 150,
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.current_source = None
        self._bulk_dir, self._bulk_note = None, None
        self._socks, self._socks_lock = set(), threading.Lock()

    # ---------- streaming (collector_v3) ----------

    STALL_S = 10.0          # no gpsd message for this long -> raise; the collector restarts the stream
    EPOCH_FLUSH_S = 1.2     # an epoch with no newer TPV is emitted after this long

    def is_streaming(self) -> bool:
        return self.config.get('mode', 'poll') == 'stream'

    def set_bulk_dir(self, path, note=None):
        """Where bulk files go (the collector's session directory), and a callback(path)
        so the JSONL can point at each new file."""
        self._bulk_dir, self._bulk_note = path, note

    def abort(self):
        with self._socks_lock:
            socks = list(self._socks)
        for s in socks:
            try:
                s.close()
            except OSError:
                pass

    def _connect(self, watch):
        s = socket.create_connection(('localhost', int(self.config.get('gpsd_port', 2947))),
                                     timeout=self.config.get('timeout', 5))
        s.sendall(('?WATCH=' + json.dumps(watch) + '\n').encode())
        with self._socks_lock:
            self._socks.add(s)
        return s

    def _drop(self, s):
        with self._socks_lock:
            self._socks.discard(s)
        try:
            s.close()
        except OSError:
            pass

    def _receiver_record(self, path, st):
        r = self._build_gpsd_result(st['tpv'], st.get('sky'), st.get('device'), st.get('gst'))
        r['sky_age_s'] = None if st.get('sky_t') is None else round(time.time() - st['sky_t'], 1)
        res = self._create_result(
            valid=bool(r.get('valid')),
            data={**r, 'source': 'gpsd'},
            metadata={'source': 'gpsd', 'instance': path, 'mode': 'stream',
                      **({} if r.get('valid') else {'no_fix': True})},
            errors=[] if r.get('valid') else ['no fix'])
        res['instance'] = path
        return res

    def stream(self, emit, should_stop):
        """Emit each receiver's epochs as gpsd reports them, until should_stop()."""
        stop = threading.Event()
        raw_threads = {}
        s = self._connect({'enable': True, 'json': True})
        st = {}                                  # device path -> state
        buf, last_msg = b'', time.time()

        def flush(path, force=False):
            d = st.get(path)
            if d and d.get('tpv') is not None and (force or time.time() - d['t_first'] >= self.EPOCH_FLUSH_S):
                emit(self._receiver_record(path, d), d['t_first'] - 1.0)
                d['tpv'] = None

        def start_raw(path):
            # one raw watch per receiver path; a receiver that comes back under a new path (ttyACM2 -> ttyACM0
            # after a replug, 2026-10-16) arrives as a DEVICE message, not in the connect-time DEVICES list
            if not (self.config.get('raw_nmea') and self._bulk_dir and path and path != '?'):
                return
            t = raw_threads.get(path)
            if t is not None and t.is_alive():
                return
            t = threading.Thread(target=self._raw_worker, args=(path, stop),
                                 daemon=True, name=f'gps-raw-{os.path.basename(path)[:24]}')
            raw_threads[path] = t
            t.start()

        try:
            s.settimeout(0.25)
            while not should_stop():
                try:
                    chunk = s.recv(65536)
                    if not chunk:
                        raise IOError('gpsd closed the connection')
                    buf += chunk
                    last_msg = time.time()
                except socket.timeout:
                    pass
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    try:
                        msg = json.loads(line.decode('utf-8'))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    cls = msg.get('class')
                    if cls == 'DEVICES':
                        for dv in msg.get('devices', []):
                            path = dv.get('path')
                            if path:
                                st.setdefault(path, {'tpv': None})['device'] = dv
                                start_raw(path)
                        continue
                    path = msg.get('device') or msg.get('path') or '?'
                    d = st.setdefault(path, {'tpv': None})
                    if cls == 'TPV':
                        key = msg.get('time')
                        new_epoch = (key != d.get('key')) if key is not None else \
                            (d.get('key') is not None or time.time() - d.get('t_first', 0) > 0.9)
                        if d.get('tpv') is not None and new_epoch:
                            flush(path, force=True)          # a new epoch: the previous one is complete
                        if d.get('tpv') is None:
                            d.update(tpv=msg, key=key, t_first=time.time())
                        elif msg.get('mode', 0) >= d['tpv'].get('mode', 0):
                            d['tpv'] = msg                    # same epoch: keep the best mode
                    elif cls == 'SKY':
                        prev = d.get('sky') or {}
                        # a bare SKY (uSat only) must not replace one carrying the satellite array
                        if msg.get('satellites') or not prev.get('satellites'):
                            d['sky'], d['sky_t'] = msg, time.time()
                    elif cls == 'DEVICE':
                        d['device'] = msg
                        if msg.get('activated', True):      # hotplugged receiver (udev -> gpsdctl add): raw watch too
                            start_raw(path)
                    elif cls == 'GST':
                        d['gst'] = msg
                for path in list(st):
                    flush(path)
                if time.time() - last_msg > self.STALL_S:
                    raise TimeoutError(f'no gpsd message for {time.time() - last_msg:.0f} s')
            for path in list(st):
                flush(path, force=True)
        finally:
            stop.set()
            self._drop(s)
            for t in raw_threads.values():
                t.join(timeout=2)

    def _raw_worker(self, path, stop):
        """One receiver's raw NMEA -> hourly bulk file, each line prefixed with the host receive time."""
        tag = ''.join(ch if ch.isalnum() or ch in '-_.' else '_' for ch in os.path.basename(path))
        os.makedirs(self._bulk_dir, exist_ok=True)
        fh, hour = None, None
        while not stop.is_set():
            try:
                s = self._connect({'enable': True, 'raw': 1, 'device': path})
            except OSError:
                stop.wait(2)
                continue
            try:
                s.settimeout(0.5)
                buf = b''
                while not stop.is_set():
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    now = time.time()
                    buf += chunk
                    h = time.strftime('%Y-%m-%d_%H', time.gmtime(now))
                    if h != hour:
                        if fh:
                            fh.close()
                        fp = os.path.join(self._bulk_dir, f'gps-raw_{tag}_{h}.nmea')
                        fh, hour = open(fp, 'a'), h
                        if self._bulk_note:
                            self._bulk_note(fp)
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        line = line.strip()
                        if line.startswith(b'$') or line.startswith(b'!'):
                            fh.write(f'{now:.3f} {line.decode("ascii", "replace")}\n')
                    fh.flush()
            except OSError:
                stop.wait(1)
            finally:
                self._drop(s)
        if fh:
            fh.close()
        # Persistent pyserial handle. Re-opening a u-blox 7 every cycle
        # restarts the NMEA stream and loses warm GPS state.
        self._nmea_serial = None
        # Latest parsed NMEA fix — survives across collect() calls so that
        # we can serve a result even when the device only emits the
        # complete sentence set every few seconds.
        self._nmea_latest: Dict = {}

    def validate(self) -> Tuple[bool, str]:
        """Check if GPS sources are available"""
        sources = self.config.get('sources', ['gpsd', 'modemmanager'])

        # Check nmea_serial (direct u-blox/SiRF NMEA)
        if 'nmea_serial' in sources:
            port = self.config.get('nmea_serial_port')
            if port and os.path.exists(port):
                return True, f"NMEA serial available ({port})"

        # Check gpsd
        if 'gpsd' in sources:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(1)
                    sock.connect(('localhost', 2947))
                return True, "gpsd available"
            except (OSError, socket.timeout):
                pass

        # Check ModemManager
        if 'modemmanager' in sources:
            if shutil.which('mmcli'):
                try:
                    result = subprocess.run(
                        ['mmcli', '-L'],
                        capture_output=True,
                        text=True,
                        timeout=2
                    )
                    if 'modem' in result.stdout.lower():
                        return True, "ModemManager modem found"
                except (subprocess.SubprocessError, OSError):
                    pass

        return False, "No GPS sources available"

    def collect(self) -> Dict:
        """Collect GPS data from available sources, with per-source diagnostics."""
        sources = self.config.get('sources', ['gpsd', 'modemmanager'])

        per_source: Dict[str, Dict] = {}
        for source in sources:
            try:
                if source == 'nmea_serial':
                    data = self._collect_nmea_serial()
                elif source == 'gpsd':
                    data = self._collect_gpsd()
                elif source == 'modemmanager':
                    data = self._collect_mc7750()
                else:
                    continue
            except Exception as e:
                per_source[source] = {'error': f'{type(e).__name__}: {e}'}
                continue

            if data is None:
                per_source[source] = {'error': 'no response'}
                continue

            # gpsd hands back a {device_path: solution} map. Each receiver is a
            # separate instrument and gets its own event.
            if source == 'gpsd':
                results = []
                for path, r in data.items():
                    results.append(self._create_result(
                        valid=bool(r.get('valid')),
                        data={**r, 'source': 'gpsd'},
                        metadata={
                            'source': 'gpsd',
                            'instance': path,
                            # Expected condition, not a fault: no sky view must
                            # not trigger quarantine backoff or GPS gets skipped
                            # for up to an hour after a stretch indoors.
                            **({} if r.get('valid') else {'no_fix': True}),
                        },
                        errors=[] if r.get('valid') else ['no fix'],
                    ))
                    results[-1]['instance'] = path
                if results:
                    self.current_source = 'gpsd'
                    return results
                per_source[source] = {'error': 'no receivers'}
                continue

            # Capture diagnostics whether or not the fix was valid — this is
            # how we tell RF/antenna failures apart from sky-view failures.
            per_source[source] = {
                'mode': data.get('mode'),
                'satellites': data.get('satellites_used') or data.get('satellites'),
                'satellites_visible': data.get('satellites_visible'),
                'sats_with_signal': data.get('sats_with_signal'),
                'peak_signal_dbhz': data.get('peak_signal_dbhz'),
                'error': data.get('error'),
            }
            if data.get('receivers'):
                # Per-receiver diagnostics survive a no-fix cycle too.
                per_source[source]['receivers'] = {
                    path: {k: r.get(k) for k in ('mode', 'satellites_used', 'satellites_visible',
                                                 'sats_with_signal', 'peak_signal_dbhz')}
                    for path, r in data['receivers'].items()}

            if data.get('valid'):
                self.current_source = source
                return self._create_result(
                    valid=True,
                    data={**data, 'sources_tried': list(sources), 'per_source': per_source},
                    metadata={
                        'source': source,
                        'fallback_enabled': self.config.get('fallback', True)
                    }
                )

        # No fix from any source — keep the diagnostics so we can debug
        # RF/antenna failures after the session.
        return self._create_result(
            valid=False,
            data={
                'valid': False,
                'source': None,
                'mode': 0,
                'sources_tried': list(sources),
                'per_source': per_source,
            },
            # no_fix tells the collector this is an expected condition (no sky
            # view), not a device fault, so it must not trigger quarantine
            # backoff — otherwise GPS gets skipped for up to an hour after a
            # stretch indoors and misses the start of a walk.
            metadata={'sources_tried': sources, 'no_fix': True},
            errors=['No GPS fix from any source']
        )

    def _ensure_nmea_serial(self):
        """Open the NMEA serial port once and keep it open across collect() calls."""
        if self._nmea_serial and self._nmea_serial.is_open:
            return self._nmea_serial
        try:
            import serial
        except ImportError:
            return None
        port = self.config.get('nmea_serial_port')
        baud = self.config.get('nmea_serial_baud', 9600)
        if not port or not os.path.exists(port):
            return None
        try:
            self._nmea_serial = serial.Serial(port, baud, timeout=0.05)
        except Exception:
            self._nmea_serial = None
        return self._nmea_serial

    def _collect_nmea_serial(self) -> Dict:
        """Drain whatever NMEA arrived since last call; merge into self._nmea_latest."""
        ser = self._ensure_nmea_serial()
        if ser is None:
            return {'valid': False, 'error': 'nmea serial port unavailable'}

        def to_decimal(val, hemi):
            if not val or not hemi:
                return None
            try:
                if '.' not in val:
                    return None
                dot = val.index('.')
                deg = int(val[:dot - 2])
                minutes = float(val[dot - 2:])
                d = deg + minutes / 60.0
                return -d if hemi.upper() in ('S', 'W') else d
            except Exception:
                return None

        try:
            buf = ser.read(8192).decode('ascii', errors='ignore')
        except Exception:
            buf = ''
        sats_view = 0
        for raw in buf.splitlines():
            if not raw.startswith('$'):
                continue
            core = raw.split('*')[0]
            parts = core.split(',')
            tag = parts[0]
            if tag.endswith('GGA') and len(parts) >= 10:
                try:
                    fix_q = int(parts[6]) if parts[6] else 0
                    self._nmea_latest['fix_quality'] = fix_q
                    if fix_q > 0:
                        self._nmea_latest['latitude'] = to_decimal(parts[2], parts[3])
                        self._nmea_latest['longitude'] = to_decimal(parts[4], parts[5])
                        if parts[7]:
                            self._nmea_latest['satellites'] = int(parts[7])
                        if parts[8]:
                            self._nmea_latest['hdop'] = float(parts[8])
                        if parts[9]:
                            self._nmea_latest['altitude'] = float(parts[9])
                        self._nmea_latest['utc'] = parts[1]
                except Exception:
                    pass
            elif tag.endswith('RMC') and len(parts) >= 9:
                try:
                    if parts[2] == 'A':
                        if parts[7]:
                            self._nmea_latest['speed_knots'] = float(parts[7])
                        if parts[8]:
                            self._nmea_latest['course'] = float(parts[8])
                        if parts[9]:
                            self._nmea_latest['date'] = parts[9]
                except Exception:
                    pass
            elif tag.endswith('GSV') and len(parts) >= 4:
                try:
                    sats_view = max(sats_view, int(parts[3]) if parts[3] else 0)
                except Exception:
                    pass
        if sats_view:
            self._nmea_latest['satellites_visible'] = sats_view

        valid = (self._nmea_latest.get('fix_quality', 0) > 0
                 and self._nmea_latest.get('latitude') is not None
                 and self._nmea_latest.get('longitude') is not None)
        return {
            'valid': valid,
            'source': 'nmea_serial',
            'port': self.config.get('nmea_serial_port'),
            **self._nmea_latest,
        }

    def cleanup(self):
        if self._nmea_serial:
            try:
                self._nmea_serial.close()
            except Exception:
                pass
            self._nmea_serial = None

    def _collect_gpsd(self) -> Optional[Dict]:
        """Collect GPS data from gpsd."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.config.get('timeout', 5))
                sock.connect(('localhost', 2947))

                # Enable JSON output
                sock.send(b'?WATCH={"enable":true,"json":true}\n')

                # gpsd can own several receivers; every TPV/SKY carries the
                # `device` path, so track each receiver separately.
                per_dev: Dict[str, Dict] = {}
                known_devices = []
                buffer = b''
                max_attempts = 60
                # Overall read budget. gpsd sends TPV every cycle but SKY only
                # every few seconds (notably with the receiver in NMEA mode /
                # gpsd -b), so waiting for both could exceed the collector's
                # 4 s watchdog and trigger quarantine. Stop at the deadline and
                # use what we have.
                deadline = time.monotonic() + self.config.get('read_budget', 2.5)

                def complete():
                    # A SKY without the satellite array does not count: exiting
                    # on one loses the per-satellite detail that the next
                    # message would have carried.
                    return known_devices and all(
                        per_dev.get(d, {}).get('tpv') is not None
                        and (per_dev.get(d, {}).get('sky') or {}).get('satellites')
                        for d in known_devices)

                for _ in range(max_attempts):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    sock.settimeout(remaining)
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    buffer += chunk
                    # Pull complete lines; leave any partial line in buffer.
                    while b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line.decode('utf-8'))
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue

                        cls = msg.get('class')
                        if cls == 'DEVICES':
                            known_devices = [d.get('path') for d in msg.get('devices', []) if d.get('path')]
                            for d in msg.get('devices', []):
                                per_dev.setdefault(d.get('path'), {})['device'] = d
                            continue
                        dev = per_dev.setdefault(msg.get('device') or msg.get('path') or '?', {})
                        if cls == 'TPV':
                            # In NMEA mode gpsd can emit several TPVs for the
                            # same epoch, some with mode 1; keep the best fix.
                            if dev.get('tpv') is None or msg.get('mode', 0) >= dev['tpv'].get('mode', 0):
                                dev['tpv'] = msg
                        elif cls == 'SKY':
                            # gpsd emits several SKY per epoch and only some
                            # carry the `satellites` array; the rest have just
                            # uSat. Overwriting on every message threw the
                            # per-satellite detail away whenever a bare SKY
                            # arrived last, which is why satellites_full was
                            # usually empty. Keep the richest one seen.
                            prev = dev.get('sky') or {}
                            if len(msg.get('satellites') or []) >= len(prev.get('satellites') or []):
                                dev['sky'] = msg
                        elif cls == 'DEVICE':
                            dev['device'] = msg
                        elif cls == 'GST':
                            dev['gst'] = msg

                    if complete():
                        break

            receivers = {path: self._build_gpsd_result(d['tpv'], d.get('sky'), d.get('device'), d.get('gst'))
                         for path, d in per_dev.items() if d.get('tpv') is not None}
            if not receivers:
                return None

            # Return every receiver's own solution, verbatim and complete.
            # Nothing is selected, summarised or stripped here: choosing between
            # receivers is an analysis decision that can be revised and re-run,
            # whereas satellite detail discarded at walk time is gone for good.
            # (It was: before 2026-09-24 `satellites_full` was kept only for the
            # selected receiver, so a whole walk's per-satellite SNR for the
            # SiRF -- the receiver under investigation -- was lost.)
            return receivers

        except (OSError, socket.timeout):
            return None

    @staticmethod
    def _fix_rank(r, min_satellites):
        """Rank a receiver's solution, or None if it should not be trusted.

        A `valid` flag only means the receiver claimed mode >= 2. It says
        nothing about whether a solution was actually computed: a receiver can
        report a 2D fix with zero satellites used and a position hundreds of
        metres away. Require satellites in the solution before believing it.
        """
        if not r.get('valid'):
            return None
        used = r.get('satellites_used')
        if used is None:
            # No satellite count reported (the u-blox emits no SKY under
            # gpsd's -b). Fall back to trusting the mode, since we have
            # nothing better -- but rank it below a receiver that proves it.
            return (r.get('mode') or 0, -1)
        if used < min_satellites:
            return None
        return (r.get('mode') or 0, used)

    @staticmethod
    def _disagreement_m(receivers, trustworthy):
        """Great-circle separation between the two best trustworthy fixes."""
        pts = [(receivers[p].get('lat'), receivers[p].get('lon')) for p in trustworthy]
        pts = [(a, b) for a, b in pts if isinstance(a, (int, float)) and isinstance(b, (int, float))]
        if len(pts) < 2:
            return None
        (lat1, lon1), (lat2, lon2) = pts[0], pts[1]
        dy = (lat1 - lat2) * 111320.0
        dx = (lon1 - lon2) * 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
        return round(math.hypot(dx, dy), 1)

    @staticmethod
    def _build_gpsd_result(tpv_data: Dict, sky_data: Optional[Dict],
                           device_data: Optional[Dict], gst_data: Optional[Dict]) -> Dict:
        """Translate gpsd JSON messages into our schema."""
        constellation_names = {
            0: 'GPS', 1: 'SBAS', 2: 'Galileo',
            3: 'BeiDou', 4: 'IMES', 5: 'QZSS', 6: 'GLONASS'
        }
        sat_by_constellation: Dict[str, int] = {}
        satellites_full = []
        peak_signal = None
        sats_with_signal = 0

        if sky_data:
            for sat in sky_data.get('satellites', []):
                gnssid = sat.get('gnssid', 0)
                const_name = constellation_names.get(gnssid, f'Unknown({gnssid})')
                sat_by_constellation[const_name] = sat_by_constellation.get(const_name, 0) + 1
                ss = sat.get('ss')
                if isinstance(ss, (int, float)) and ss > 0:
                    sats_with_signal += 1
                    if peak_signal is None or ss > peak_signal:
                        peak_signal = ss
                satellites_full.append({
                    'prn': sat.get('PRN'),
                    'svid': sat.get('svid'),
                    'gnssid': gnssid,
                    'constellation': const_name,
                    'azimuth': sat.get('az'),
                    'elevation': sat.get('el'),
                    'signal_strength': ss,
                    'used': sat.get('used', False),
                    'health': sat.get('health')
                })

        mode = tpv_data.get('mode', 0)
        speed = tpv_data.get('speed')
        result = {
            'valid': mode >= 2,
            'mode': mode,
            'mode_text': {0: 'no_mode', 1: 'no_fix', 2: '2D', 3: '3D'}.get(mode, 'unknown'),
            'source': 'gpsd',
            'time': tpv_data.get('time'),
            'device': tpv_data.get('device'),

            'lat': tpv_data.get('lat'),
            'lon': tpv_data.get('lon'),
            'alt': tpv_data.get('alt'),
            'altHAE': tpv_data.get('altHAE'),
            'altMSL': tpv_data.get('altMSL'),

            'speed': speed,
            'track': tpv_data.get('track'),
            'climb': tpv_data.get('climb'),
            'speed_knots': speed * 1.94384 if speed else None,

            'epx': tpv_data.get('epx'),
            'epy': tpv_data.get('epy'),
            'epv': tpv_data.get('epv'),
            'ept': tpv_data.get('ept'),
            'eps': tpv_data.get('eps'),
            'epc': tpv_data.get('epc'),
            'epd': tpv_data.get('epd'),

            'satellites_used': (sky_data or {}).get('uSat', 0),
            'satellites_visible': (sky_data or {}).get('nSat', 0),
            'sats_with_signal': sats_with_signal,
            'peak_signal_dbhz': peak_signal,
            'constellations': sat_by_constellation,
            'satellites_full': satellites_full,

            'gdop': (sky_data or {}).get('gdop'),
            'pdop': (sky_data or {}).get('pdop'),
            'hdop': (sky_data or {}).get('hdop'),
            'vdop': (sky_data or {}).get('vdop'),
            'tdop': (sky_data or {}).get('tdop'),
            'xdop': (sky_data or {}).get('xdop'),
            'ydop': (sky_data or {}).get('ydop'),
        }

        if device_data:
            result['device_info'] = {
                'path': device_data.get('path'),
                'driver': device_data.get('driver'),
                'subtype': device_data.get('subtype'),
                'subtype1': device_data.get('subtype1'),
                'activated': device_data.get('activated'),
                'bps': device_data.get('bps'),
                'cycle': device_data.get('cycle')
            }

        if gst_data:
            result['gst'] = {
                'time': gst_data.get('time'),
                'rms': gst_data.get('rms'),
                'major': gst_data.get('major'),
                'minor': gst_data.get('minor'),
                'orient': gst_data.get('orient'),
                'lat': gst_data.get('lat'),
                'lon': gst_data.get('lon'),
                'alt': gst_data.get('alt')
            }

        return result

    def _collect_mc7750(self) -> Optional[Dict]:
        """Collect GPS data from EM7355/MC7750 modem via ModemManager."""
        # Modem index 0 matches the EM7355 enumeration on the 7404; the
        # previous hardcoded `-m 3` was for a different host's modem slot.
        modem_index = str(self.config.get('modem_index', 0))
        try:
            result = subprocess.run(
                ['mmcli', '-m', modem_index, '--location-get'],
                capture_output=True,
                text=True,
                timeout=self.config.get('timeout', 5)
            )

            if result.returncode != 0:
                return None

            output = result.stdout

            # Parse NMEA sentences
            gps_data = {
                'valid': False,
                'mode': 0,
                'source': 'mc7750',
                'lat': None,
                'lon': None,
                'alt': None,
                'speed': None,
                'track': None,
                'satellites': 0,
                'time': None
            }

            # Parse GPRMC (position and speed)
            gprmc_match = re.search(r'\$GPRMC,([^*]+)', output)
            if gprmc_match:
                fields = gprmc_match.group(1).split(',')
                if len(fields) >= 9 and fields[1] == 'A':
                    # Time
                    if fields[0] and len(fields[0]) >= 6:
                        time_str = fields[0]
                        hh, mm, ss = time_str[0:2], time_str[2:4], time_str[4:6]
                        gps_data['time'] = f"{hh}:{mm}:{ss}Z"

                    # Latitude
                    if fields[2] and fields[3]:
                        lat = float(fields[2][:2]) + float(fields[2][2:]) / 60.0
                        if fields[3] == 'S':
                            lat = -lat
                        gps_data['lat'] = lat

                    # Longitude
                    if fields[4] and fields[5]:
                        lon = float(fields[4][:3]) + float(fields[4][3:]) / 60.0
                        if fields[5] == 'W':
                            lon = -lon
                        gps_data['lon'] = lon

                    # Speed (knots to m/s)
                    if fields[6]:
                        gps_data['speed'] = float(fields[6]) * 0.514444

                    # Track
                    if fields[7]:
                        gps_data['track'] = float(fields[7])

                    gps_data['valid'] = True
                    gps_data['mode'] = 3

            # Parse GPGGA (altitude and satellites)
            gpgga_match = re.search(r'\$GPGGA,([^*]+)', output)
            if gpgga_match:
                fields = gpgga_match.group(1).split(',')
                if len(fields) >= 10:
                    if fields[8]:
                        try:
                            gps_data['alt'] = float(fields[8])
                        except ValueError:
                            pass
                    if fields[6]:
                        try:
                            gps_data['satellites'] = int(fields[6])
                        except ValueError:
                            pass

            # Parse GPGSA (fix type)
            gpgsa_match = re.search(r'\$GPGSA,([^*]+)', output)
            if gpgsa_match:
                fields = gpgsa_match.group(1).split(',')
                if len(fields) >= 2 and fields[1]:
                    try:
                        fix_type = int(fields[1])
                        gps_data['mode'] = fix_type
                        if fix_type >= 2:
                            gps_data['valid'] = True
                    except ValueError:
                        pass

            return gps_data if gps_data['valid'] else None

        except (subprocess.SubprocessError, OSError, ValueError):
            return None

    def get_schema(self) -> Dict:
        """Describe comprehensive GPS data format with full telemetry"""
        return {
            # Core fix status
            'valid': 'boolean - GPS has valid fix',
            'mode': 'integer - 0=no_mode, 1=no_fix, 2=2D, 3=3D',
            'mode_text': 'string - Human-readable mode',
            'source': 'string - Data source (nmea_serial/gpsd/mc7750)',
            'time': 'string - GPS atomic time (ISO 8601)',
            'device': 'string - Device path',
            'primary_device': 'string - gpsd receiver chosen as primary (gpsd_primary)',
            'fallback_receiver': 'bool - fix came from a non-primary receiver',
            'receivers': 'dict - path -> that receiver\'s own solution (multi-receiver gpsd only)',

            # Position
            'lat': 'float - Latitude (degrees)',
            'lon': 'float - Longitude (degrees)',
            'alt': 'float - Altitude (meters)',
            'altHAE': 'float - Height above ellipsoid',
            'altMSL': 'float - Height above sea level',

            # Velocity
            'speed': 'float - Speed (m/s)',
            'speed_knots': 'float - Speed (knots)',
            'track': 'float - Track angle (degrees)',
            'climb': 'float - Vertical speed (m/s)',

            # Error estimates (1-sigma)
            'epx': 'float - Longitude error (m)',
            'epy': 'float - Latitude error (m)',
            'epv': 'float - Vertical error (m)',
            'ept': 'float - Time error (s)',
            'eps': 'float - Speed error (m/s)',
            'epc': 'float - Climb error (m/s)',
            'epd': 'float - Track error (degrees)',

            # Satellites
            'satellites_used': 'integer - Sats in solution',
            'satellites_visible': 'integer - Sats in view',
            'sats_with_signal': 'integer - Sats with non-zero signal',
            'peak_signal_dbhz': 'float - Peak signal across all sats',
            'constellations': 'object - Count by system',
            'satellites_full': 'array - Complete sat details',

            # DOP values
            'gdop': 'float - Geometric DOP',
            'pdop': 'float - Position DOP',
            'hdop': 'float - Horizontal DOP',
            'vdop': 'float - Vertical DOP',
            'tdop': 'float - Time DOP',
            'xdop': 'float - Longitude DOP',
            'ydop': 'float - Latitude DOP',

            # Device info
            'device_info': 'object - Hardware details',

            # GST errors
            'gst': 'object - Pseudorange errors',

            # Diagnostics (multi-source)
            'sources_tried': 'array - Source names attempted this cycle',
            'per_source': 'object - Per-source diagnostics on no-fix',
        }


if __name__ == '__main__':
    """Test GPS sensor plugin"""
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = GPSSensor({'enabled': True})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        # Collect data
        result = sensor.collect()
        print(json.dumps(result, indent=2))
