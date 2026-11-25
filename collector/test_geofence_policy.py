#!/usr/bin/env python3
"""
Tests for automatic work mode (geofence_policy.py).

  python3 test_geofence_policy.py            rule checks on invented tracks

Every track here is invented. The restricted place is a 100 m circle around an
invented origin (lat 10.0, lon 20.0) and each fix is placed a stated number of
metres north of it; no recorded session and no real place is used. The last
part builds a throwaway registry in a temp directory through registry/core.py,
with invented places, and checks that the policy reads its rule from there.
The live switch file is redirected to a temp path so the real one is never
touched.
"""
import logging
import math
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import geofence_policy as gp

WORK = {'lat': 10.0, 'lon': 20.0, 'radius_m': 100}        # invented origin
RULE = {'place': 'work', 'version': 2, 'geofence': WORK,
        'allowed': {'gps', 'radiation', 'spectrum', 'adsb', 'ais', 'system', 'usb_monitor'}}
LOADED = ['gps', 'wifi', 'bluetooth', 'audio_spectrum', 'flipper', 'radiation', 'system']


def at(dist_m, sats=8, mode=3, hdop=None, device='test'):
    """A GPS result dist_m north of the work geofence centre."""
    return {'data': {'lat': WORK['lat'] + dist_m / 111320, 'lon': WORK['lon'], 'mode': mode,
                     'satellites_used': sats, 'hdop': hdop, 'device': device}}


def policy(enabled=True):
    ctl = []
    p = gp.GeofencePolicy({'enabled': enabled, 'registry_db': '/nonexistent'},
                          logging.getLogger('t'), lambda ev, **f: ctl.append((ev, f)))
    p.rules = [RULE]
    return p, ctl


def main():
    tmp = tempfile.mkdtemp(prefix='policytest.', dir=os.environ.get('TMPDIR', '/tmp'))
    gp.STATE_FILE = os.path.join(tmp, 'switch')          # never touch the real switch
    fails = 0

    def check(label, cond):
        nonlocal fails
        print(f"  {'ok  ' if cond else 'FAIL'} {label}")
        fails += 0 if cond else 1

    print('invented tracks:')
    # 2026-11-16: indoors the SiRF gave "3D" fixes from 3 satellites, HDOP 4.3, 93 km away, for minutes
    p, ctl = policy()
    p.observe(at(30, sats=8), LOADED, now=0)
    for i in range(120):
        p.observe(at(93000, sats=3, mode=3, hdop=4.3, device='usb-FTDI_FT232R'), LOADED, now=6000 + 2 * i)
    check('3-satellite "3D" fixes 93 km away do not release work mode', p.active is not None)
    for i in range(120):
        p.observe(at(93000, sats=4, mode=3, hdop=2.0), LOADED, now=7000 + 2 * i)
    check('4-satellite fixes 93 km away do not release it either (far needs 5)', p.active is not None)
    for i in range(80):
        p.observe(at(400 + 3 * i, sats=0, mode=3, hdop=1.5, device='usb-u-blox_7'), LOADED, now=8000 + 2 * i)
    check('a real walk away with no used-count and a low HDOP still releases it', p.active is None)
    p, ctl = policy()
    p.observe(at(30, sats=8), LOADED, now=0)
    for i in range(80):
        p.observe(at(20000, sats=7, mode=3, hdop=1.2), LOADED, now=9000 + 2 * i)
    check('good fixes far away (7 satellites) release it: the unit really is elsewhere', p.active is None)
    # two receivers that disagree (2026-10-15): a SiRF outlier must not re-enter while the u-blox is far away
    p, ctl = policy()
    p.observe(at(600, sats=9) | {'data': {**at(600, sats=9)['data'], 'device': 'ublox'}}, LOADED, now=1000)
    sirf = at(40, sats=3, mode=3, hdop=None); sirf['data']['device'] = 'sirf'
    p.observe(sirf, LOADED, now=1002)
    check('SiRF outlier 560 m from a trusted u-blox fix does not enter', p.active is None)
    check('the ignored fix is a fix_ignored event', any(e == 'fix_ignored' for e, _ in ctl))
    p.observe(sirf, LOADED, now=1030)
    check('after the window the lone SiRF fix enters (fast enter kept)', p.active is not None)
    p, ctl = policy()
    p.observe(sirf, LOADED, now=2000)
    check('a lone receiver still enters on one fix', p.active is not None)
    for i in range(6):
        ub = at(600, sats=9); ub['data']['device'] = 'ublox'
        p.observe(ub, LOADED, now=2100 + 30 * i)
        if i == 2:
            p.observe(sirf, LOADED, now=2100 + 30 * i + 1)   # SiRF outlier inside, contradicted
    check('a contradicted inside fix does not reset the exit run', p.active is None)

    p, ctl = policy()
    t = 1000.0
    p.observe(at(400), LOADED, t); check('400 m out: not restricted', not p.blocks('wifi'))
    p.observe(at(140), LOADED, t + 10); check('140 m (inside radius + 50 m margin): restricted', p.blocks('wifi'))
    check('allowed sensors keep running (gps, radiation)', not p.blocks('gps') and not p.blocks('radiation'))
    check('entry logged as policy_enter with the paused list',
          ctl[-1][0] == 'policy_enter' and set(ctl[-1][1]['paused']) == {'wifi', 'bluetooth', 'audio_spectrum', 'flipper'})
    t += 3600    # an hour indoors with NO fixes
    check('no fixes for an hour: still restricted', p.blocks('wifi'))
    p.observe(at(400), LOADED, t); check('one fix outside: still restricted', p.blocks('wifi'))
    p.observe(at(50), LOADED, t + 5); check('a fix back inside resets the exit count', p.exit_run == [])
    for i in range(10):
        p.observe(at(400, sats=3), LOADED, t + 10 + i * 30)
    check('outside fixes on 3 satellites (no HDOP) never count toward leaving', p.blocks('wifi'))
    for i in range(4):
        p.observe(at(400), LOADED, t + 400 + i * 40)
    check('4 good outside fixes over 120 s: still restricted (needs 5)', p.blocks('wifi'))
    p.observe(at(400), LOADED, t + 400 + 4 * 40)
    check('5 good outside fixes over >=120 s: released', not p.blocks('wifi'))
    check('exit logged as policy_exit', ctl[-1][0] == 'policy_exit')
    check('first wifi result after leaving is discarded', p.discard_after_resume('wifi'))
    check('...only the first', not p.discard_after_resume('wifi'))
    check('gps was never paused, so its results are never discarded', not p.discard_after_resume('gps'))

    # the u-blox under gpsd -b reports some 3D fixes with a used-count of 0-3 (no SKY)
    for label, kw, released in [
            ('3D, 3 sats, HDOP 2.1 (u-blox under -b): counts', dict(sats=3, hdop=2.1, device='usb-u-blox_7'), True),
            ('3D, 0 sats, HDOP 4.9 (u-blox): counts', dict(sats=0, hdop=4.9, device='usb-u-blox_7'), True),
            ('3D, 3 sats, HDOP 2.1 from the SiRF: never counts', dict(sats=3, hdop=2.1, device='usb-FTDI_FT232R'), False),
            ('3D, 0 sats, HDOP 4.9 from the SiRF: never counts', dict(sats=0, hdop=4.9, device='usb-FTDI_FT232R'), False),
            ('3D, 3 sats, HDOP 8 (weak fix, u-blox): never counts', dict(sats=3, hdop=8.0, device='usb-u-blox_7'), False),
            ('2D, 3 sats, HDOP 1.0: never counts', dict(sats=3, mode=2, hdop=1.0), False),
            ('3D, 3 sats, no HDOP: never counts', dict(sats=3), False)]:
        q, _ = policy()
        q.observe(at(140, device=kw.get('device', 'test')), LOADED, 0)   # same receiver: now=0 reads as 'no time given'
        for i in range(6):
            q.observe(at(400, **kw), LOADED, 10 + i * 30)
        check(label, (not q.blocks('wifi')) == released)

    p, ctl = policy(enabled=False)
    p.observe(at(0), LOADED, 1); check('disabled in config: nothing restricted even at the centre', not p.blocks('wifi'))
    with open(gp.STATE_FILE, 'w') as f:
        f.write('on\n')
    p.tick(); p.observe(at(0), LOADED, 2)
    check('live switch ON takes effect without restart', p.blocks('wifi') and ctl[0][0] == 'policy_enabled')
    with open(gp.STATE_FILE, 'w') as f:
        f.write('off\n')
    p.tick()
    check('live switch OFF releases immediately and logs it',
          not p.blocks('wifi') and [c[0] for c in ctl][-2:] == ['policy_disabled', 'policy_exit'])
    os.remove(gp.STATE_FILE)

    print('rule read from a throwaway registry (invented places):')
    from registry import core
    db = os.path.join(tmp, 'registry.db')
    conn = core.connect(db)
    allowed = sorted(RULE['allowed'])
    with core.change(conn, 'test: invented places', author='test') as cid:
        core.add_entity(conn, cid, 'place-a', 'place', 'individual', 'place A',
                        attributes={'geofence': WORK, 'allowed_sensors': allowed})
        core.add_entity(conn, cid, 'place-b', 'place', 'individual', 'place B',
                        attributes={'geofence': {'lat': 10.5, 'lon': 20.5, 'radius_m': 80}})
    conn.close()
    ctl = []
    p = gp.GeofencePolicy({'enabled': True, 'registry_db': db}, logging.getLogger('t'),
                          lambda ev, **f: ctl.append((ev, f)))
    check('only the place with both a geofence and an allowed_sensors rule becomes a rule',
          [r['place'] for r in p.rules] == ['place-a'] and p.rules[0]['allowed'] == set(allowed))
    p.observe(at(400), LOADED, 100); check('registry rule: 400 m out, not restricted', not p.blocks('wifi'))
    p.observe(at(20), LOADED, 110)
    check('registry rule: inside place A, restricted, and the event names the place',
          p.blocks('wifi') and not p.blocks('gps') and ctl[-1][0] == 'policy_enter' and ctl[-1][1]['place'] == 'place-a')
    q, _ = policy()
    q.rules = p.rules
    q.observe({'data': {'lat': 10.5, 'lon': 20.5, 'mode': 3, 'satellites_used': 9, 'device': 'test'}}, LOADED, 1)
    check('a place with a geofence but no rule restricts nothing', not q.blocks('wifi'))
    return fails


if __name__ == '__main__':
    n = main()
    print('ALL GOOD' if n == 0 else f'{n} FAILURES')
    sys.exit(1 if n else 0)
