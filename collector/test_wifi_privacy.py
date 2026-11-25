#!/usr/bin/env python3
"""WiFi plugin privacy (v3.0): no BSSID or private SSID is ever emitted.  venv/bin/python test_wifi_privacy.py -> ALL GOOD"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sensors.wifi_plugin import WiFiSensor
FAILS = []
def check(n, c, d=''):
    print(('ok   ' if c else 'FAIL ') + n + (f'  [{d}]' if d and not c else '')); FAILS.append(n) if not c else None

salt = os.path.join(tempfile.mkdtemp(), 'salt')
w = WiFiSensor({'salt_file': salt}); w.interfaces = ['fake0']
nets = [{'bssid': '00:11:22:AA:BB:01', 'ssid': 'Robin R', 'rssi': -65, 'channel': 6},
        {'bssid': '02:11:22:aa:bb:02', 'ssid': 'Robin R', 'rssi': -70, 'channel': 36},   # same mesh, 2nd AP, random MAC
        {'bssid': '00:11:22:33:44:55', 'ssid': 'xfinitywifi', 'rssi': -80, 'channel': 1},
        {'bssid': '00:11:22:33:44:66', 'ssid': '<hidden>', 'rssi': -85, 'channel': 11},
        {'bssid': '00:11:22:33:44:77', 'ssid': '1234 Oak Apt 4', 'rssi': -60, 'channel': 11}]
w._scan_interface_iw = lambda iface: [dict(n) for n in nets]
r = w.collect()
blob = json.dumps(r)
check('no raw BSSID anywhere in the result', not any(n['bssid'].lower() in blob.lower() for n in nets))
check('no personal network name anywhere in the result', 'Robin' not in blob)
check('address-like name kept as-is (owner: addresses need no hashing)', any(n.get('ssid') == '1234 Oak Apt 4' and n.get('ssid_kind') == 'address' for n in r['data']['networks']))
out = {n.get('ssid') or n.get('ssid_h') or 'hidden': n for n in r['data']['networks']}
check('public carrier SSID kept', 'xfinitywifi' in out and out['xfinitywifi'].get('ssid_kind') == 'public')
for name, want in [('1234Oak', True), ('2100 Example Ave', True), ('12 N Main', True), ('Robin R', False), ('Sam Guest', False), ('5G Home', False), ('NETGEAR42', False)]:
    check(f'address rule: {name!r} kept={want}', (w._kept_kind(name) == 'address') == want)
private = [n for n in r['data']['networks'] if n.get('ssid_h')]
check('personal SSIDs hashed, with length', len(private) == 2 and all(n['ssid_len'] > 0 for n in private))
check('same name -> same hash (mesh APs group)', len({n['ssid_h'] for n in private}) == 1)
check('each AP has a distinct bssid hash', len({n['bssid_h'] for n in r['data']['networks']}) == 5)
check('hidden network flagged', sum(n['hidden'] for n in r['data']['networks']) == 1)
check('OUI kept for a globally administered MAC, dropped for a random one',
      any(n.get('oui') == '00:11:22' for n in r['data']['networks']) and not any(n.get('oui') == '02:11:22' for n in r['data']['networks']))
check('signal and channel kept', all('rssi' in n and 'channel' in n for n in r['data']['networks']))
check('hashes stable across scans (same salt)', json.dumps(sorted(n['bssid_h'] for n in w.collect()['data']['networks'])) == json.dumps(sorted(n['bssid_h'] for n in r['data']['networks'])))
check('salt file private (0600)', oct(os.stat(salt).st_mode & 0o777) == '0o600')
print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}'); sys.exit(1 if FAILS else 0)
