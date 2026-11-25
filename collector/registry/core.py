"""
The registry: what we know about things, stored once. See docs/ENTITY_MODEL.md.

SQLite is the source of truth, and it is append-only: facts are never updated
or deleted. A new entity version, a retraction, or a correcting observation is
always a new row, written inside a `changes` entry that records when, by whom,
and why. The schema's triggers refuse UPDATE and DELETE, so this holds for every
writer, not only for this module.

A deterministic text dump (registry/dump/*.jsonl) is regenerated after every
write and committed to git. It gives readable diffs and is the backup: the
database can be rebuilt from it with `restore`.
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get('REGISTRY_DB', os.path.join(HERE, 'registry.db'))
DUMP_DIR = os.path.join(HERE, 'dump')
SCHEMA = os.path.join(HERE, 'schema.sql')

# Tables in dependency order, with the columns that order a dump deterministically.
TABLES = [
    ('changes', 'id'),
    ('entities', 'id'),
    ('entity_versions', 'entity_id, version'),
    ('relations', 'id'),
    ('observations', 'id'),
    ('observation_roles', 'observation_id, entity_id, role'),
    ('signatures', 'id'),
    ('sessions', 'id'),
    ('session_instruments', 'session_id, entity_id, sensor'),
    ('visit_checks', 'session_id, place_id, place_version'),
    ('place_visits', 'id'),
    ('markers', 'id'),
    ('retractions', 'id'),
]
JSON_COLS = {'attributes', 'open_questions', 'data', 'conditions', 'result', 'feature', 'evidence', 'sensors'}
VERSION_FIELDS = ['kind', 'scope', 'name', 'description', 'identity_basis', 'status',
                  'sensitivity', 'attributes', 'open_questions']


class RegistryError(Exception):
    pass


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    with open(SCHEMA) as f:
        conn.executescript(f.read())
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _j(v, default):
    if v is None:
        v = default
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)


@contextmanager
def change(conn, reason, author=None, at=None):
    """Open one ledger entry. Everything written inside it cites it."""
    author = author or os.environ.get('REGISTRY_AUTHOR', 'claude')
    try:
        conn.execute('BEGIN')
        cur = conn.execute('INSERT INTO changes(at, author, reason) VALUES (?,?,?)',
                           (at or now(), author, reason))
        yield cur.lastrowid
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


# ---------- writes ----------

def add_entity(conn, cid, id, kind, scope, name, **f):
    if conn.execute('SELECT 1 FROM entities WHERE id=?', (id,)).fetchone():
        raise RegistryError(f"entity '{id}' already exists - use update_entity")
    conn.execute('INSERT INTO entities(id, created_by) VALUES (?,?)', (id, cid))
    _insert_version(conn, cid, id, 1, dict(kind=kind, scope=scope, name=name, **f))


def update_entity(conn, cid, id, **changes):
    cur = current_entity(conn, id)
    if not cur:
        raise RegistryError(f"no entity '{id}'")
    fields = {k: cur[k] for k in VERSION_FIELDS}
    unknown = set(changes) - set(VERSION_FIELDS)
    if unknown:
        raise RegistryError(f'unknown fields: {sorted(unknown)}')
    fields.update(changes)
    _insert_version(conn, cid, id, cur['version'] + 1, fields)


def _insert_version(conn, cid, id, version, f):
    conn.execute(
        'INSERT INTO entity_versions(entity_id, version, change_id, kind, scope, name, description,'
        ' identity_basis, status, sensitivity, attributes, open_questions)'
        ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (id, version, cid, f['kind'], f['scope'], f['name'], f.get('description'),
         f.get('identity_basis'), f.get('status'), f.get('sensitivity') or 'normal',
         _j(f.get('attributes'), {}), _j(f.get('open_questions'), [])))


def relate(conn, cid, subject, predicate, object, detail=None, valid_from=None,
           valid_until=None, confidence=None):
    conn.execute('INSERT INTO relations(change_id, subject, predicate, object, detail,'
                 ' valid_from, valid_until, confidence) VALUES (?,?,?,?,?,?,?,?)',
                 (cid, subject, predicate, object, detail, valid_from, valid_until, confidence))


def observe(conn, cid, obs, roles):
    """obs: dict of observation columns. roles: [(entity_id, role, detail), ...].
    An observation must have at least one subject."""
    if not any(r[1] == 'subject' for r in roles):
        raise RegistryError(f"observation {obs.get('id')} has no subject")
    cols = ['id', 'started', 'ended', 'tz', 'when_text', 'session', 'data', 'method',
            'reproducible', 'conditions', 'result', 'notes', 'corrects']
    vals = []
    for c in cols:
        v = obs.get(c)
        if c in JSON_COLS:
            v = _j(v, [] if c == 'data' else {})
        if c == 'reproducible' and v is not None:
            v = 1 if v else 0
        vals.append(v)
    conn.execute(f'INSERT INTO observations(change_id, {",".join(cols)})'
                 f' VALUES (?,{",".join("?" * len(cols))})', [cid] + vals)
    for ent, role, detail in roles:
        conn.execute('INSERT INTO observation_roles(observation_id, entity_id, role, detail, change_id)'
                     ' VALUES (?,?,?,?,?)', (obs['id'], ent, role, detail, cid))


def add_role(conn, cid, observation_id, entity_id, role, detail=None):
    """Add a participant to an existing observation (e.g. the calibration used,
    recorded after the fact). Adding is allowed; changing or removing is a retraction."""
    conn.execute('INSERT INTO observation_roles(observation_id, entity_id, role, detail, change_id)'
                 ' VALUES (?,?,?,?,?)', (observation_id, entity_id, role, detail, cid))


def add_signature(conn, cid, id, entity_id, sensor, feature=None, confidence=None, evidence=None):
    conn.execute('INSERT INTO signatures(id, change_id, entity_id, sensor, feature, confidence, evidence)'
                 ' VALUES (?,?,?,?,?,?,?)',
                 (id, cid, entity_id, sensor, _j(feature, {}), confidence, _j(evidence, [])))


def retract(conn, cid, table, key):
    key = str(key)
    checks = {
        'relations': ('SELECT 1 FROM relations WHERE id=?', (key,)),
        'observations': ('SELECT 1 FROM observations WHERE id=?', (key,)),
        'signatures': ('SELECT 1 FROM signatures WHERE id=?', (key,)),
        'entities': ('SELECT 1 FROM entities WHERE id=?', (key,)),
        'observation_roles': ("SELECT 1 FROM observation_roles WHERE observation_id||'|'||entity_id||'|'||role=?", (key,)),
        'sessions': ('SELECT 1 FROM sessions WHERE id=?', (key,)),
        'place_visits': ('SELECT 1 FROM place_visits WHERE id=?', (key,)),
        'markers': ('SELECT 1 FROM markers WHERE id=?', (key,)),
    }
    if table not in checks:
        raise RegistryError(f'cannot retract from {table}')
    if not conn.execute(*checks[table]).fetchone():
        raise RegistryError(f'nothing to retract: {table} {key}')
    conn.execute('INSERT INTO retractions(change_id, target_table, target_key) VALUES (?,?,?)',
                 (cid, table, key))


# ---------- reads ----------

def current_entity(conn, id):
    r = conn.execute('SELECT * FROM current_entities WHERE entity_id=?', (id,)).fetchone()
    return dict(r) if r else None


def show(conn, id):
    e = current_entity(conn, id)
    if not e:
        raise RegistryError(f"no current entity '{id}'")
    rel_out = [dict(r) for r in conn.execute(
        'SELECT * FROM current_relations WHERE subject=? ORDER BY predicate, object', (id,))]
    rel_in = [dict(r) for r in conn.execute(
        'SELECT * FROM current_relations WHERE object=? ORDER BY predicate, subject', (id,))]
    obs = [dict(r) for r in conn.execute(
        'SELECT o.id, o.started, o.when_text, o.corrects, o.corrected_by, r.role, r.detail'
        ' FROM current_roles r JOIN current_observations o ON o.id=r.observation_id'
        ' WHERE r.entity_id=? ORDER BY ifnull(o.started, o.id), o.id', (id,))]
    sigs = [dict(r) for r in conn.execute('SELECT id, sensor, confidence FROM signatures WHERE entity_id=?', (id,))]
    return e, rel_out, rel_in, obs, sigs


def observation(conn, oid):
    o = conn.execute('SELECT * FROM current_observations WHERE id=?', (oid,)).fetchone()
    if not o:
        raise RegistryError(f"no observation '{oid}'")
    roles = [dict(r) for r in conn.execute(
        'SELECT entity_id, role, detail FROM current_roles WHERE observation_id=? ORDER BY role, entity_id', (oid,))]
    return dict(o), roles


def history(conn, entity=None):
    """Every change, newest last, with what it wrote. Optionally only changes touching one entity."""
    out = []
    for c in conn.execute('SELECT * FROM changes ORDER BY id'):
        c = dict(c); items = []
        for v in conn.execute('SELECT * FROM entity_versions WHERE change_id=?', (c['id'],)):
            v = dict(v)
            if entity and v['entity_id'] != entity:
                continue
            prev = conn.execute('SELECT * FROM entity_versions WHERE entity_id=? AND version=?',
                                (v['entity_id'], v['version'] - 1)).fetchone()
            if prev is None:
                items.append(f"+ entity {v['entity_id']} ({v['kind']}, {v['scope']}): {v['name']}")
            else:
                diffs = [f"{k}: {prev[k]!r} -> {v[k]!r}" for k in VERSION_FIELDS if prev[k] != v[k]]
                items.append(f"~ entity {v['entity_id']} v{v['version']}: " + '; '.join(diffs))
        for r in conn.execute('SELECT * FROM relations WHERE change_id=?', (c['id'],)):
            if entity and entity not in (r['subject'], r['object']):
                continue
            items.append(f"+ relation {r['subject']} {r['predicate']} {r['object']}"
                         + (f" [{r['detail']}]" if r['detail'] else ''))
        for o in conn.execute('SELECT * FROM observations WHERE change_id=?', (c['id'],)):
            roles = [dict(r) for r in conn.execute('SELECT entity_id, role FROM observation_roles WHERE observation_id=?', (o['id'],))]
            if entity and entity not in [r['entity_id'] for r in roles]:
                continue
            tag = f" CORRECTS {o['corrects']}" if o['corrects'] else ''
            items.append(f"+ observation {o['id']}{tag}: " + ', '.join(f"{r['role']}={r['entity_id']}" for r in roles))
        for s in conn.execute('SELECT * FROM signatures WHERE change_id=?', (c['id'],)):
            if entity and s['entity_id'] != entity:
                continue
            items.append(f"+ signature {s['id']} of {s['entity_id']} in {s['sensor']}")
        for x in conn.execute('SELECT * FROM retractions WHERE change_id=?', (c['id'],)):
            if entity and entity not in x['target_key']:
                continue
            items.append(f"- retracted {x['target_table']} {x['target_key']}")
        if items:
            out.append((c, items))
    return out


def check(conn):
    """Integrity checks the schema can't express. Returns a list of problems."""
    p = []
    fk = conn.execute('PRAGMA foreign_key_check').fetchall()
    p += [f'foreign key violation: {tuple(r)}' for r in fk]
    for r in conn.execute('SELECT id FROM entities WHERE id NOT IN (SELECT entity_id FROM entity_versions)'):
        p.append(f"entity {r['id']} has no version")
    for r in conn.execute("SELECT id FROM observations WHERE id NOT IN"
                          " (SELECT observation_id FROM observation_roles WHERE role='subject')"):
        p.append(f"observation {r['id']} has no subject")
    for r in conn.execute("SELECT r.subject, r.object FROM current_relations r WHERE r.predicate='instance_of'"
                          " AND r.object NOT IN (SELECT entity_id FROM current_entities WHERE scope='class')"):
        p.append(f"{r['subject']} instance_of {r['object']}, which is not a class")
    for r in conn.execute("SELECT entity_id FROM current_entities WHERE scope='individual'"
                          " AND (identity_basis IS NULL OR trim(identity_basis)='')"):
        p.append(f"individual {r['entity_id']} has no identity_basis")
    return p


# ---------- dump / restore ----------

def dump(conn, directory=DUMP_DIR):
    """Deterministic text form of every table: sorted rows, sorted keys, one JSON object per line."""
    os.makedirs(directory, exist_ok=True)
    for table, order in TABLES:
        rows = conn.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()
        with open(os.path.join(directory, f'{table}.jsonl'), 'w') as f:
            for r in rows:
                d = dict(r)
                for k in JSON_COLS & d.keys():
                    if isinstance(d[k], str):
                        d[k] = json.loads(d[k])
                f.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + '\n')


def restore(directory, path):
    if os.path.exists(path):
        raise RegistryError(f'{path} exists - restore only into a new file')
    conn = connect(path)
    conn.execute('BEGIN')
    conn.execute('PRAGMA defer_foreign_keys = ON')
    for table, _ in TABLES:
        fn = os.path.join(directory, f'{table}.jsonl')
        if not os.path.exists(fn):
            continue
        for line in open(fn):
            d = json.loads(line)
            for k in JSON_COLS & d.keys():
                d[k] = _j(d[k], None)
            cols = list(d)
            conn.execute(f'INSERT INTO {table}({",".join(cols)}) VALUES ({",".join("?" * len(cols))})',
                         [d[c] for c in cols])
    conn.execute('COMMIT')
    return conn
