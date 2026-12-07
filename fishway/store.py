"""Versioned SQLite entities, idempotent writes, and read-only replay."""
from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3
from . import engine, routing
from .input import Invalid, canonical, identifier, integer, validate

SCHEMA = 1
STATE_TABLES = dict(water='water_bodies', groups='fish_groups', gate='chambers',
                    batches='batches', routing='routing_state')
LEDGER_TABLES = ('water_entries', 'fish_entries', 'lineage', 'gate_entries')
TABLES = (*STATE_TABLES.values(), *LEDGER_TABLES)


class Storage(RuntimeError):
    pass


@contextmanager
def connect(path, mode='rw'):
    db = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=' + mode, uri=True,
                         isolation_level=None, timeout=10)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db, immediate=False):
    db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def schema(db, initialize=False):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == SCHEMA:
        return
    if not initialize or version != 0 or db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
        raise Storage(f'UNKNOWN_SCHEMA_VERSION:{version}')
    db.execute('''CREATE TABLE scenes (
        scene TEXT PRIMARY KEY, mode TEXT NOT NULL, config TEXT NOT NULL, current INTEGER NOT NULL,
        FOREIGN KEY(scene,current) REFERENCES versions(scene,version) DEFERRABLE INITIALLY DEFERRED)''')
    db.execute('''CREATE TABLE versions (
        scene TEXT NOT NULL REFERENCES scenes(scene), version INTEGER NOT NULL,
        event_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, receipt TEXT,
        PRIMARY KEY(scene, version))''')
    for table in TABLES:
        db.execute(f'''CREATE TABLE {table} (
            scene TEXT NOT NULL, version INTEGER NOT NULL, entity TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(scene, version, entity),
            FOREIGN KEY(scene,version) REFERENCES versions(scene,version))''')
    db.execute(f'PRAGMA user_version={SCHEMA}')


def init(path):
    with connect(path, 'rwc') as db, transaction(db, True):
        schema(db, initialize=True)
    return dict(code='INITIALIZED', schema=SCHEMA)


def scene_record(db, scene):
    identifier(scene, 'scene')
    row = db.execute('SELECT mode,config,current FROM scenes WHERE scene=?', (scene,)).fetchone()
    if row is None:
        raise Invalid('SCENE_NOT_FOUND', scene)
    return row[0], json.loads(row[1]), row[2]


def get_rows(db, table, scene, version):
    return {key: json.loads(data) for key, data in db.execute(
        f'SELECT entity,data FROM {table} WHERE scene=? AND version=? ORDER BY entity', (scene, version))}


def put_rows(db, table, scene, version, entities):
    db.executemany(f'INSERT INTO {table} VALUES (?,?,?,?)',
                   ((scene, version, key, canonical(data)) for key, data in entities.items()))


def read_state(db, mode, scene, version):
    state = {}
    for name, table in STATE_TABLES.items():
        if ((name == 'water' and mode == 'fish') or (name == 'groups' and mode == 'water') or
                (name in ('gate', 'batches') and mode not in ('gate', 'run')) or
                (name == 'routing' and mode != 'run')):
            continue
        rows = get_rows(db, table, scene, version)
        if name == 'gate':
            state[name] = rows['gate']
        elif name == 'routing':
            if 'book' in rows:
                state[name] = rows['book']
        else:
            state[name] = rows
    return state


def facts(state, stages, legs, edges):
    rows = {table: state.get(name, {}) for name, table in STATE_TABLES.items()}
    rows['chambers'] = {'gate': state['gate']} if 'gate' in state else {}
    book = state.get('routing')
    rows['routing_state'] = {'book': book} if book is not None else {}
    rows['water_entries'] = legs
    rows['lineage'] = {str(i): edge for i, edge in enumerate(edges, 1)}
    fish = stages.get('fish', {})
    rows['fish_entries'] = {f'action:{key}': value for key, value in fish.get('actions', {}).items()}
    if 'merge' in fish:
        rows['fish_entries']['merge'] = fish['merge']
    rows['gate_entries'] = {}
    if 'gate' in stages:
        gate = stages['gate']
        rows['gate_entries']['decision'] = {k: v for k, v in gate.items() if k not in ('loads', 'releases')}
        for kind in ('loads', 'releases'):
            rows['gate_entries'].update({f'{kind}:{i}': row for i, row in enumerate(gate.get(kind, []), 1)})
    return rows


def receipt(mode, scene, version, config, state, stages):
    return dict(code='CREATED' if not version else 'COMMITTED', scene=scene, mode=mode, version=version,
                tick=version, stages=stages, state=state, totals=engine.conservation(config, state))


def write(path, mode, event, fault=None):
    # fault is an in-process seam used by tests only.
    with connect(path) as db, transaction(db, True):
        schema(db)
        if type(event) is not dict:
            raise Invalid('INVALID_INPUT', 'event')
        key = event.get('key')
        identifier(key, 'key')
        existing = db.execute('SELECT payload,receipt FROM versions WHERE event_key=?', (key,)).fetchone()
        payload = canonical(dict(mode=mode, event=event))
        if existing:
            if existing[0] != payload:
                raise Invalid('EVENT_CONFLICT', key)
            return json.loads(existing[1])
        validate(mode, event)
        scene = event['scene']
        if event['kind'] == 'create':
            if db.execute('SELECT 1 FROM scenes WHERE scene=?', (scene,)).fetchone():
                raise Invalid('SCENE_EXISTS', scene)
            config, version = event, 0
            state = engine.initial(config)
            stages, legs, edges = {}, {}, []
            db.execute('INSERT INTO scenes VALUES (?,?,?,0)', (scene, mode, canonical(config)))
        else:
            stored_mode, config, previous = scene_record(db, scene)
            if mode != stored_mode:
                raise Invalid('MODE_MISMATCH', scene)
            if event['version'] != previous:
                raise Invalid('VERSION_CONFLICT', 'version')
            version = previous + 1
            if event['tick'] != version:
                raise Invalid('TICK_CONFLICT', 'tick')
            if version > config['limit']:
                raise Invalid('TICK_LIMIT', 'tick')
            state = read_state(db, mode, scene, previous)
            stages, legs, edges = engine.advance(mode, config, state, event)
        outcome = receipt(mode, scene, version, config, state, stages)
        db.execute('INSERT INTO versions VALUES (?,?,?,?,NULL)', (scene, version, key, payload))
        rows = facts(state, stages, legs, edges)
        put_rows(db, 'water_entries', scene, version, rows.pop('water_entries'))
        if fault:
            fault('after_water_entries')
        for table, entities in rows.items():
            put_rows(db, table, scene, version, entities)
        db.execute('UPDATE versions SET receipt=? WHERE event_key=?', (canonical(outcome), key))
        db.execute('UPDATE scenes SET current=? WHERE scene=?', (version, scene))
    if fault:
        fault('after_commit')
    return outcome


def version_record(db, scene, version):
    row = db.execute('SELECT event_key,payload,receipt FROM versions WHERE scene=? AND version=?',
                     (scene, version)).fetchone()
    if row is None:
        raise Invalid('VERSION_NOT_FOUND', 'version')
    key, payload, saved = row
    return key, json.loads(payload), json.loads(saved)


def show(path, scene, version=None):
    with connect(path, 'ro') as db, transaction(db):
        schema(db)
        mode, config, current = scene_record(db, scene)
        if version is None:
            version = current
        integer(version, 'version', 0, 10000)
        key, payload, saved = version_record(db, scene, version)
        state = read_state(db, mode, scene, version)
        lineage = [dict(version=v, **json.loads(data)) for v, data in db.execute(
            'SELECT version,data FROM lineage WHERE scene=? AND version<=? ORDER BY version,CAST(entity AS INTEGER)',
            (scene, version))]
        ledger = {table: get_rows(db, table, scene, version) for table in LEDGER_TABLES
                  if (table != 'water_entries' or 'water' in state)
                  and (table not in ('fish_entries', 'lineage') or 'groups' in state)
                  and (table != 'gate_entries' or 'gate' in state)}
        output = dict(saved, state=state, config=config, event=payload['event'], key=key,
                     **({'lineage': lineage} if 'groups' in state else {}), ledger=ledger)
        if state.get('routing') is not None:
            output['routing'] = routing.public_book(state['routing'])
        return output


def rehearse(path, scene, version, sheet):
    with connect(path, 'ro') as db, transaction(db):
        schema(db)
        mode, config, current = scene_record(db, scene)
        if mode != 'run':
            raise Invalid('MODE_MISMATCH', scene)
        if version is None:
            version = current
        integer(version, 'version', 0, 10000)
        version_record(db, scene, version)
        state = read_state(db, mode, scene, version)
        return routing.rehearse_sheet(config, state, sheet, base_version=version)


class Difference(Storage):
    def __init__(self, version, entity, field):
        super().__init__('AUDIT_DIFFERENCE')
        self.detail = dict(version=version, entity=entity, field=field)


def compare(expected, actual, version, entity, field=''):
    if type(expected) is type(actual) is dict:
        for key in sorted(expected.keys() | actual.keys()):
            name = f'{field}.{key}' if field else key
            if key not in expected or key not in actual:
                raise Difference(version, entity, name)
            compare(expected[key], actual[key], version, entity, name)
    elif type(expected) is type(actual) is list and len(expected) == len(actual):
        for i, item in enumerate(expected):
            compare(item, actual[i], version, entity, f'{field}[{i}]')
    elif type(expected) is not type(actual) or expected != actual:
        raise Difference(version, entity, field or '$')


def audit(path, scene):
    with connect(path, 'ro') as db, transaction(db):
        schema(db)
        mode, config, current = scene_record(db, scene)
        versions = db.execute('SELECT version,event_key,payload,receipt FROM versions WHERE scene=? ORDER BY version',
                              (scene,))
        seen = -1
        for expected, (version, key, payload, saved) in enumerate(versions):
            compare(expected, version, expected, 'versions', 'version')
            try:
                event = json.loads(payload)['event']
                validate(mode, event)
                compare(canonical(dict(mode=mode, event=event)), payload, version, 'versions', 'payload')
                compare(key, event['key'], version, 'versions', 'event_key')
                compare(scene, event['scene'], version, 'versions', 'scene')
                compare('tick' if version else 'create', event['kind'], version, 'versions', 'kind')
                if not version:
                    compare(event, config, version, 'scenes', 'config')
                    state = engine.initial(event)
                    stages, legs, edges = {}, {}, []
                else:
                    compare(version - 1, event['version'], version, 'versions', 'expected_version')
                    compare(version, event['tick'], version, 'versions', 'tick')
                    if version > config['limit']:
                        raise Difference(version, 'versions', 'limit')
                    stages, legs, edges = engine.advance(mode, config, state, event)
            except (ValueError, KeyError, TypeError) as exc:
                raise Difference(version, 'versions', 'payload') from exc
            for table, entities in facts(state, stages, legs, edges).items():
                try:
                    stored = get_rows(db, table, scene, version)
                except ValueError as exc:
                    raise Difference(version, table, 'data') from exc
                compare(entities, stored, version, table)
            try:
                actual_receipt = json.loads(saved)
            except (ValueError, TypeError) as exc:
                raise Difference(version, 'versions', 'receipt') from exc
            compare(receipt(mode, scene, version, config, state, stages), actual_receipt, version, 'receipt')
            seen = version
        if seen != current or seen < 0:
            raise Difference(max(0, min(seen, current) + 1), 'scenes', 'current')
        return dict(code='AUDIT_OK', scene=scene, version=current, tick=current,
                    versions_checked=current + 1, totals=engine.conservation(config, state))
