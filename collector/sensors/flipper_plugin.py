#!/usr/bin/env python3
"""
Flipper Zero Sensor Plugin (receive-only)

Uses a USB-attached Flipper Zero (official firmware CLI over its CDC-ACM
serial port) as a passive radio sensor:

- Sub-GHz: `subghz rx <freq> <radio>` on each configured frequency in turn,
  capturing protocols the firmware can decode (remotes, sensors, fobs)
- Band activity: `subghz rx_raw <freq>` per frequency, reduced to statistics
  only (samples, on-time, duty cycle, burst count, pulse-width percentiles).
  No pulse sequences are stored, so nothing can be reconstructed or replayed.
- Infrared: `ir rx` (decoded IR remote signals nearby)
- The Flipper's own battery state and temperature (`info power`)
- Reader fields: `fielddet <s> <poll_ms>`, an external CLI command built from
  `flipper/cli_fielddet/` (install it first; see its README). Passive: it
  reports when a 13.56 MHz NFC or 125 kHz-band RFID reader's field is present.
  With `field_interleave`, a short field dwell follows every Sub-GHz dwell.

Design notes:
- The collector calls sensors one after another, so a long receive inside
  collect() would stall GPS and every other sensor. A background thread owns
  the serial port and cycles through the receive modes; collect() only drains
  what it buffered and returns immediately.
- RECEIVE ONLY. Every command goes through _send(), which allows just
  `subghz rx`, `subghz rx_raw`, `ir rx`, `fielddet`, `info power`, a newline and Ctrl-C. Transmit, power
  and storage commands can never be issued by this plugin.
- Privacy: decoded Sub-GHz packets can contain fixed or rolling codes of
  other people's garage doors and key fobs. By default the sensitive fields
  are replaced by a salted hash (still enough to count distinct devices).
  Set `store_raw_keys: true` to keep the raw values.
- The serial device is resolved via /dev/serial/by-id and checked by USB
  ID (0483:5740); ttyACM indices change with plug order.
"""
import collections
import glob
import hashlib
import os
import re
import secrets
import threading
import time
from typing import Dict, List, Optional, Tuple

from .base import BaseSensor

try:
    import serial
except ImportError:  # validate() reports this
    serial = None

FLIPPER_VID_PID = ('0483', '5740')
BY_ID_GLOB = '/dev/serial/by-id/usb-Flipper_Devices_Inc.*-if00'
PROMPT = '>:'
CTRL_C = '\x03'
ALLOWED_PREFIXES = ('subghz rx ', 'subghz rx_raw ', 'ir rx', 'fielddet ', 'info power')

# Decoded-packet fields that identify a specific transmitter or its codes
SENSITIVE_FIELDS = {'key', 'yek', 'sn', 'cnt', 'fix', 'hop', 'data', 'serial'}


def _usb_vid_pid(tty_path: str) -> Optional[Tuple[str, str]]:
    """Resolve a tty to its USB (vid, pid) via sysfs without opening it."""
    path = os.path.realpath(f'/sys/class/tty/{os.path.basename(os.path.realpath(tty_path))}/device')
    for _ in range(6):
        try:
            with open(os.path.join(path, 'idVendor')) as f:
                vid = f.read().strip().lower()
            with open(os.path.join(path, 'idProduct')) as f:
                return vid, f.read().strip().lower()
        except OSError:
            path = os.path.dirname(path)
    return None


class FlipperSensor(BaseSensor):
    """Receive-only Sub-GHz / IR / reader-field / battery sensor via a Flipper Zero"""

    name = "flipper"
    description = "Flipper Zero receive-only Sub-GHz + IR decoding, reader-field detection, battery telemetry"
    version = "1.0"
    resources = ['flipper']

    default_config = {
        'enabled': False,
        'interval': 10,
        'priority': 5,
        'timeout': 5,
        'port': 'auto',                            # or an explicit /dev/serial/by-id path
        'frequencies': [433920000, 315000000],     # Hz, cycled in order
        'radio': 0,                                # 0 = internal CC1101, 1 = external module
        'dwell': 30,                               # seconds per Sub-GHz frequency (decode)
        'raw': True,                               # band-activity statistics via rx_raw
        'raw_frequencies': None,                   # None = same list as `frequencies`
        'raw_dwell': 8,                            # seconds of rx_raw per frequency
        'burst_gap_us': 10000,                     # quiet gap that separates bursts
        'ir': True,
        'ir_dwell': 10,                            # seconds of IR receive per cycle
        'field': True,                             # reader-field detection (needs cli_fielddet.fal)
        'field_dwell': 5,                          # seconds per field dwell
        'field_poll_ms': 20,
        'field_interleave': True,                  # after every Sub-GHz dwell, not once per cycle
        'power_every': 60,                         # seconds between battery reads
        'store_raw_keys': False,
        'salt_file': '~/.config/data_logger/flipper_salt',
        'max_buffer': 2000,                        # cap on buffered events between collects
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.port: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._events: collections.deque = collections.deque(maxlen=self.config['max_buffer'])
        self._dwells: List[Dict] = []
        self._power: Optional[Dict] = None
        self._thread_error: Optional[str] = None
        self._field_unavailable: Optional[List[str]] = None
        self._ser = None
        self._salt = None

    # ------------------------------------------------------------------
    # Plugin contract
    # ------------------------------------------------------------------

    def _resolve_port(self) -> Optional[str]:
        port = self.config.get('port', 'auto')
        candidates = sorted(glob.glob(BY_ID_GLOB)) if port == 'auto' else [os.path.expanduser(port)]
        for c in candidates:
            if os.path.exists(c) and _usb_vid_pid(c) == FLIPPER_VID_PID:
                return c
        return None

    def validate(self) -> Tuple[bool, str]:
        if serial is None:
            return False, "pyserial not installed"
        self.port = self._resolve_port()
        if not self.port:
            return False, "No Flipper Zero (USB 0483:5740) found under /dev/serial/by-id"
        try:
            with serial.Serial(self.port, 230400, timeout=0.3) as s:
                s.write(b'\r\n')
                deadline = time.time() + 3
                buf = ''
                while time.time() < deadline and PROMPT not in buf:
                    buf += s.read(256).decode('utf-8', 'replace')
            if PROMPT not in buf:
                return False, f"Flipper at {self.port} did not show a CLI prompt (busy in another app?)"
        except (OSError, serial.SerialException) as e:
            return False, f"Cannot open Flipper at {self.port}: {e}"
        return True, f"Flipper Zero CLI at {self.port}"

    def collect(self) -> Dict:
        if self._thread is None or not self._thread.is_alive():
            if self._thread is not None and self._thread_error:
                # Thread died; restart it but report this cycle as failed
                err = self._thread_error
                self._start_thread()
                return self._create_result(valid=False, errors=[f"flipper reader restarted: {err}"])
            self._start_thread()

        with self._lock:
            events = list(self._events)
            self._events.clear()
            dwells, self._dwells = self._dwells, []
            power = self._power

        subghz = [e for e in events if e['type'] == 'subghz']
        ir = [e for e in events if e['type'] == 'ir']
        field = [e for e in events if e['type'] == 'field']
        return self._create_result(
            valid=True,
            data={
                'subghz_packets': subghz,
                'subghz_packet_count': len(subghz),
                'ir_signals': ir,
                'ir_signal_count': len(ir),
                'field_events': field,
                'dwells': dwells,
                'power': power,
                'port': self.port,
            },
            metadata={'thread_alive': bool(self._thread and self._thread.is_alive()),
                      'raw_keys': bool(self.config.get('store_raw_keys')),
                      'field_unavailable': self._field_unavailable},
        )

    def pause(self):
        """Stop the reader thread (and with it the Flipper's receive loop), not merely stop recording:
        called by the collector when a place or a manual restriction blocks this sensor. Buffered events
        are dropped; collect() restarts the thread afterwards."""
        self._stop.set()
        with self._lock:
            self._events.clear()

    def cleanup(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def get_schema(self) -> Dict:
        return {
            'subghz_packets': [{
                'time': 'float - unix time the packet was decoded',
                'frequency_hz': 'int - frequency being received',
                'protocol': 'string - first line of the decoded block (e.g. "Princeton 24bit")',
                'fields': 'dict - decoded fields; Key/Sn/Cnt/... are salted hashes unless store_raw_keys',
            }],
            'subghz_packet_count': 'int',
            'ir_signals': [{'time': 'float', 'text': 'string - decoded IR line(s)'}],
            'ir_signal_count': 'int',
            'field_events': [{'time': 'float', 'band': 'nfc|rfid', 'frequency_hz': 'int|None (rfid)'}],
            'dwells': [{'mode': 'subghz|raw|ir', 'frequency_hz': 'int|None', 'start': 'float',
                        'seconds': 'float', 'packets_reported': 'int|None (subghz)',
                        'samples': 'int (raw) - pulse edges reported by the CC1101',
                        'high_us': 'int (raw) - total signal-present time',
                        'busy_fraction': 'float (raw) - signal-present time / dwell time',
                        'duty': 'float (raw) - high / (high + low) within the span the chip reported',
                        'bursts': 'int (raw) - groups separated by > burst_gap_us of quiet',
                        'high_p50_us': 'int (raw)', 'high_p95_us': 'int (raw)',
                        'polls': 'int (field)', 'nfc_on': 'int (field) - polls with an NFC field',
                        'nfc_edges': 'int (field)', 'rfid_on': 'int (field)', 'rfid_edges': 'int (field)',
                        'rfid_fmin': 'int Hz (field)', 'rfid_fmax': 'int Hz (field)',
                        'lf_count_max': 'int Hz (field) - largest LF counter reading, in band or not'}],
            'power': 'dict - latest `info power` (charge.level %, battery.voltage mV, battery.temp C, ...)',
            'port': 'string - serial by-id path',
        }

    # ------------------------------------------------------------------
    # Background reader
    # ------------------------------------------------------------------

    def _start_thread(self):
        self._stop.clear()
        self._thread_error = None
        self._thread = threading.Thread(target=self._run, name='flipper-reader', daemon=True)
        self._thread.start()

    def _send(self, cmd: str):
        """Write a command to the Flipper CLI. Receive-only allowlist enforced here."""
        if cmd not in ('', CTRL_C) and not cmd.startswith(ALLOWED_PREFIXES):
            raise ValueError(f"flipper plugin refuses non-allowlisted command: {cmd!r}")
        payload = cmd if cmd == CTRL_C else cmd + '\r\n'
        self._ser.write(payload.encode())

    def _read_until(self, marker: str, max_seconds: float) -> str:
        buf = ''
        deadline = time.time() + max_seconds
        while time.time() < deadline:
            chunk = self._ser.read(1024)
            if chunk:
                buf += chunk.decode('utf-8', 'replace')
                if marker in buf:
                    break
        return buf.replace('\r', '')

    def _stream(self, cmd: str, seconds: float, on_text) -> str:
        """Run a receive command for `seconds`, feeding text as it arrives, then Ctrl-C."""
        self._ser.reset_input_buffer()
        self._send(cmd)
        buf = ''
        end = time.time() + seconds
        while time.time() < end and not self._stop.is_set():
            chunk = self._ser.read(1024)
            if chunk:
                text = chunk.decode('utf-8', 'replace').replace('\r', '')
                buf += text
                buf = on_text(buf)
        self._send(CTRL_C)
        tail = self._read_until(PROMPT, 5)
        on_text(buf + tail, final=True) if on_text else None
        return buf + tail

    def _hash(self, value: str) -> str:
        if self._salt is None:
            path = os.path.expanduser(self.config['salt_file'])
            try:
                with open(path) as f:
                    self._salt = f.read().strip()
            except OSError:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self._salt = secrets.token_hex(16)
                with open(path, 'w') as f:
                    f.write(self._salt)
                os.chmod(path, 0o600)
        return 'h:' + hashlib.sha256((self._salt + value).encode()).hexdigest()[:12]

    def _parse_subghz_block(self, block: str, freq: int) -> Optional[Dict]:
        lines = [l.strip() for l in block.split('\n') if l.strip()]
        if not lines:
            return None
        first = lines[0]
        if first.startswith(('Listening', 'Load_keystore', 'Press', 'subghz', 'Packets received', PROMPT, '^C')):
            return None
        fields = {}
        for l in lines[1:]:
            m = re.match(r'^([A-Za-z][A-Za-z0-9 _]*?)\s*:\s*(.+)$', l)
            if not m:
                fields.setdefault('_extra', []).append(l)
                continue
            k, v = m.group(1).strip(), m.group(2).strip()
            if k.lower() in SENSITIVE_FIELDS and not self.config.get('store_raw_keys'):
                v = self._hash(v)
            fields[k] = v
        return {'type': 'subghz', 'time': time.time(), 'frequency_hz': freq,
                'protocol': first, 'fields': fields}

    def _subghz_dwell(self, freq: int):
        start = time.time()
        packets_reported = None
        radio = int(self.config.get('radio', 0))
        state = {'consumed': 0}

        def on_text(buf, final=False):
            nonlocal packets_reported
            # Decoded packets arrive as blank-line separated blocks; only
            # parse complete blocks (followed by a blank line) unless final.
            body = buf[state['consumed']:]
            parts = body.split('\n\n')
            complete = parts if final else parts[:-1]
            for block in complete:
                m = re.search(r'Packets received (\d+)', block)
                if m:
                    packets_reported = int(m.group(1))
                    continue
                ev = self._parse_subghz_block(block, freq)
                if ev:
                    with self._lock:
                        self._events.append(ev)
            if not final:
                state['consumed'] += sum(len(p) + 2 for p in complete)
            return buf

        self._stream(f'subghz rx {int(freq)} {radio}', float(self.config['dwell']), on_text)
        with self._lock:
            self._dwells.append({'mode': 'subghz', 'frequency_hz': int(freq), 'start': start,
                                 'seconds': round(time.time() - start, 1),
                                 'packets_reported': packets_reported})

    def _raw_dwell(self, freq: int):
        """Band activity via rx_raw, reduced to statistics (no pulse sequences kept)."""
        start = time.time()
        text = self._stream(f'subghz rx_raw {int(freq)}', float(self.config['raw_dwell']),
                            lambda buf, final=False: buf)
        body = text.split('Press CTRL+C to stop', 1)[-1]
        durations = [int(t) for t in re.findall(r'(?<![\w])([+-]\d+)(?![\w])', body)]
        highs = sorted(d for d in durations if d > 0)
        lows = [-d for d in durations if d < 0]
        high_us, low_us = sum(highs), sum(lows)
        gap = int(self.config.get('burst_gap_us', 10000))
        bursts = (1 + sum(1 for l in lows if l > gap)) if highs else 0
        pick = lambda v, q: v[min(len(v) - 1, int(len(v) * q))] if v else None
        seconds = time.time() - start
        with self._lock:
            self._dwells.append({
                'mode': 'raw', 'frequency_hz': int(freq), 'start': start,
                'seconds': round(seconds, 1), 'packets_reported': None,
                'busy_fraction': round(high_us / (seconds * 1e6), 6) if seconds > 0 else 0.0,
                'samples': len(durations), 'high_us': high_us,
                'duty': round(high_us / (high_us + low_us), 5) if (high_us + low_us) else 0.0,
                'bursts': bursts, 'high_p50_us': pick(highs, 0.5), 'high_p95_us': pick(highs, 0.95),
            })

    def _ir_dwell(self):
        start = time.time()
        state = {'consumed': 0}

        def on_text(buf, final=False):
            body = buf[state['consumed']:]
            lines = body.split('\n')
            complete = lines if final else lines[:-1]
            for l in complete:
                l = l.strip()
                if not l or l.startswith(('ir rx', 'Receiving', 'Press', PROMPT, '^C')):
                    continue
                with self._lock:
                    self._events.append({'type': 'ir', 'time': time.time(), 'text': l})
            if not final:
                state['consumed'] += sum(len(l) + 1 for l in complete)
            return buf

        self._stream('ir rx', float(self.config['ir_dwell']), on_text)
        with self._lock:
            self._dwells.append({'mode': 'ir', 'frequency_hz': None, 'start': start,
                                 'seconds': round(time.time() - start, 1), 'packets_reported': None})

    def _field_dwell(self):
        """Passive reader-field detection via the external `fielddet` command."""
        seconds = int(self.config['field_dwell'])
        self._ser.reset_input_buffer()
        start = time.time()
        self._send(f"fielddet {seconds} {int(self.config['field_poll_ms'])}")
        text = self._read_until('SUMMARY', seconds + 5)
        text += self._read_until(PROMPT, 2)
        if 'SUMMARY' not in text:
            self._send(CTRL_C)
            self._read_until(PROMPT, 3)
            if 'START' not in text:  # command missing (fal not installed) or NFC busy
                self._field_unavailable = text.strip().splitlines()[-1:] or ['no output']
            return
        for m in re.finditer(r'^(NFC|RFID) ON t=(\d+)(?: f=(\d+))?', text, re.M):
            with self._lock:
                self._events.append({'type': 'field', 'band': m.group(1).lower(),
                                     'time': start + int(m.group(2)) / 1000.0,
                                     'frequency_hz': int(m.group(3)) if m.group(3) else None})
        summary = dict(re.findall(r'(\w+)=(\d+)', text.split('SUMMARY', 1)[1].split('\n', 1)[0]))
        with self._lock:
            self._dwells.append({'mode': 'field', 'frequency_hz': None, 'start': start,
                                 'seconds': round(int(summary.get('ms', 0)) / 1000.0, 1),
                                 'packets_reported': None,
                                 **{k: int(v) for k, v in summary.items() if k != 'ms'}})

    def _field_ok(self) -> bool:
        return bool(self.config.get('field')) and not self._field_unavailable and not self._stop.is_set()

    def _read_power(self):
        self._ser.reset_input_buffer()
        self._send('info power')
        text = self._read_until(PROMPT, 3)
        power = {}
        for l in text.split('\n'):
            m = re.match(r'^([a-z][a-z0-9_.]+)\s*:\s*(\S+)', l.strip())
            if m:
                v = m.group(2)
                power[m.group(1)] = int(v) if v.lstrip('-').isdigit() else v
        if power:
            power['time'] = time.time()
            with self._lock:
                self._power = power

    def _run(self):
        last_power = 0.0
        while not self._stop.is_set():
            try:
                if self._ser is None:
                    self._ser = serial.Serial(self.port, 230400, timeout=0.2)
                    self._send(CTRL_C)          # leave any running app/command
                    self._send('')
                    self._read_until(PROMPT, 3)
                for freq in self.config['frequencies']:
                    if self._stop.is_set():
                        break
                    if time.time() - last_power >= self.config['power_every']:
                        self._read_power()
                        last_power = time.time()
                    self._subghz_dwell(freq)
                    if self.config.get('field_interleave') and self._field_ok():
                        self._field_dwell()
                if self.config.get('raw'):
                    for freq in (self.config.get('raw_frequencies') or self.config['frequencies']):
                        if self._stop.is_set():
                            break
                        self._raw_dwell(freq)
                if self.config.get('ir') and not self._stop.is_set():
                    self._ir_dwell()
                if not self.config.get('field_interleave') and self._field_ok():
                    self._field_dwell()
            except Exception as e:  # serial unplug, decode error, etc.
                self._thread_error = f'{type(e).__name__}: {e}'
                try:
                    if self._ser:
                        self._ser.close()
                except Exception:
                    pass
                self._ser = None
                if self._stop.wait(5):
                    break
                # re-resolve in case the Flipper re-enumerated
                self.port = self._resolve_port() or self.port
        try:
            if self._ser:
                self._send(CTRL_C)
                self._ser.close()
        except Exception:
            pass
        self._ser = None
