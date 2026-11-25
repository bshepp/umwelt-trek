#!/usr/bin/env python3
"""
Light node plugin: a microcontroller with a light sensor that prints one JSON line per reading.

First node: node-6 (Uno R3) + TSL2591, sketch `nodes/light_tsl2591/` (the dawn project's ground truth):
    {"seq":12,"ms":13456,"full":1234,"ir":310,"gain":25,"it_ms":100,"lux":18.431}
`full`/`ir` are the raw counts of the two photodiodes, `gain` and `it_ms` the settings they were taken
with, `lux` the library's estimate; `"sat":1` marks a saturated reading, `"settle":1` the first reading
after the node changed range. Lines starting with '#' are the node's comments.

Streaming only (collector_v3): stream() holds the port open and emits one record per line, timestamped
on arrival (the exposure ended about then; `started` is arrival minus the integration time). `seq` is the
node's own counter, so `missed` shows lines that never arrived and `node_restart` a reboot of the node.

Identity (fleet ID? convention): after opening the port (which resets an Uno) the plugin asks `ID?` and
only goes on if the answer starts with `ID <expect_id>`; a different board on that port is refused. The
device is a /dev/serial/by-id path: an Uno's 16U2 has a real serial number, and ttyACM numbers vary (the
u-blox is also ttyACM).
"""
import glob
import json
import logging
import os
import threading
import random
import time
from typing import Dict, Tuple

import serial

from .base import BaseSensor

log = logging.getLogger(__name__)


class LightSensor(BaseSensor):
    name = "light"
    description = "Light node (TSL2591 on a microcontroller): raw counts, gain, exposure, lux"
    version = "1.1"

    default_config = {
        'enabled': False,
        'mode': 'stream',
        'interval': 1,
        'priority': 5,
        'device': '/dev/serial/by-id/usb-Arduino__www.arduino.cc__0043_SERIAL_HERE-if00',
        'baud_rate': 115200,
        'expect_id': 'node-6 light_tsl2591',     # the node must answer "ID <this> <version>"
        'sensor': 'TSL2591',
        'id_timeout_s': 8,
        'usb_id': None,                             # 'vvvv:pppp': look for the node on every serial port with this USB ID (see _candidates)
    }
    STALL_S = 10.0          # readings come every ~1 s; this long with nothing means the node or cable is gone
    NOTE_REPEAT_S = 3600.0   # the same '#' line from the node is recorded again only after this long
    NEVER_OPEN = ('067b:2303',)   # the PL2303 freeze trap: no configuration may point a scan at it
    EN_WAIT_S = 3.5         # wait for the ID answer after an EN pulse (a reset ESP32 answers within ~2.5 s)
    HELLO = None            # a command sent once the node has answered ID? (the plate: b'BUS?\n' for its bus line check)

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.serial = None
        self.identity = None
        self._lock = threading.Lock()

    def _candidates(self):
        """The ports the node may be on. Without `usb_id`: the configured device only. With it ('10c4:ea60'):
        every serial port whose USB adapter has exactly that vendor:product, read from sysfs without opening
        anything. Needed for boards that share one USB serial number (the three ESP32 devkits' CP2102 all say
        "0001", so /dev/serial/by-id holds ONE link for all of them and it points at whichever came last): the
        node is then found by its ID answer, not by its path. Only ports with the given ID are ever opened, so
        the PL2303 (067b:2303) cannot be touched this way."""
        want = (self.config.get('usb_id') or '').lower()
        if not want:
            return [self.config['device']]
        if want in self.NEVER_OPEN:
            raise ValueError(f'usb_id {want} is on the never-open list (the PL2303 freezes the machine when opened)')
        found = []
        for tty in sorted(glob.glob('/sys/class/tty/ttyUSB*') + glob.glob('/sys/class/tty/ttyACM*')):
            node = os.path.realpath(os.path.join(tty, 'device'))
            for _ in range(4):                               # the USB device is one to three levels above the tty
                try:
                    with open(os.path.join(node, 'idVendor')) as fv, open(os.path.join(node, 'idProduct')) as fp:
                        if f'{fv.read().strip()}:{fp.read().strip()}'.lower() == want:
                            found.append('/dev/' + os.path.basename(tty))
                    break
                except OSError:
                    node = os.path.dirname(node)
        return found

    def validate(self) -> Tuple[bool, str]:
        dev = self.config['device']
        if self.config.get('usb_id'):
            c = self._candidates()
            if not c:
                return False, f"light node not attached (no serial port with USB ID {self.config['usb_id']})"
            return True, f"light node on one of {len(c)} port(s) with USB ID {self.config['usb_id']} (identity checked on open)"
        if not os.path.exists(dev):
            return False, f"light node not attached ({os.path.basename(dev)})"
        return True, f"light node at {os.path.basename(dev)} (identity checked on open)"

    def is_streaming(self) -> bool:
        return True

    def collect(self) -> Dict:
        return self._create_result(valid=False, errors=['light node is streaming-only (collector_v3)'])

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

    def stream(self, emit, should_stop):
        cands = self._candidates()
        if not cands:
            raise IOError(f"no serial port with USB ID {self.config.get('usb_id')}")
        if len(cands) == 1 and not self.config.get('usb_id'):
            return self._stream_port(cands[0], emit, should_stop, exclusive=False)
        # Several boards with the same USB ID: try each port until one answers with our ID. A port another
        # plugin holds is skipped (exclusive open), a board that answers with a different ID is released.
        # Two readers that start together collide: each takes one port, finds the other's board on it, and finds
        # its own port held by the other (both boxes unread from the 2026-11-24 06:32Z restart). So a round that
        # met a held port is repeated after a random pause, which takes the readers out of step.
        last = None
        for attempt in range(3):
            held = False
            for dev in cands:
                if should_stop():
                    return
                try:
                    return self._stream_port(dev, emit, should_stop, exclusive=True)
                except (IOError, OSError, serial.SerialException) as e:
                    if self.identity is not None:        # it was our node and it failed later: a real error
                        raise
                    last = e
                    held = held or 'lock' in str(e).lower() or getattr(e, 'errno', None) == 11
                    log.debug('%s: not on %s (%s)', self.config.get('name', self.name), dev, e)
            if not held:
                break
            time.sleep(random.uniform(0.3, 2.5))
        raise IOError(f'no "ID {self.config["expect_id"]}" answer on any of {len(cands)} port(s) with USB ID '
                      f'{self.config["usb_id"]} (last: {last})')

    def _stream_port(self, dev, emit, should_stop, exclusive=False):
        expect = self.config['expect_id']
        self.identity = None
        self.serial = serial.Serial(dev, self.config['baud_rate'], timeout=0.5, write_timeout=1,
                                    **({'exclusive': True} if exclusive else {}))
        meta = {'device': os.path.basename(dev), 'sensor': self.config['sensor']}
        try:
            opened, asked, last_rx, last_seq = time.time(), 0.0, time.time(), None
            fragment = ''                                   # the last unparsable text: where a hung node stopped
            partial = b''                                   # a line the node is still writing (see below)
            notes_seen: Dict[str, float] = {}
            pending_notes = []                              # '#' lines printed before the node answered ID? (its boot report)
            self.identity = None
            resets = 0                                      # EN pulses spent on a node that does not answer
            # How long to wait for the ID answer. With EN pulses allowed the first wait is short, so that the
            # pulses fit inside the collector's 20 s stream-silence limit (a running ESP32 answers in ~2.5 s).
            id_wait = float(self.config['id_timeout_s'])
            if int(self.config.get('en_resets', 0)):
                id_wait = min(id_wait, 5.0)
            while not should_stop():
                ser = self._live()
                now = time.time()
                if self.identity is None:
                    if now - opened > id_wait:
                        # An ESP32 devkit can start up unreadable when it is plugged in with sensors on its 3V3
                        # rail (serial output ~7 % fast, no ID answer; plate 2026-11-22, env box 2026-11-23). A
                        # pulse on EN over RTS clears it, sometimes only at the second or third try. `en_resets`
                        # is how many pulses to spend before giving the port up (0 = never touch the lines).
                        if resets < int(self.config.get('en_resets', 0)):
                            resets += 1
                            log.warning('%s: no ID answer from %s, pulsing EN (reset %d of %d)',
                                        self.config.get('name', self.name), os.path.basename(dev), resets,
                                        int(self.config.get('en_resets', 0)))
                            try:
                                ser.dtr = False; ser.rts = True; time.sleep(0.2); ser.rts = False
                                ser.reset_input_buffer()
                            except (OSError, serial.SerialException) as e:     # a port without modem lines
                                log.debug('EN pulse not possible on %s: %s', os.path.basename(dev), e)
                            opened, asked, last_rx, partial = time.time(), 0.0, time.time(), b''
                            id_wait = self.EN_WAIT_S
                            pending_notes = []
                            continue
                        raise IOError(f'no "ID {expect}" answer from {os.path.basename(dev)}'
                                      + (f' after {resets} EN reset(s)' if resets else ''))
                    if now - opened > 1.8 and now - asked > 1.5:      # an Uno needs ~1.5 s after the reset
                        ser.write(b'ID?\n'); asked = now
                try:
                    raw = ser.readline()
                except (TypeError, OSError, serial.SerialException):
                    if self.serial is None:                 # abort() closed the port under us (stall or stop)
                        raise IOError('serial port closed (aborted)')
                    raise
                now = time.time()
                if not raw:
                    if now - last_rx > self.STALL_S:
                        raise TimeoutError(f'no line from the light node for {now - last_rx:.0f} s'
                                           + (f' (last fragment: {fragment!r})' if fragment else ''))
                    continue
                last_rx = now
                # The node prints the head of a line, then blocks for the sensor's integration time (the
                # TSL2591 at 500-600 ms) before the rest. readline() returns at its 0.5 s timeout, so the head
                # arrives alone, then the tail: neither parses and the collector saw "no record for 20 s" and
                # quarantined a node that was printing all along (every lights-off, 2026-11-04 and 11-06).
                # Join the pieces until the newline.
                if not raw.endswith(b'\n'):
                    partial = (partial + raw)[-4096:]
                    continue
                raw, partial = partial + raw, b''
                line = raw.decode('utf-8', 'replace').strip()
                if line.startswith('ID '):
                    if not line[3:].startswith(expect):
                        raise IOError(f'wrong device on {os.path.basename(dev)}: "{line}" (expected "ID {expect}")')
                    self.identity = line[3:]
                    meta = {**meta, 'node': self.identity}
                    for t, text in pending_notes:
                        self._note(text, t, meta, emit, notes_seen)
                    pending_notes = []
                    if self.HELLO:
                        ser.write(self.HELLO)
                    continue
                if line.startswith('#'):
                    # The node's own words: its boot report (firmware, reset reason, bus line check, what it
                    # found), and "x NOT found" / "x lost" while it runs. Dropped until 2026-11-07, which hid a
                    # plate whose bus died while the node kept printing (TODO). One record per distinct text
                    # per NOTE_REPEAT_S; the full stream goes to the log at DEBUG.
                    text = line[1:].strip()
                    if self.identity is None:
                        pending_notes = (pending_notes + [(now, text)])[-40:]
                    else:
                        self._note(text, now, meta, emit, notes_seen)
                    continue
                if self.identity is None or not line.startswith('{'):
                    continue                        # readings before we know who is talking
                try:
                    d = json.loads(line)
                except ValueError:
                    fragment = line[-160:]          # a line cut by the reset, or a node that died mid-line
                    continue
                fragment = ''
                seq = d.get('seq')
                data = {'seq': seq, 'node_ms': d.get('ms')}
                if isinstance(seq, int) and isinstance(last_seq, int):
                    if seq > last_seq + 1:
                        data['missed'] = seq - last_seq - 1
                    elif seq <= last_seq:
                        data['node_restart'] = True
                last_seq = seq if isinstance(seq, int) else last_seq
                if 'error' in d:
                    emit(self._create_result(valid=False, data=data, errors=[str(d['error'])], metadata=meta), now)
                    continue
                started = self._fill(d, data, now)
                emit(self._create_result(valid=True, data=data, metadata=meta), started)
        finally:
            self.abort()

    def _note(self, text: str, now: float, meta: Dict, emit, seen: Dict[str, float]):
        """Record a '#' line from the node as a node_note record (deduplicated per text)."""
        log.debug('%s: # %s', self.config.get('name', self.__class__.__name__), text)
        if now - seen.get(text, 0.0) < self.NOTE_REPEAT_S:
            return
        seen[text] = now
        log.info('%s node: %s', self.config.get('name', self.__class__.__name__), text)
        emit(self._create_result(valid=True, data={'node_note': text}, metadata=meta), now)

    def _fill(self, d: Dict, data: Dict, now: float) -> float:
        """Copy the node's reading into `data`; return the record's start time. Subclasses parse other nodes."""
        sat = bool(d.get('sat'))
        data.update(full=d.get('full'), ir=d.get('ir'), gain=d.get('gain'), it_ms=d.get('it_ms'),
                    lux=None if sat else d.get('lux'))
        if sat:
            data['saturated'] = True
        if d.get('settle'):
            data['settling'] = True
        return now - (d.get('it_ms') or 0) / 1000.0

    def cleanup(self):
        self.abort()

    def get_schema(self) -> Dict:
        return {
            'seq': 'int - the node\'s own reading counter',
            'node_ms': 'int - the node\'s millis() at the reading',
            'full': 'int - raw count, visible + IR photodiode (ch0)',
            'ir': 'int - raw count, IR photodiode (ch1)',
            'gain': 'int - 1, 25, 428 or 9876',
            'it_ms': 'int - integration time, 100..600 ms',
            'lux': 'float or null - library estimate; null when saturated',
            'saturated': 'bool - a channel reached the top of its range',
            'node_note': "str - a '#' line the node printed (boot report, 'NOT found', 'lost'); such a record has no reading",
            'settling': 'bool - first reading after the node changed gain or integration time',
            'missed': 'int - readings the node sent that did not arrive before this one',
            'node_restart': 'bool - the node\'s counter went back (it rebooted)',
        }
