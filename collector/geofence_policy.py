#!/usr/bin/env python3
"""
Automatic work mode: pause restricted sensors inside a geofenced place.

The collector hands every GPS result to GeofencePolicy.observe(). When a fix
lands inside a place that carries an `allowed_sensors` rule in the registry
(today: `work`), every sensor not on that list is paused until we have clearly
left. The rule and the geofence are read from the registry, so the policy and
`registry audit` check the same thing.

Design, privacy first:
  - ENTER fast: one fix inside the fence plus `enter_margin_m` pauses sensors,
    so the approach to the building is caught. A false entry only pauses sensors.
  - EXIT slowly: `exit_fixes` fixes outside the fence plus both margins, over at
    least `exit_seconds`, with no inside fix in between. NO FIXES NEVER COUNTS AS
    LEAVING - GPS going quiet indoors keeps work mode on. An outside fix counts
    only if it is trustworthy: >= 4 satellites used; or, from the u-blox only (under
    gpsd -b it gets no SKY and reports a used-count of 0-3 on some good fixes), a 3D
    fix with HDOP <= `exit_max_hdop`. Any other receiver's fix from fewer than 4
    satellites never counts, and a fix more than `exit_far_m` from the fence needs
    `exit_far_min_sats` satellites (2026-11-16: false release on SiRF
    3-satellite fixes 93 km away; three paused sensors recorded for 1 h 57 min).
  - TWO RECEIVERS THAT DISAGREE (added 2026-10-15): a fix is ignored when another
    receiver's trusted fix from the last `disagree_window_s` seconds puts the unit
    more than `disagree_m` away from it and that other fix is at least as good
    (trusted, with no fewer satellites used). The SiRF's 3-5 satellite outliers
    once re-entered a fence from another place several hundred metres away while the
    u-blox sat 11 m from that place's centre, and sensors were paused for nothing.
    With one receiver nothing changes: a lone fix still enters fast. Each ignored
    fix is a `fix_ignored` control event (at most one a minute per receiver).
  - Nothing measured across the boundary is written: a blocked sensor's result
    is discarded, and each resumed sensor's first result after exit is discarded
    too (plugins that buffer in the background, like the Flipper, would otherwise
    flush what they heard inside).
  - Every transition is a `_control` event in the session.

On/off:
  - config `geofence_policy.enabled` sets the default;
  - `python3 geofence_policy.py on|off` overrides it live, no restart
    (a one-word state file, re-read every collection pass);
  - `python3 geofence_policy.py status` shows the switch, the rules, and the
    running collector's latest policy events.
"""
import json
import math
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get('GEOFENCE_POLICY_STATE', os.path.expanduser('~/.config/data_logger/geofence_policy'))
DEFAULTS = {'enabled': False, 'registry_db': 'registry/registry.db', 'enter_margin_m': 50,
            'exit_hysteresis_m': 50, 'exit_fixes': 5, 'exit_seconds': 120, 'exit_max_hdop': 5.0,
            'disagree_m': 200, 'disagree_window_s': 15,
            'exit_far_m': 5000, 'exit_far_min_sats': 5}


def distance_m(lat, lon, g):
    dy = (lat - g['lat']) * 111320
    dx = (lon - g['lon']) * 111320 * math.cos(math.radians(g['lat']))
    return math.hypot(dx, dy)


def trusted_fix(d, max_hdop, hdop_devices=('u-blox',)):
    """Good enough to count toward leaving: >= 4 satellites used. For a receiver whose used-count cannot be
    relied on (the u-blox under gpsd -b, which gets no SKY and reports 0-3 on some good fixes), a 3D fix with a
    low HDOP also counts. For every other receiver a count below 4 is never trusted, whatever its mode and HDOP
    (2026-11-16: the SiRF, indoors, gave 89 "3D" fixes from 3 satellites with HDOP 4.3, all about
    93 km away, and work mode was released)."""
    if (d.get('satellites_used') or 0) >= 4:
        return True
    if not any(k in str(d.get('device') or '') for k in hdop_devices):
        return False
    hdop = d.get('hdop')
    return (d.get('mode') or 0) >= 3 and hdop is not None and hdop <= max_hdop


def load_rules(db_path):
    """Places with both a geofence and an allowed_sensors rule, from the registry (read-only)."""
    path = db_path if os.path.isabs(db_path) else os.path.join(HERE, db_path)
    if not os.path.exists(path):
        return [], f'registry not found at {path}'
    try:
        con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        rows = con.execute("SELECT entity_id, version, attributes FROM current_entities WHERE kind='place'").fetchall()
        con.close()
    except sqlite3.Error as e:
        return [], f'registry unreadable: {e}'
    rules = []
    for pid, ver, attrs in rows:
        a = json.loads(attrs)
        if a.get('geofence') and a.get('allowed_sensors'):
            rules.append({'place': pid, 'version': ver, 'geofence': a['geofence'],
                          'allowed': set(a['allowed_sensors'])})
    return rules, None


def switch_state():
    """'on', 'off', or None if the live switch has never been set."""
    try:
        with open(STATE_FILE) as f:
            v = f.read().strip().lower()
        return v if v in ('on', 'off') else None
    except OSError:
        return None


MANUAL_FILE = os.path.expanduser('~/.config/data_logger/manual_restrict')
MANUAL_ALLOWED = ('gps', 'radiation', 'spectrum', 'adsb', 'ais', 'system', 'usb_monitor', 'imu')   # imu: the unit's own motion, nothing about anyone (owner, 2026-10-19)


def manual_state():
    """The persisted manual restriction: {'since': iso, 'source': str} or None."""
    try:
        with open(MANUAL_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


class GeofencePolicy:
    """...and a MANUAL restriction (2026-10-03): the owner can restrict collection by hand (the watch's "restricted"
    button, e.g. near a protest). It pauses every sensor outside `manual_allowed`, exactly like a place does, but it
    is independent of the geofence switch (it applies even when the geofence policy is disabled), it persists in
    MANUAL_FILE across collector restarts, and releasing it never loosens a geofence that is active at the time."""

    def __init__(self, cfg, logger, control):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.log = logger
        self.control = control           # collector._control(event, **fields)
        self.rules, err = load_rules(self.cfg['registry_db'])
        if err:
            self.log.warning(f'geofence policy: {err}')
        self.active = None               # the rule we are inside, or None
        self.entered_at = None
        self.exit_run = []               # timestamps of consecutive outside fixes
        self.flush = set()               # sensors whose next result is discarded
        self.paused = set()              # what _enter paused, so _leave resumes exactly that
        self._switch = switch_state()
        self.enabled = self._resolve_enabled()
        self.manual_allowed = set(self.cfg.get('manual_allowed') or MANUAL_ALLOWED)
        self.last_fix = {}               # device -> (time, lat, lon, trusted, sats) for the disagreement check
        self._ignored_at = {}            # device -> time of the last fix_ignored event
        self.manual = manual_state()         # restricted by hand since before this start?

    def _resolve_enabled(self):
        return {'on': True, 'off': False}.get(self._switch, bool(self.cfg['enabled']))

    def start(self):
        self.control('policy_armed' if self.enabled else 'policy_disarmed',
                     places=[r['place'] for r in self.rules],
                     source='switch file' if self._switch else 'config',
                     rules_loaded=len(self.rules))
        if self.manual:
            self.control('policy_manual_active', since=self.manual.get('since'), source=self.manual.get('source'),
                         allowed=sorted(self.manual_allowed), note='restored from the state file at start')

    def tick(self):
        """Re-read the live switch; called once per collection pass."""
        s = switch_state()
        if s == self._switch:
            return
        self._switch = s
        was, self.enabled = self.enabled, self._resolve_enabled()
        if was == self.enabled:
            return
        self.control('policy_enabled' if self.enabled else 'policy_disabled', source='switch file')
        if not self.enabled and self.active:
            self._leave(time.time(), reason='policy disabled')

    def blocks(self, sensor):
        if self.manual and sensor not in self.manual_allowed:
            return True
        return bool(self.enabled and self.active and sensor not in self.active['allowed'])

    def manual_restrict(self, on, sensors_loaded, source='watch', now=None):
        """Turn the manual restriction on or off. Returns True if the state changed."""
        now = now or time.time()
        if on:
            if self.manual:
                return False
            self.manual = {'since': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)), 'source': source}
            os.makedirs(os.path.dirname(MANUAL_FILE), exist_ok=True)
            with open(MANUAL_FILE, 'w') as f:
                json.dump(self.manual, f)
            paused = sorted(s for s in sensors_loaded if s not in self.manual_allowed)
            self.flush -= set(paused)
            self.log.warning(f'manual restriction ON ({source}) - pausing {paused}')
            self.control('policy_manual_enter', source=source, paused=paused, allowed=sorted(self.manual_allowed))
            return True
        if not self.manual:
            return False
        since = self.manual.get('since')
        self.manual = None
        try:
            os.remove(MANUAL_FILE)
        except OSError:
            pass
        # what resumes now: everything the manual rule paused, except what an active place still blocks
        resumed = sorted(s for s in sensors_loaded if s not in self.manual_allowed and not self.blocks(s))
        self.flush |= set(resumed)               # first result after resuming may hold data buffered while restricted
        self.log.warning(f'manual restriction OFF ({source}) - resuming {resumed}')
        self.control('policy_manual_exit', source=source, resumed=resumed, since=since,
                     still_in_place=self.active['place'] if (self.enabled and self.active) else None)
        return True

    def discard_after_resume(self, sensor):
        """True (once) for a sensor's first result after leaving a restricted place."""
        if sensor in self.flush:
            self.flush.discard(sensor)
            return True
        return False

    def observe(self, results, sensors_loaded, now=None):
        """Feed the GPS plugin's results (a dict or a list, one per receiver)."""
        if not self.enabled or not self.rules:
            return
        now = now or time.time()
        for r in (results if isinstance(results, list) else [results]):
            d = (r or {}).get('data') or {}
            lat, lon = d.get('lat'), d.get('lon')
            if lat is None or lon is None or (d.get('mode') or 0) < 2:
                continue
            device = d.get('device') or r.get('instance') or '?'
            trusted, sats = trusted_fix(d, self.cfg['exit_max_hdop']), d.get('satellites_used') or 0
            if self._contradicted(device, lat, lon, trusted, sats, now):
                continue
            self.last_fix[device] = (now, lat, lon, trusted, sats)
            if self.active is None:
                for rule in self.rules:
                    dist = distance_m(lat, lon, rule['geofence'])
                    if dist <= rule['geofence']['radius_m'] + self.cfg['enter_margin_m']:
                        self._enter(rule, now, sensors_loaded, dist, d.get('device'))
                        break
            else:
                g = self.active['geofence']
                dist = distance_m(lat, lon, g)
                if dist <= g['radius_m'] + self.cfg['enter_margin_m'] + self.cfg['exit_hysteresis_m']:
                    self.exit_run = []           # any fix back inside resets the exit count
                elif trusted_fix(d, self.cfg['exit_max_hdop']) and (
                        dist <= self.cfg['exit_far_m'] or sats >= self.cfg['exit_far_min_sats']):
                    # a fix far from the fence counts only with a solid satellite count: nobody leaves a
                    # building by appearing 90 km away, and that is what a bad indoor solution looks like
                    self.exit_run.append(now)
                    if (len(self.exit_run) >= self.cfg['exit_fixes']
                            and now - self.exit_run[0] >= self.cfg['exit_seconds']):
                        self._leave(now, reason=f'{len(self.exit_run)} fixes outside over '
                                                f'{now - self.exit_run[0]:.0f} s', dist=dist)

    def _contradicted(self, device, lat, lon, trusted, sats, now):
        """True when another receiver's recent trusted fix is far from this one and at least as good."""
        for other, (t, olat, olon, otrusted, osats) in self.last_fix.items():
            if other == device or not otrusted or now - t > self.cfg['disagree_window_s']:
                continue
            gap = distance_m(lat, lon, {'lat': olat, 'lon': olon})
            if gap > self.cfg['disagree_m'] and (not trusted or osats >= sats):
                if now - self._ignored_at.get(device, 0) >= 60:
                    self._ignored_at[device] = now
                    self.log.info(f'geofence policy: ignoring {device} fix {gap:.0f} m from {other}')
                    self.control('fix_ignored', receiver=device, other=other, gap_m=round(gap),
                                 satellites_used=sats, trusted=trusted)
                return True
        return False

    def _enter(self, rule, now, sensors_loaded, dist, device):
        self.active, self.entered_at, self.exit_run = rule, now, []
        paused = sorted(s for s in sensors_loaded if s not in rule['allowed'])
        self.paused = set(paused)
        self.flush -= self.paused
        self.log.warning(f"geofence policy: entered {rule['place']} - pausing {paused}")
        self.control('policy_enter', place=rule['place'], place_version=rule['version'],
                     paused=paused, distance_m=round(dist), receiver=device)

    def _leave(self, now, reason, dist=None):
        rule, dwell = self.active, now - (self.entered_at or now)
        resumed = sorted(self.paused)
        self.flush |= self.paused
        self.paused = set()
        self.active, self.entered_at, self.exit_run = None, None, []
        self.log.warning(f"geofence policy: left {rule['place']} ({reason}) - resuming {resumed}")
        self.control('policy_exit', place=rule['place'], resumed=resumed, reason=reason,
                     dwell_s=round(dwell), distance_m=None if dist is None else round(dist))


def _status():
    s = switch_state()
    print(f"live switch: {s or 'not set (config default applies)'}   ({STATE_FILE})")
    rules, err = load_rules(DEFAULTS['registry_db'])
    if err:
        print(' ', err)
    for r in rules:
        g = r['geofence']
        print(f"  rule: {r['place']} (v{r['version']}) radius {g['radius_m']} m "
              f"-> allowed: {', '.join(sorted(r['allowed']))}")
    # latest policy events from any running collector
    import glob, subprocess
    out = subprocess.run(['ps', '-eo', 'args'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if ('collector_v2' in line or 'collector_v3' in line) and ' -o ' in line:
            d = line.split(' -o ')[1].split()[0]
            evs = []
            for p in glob.glob(os.path.join(os.path.expanduser(d), '**', 'data_*.jsonl'), recursive=True):
                for l in open(p):
                    if '"policy_' in l:
                        e = json.loads(l); evs.append((e.get('timestamp', ''), e.get('data', {})))
            print(f"  running collector: {d}")
            for t, dd in sorted(evs, key=lambda x: x[0])[-5:]:
                print(f"    {t[:19]}  {dd.get('event')}  {dd.get('place', '')}  "
                      f"{dd.get('paused') or dd.get('resumed') or ''}")
            if not evs:
                print('    no policy events yet (started before the policy existed, or not armed)')


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if cmd in ('on', 'off'):
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, 'w') as f:
            f.write(cmd + '\n')
        print(f'geofence policy switched {cmd.upper()} - running collectors pick this up on their next pass')
    elif cmd == 'status':
        _status()
    else:
        sys.exit('usage: geofence_policy.py on | off | status')
