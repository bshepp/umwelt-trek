-- Registry schema. See docs/ENTITY_MODEL.md.
--
-- Source of truth for what we know about things. APPEND-ONLY: no statement in
-- registry/core.py ever UPDATEs or DELETEs a fact. A change is a new row; a
-- withdrawal is a row in `retractions`; a new version of an entity is a new row
-- in `entity_versions`. Every row points at the `changes` row that wrote it, so
-- the database carries its own history: when, who, and why.
--
-- Raw sensor data never enters this database. It holds pointers to sessions and
-- files, and the results derived from them.

PRAGMA foreign_keys = ON;

-- The ledger. One row per write operation.
CREATE TABLE IF NOT EXISTS changes (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,                  -- UTC ISO-8601
    author  TEXT NOT NULL,                  -- 'owner', 'claude', 'collector', ...
    reason  TEXT NOT NULL CHECK (length(trim(reason)) > 0)
);

-- The set of entity ids. An id is created once and never reused or removed.
CREATE TABLE IF NOT EXISTS entities (
    id         TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    created_by INTEGER NOT NULL REFERENCES changes(id)
);

-- Content of an entity. A new version is a new row; the highest version is current.
CREATE TABLE IF NOT EXISTS entity_versions (
    entity_id      TEXT    NOT NULL REFERENCES entities(id),
    version        INTEGER NOT NULL CHECK (version >= 1),
    change_id      INTEGER NOT NULL REFERENCES changes(id),
    kind           TEXT NOT NULL CHECK (kind IN ('instrument','chain-part','configuration',
                         'place','person','animal','vehicle','emitter','structure','unknown')),
    scope          TEXT NOT NULL CHECK (scope IN ('individual','class','phenomenon')),
    name           TEXT NOT NULL,
    description    TEXT,
    identity_basis TEXT,
    status         TEXT,
    sensitivity    TEXT NOT NULL DEFAULT 'normal' CHECK (sensitivity IN ('normal','private')),
    attributes     TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes)),
    open_questions TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(open_questions)),
    PRIMARY KEY (entity_id, version)
);

-- Durable links between entities. Temporary arrangements are observation roles instead.
CREATE TABLE IF NOT EXISTS relations (
    id         INTEGER PRIMARY KEY,
    change_id  INTEGER NOT NULL REFERENCES changes(id),
    subject    TEXT NOT NULL REFERENCES entities(id),
    predicate  TEXT NOT NULL CHECK (predicate IN ('instance_of','part_of','located_at',
                     'stored_in','attributed_to','made_with','see_also')),
    object     TEXT NOT NULL REFERENCES entities(id),
    detail     TEXT,                        -- e.g. 'slot 2'
    valid_from TEXT,
    valid_until TEXT,
    confidence TEXT,
    CHECK (subject <> object)
);
CREATE UNIQUE INDEX IF NOT EXISTS relations_once
    ON relations(subject, predicate, object, ifnull(detail,''), ifnull(valid_from,''), ifnull(valid_until,''));

-- One row per measurement event.
CREATE TABLE IF NOT EXISTS observations (
    id           TEXT PRIMARY KEY CHECK (id LIKE 'obs-%'),
    change_id    INTEGER NOT NULL REFERENCES changes(id),
    started      TEXT,                      -- UTC ISO-8601, when known
    ended        TEXT,
    tz           TEXT,
    when_text    TEXT,                      -- the original human wording ('~01:30', 'afternoon')
    session      TEXT,
    data         TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(data)),        -- file paths
    method       TEXT,
    reproducible INTEGER CHECK (reproducible IN (0,1)),                      -- NULL = no measurement
    conditions   TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(conditions)),
    result       TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(result)),
    notes        TEXT,
    corrects     TEXT REFERENCES observations(id),   -- corrections are new observations
    CHECK (corrects IS NULL OR corrects <> id)
);

-- Who took part in an observation, and how. The join that removes copying.
CREATE TABLE IF NOT EXISTS observation_roles (
    observation_id TEXT NOT NULL REFERENCES observations(id),
    entity_id      TEXT NOT NULL REFERENCES entities(id),
    role           TEXT NOT NULL CHECK (role IN ('subject','instrument','via','calibration',
                         'setup','place','interferer','confound','reference')),
    detail         TEXT,
    change_id      INTEGER NOT NULL REFERENCES changes(id),
    PRIMARY KEY (observation_id, entity_id, role)
);

-- How a thing shows up in one sensor.
CREATE TABLE IF NOT EXISTS signatures (
    id         TEXT PRIMARY KEY,
    change_id  INTEGER NOT NULL REFERENCES changes(id),
    entity_id  TEXT NOT NULL REFERENCES entities(id),
    sensor     TEXT NOT NULL,
    feature    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(feature)),
    confidence TEXT,
    evidence   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence))
);

-- ---------- Level 2: sessions and what they contain (all DERIVED from ~/data) ----------
-- Written only by `registry sync`, from each session's own logs. Never hand-edited.

-- One row per FINISHED collection session. A running session is not registered.
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,               -- the directory name under ~/data
    change_id  INTEGER NOT NULL REFERENCES changes(id),
    path       TEXT NOT NULL,
    started    TEXT,
    ended      TEXT,
    end_state  TEXT NOT NULL CHECK (end_state IN ('stopped','no-stop-event','v1-format','empty')),
    config     TEXT,
    sensors    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sensors)),
    events     INTEGER NOT NULL DEFAULT 0,
    attributes TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes))
);

-- Which registered instrument each sensor actually was, in that session.
CREATE TABLE IF NOT EXISTS session_instruments (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    entity_id  TEXT NOT NULL REFERENCES entities(id),
    sensor     TEXT NOT NULL,
    detail     TEXT,
    change_id  INTEGER NOT NULL REFERENCES changes(id),
    PRIMARY KEY (session_id, entity_id, sensor)
);

-- A (session, place, geofence version) pair that has been evaluated, with or without visits.
CREATE TABLE IF NOT EXISTS visit_checks (
    session_id    TEXT NOT NULL REFERENCES sessions(id),
    place_id      TEXT NOT NULL REFERENCES entities(id),
    place_version INTEGER NOT NULL,
    visits        INTEGER NOT NULL,
    change_id     INTEGER NOT NULL REFERENCES changes(id),
    PRIMARY KEY (session_id, place_id, place_version)
);

-- An interval when one receiver's fixes were inside a place's geofence.
CREATE TABLE IF NOT EXISTS place_visits (
    id            INTEGER PRIMARY KEY,
    change_id     INTEGER NOT NULL REFERENCES changes(id),
    session_id    TEXT NOT NULL REFERENCES sessions(id),
    place_id      TEXT NOT NULL REFERENCES entities(id),
    place_version INTEGER NOT NULL,
    receiver_id   TEXT NOT NULL REFERENCES entities(id),
    entered       TEXT NOT NULL,
    left_at       TEXT NOT NULL,
    fixes         INTEGER NOT NULL CHECK (fixes >= 3),
    UNIQUE (session_id, place_id, place_version, receiver_id, entered)
);

-- The owner's markers, attached to their session.
CREATE TABLE IF NOT EXISTS markers (
    id         INTEGER PRIMARY KEY,
    change_id  INTEGER NOT NULL REFERENCES changes(id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    at         TEXT NOT NULL,
    text       TEXT NOT NULL,
    source     TEXT,
    UNIQUE (session_id, at, text)
);

-- Withdrawals. Nothing is deleted; a retracted row simply stops being current.
CREATE TABLE IF NOT EXISTS retractions (
    id           INTEGER PRIMARY KEY,
    change_id    INTEGER NOT NULL REFERENCES changes(id),
    target_table TEXT NOT NULL CHECK (target_table IN ('relations','observations',
                        'observation_roles','signatures','entities','sessions','session_instruments',
                        'place_visits','markers')),
    target_key   TEXT NOT NULL,             -- the row's key, as text
    UNIQUE (target_table, target_key)
);

-- Guard rails: the append-only rule, enforced by the database itself.
CREATE TRIGGER IF NOT EXISTS no_update_changes  BEFORE UPDATE ON changes          BEGIN SELECT RAISE(ABORT,'append-only: changes'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_changes  BEFORE DELETE ON changes          BEGIN SELECT RAISE(ABORT,'append-only: changes'); END;
CREATE TRIGGER IF NOT EXISTS no_update_versions BEFORE UPDATE ON entity_versions  BEGIN SELECT RAISE(ABORT,'append-only: add a new version'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_versions BEFORE DELETE ON entity_versions  BEGIN SELECT RAISE(ABORT,'append-only: add a new version'); END;
CREATE TRIGGER IF NOT EXISTS no_update_obs      BEFORE UPDATE ON observations     BEGIN SELECT RAISE(ABORT,'append-only: add a correcting observation'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_obs      BEFORE DELETE ON observations     BEGIN SELECT RAISE(ABORT,'append-only: retract instead'); END;
CREATE TRIGGER IF NOT EXISTS no_update_rel      BEFORE UPDATE ON relations        BEGIN SELECT RAISE(ABORT,'append-only: retract and relate again'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_rel      BEFORE DELETE ON relations        BEGIN SELECT RAISE(ABORT,'append-only: retract instead'); END;
CREATE TRIGGER IF NOT EXISTS no_update_roles    BEFORE UPDATE ON observation_roles BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_roles    BEFORE DELETE ON observation_roles BEGIN SELECT RAISE(ABORT,'append-only: retract instead'); END;
CREATE TRIGGER IF NOT EXISTS no_update_retract  BEFORE UPDATE ON retractions      BEGIN SELECT RAISE(ABORT,'append-only'); END;
CREATE TRIGGER IF NOT EXISTS no_update_sessions BEFORE UPDATE ON sessions BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_sessions BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_update_session_instruments BEFORE UPDATE ON session_instruments BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_session_instruments BEFORE DELETE ON session_instruments BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_update_visit_checks BEFORE UPDATE ON visit_checks BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_visit_checks BEFORE DELETE ON visit_checks BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_update_place_visits BEFORE UPDATE ON place_visits BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_place_visits BEFORE DELETE ON place_visits BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_update_markers BEFORE UPDATE ON markers BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_markers BEFORE DELETE ON markers BEGIN SELECT RAISE(ABORT,'append-only: derived by sync'); END;
CREATE TRIGGER IF NOT EXISTS no_delete_retract  BEFORE DELETE ON retractions      BEGIN SELECT RAISE(ABORT,'append-only'); END;

-- Current state.
CREATE VIEW IF NOT EXISTS current_entities AS
SELECT v.* FROM entity_versions v
JOIN (SELECT entity_id, max(version) AS version FROM entity_versions GROUP BY entity_id) m
  USING (entity_id, version)
WHERE v.entity_id NOT IN (SELECT target_key FROM retractions WHERE target_table='entities');

CREATE VIEW IF NOT EXISTS current_relations AS
SELECT * FROM relations
WHERE CAST(id AS TEXT) NOT IN (SELECT target_key FROM retractions WHERE target_table='relations');

CREATE VIEW IF NOT EXISTS current_observations AS
SELECT o.*, (SELECT c.id FROM observations c WHERE c.corrects = o.id LIMIT 1) AS corrected_by
FROM observations o
WHERE o.id NOT IN (SELECT target_key FROM retractions WHERE target_table='observations');

CREATE VIEW IF NOT EXISTS current_roles AS
SELECT * FROM observation_roles
WHERE observation_id || '|' || entity_id || '|' || role
      NOT IN (SELECT target_key FROM retractions WHERE target_table='observation_roles');
