"""
Registry command line. Every write needs --reason, and regenerates the text dump.

  python3 -m registry list [--kind K]
  python3 -m registry show W-2
  python3 -m registry obs obs-20260926-...
  python3 -m registry history [ENTITY]
  python3 -m registry check

  python3 -m registry add-entity  --reason "..." --json '{"id":"W-3","kind":"chain-part",...}'
  python3 -m registry update      --reason "..." W-2 --json '{"status":"retired"}'
  python3 -m registry relate      --reason "..." W-1 instance_of baofeng-uv-antenna
  python3 -m registry observe     --reason "..." --json @obs.json     # {"obs":{...},"roles":[[e,role,detail],...]}
  python3 -m registry retract     --reason "..." relations 12

  python3 -m registry dump
  python3 -m registry restore --dir registry/dump --db /tmp/rebuilt.db

Author is $REGISTRY_AUTHOR (default 'claude'); the owner writes as 'owner'.
"""
import argparse
import json
import sys

from . import core
from datetime import datetime


def core_parse(x):
    return datetime.fromisoformat(x.replace('Z', '+00:00'))


def _load(s):
    if s.startswith('@'):
        with open(s[1:]) as f:
            return json.load(f)
    return json.loads(s)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='registry', description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list').add_argument('--kind')
    sub.add_parser('show').add_argument('id')
    sub.add_parser('obs').add_argument('id')
    sub.add_parser('history').add_argument('entity', nargs='?')
    sub.add_parser('check')
    sub.add_parser('dump')
    sub.add_parser('sync')
    sub.add_parser('sessions')
    sub.add_parser('visits').add_argument('--place')
    sub.add_parser('audit')
    r = sub.add_parser('restore'); r.add_argument('--dir', default=core.DUMP_DIR); r.add_argument('--db', required=True)
    for name in ('add-entity', 'update', 'relate', 'observe', 'retract'):
        s = sub.add_parser(name); s.add_argument('--reason', required=True)
        if name in ('add-entity', 'observe'):
            s.add_argument('--json', required=True)
        if name == 'update':
            s.add_argument('id'); s.add_argument('--json', required=True)
        if name == 'relate':
            s.add_argument('subject'); s.add_argument('predicate'); s.add_argument('object')
            s.add_argument('--detail'); s.add_argument('--from', dest='valid_from')
            s.add_argument('--until', dest='valid_until'); s.add_argument('--confidence')
        if name == 'retract':
            s.add_argument('table'); s.add_argument('key')
    a = ap.parse_args(argv)

    if a.cmd == 'restore':
        conn = core.restore(a.dir, a.db)
        print(f'restored into {a.db}; problems: {core.check(conn) or "none"}')
        return
    conn = core.connect()
    try:
        if a.cmd == 'list':
            q = 'SELECT entity_id, kind, scope, status, sensitivity, name FROM current_entities'
            rows = conn.execute(q + (' WHERE kind=?' if a.kind else '') + ' ORDER BY kind, entity_id',
                                (a.kind,) if a.kind else ()).fetchall()
            for r in rows:
                n = conn.execute('SELECT count(*) FROM current_roles WHERE entity_id=?', (r['entity_id'],)).fetchone()[0]
                flag = ' [private]' if r['sensitivity'] == 'private' else ''
                print(f"{r['entity_id']:28} {r['kind']:13} {r['scope']:11} {n:3} obs  {r['status'] or '':24}{flag} {r['name'][:60]}")
            print(f'{len(rows)} entities')
        elif a.cmd == 'show':
            e, rout, rin, obs, sigs = core.show(conn, a.id)
            print(f"{e['entity_id']}  v{e['version']}  [{e['kind']} / {e['scope']}]"
                  + ('  PRIVATE' if e['sensitivity'] == 'private' else ''))
            print(f"  {e['name']}")
            for k in ('description', 'identity_basis', 'status'):
                if e[k]:
                    print(f'  {k}: {e[k]}')
            attrs = json.loads(e['attributes'])
            if attrs:
                print('  attributes: ' + json.dumps(attrs, ensure_ascii=False)[:600])
            def when(r):
                w = ''
                if r['valid_from'] or r['valid_until']:
                    w = f"  {r['valid_from'] or '?'} .. {r['valid_until'] or 'now'}"
                if r['confidence']:
                    w += f"  ({r['confidence']})"
                return w
            for r in rout:
                print(f"  -> {r['predicate']} {r['object']}" + (f" [{r['detail']}]" if r['detail'] else '') + when(r))
            for r in rin:
                print(f"  <- {r['subject']} {r['predicate']}" + (f" [{r['detail']}]" if r['detail'] else '') + when(r))
            for s in sigs:
                print(f"  signature {s['id']} ({s['sensor']}, {s['confidence']})")
            for o in obs:
                t = o['started'] or o['when_text'] or ''
                mark = f"  (corrected by {o['corrected_by']})" if o['corrected_by'] else ''
                mark += f"  (corrects {o['corrects']})" if o['corrects'] else ''
                print(f"  obs {o['id']}  as {o['role']}  {t}{mark}")
            for q in json.loads(e['open_questions']):
                print(f'  ? {q}')
        elif a.cmd == 'obs':
            o, roles = core.observation(conn, a.id)
            print(json.dumps({k: (json.loads(v) if k in core.JSON_COLS and isinstance(v, str) else v)
                              for k, v in o.items()}, indent=1, ensure_ascii=False))
            for r in roles:
                print(f"  {r['role']:11} {r['entity_id']}" + (f"  [{r['detail']}]" if r['detail'] else ''))
        elif a.cmd == 'history':
            for c, items in core.history(conn, a.entity):
                print(f"{c['at']}  #{c['id']}  {c['author']}: {c['reason']}")
                for i in items:
                    print(f'    {i}')
        elif a.cmd == 'check':
            p = core.check(conn)
            print('\n'.join(p) if p else 'ok - no problems')
            sys.exit(1 if p else 0)
        elif a.cmd == 'sync':
            from . import sessions
            r = sessions.sync(conn)
            print(f"registered {r['registered']}, already {r['already']}, no data {r['no_data']}, "
                  f"running (skipped until finished): {r['running_skipped'] or 'none'}; "
                  f"no timestamps (skipped): {r['no_timestamps'] or 'none'}")
        elif a.cmd == 'sessions':
            for r in conn.execute('SELECT s.*, (SELECT count(*) FROM place_visits v WHERE v.session_id=s.id) nv,'
                                  ' (SELECT count(*) FROM markers m WHERE m.session_id=s.id) nm FROM sessions s ORDER BY started'):
                print(f"{r['id']:34} {r['started'][:16]} -> {(r['ended'] or '')[11:16]}  {r['end_state']:13} "
                      f"{r['events']:6} ev  visits {r['nv']:2}  markers {r['nm']:2}  {r['config'] or ''}")
        elif a.cmd == 'visits':
            q = ('SELECT v.*, e.sensitivity FROM place_visits v JOIN current_entities e ON e.entity_id=v.place_id'
                 + (' WHERE v.place_id=?' if a.place else '') + ' ORDER BY v.entered')
            for r in conn.execute(q, (a.place,) if a.place else ()):
                mins = (core_parse(r['left_at']) - core_parse(r['entered'])).total_seconds() / 60
                print(f"{r['place_id']:22} {r['entered'][:16]} {mins:6.1f} min  {r['fixes']:5} fixes  "
                      f"{r['receiver_id']:13} {r['session_id']}" + ('  [private]' if r['sensitivity'] == 'private' else ''))
        elif a.cmd == 'audit':
            from . import sessions
            for r in sessions.audit(conn):
                warn = f"  !! outside the {r['place']} rule: {r['outside_rule']}" if r['outside_rule'] else ''
                print(f"{r['place']:6} {r['kind']:8} {r['entered'][:16]} {r['minutes']:6.1f} min  {r['session']:28} "
                      f"via {r['receiver']:13} recording: {','.join(r['sensors_during'])}{warn}")
        elif a.cmd == 'dump':
            core.dump(conn); print(f'dumped to {core.DUMP_DIR}')
        else:
            with core.change(conn, a.reason) as cid:
                if a.cmd == 'add-entity':
                    d = _load(a.json); core.add_entity(conn, cid, **d)
                elif a.cmd == 'update':
                    core.update_entity(conn, cid, a.id, **_load(a.json))
                elif a.cmd == 'relate':
                    core.relate(conn, cid, a.subject, a.predicate, a.object, a.detail,
                                a.valid_from, a.valid_until, a.confidence)
                elif a.cmd == 'observe':
                    d = _load(a.json); core.observe(conn, cid, d['obs'], [tuple(x) for x in d['roles']])
                elif a.cmd == 'retract':
                    core.retract(conn, cid, a.table, a.key)
            core.dump(conn)
            print(f'ok (change #{cid}); dump updated')
    except core.RegistryError as e:
        sys.exit(f'refused: {e}')
    except Exception as e:
        if 'constraint' in str(e).lower() or 'append-only' in str(e) or 'FOREIGN KEY' in str(e):
            sys.exit(f'refused by the database: {e}')
        raise


if __name__ == '__main__':
    main()
