#!/usr/bin/env python3
"""
Read the event stream a session writes.

One record per measurement, not per collection cycle. Each carries its own
`started`, `duration_s` and `seq`, so a 25 s Bluetooth scan and an
instantaneous GPS fix are no longer forced to share a timestamp neither of them
owns. See `docs/DEVELOPMENT_PLAN.md` section 0.

Anything that reads session data should import this rather than parsing JSONL
itself, so the meaning of a record lives in one place.

  from analysis.events import read, by_sensor, window

  evs = list(read('~/data/SESSION_NAME'))
  gps = by_sensor(evs, 'gps')                     # every receiver's own events
  sirf = by_sensor(evs, 'gps', instance='FT232R') # just one instrument
"""
import glob
import json
import os
from datetime import datetime, timezone

CONTROL = '_control'

# Sessions before 2026-09-24 wrote one wide row per collection cycle, with each
# sensor's payload under its own top-level key. They are translated on read so
# old walks stay analysable — but the translation is lossy in one way that
# matters: a wide row has a single `timestamp` for the whole cycle, so a 25 s
# Bluetooth scan and an instantaneous GPS fix share a time neither of them owns.
# That is the defect the event stream exists to fix. Translated events carry
# `format: 'v1'` so analysis can say so.
_V1_META = {'timestamp', 'timestamp_unix', 'session', 'seq', 'collection_number',
            'errors', 'metadata'}


def _is_v1(rec):
    """A v1 wide row: no `sensor` key, but sensor payloads at the top level."""
    return ('sensor' not in rec and 'data' not in rec
            and any(k not in _V1_META and isinstance(rec.get(k), dict) for k in rec))


def _expand_v1(rec):
    """One wide row -> one synthetic event per sensor present in it."""
    out = []
    for k, v in rec.items():
        if k in _V1_META or not isinstance(v, dict):
            continue
        out.append({
            'timestamp': rec.get('timestamp'),
            'timestamp_unix': rec.get('timestamp_unix'),
            'started': rec.get('timestamp'),   # v1 recorded no start time
            'duration_s': None,
            'session': rec.get('session'),
            'seq': rec.get('seq') or rec.get('collection_number'),
            'sensor': k,
            'valid': v.get('valid', True),
            'data': v,
            'metadata': {},
            'errors': [],
            'format': 'v1',
        })
    return out


def _paths(session):
    session = os.path.expanduser(session)
    if os.path.isfile(session):
        return [session]
    hits = sorted(glob.glob(os.path.join(session, '**', 'data_*.jsonl'), recursive=True))
    if not hits:
        raise SystemExit(f'{session}: no data_*.jsonl found')
    return hits


def read(session, sensor=None):
    """Yield events, ordered by when each measurement *started*.

    Ordering matters and is not the file order: a long scan that began earlier
    can be written after a later short one, because events are appended as they
    complete.
    """
    out = []
    for p in _paths(session):
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                for e in (_expand_v1(e) if _is_v1(e) else [e]):
                    if sensor and e.get('sensor') != sensor:
                        continue
                    out.append(e)
    out.sort(key=lambda e: (e.get('started') or e.get('timestamp') or '', e.get('seq') or 0))
    return out


def is_v1(events):
    """True if any event came from a pre-2026-09-24 wide-row session."""
    return any(e.get('format') == 'v1' for e in events)


def by_sensor(events, sensor, instance=None):
    """Events from one sensor, optionally one instrument of it.

    `instance` matches as a substring, so a receiver can be selected by a
    recognisable fragment of its device path rather than the whole thing.
    """
    out = [e for e in events if e.get('sensor') == sensor]
    if instance is not None:
        out = [e for e in out if instance in (e.get('instance') or '')]
    return out


def instances(events, sensor):
    """Distinct instrument identifiers seen for a sensor."""
    return sorted({e.get('instance') for e in by_sensor(events, sensor)
                   if e.get('instance')})


def controls(events):
    """Collection-state changes: session start/stop, quarantine, enable/disable.

    A gap in a sensor's events is ambiguous on its own — it could be a silent
    instrument or a disabled one. These records are what disambiguates it.
    """
    return [e for e in events if e.get('sensor') == CONTROL]


def ts(event):
    """Event time as a UTC datetime. Uses `started` where present."""
    raw = event.get('started') or event.get('timestamp')
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(timezone.utc)
    except ValueError:
        return None


def window(events, seconds):
    """Group events into fixed time bins -> [(bin_start_iso, [events])].

    Cross-referencing sensors is a deliberate analysis step now, done at a
    stated resolution, instead of an accident of how rows happened to be
    written. An event is assigned to the bin its measurement *started* in.
    """
    bins = {}
    for e in events:
        t = ts(e)
        if t is None:
            continue
        key = int(t.timestamp() // seconds)
        bins.setdefault(key, []).append(e)
    return [(datetime.fromtimestamp(k * seconds, timezone.utc)
             .replace(tzinfo=None).isoformat() + 'Z', v)
            for k, v in sorted(bins.items())]


def summarise(session):
    """Human-readable overview of a session."""
    evs = read(session)
    if not evs:
        return 'no events'
    counts, dur = {}, {}
    for e in evs:
        s = e.get('sensor')
        counts[s] = counts.get(s, 0) + 1
        d = e.get('duration_s')
        if isinstance(d, (int, float)):
            dur.setdefault(s, []).append(d)
    span = [e for e in evs if e.get('started') or e.get('timestamp')]
    a = (span[0].get('started') or span[0].get('timestamp') or '?')[11:19]
    b = (span[-1].get('timestamp') or span[-1].get('started') or '?')[11:19]
    lines = [f'{len(evs)} events, {a} to {b} UTC']
    for s in sorted(counts, key=lambda k: -counts[k]):
        d = dur.get(s) or []
        mean = f"  mean {sum(d)/len(d):.2f}s" if d else ''
        insts = instances(evs, s)
        tag = f"  [{len(insts)} instruments]" if len(insts) > 1 else ''
        lines.append(f'  {s:16} {counts[s]:5}{mean}{tag}')
    for c in controls(evs):
        lines.append(f"  control {c.get('timestamp','')[11:19]}  {c.get('data')}")
    return '\n'.join(lines)


if __name__ == '__main__':
    import sys
    if len(sys.argv) < 2:
        sys.exit(__doc__.strip().splitlines()[0])
    print(summarise(sys.argv[1]))
