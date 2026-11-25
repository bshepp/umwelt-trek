#!/usr/bin/env python3
"""
WiFi Sensor Plugin
Scans for WiFi networks and collects signal strength, channel and security per access point.
Supports multiple interfaces with automatic detection.

Privacy (v3.0, owner's decision 2026-09-30, replacing "WiFi logged raw"): many private
networks are named after people or addresses, and a BSSID is a stable identifier of a
household's router. So nothing identifying is written:
  - `bssid` -> `bssid_h`: salted SHA-256 (same salt file as the Bluetooth sensor, local,
    0600). Stable, so the same AP seen again is recognisable, but not reversible or
    linkable outside this installation. `oui` (vendor prefix) is kept only for
    globally administered addresses; it names a manufacturer, not a person.
  - `ssid` is kept for public/carrier networks matching `public_ssid_patterns`, and for
    ADDRESS-like names (a 2-5 digit street number followed by a word, e.g. "1234 Oak"):
    owner, 2026-09-30: "addresses are not things we need to hash" - GPS already records
    where we are, so a building's name adds nothing. (Unit numbers stay too, by that rule.)
    Every other name - notably people's names - becomes `ssid_h` (salted hash, so a mesh
    network's APs still group together) plus `ssid_len`; `hidden` says whether it was
    broadcast at all; `ssid_kind` says why a name was kept ('public' or 'address').
  - Signal, frequency, channel and security flags are kept: they describe the radio.
Set `hash_ids: false` only for a deliberate, local-only investigation.
"""
import fnmatch
import hashlib
import os
import secrets
import subprocess
import re
import shutil
from typing import Dict, Tuple, List
from .base import BaseSensor


class WiFiSensor(BaseSensor):
    """WiFi network scanning sensor"""

    name = "wifi"
    description = "WiFi network scanner (SSID, BSSID, RSSI, channel)"
    version = "3.0"

    default_config = {
        'enabled': True,
        'interval': 10,
        'priority': 2,
        'interfaces': 'auto',  # 'auto' or list of interfaces
        'scan_timeout': 10,
        'hash_ids': True,
        'keep_address_ssids': True,   # owner 2026-09-30: addresses need no hashing (GPS knows where we are)
        'salt_file': '~/.config/data_logger/device_salt',
        # Public / carrier hotspots whose names identify no one (case-insensitive globs).
        'public_ssid_patterns': ['xfinitywifi', 'XFINITY', 'attwifi',
                                 'Google Starbucks', 'Spectrum*WiFi*', 'CableWiFi', 'optimumwifi',
                                 'eduroam'],   # add your own city's public networks in the config
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.interfaces = []

    def initialize(self) -> bool:
        """Detect available WiFi interfaces"""
        interfaces_config = self.config.get('interfaces', 'auto')

        if interfaces_config == 'auto':
            # Auto-detect WiFi interfaces from hardware discovery
            if self.hardware and 'network' in self.hardware:
                self.interfaces = [
                    dev['interface'] for dev in self.hardware['network']
                    if dev.get('type') == 'wifi' and dev.get('can_scan')
                ]
            else:
                # Fallback: try to detect interfaces manually
                try:
                    result = subprocess.run(
                        ['nmcli', 'device', 'status'],
                        capture_output=True,
                        text=True
                    )
                    for line in result.stdout.split('\n')[1:]:
                        parts = line.split()
                        if len(parts) >= 2 and parts[1] == 'wifi':
                            self.interfaces.append(parts[0])
                except Exception:
                    pass
        elif isinstance(interfaces_config, list):
            self.interfaces = interfaces_config
        else:
            self.interfaces = [interfaces_config]

        return len(self.interfaces) > 0

    def validate(self) -> Tuple[bool, str]:
        """Check if WiFi scanning is available"""
        # Check for iw or nmcli
        if not (shutil.which('iw') or shutil.which('nmcli')):
            return False, "Neither 'iw' nor 'nmcli' found"

        # Check if we have interfaces
        if not self.interfaces:
            self.initialize()

        if not self.interfaces:
            return False, "No WiFi interfaces found"

        return True, f"WiFi interfaces: {', '.join(self.interfaces)}"

    def collect(self) -> Dict:
        """Scan for WiFi networks on all configured interfaces"""
        all_networks = []
        errors = []
        methods = set()

        for interface in self.interfaces:
            try:
                networks = self._scan_interface_iw(interface)
                method = 'iw'

                # Fallback to nmcli if iw fails (no passwordless sudo). nmcli's
                # SIGNAL is a 0-100 percentage, so dBm is filled in from the
                # kernel's cached iw scan results where available.
                if not networks or 'error' in str(networks):
                    networks = self._scan_interface_nmcli(interface)
                    method = 'nmcli+iw_dump'
                methods.add(method)

                if isinstance(networks, list):
                    # Tag networks with interface
                    for network in networks:
                        network['interface'] = interface
                    all_networks.extend(networks)
                else:
                    errors.append(f"Interface {interface}: {networks.get('error', 'Unknown error')}")

            except Exception as e:
                errors.append(f"Interface {interface}: {str(e)}")

        # Deduplicate by BSSID (keep strongest signal; rssi may be None when
        # no dBm reading was available)
        def strength(net):
            rssi = net.get('rssi')
            return rssi if rssi is not None else -1000

        unique_networks = {}
        for network in all_networks:
            bssid = network.get('bssid')
            if bssid:
                if bssid not in unique_networks or \
                   strength(network) > strength(unique_networks[bssid]):
                    unique_networks[bssid] = network

        networks_list = [self._privatize(n) for n in unique_networks.values()]

        return self._create_result(
            valid=len(networks_list) > 0,
            data={
                'network_count': len(networks_list),
                'networks': networks_list
            },
            metadata={
                'interfaces': self.interfaces,
                'scan_method': ','.join(sorted(methods)) if methods else None
            },
            errors=errors if errors else None
        )

    # ---------- privacy ----------

    def _salted(self, value: str) -> str:
        if getattr(self, '_salt', None) is None:
            path = os.path.expanduser(self.config.get('salt_file', self.default_config['salt_file']))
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

    ADDRESS = re.compile(r'^\s*\d{2,5}[A-Za-z]?\s*[-_]?\s*(?:[NSEW]\.?\s+)?[A-Za-z]{3,}')

    def _kept_kind(self, ssid: str):
        """'public' or 'address' if this name may be stored as-is, else None."""
        pats = self.config.get('public_ssid_patterns', self.default_config['public_ssid_patterns'])
        if any(fnmatch.fnmatch(ssid.lower(), p.lower()) for p in pats):
            return 'public'
        if self.config.get('keep_address_ssids', True) and self.ADDRESS.match(ssid):
            return 'address'
        return None

    def _is_public(self, ssid: str) -> bool:
        return self._kept_kind(ssid) is not None

    def _privatize(self, net: Dict) -> Dict:
        """Replace identifying fields (BSSID, private SSIDs) with salted hashes."""
        if not self.config.get('hash_ids', True):
            return net
        n = dict(net)
        bssid = (n.pop('bssid', None) or '').lower()
        if bssid:
            n['bssid_h'] = self._salted('wifi-bssid:' + bssid)
            try:
                first = int(bssid.split(':')[0], 16)
                if not first & 0x02:                       # globally administered -> real vendor prefix
                    n['oui'] = bssid[:8]
            except ValueError:
                pass
        ssid = n.pop('ssid', None)
        hidden = ssid in (None, '', '<hidden>')
        n['hidden'] = hidden
        if not hidden:
            n['ssid_len'] = len(ssid)
            kind = self._kept_kind(ssid)
            if kind:
                n['ssid'], n['ssid_kind'] = ssid, kind
            else:
                n['ssid_h'] = self._salted('wifi-ssid:' + ssid)
        return n

    def _scan_interface_iw(self, interface: str) -> List[Dict]:
        """Scan WiFi using iw command"""
        networks = []

        try:
            # `-n` makes sudo fail fast instead of blocking on a password
            # prompt — we'd rather fall back to nmcli than hang the collector.
            result = subprocess.run(
                ['sudo', '-n', 'iw', 'dev', interface, 'scan'],
                capture_output=True,
                text=True,
                timeout=self.config.get('scan_timeout', 10)
            )

            if result.returncode != 0:
                stderr = (result.stderr or '').strip()
                if 'a password is required' in stderr or 'sudo: a terminal' in stderr:
                    return {'error': 'sudo not available for iw scan; falling back to nmcli'}
                return {'error': f'iw scan failed: {stderr}'}

            networks = self._parse_iw_scan(result.stdout)
            for network in networks:
                network.pop('last_seen_ms', None)  # fresh scan; age is ~0
            return networks

        except subprocess.TimeoutExpired:
            return {'error': 'WiFi scan timeout'}
        except Exception as e:
            return {'error': str(e)}

    def _parse_iw_scan(self, text: str) -> List[Dict]:
        """Parse `iw dev <if> scan` / `scan dump` output into network dicts."""
        networks = []
        current_network = {}
        for line in text.split('\n'):
            line = line.strip()

            # New BSS (network) entry
            if line.startswith('BSS '):
                if current_network:
                    networks.append(current_network)
                mac = line.split()[1].split('(')[0]
                current_network = {'bssid': mac}

            # SSID
            elif line.startswith('SSID: ') or line == 'SSID:':
                ssid = line[6:]
                current_network['ssid'] = ssid if ssid else '<hidden>'

            # Signal strength (dBm)
            elif line.startswith('signal:'):
                match = re.search(r'signal:\s*(-?\d+\.?\d*)', line)
                if match:
                    current_network['rssi'] = float(match.group(1))

            # Age of the cached result ("last seen: 29021 ms ago")
            elif line.startswith('last seen:') and line.endswith('ms ago'):
                match = re.search(r'(\d+)\s*ms ago', line)
                if match:
                    current_network['last_seen_ms'] = int(match.group(1))

            # Channel/Frequency
            elif line.startswith('DS Parameter set: channel'):
                match = re.search(r'channel\s+(\d+)', line)
                if match:
                    current_network['channel'] = int(match.group(1))
            elif line.startswith('freq:'):
                freq = int(float(line.split(':')[1].strip()))
                current_network['frequency'] = freq
                if 'channel' not in current_network:
                    current_network['channel'] = self._freq_to_channel(freq)

        # Add last network
        if current_network:
            networks.append(current_network)

        return networks

    def _iw_scan_dump(self, interface: str) -> Dict[str, Dict]:
        """Read the kernel's cached scan results (no root needed), keyed by BSSID."""
        try:
            result = subprocess.run(
                ['iw', 'dev', interface, 'scan', 'dump'],
                capture_output=True,
                text=True,
                timeout=self.config.get('scan_timeout', 10)
            )
            if result.returncode != 0:
                return {}
            return {n['bssid'].lower(): n for n in self._parse_iw_scan(result.stdout) if n.get('bssid')}
        except Exception:
            return {}

    def _scan_interface_nmcli(self, interface: str) -> List[Dict]:
        """Fallback WiFi scanning using nmcli (doesn't require sudo).

        nmcli's SIGNAL column is a 0-100 quality percentage, NOT dBm. It is kept
        as `signal_percent`; `rssi` (dBm) comes from the kernel's cached iw
        scan results when that BSSID was seen recently, else it is None.
        (Before 2026-09-14 this path stored the percentage in `rssi`; in old
        data, positive rssi values are percentages, negative ones are dBm.)
        """
        networks = []
        max_age_ms = self.config.get('dump_max_age_ms', 60000)

        try:
            # `dev wifi list` triggers a rescan when NetworkManager's results are
            # stale, which also refreshes the kernel cache read below.
            result = subprocess.run(
                ['nmcli', '-t', '-f', 'BSSID,SSID,CHAN,SIGNAL', 'dev', 'wifi', 'list',
                 'ifname', interface],
                capture_output=True,
                text=True,
                timeout=self.config.get('scan_timeout', 10)
            )
            dump = self._iw_scan_dump(interface)

            for line in result.stdout.strip().split('\n'):
                if not line:
                    continue

                # nmcli escapes colons in MAC addresses as \:
                line_cleaned = line.replace('\\:', '|')
                parts = line_cleaned.split(':')

                if len(parts) >= 4:
                    bssid = parts[0].replace('|', ':')
                    network = {
                        'bssid': bssid,
                        'ssid': parts[1] if parts[1] else '<hidden>',
                        'channel': int(parts[2]) if parts[2].isdigit() else None,
                        'signal_percent': int(parts[3]) if parts[3].isdigit() else None,
                        'rssi': None,
                    }
                    cached = dump.get(bssid.lower())
                    if cached and cached.get('rssi') is not None and \
                       cached.get('last_seen_ms', 0) <= max_age_ms:
                        network['rssi'] = cached['rssi']
                        network['rssi_age_ms'] = cached.get('last_seen_ms')
                        if cached.get('frequency'):
                            network['frequency'] = cached['frequency']
                    networks.append(network)

            return networks

        except Exception as e:
            return {'error': str(e)}

    def _freq_to_channel(self, freq: int) -> int:
        """Convert WiFi frequency (MHz) to channel number"""
        if freq == 2484:
            return 14
        elif 2412 <= freq <= 2472:
            return (freq - 2412) // 5 + 1
        elif 5170 <= freq <= 5825:
            return (freq - 5170) // 5 + 34
        else:
            return None

    def get_schema(self) -> Dict:
        """Describe WiFi data format"""
        return {
            'network_count': 'integer - Number of networks detected',
            'networks': [{
                'bssid_h': 'string - salted hash of the AP MAC (the MAC itself is never written)',
                'oui': 'string - vendor prefix, only for globally administered MACs',
                'ssid': 'string - network name, only for public/carrier hotspots and address-like names',
                'ssid_kind': "string - why the name was kept: 'public' or 'address'",
                'ssid_h': 'string - salted hash of any other network name',
                'ssid_len': 'integer - length of the network name',
                'hidden': 'bool - no name broadcast',
                'rssi': 'float - Signal strength in dBm (None when no recent dBm reading; nmcli path)',
                'signal_percent': 'integer - nmcli 0-100 signal quality (nmcli path only)',
                'rssi_age_ms': 'integer - age of the cached iw dBm reading (nmcli path only)',
                'channel': 'integer - WiFi channel number',
                'frequency': 'integer - Frequency in MHz (optional)',
                'interface': 'string - Network interface used for scan'
            }]
        }


if __name__ == '__main__':
    """Test WiFi sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = WiFiSensor({'enabled': True, 'interfaces': 'auto'})

    # Initialize
    sensor.initialize()

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        # Collect data
        result = sensor.collect()
        print(json.dumps(result, indent=2))
