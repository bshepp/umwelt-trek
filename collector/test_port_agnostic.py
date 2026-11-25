#!/usr/bin/env python3
"""
Every sensor must be found whatever USB port it is plugged into (owner, 2026-10-06).

This reads the config files next to it and fails if an ENABLED sensor addresses its device by anything
that depends on the port or on plug order: a /dev/ttyUSBn or /dev/ttyACMn or /dev/videoN node, a
/dev/serial/by-path name, an ALSA card number (hw:N), or a bare device index. Disabled sensors
that break the rule are listed as warnings, so they get fixed before anyone enables them.

Allowed: /dev/serial/by-id and /dev/v4l/by-id names, serial numbers, USB IDs with an identity
probe ('auto'), network interface names (they carry the MAC), PipeWire source names.

  venv/bin/python test_port_agnostic.py      -> ALL GOOD
"""
import glob, os, re, sys
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
BAD = [(re.compile(r'/dev/ttyUSB\d+'), 'a ttyUSB index'), (re.compile(r'/dev/ttyACM\d+'), 'a ttyACM index'),
       (re.compile(r'/dev/video\d+'), 'a /dev/video index'), (re.compile(r'by-path'), 'a by-path (per-socket) name'),
       (re.compile(r'\b(plug)?hw:\d'), 'an ALSA card number')]
INDEX_KEYS = ('device_index', 'camera_index', 'card', 'index')


def problems(name, cfg):
    out = []

    def walk(key, v):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(k, x)
        elif isinstance(v, list):
            for x in v:
                walk(key, x)
        elif isinstance(v, str):
            for rx, what in BAD:
                if rx.search(v):
                    out.append(f'{key}: {v!r} is {what}')
        elif isinstance(v, int) and not isinstance(v, bool):
            if key in INDEX_KEYS:
                out.append(f'{key}: {v} is a bare device index')
            if name == 'camera' and key == 'device':
                out.append(f'device: {v} is a /dev/video index')
    walk(None, cfg)
    return out


def main():
    fails, warns = [], []
    files = sorted(glob.glob(os.path.join(HERE, 'config*.yaml')))
    for f in files:
        cfg = yaml.safe_load(open(f)) or {}
        for name, sc in (cfg.get('sensors') or {}).items():
            if not isinstance(sc, dict):
                continue
            for p in problems(name, sc):
                (fails if sc.get('enabled') else warns).append(f'{os.path.basename(f)}: {name}: {p}')
        for p in problems('control_server', cfg.get('control_server') or {}):
            fails.append(f'{os.path.basename(f)}: control_server: {p}')
    print(f'{len(files)} configs checked')
    for w in warns:
        print('warn (sensor disabled):', w)
    for x in fails:
        print('FAIL', x)
    print('\nALL GOOD' if not fails else f'\n{len(fails)} FAILED')
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
