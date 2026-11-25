#!/usr/bin/env python3
"""
Bluetooth Sensor Plugin (v3.1) — BLE + Bluetooth Classic activity, skimmer-module flags

Scans through BlueZ as a normal user (no sudo; v2 used `sudo -n hcitool lescan`,
which fails without passwordless sudo and blocked the collector for the whole scan).

Emissions: standard discovery, NOT receive-only. BLE scanning is active (scan
requests to advertisers), and Classic inquiry is answered only by discoverable
devices, which BlueZ may follow with a remote-name request. It never connects,
pairs or reads device data. Policy: README_V2 "Emissions & Data-Handling Policy".

Design notes:
- The collector calls sensors one after another, so a scan inside collect()
  would stall GPS. A background thread (with its own asyncio loop) runs a BLE
  window (`bleak`) of `scan_window` s every `scan_every` s, and a Bluetooth
  Classic (BR/EDR inquiry) window of `classic_window` s every `classic_every` s
  over BlueZ D-Bus. collect() only drains the buffered window summaries.
- Why Classic: many gas-pump/ATM card skimmers carry a cheap Bluetooth Classic
  serial module (HC-05/HC-06 and similar), often with its default name, so the
  data can be pulled from nearby. BLE scanning can't see those. A flag means
  "worth a look": hobby projects, OBD dongles and printers use the same modules.
- Privacy: MAC addresses are never written, only salted hashes (salt in
  `salt_file`, local, 0600), and only for devices worth re-sighting across walks:
  BLE devices with a public (fixed) address or a flag, and Classic devices
  (always fixed addresses; they are only visible while discoverable). Phones
  mostly rotate random BLE addresses, so they stay in the aggregates only.
  Device names are stored only when they match `flag_name_patterns` (default
  module names); otherwise just whether a name was advertised.
- `flag_company_ids` counts BLE devices advertising specific company IDs, e.g.
  0x09C8, which public Flock-camera detector projects report for Flock Safety
  (XUNTONG) devices.
- Coexistence: on this laptop Bluetooth shares the Intel 7260 radio with WiFi,
  and Classic inquiry is the more disruptive mode, hence the longer period.
"""
import asyncio
import hashlib
import os
import re
import secrets
import subprocess
import threading
import time
from collections import Counter
from typing import Dict, List, Optional, Tuple

from .base import BaseSensor

try:
    from bleak import BleakScanner
except ImportError:  # validate() reports this
    BleakScanner = None

try:
    from dbus_fast import BusType, Message, MessageType, Variant
    from dbus_fast.aio import MessageBus
except ImportError:  # installed with bleak; Classic scanning is skipped without it
    MessageBus = None

# Bluetooth SIG company identifiers commonly seen (hex id -> name)
COMPANY_NAMES = {
    '0x0006': 'Microsoft', '0x004c': 'Apple', '0x0075': 'Samsung', '0x00e0': 'Google',
    '0x0087': 'Garmin', '0x0157': 'Huami', '0x0171': 'Amazon', '0x038f': 'Xiaomi',
    '0x0059': 'Nordic Semiconductor', '0x02e5': 'Espressif', '0x05a7': 'Sonos',
    '0x012d': 'Sony', '0x0499': 'Ruuvi', '0x09c8': 'XUNTONG (reported Flock Safety)',
}
# Class of Device major classes (bits 8-12)
MAJOR_CLASSES = {
    0: 'misc', 1: 'computer', 2: 'phone', 3: 'network', 4: 'audio_video', 5: 'peripheral',
    6: 'imaging', 7: 'wearable', 8: 'toy', 9: 'health', 31: 'uncategorized',
}
BASE_UUID_SUFFIX = '-0000-1000-8000-00805f9b34fb'
SPP_UUID16 = '1101'  # Serial Port Profile
RSSI_BINS = [-100, -90, -80, -70, -60, -50]  # histogram edges; last bin is >= -50


def _pct(values: List[int], q: float) -> Optional[int]:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(len(v) * q))]


def _rssi_stats(rssi: List[int]) -> Dict:
    hist = Counter()
    for r in rssi:
        label = f'<{RSSI_BINS[0]}'
        for lo, hi in zip(RSSI_BINS, RSSI_BINS[1:] + [0]):
            if lo <= r < hi:
                label = f'{lo}..{hi}' if hi != 0 else f'>={lo}'
        hist[label] += 1
    return {'n': len(rssi), 'min': min(rssi) if rssi else None, 'p25': _pct(rssi, .25),
            'median': _pct(rssi, .5), 'p75': _pct(rssi, .75), 'max': max(rssi) if rssi else None,
            'histogram': dict(hist)}


def _uuid16(uuids) -> List[str]:
    return sorted({u[4:8] for u in uuids or [] if u.startswith('0000') and u.endswith(BASE_UUID_SUFFIX)})


def _val(x):
    return x.value if MessageBus is not None and isinstance(x, Variant) else x


class BluetoothSensor(BaseSensor):
    """BLE + Classic Bluetooth statistics; hashed IDs only, no MACs"""

    name = "bluetooth"
    description = "BLE + Classic Bluetooth activity, hashed fixed-device IDs, skimmer-module flags"
    version = "3.1"
    resources = ['bluetooth']

    default_config = {
        'enabled': False,
        'interval': 30,
        'priority': 4,
        'timeout': 5,
        'adapter': 'hci0',
        'scan_window': 10,        # seconds of BLE scanning per window
        'scan_every': 30,         # seconds between BLE window starts
        'classic': True,          # Bluetooth Classic (BR/EDR) inquiry windows
        'classic_window': 11,     # one inquiry cycle is ~10.24 s
        'classic_every': 60,
        'flag_company_ids': ['0x09c8'],
        # Default names of serial modules common in skimmers (case-insensitive)
        'flag_name_patterns': [r'^HC-?\d{2}', r'^JDY-\d+', r'^BT0[45]\b', r'^linvor', r'^RNBT-', r'^SPP-?CA'],
        'hash_ids': True,
        'salt_file': '~/.config/data_logger/device_salt',
        'max_devices': 50,        # hashed device entries kept per window
        'max_buffer': 200,        # window summaries kept between collects
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._summaries: List[Dict] = []
        self._thread_error: Optional[str] = None
        self._salt: Optional[str] = None
        self._name_res = [re.compile(p, re.I) for p in self.config['flag_name_patterns']]

    # ------------------------------------------------------------------
    # Plugin contract
    # ------------------------------------------------------------------

    def validate(self) -> Tuple[bool, str]:
        if BleakScanner is None:
            return False, "bleak not installed (pip install bleak)"
        try:
            out = subprocess.run(['bluetoothctl', 'show'], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"bluetoothctl unavailable: {e}"
        if 'Powered: yes' not in out:
            return False, "Bluetooth adapter missing or powered off"
        classic = 'on' if self.config['classic'] and MessageBus is not None else 'off'
        return True, f"BlueZ adapter powered; BLE via bleak, Classic inquiry {classic} (no sudo)"

    def collect(self) -> Dict:
        if self._thread is None or not self._thread.is_alive():
            err = self._thread_error
            self._start_thread()
            if err:
                return self._create_result(valid=False, errors=[f"bluetooth scanner restarted: {err}"])

        with self._lock:
            scans, self._summaries = self._summaries, []
        return self._create_result(
            valid=True,
            data={'scans': scans, 'scan_count': len(scans)},
            metadata={'thread_alive': bool(self._thread and self._thread.is_alive()),
                      'last_error': self._thread_error},
        )

    def pause(self):
        """Stop SCANNING, not merely stop recording (called by the collector when a place or a manual
        restriction blocks this sensor). The scan windows poll `_stop` every 0.5 s, so the adapter leaves
        discovery within about a second. What was buffered is dropped. collect() restarts the thread
        after the restriction ends. Found 2026-10-03: until then a "paused" sensor kept scanning."""
        self._stop.set()
        with self._lock:
            self._summaries = []

    def paused_cleanly(self, timeout: float = 5.0) -> bool:
        """True once the scan thread has ended (for tests and for the collector's log)."""
        t = self._thread
        if t is not None:
            t.join(timeout=timeout)
        return t is None or not t.is_alive()

    def cleanup(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(self.config['scan_window'], self.config['classic_window']) + 10)

    def get_schema(self) -> Dict:
        return {
            'scans': [{
                'kind': "str - 'ble' or 'classic'",
                'start': 'float - window start (unix)',
                'seconds': 'float - scan duration',
                'device_count': 'int - distinct devices in the window',
                'advertisement_count': 'int - BLE advertisements received (ble)',
                'adverts_per_second': 'float (ble)',
                'address_types': 'dict - public/random/unknown counts (ble)',
                'manufacturers': 'dict - company id -> {name, devices} (ble)',
                'major_classes': 'dict - Class of Device major class -> devices (classic)',
                'service_uuids16': 'dict - 16-bit service UUID -> devices',
                'named_devices': 'int - devices advertising a name (names not stored)',
                'rssi': 'dict - n, min, p25, median, p75, max, histogram (dBm bins)',
                'flagged': 'dict - flag -> devices',
                'devices': '[{id: salted hash, rssi, flags, ...}] - fixed-address or flagged devices only',
            }],
            'scan_count': 'int - windows in this collect',
        }

    # ------------------------------------------------------------------
    # Background scanner
    # ------------------------------------------------------------------

    def _start_thread(self):
        self._stop.clear()
        self._thread_error = None
        self._thread = threading.Thread(target=self._run, name='bt-scanner', daemon=True)
        self._thread.start()

    def _run(self):
        loop = asyncio.new_event_loop()
        next_classic = time.time()
        try:
            while not self._stop.is_set():
                start = time.time()
                windows = [self._scan_ble]
                if self.config['classic'] and MessageBus is not None and start >= next_classic:
                    windows.append(self._scan_classic)
                    next_classic = start + self.config['classic_every']
                for scan in windows:
                    if self._stop.is_set():
                        break
                    try:
                        summary = loop.run_until_complete(scan())
                        with self._lock:
                            self._summaries.append(summary)
                            del self._summaries[:-self.config['max_buffer']]
                    except Exception as e:  # adapter busy/off, D-Bus hiccup
                        self._thread_error = f'{scan.__name__}: {type(e).__name__}: {e}'
                wait = max(1.0, self.config['scan_every'] - (time.time() - start))
                if self._stop.wait(wait):
                    break
        finally:
            loop.close()

    def _hash(self, address: str) -> Optional[str]:
        if not self.config['hash_ids']:
            return None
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
        return 'h:' + hashlib.sha256((self._salt + address.upper()).encode()).hexdigest()[:12]

    def _name_flag(self, name: Optional[str]) -> bool:
        return bool(name) and any(r.search(name) for r in self._name_res)

    async def _scan_ble(self) -> Dict:
        seen = {}          # address -> (adv, address_type); memory only, never stored
        adverts = 0

        def on_adv(device, adv):
            nonlocal adverts
            adverts += 1
            details = getattr(device, 'details', None)
            props = details.get('props', {}) if isinstance(details, dict) else {}
            seen[device.address] = (adv, props.get('AddressType', 'unknown'))

        start = time.time()
        async with BleakScanner(detection_callback=on_adv):
            end = start + float(self.config['scan_window'])
            while time.time() < end and not self._stop.is_set():
                await asyncio.sleep(0.5)
        seconds = time.time() - start

        flag_cids = [c.lower() for c in self.config['flag_company_ids']]
        manufacturers, uuids, addr_types, flagged = Counter(), Counter(), Counter(), Counter()
        rssi, named, devices = [], 0, []
        for address, (adv, addr_type) in seen.items():
            addr_types[addr_type] += 1
            cids = [f'0x{cid:04x}' for cid in adv.manufacturer_data]
            manufacturers.update(cids)
            u16 = _uuid16(adv.service_uuids)
            uuids.update(u16)
            if adv.rssi is not None:
                rssi.append(adv.rssi)
            if adv.local_name:
                named += 1
            flags = [f'company:{c}' for c in cids if c in flag_cids]
            if self._name_flag(adv.local_name):
                flags.append('module_name')
            flagged.update(flags)
            if addr_type == 'public' or flags:
                entry = {'id': self._hash(address), 'address_type': addr_type, 'rssi': adv.rssi,
                         'company_ids': cids, 'uuids16': u16, 'flags': flags}
                if 'module_name' in flags:
                    entry['name'] = adv.local_name
                devices.append(entry)

        devices.sort(key=lambda d: (not d['flags'], -(d['rssi'] or -999)))
        return {
            'kind': 'ble',
            'start': start,
            'seconds': round(seconds, 1),
            'device_count': len(seen),
            'advertisement_count': adverts,
            'adverts_per_second': round(adverts / seconds, 2) if seconds > 0 else 0.0,
            'address_types': dict(addr_types),
            'manufacturers': {cid: {'name': COMPANY_NAMES.get(cid), 'devices': n}
                              for cid, n in manufacturers.most_common(20)},
            'service_uuids16': dict(uuids.most_common(20)),
            'named_devices': named,
            'rssi': _rssi_stats(rssi),
            'flagged': {**{f'company:{c}': 0 for c in flag_cids}, **dict(flagged)},
            'devices': devices[:self.config['max_devices']],
        }

    async def _scan_classic(self) -> Dict:
        """One BR/EDR inquiry window via BlueZ D-Bus (Adapter1.StartDiscovery, Transport=bredr)."""
        adapter = dict(destination='org.bluez', path=f"/org/bluez/{self.config['adapter']}",
                       interface='org.bluez.Adapter1')
        seen: Dict[str, Dict] = {}   # object path -> Device1 props; memory only

        def on_signal(m):
            if m.message_type != MessageType.SIGNAL:
                return
            if m.member == 'InterfacesAdded':
                path, ifaces = m.body
                if 'org.bluez.Device1' in ifaces:
                    seen.setdefault(path, {}).update({k: _val(x) for k, x in ifaces['org.bluez.Device1'].items()})
            elif (m.member == 'PropertiesChanged' and m.body and m.body[0] == 'org.bluez.Device1'
                  and 'RSSI' in m.body[1]):
                seen.setdefault(m.path, {}).update({k: _val(x) for k, x in m.body[1].items()})

        async def call(**kw):
            r = await bus.call(Message(**kw))
            if r.message_type == MessageType.ERROR:
                raise RuntimeError(f"{kw.get('member')}: {r.error_name} {r.body}")
            return r

        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        start = time.time()
        try:
            bus.add_message_handler(on_signal)
            await call(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
                       interface='org.freedesktop.DBus', member='AddMatch', signature='s',
                       body=["type='signal',sender='org.bluez'"])
            await call(**adapter, member='SetDiscoveryFilter', signature='a{sv}',
                       body=[{'Transport': Variant('s', 'bredr')}])
            await call(**adapter, member='StartDiscovery')
            try:
                end = start + float(self.config['classic_window'])
                while time.time() < end and not self._stop.is_set():
                    await asyncio.sleep(0.5)
            finally:
                await bus.call(Message(**adapter, member='StopDiscovery'))
            for path in list(seen):   # fill in Address/Class/UUIDs for devices seen this window
                r = await bus.call(Message(destination='org.bluez', path=path,
                                           interface='org.freedesktop.DBus.Properties',
                                           member='GetAll', signature='s', body=['org.bluez.Device1']))
                if r.message_type == MessageType.METHOD_RETURN:
                    seen[path] = {**{k: _val(x) for k, x in r.body[0].items()}, **seen[path]}
        finally:
            bus.disconnect()
        seconds = time.time() - start

        majors, uuids, flagged = Counter(), Counter(), Counter()
        rssi, named, devices = [], 0, []
        for props in seen.values():
            if 'Class' not in props and props.get('AddressType') != 'public':
                continue  # not a BR/EDR device
            cls = props.get('Class')
            major = MAJOR_CLASSES.get((cls >> 8) & 0x1f, 'other') if cls is not None else 'unknown'
            majors[major] += 1
            u16 = _uuid16(props.get('UUIDs'))
            uuids.update(u16)
            name = props.get('Name')  # Alias falls back to the address; don't use it
            if name:
                named += 1
            if props.get('RSSI') is not None:
                rssi.append(props['RSSI'])
            flags = []
            if self._name_flag(name):
                flags.append('module_name')
            if SPP_UUID16 in u16 and (not name or major in ('uncategorized', 'misc', 'unknown')):
                flags.append('spp_anonymous')
            flagged.update(flags)
            entry = {'id': self._hash(props.get('Address', '')), 'rssi': props.get('RSSI'),
                     'class': f'0x{cls:06x}' if cls is not None else None, 'major': major,
                     'named': bool(name), 'uuids16': u16, 'flags': flags}
            if 'module_name' in flags:
                entry['name'] = name
            devices.append(entry)

        devices.sort(key=lambda d: (not d['flags'], -(d['rssi'] or -999)))
        return {
            'kind': 'classic',
            'start': start,
            'seconds': round(seconds, 1),
            'device_count': len(devices),
            'major_classes': dict(majors),
            'service_uuids16': dict(uuids.most_common(20)),
            'named_devices': named,
            'rssi': _rssi_stats(rssi),
            'flagged': {'module_name': 0, 'spp_anonymous': 0, **dict(flagged)},
            'devices': devices[:self.config['max_devices']],
        }
