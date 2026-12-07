"""Versioned SQLite entities, idempotent writes, and read-only replay."""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
from . import engine, flow_trial
from .input import Invalid, canonical, identifier, integer, validate

SCHEMA = 2
STATE_TABLES = dict(water='water_bodies', groups='fish_groups', gate='chambers', batches='batches')
LEDGER_TABLES = ('water_entries', 'fish_entries', 'lineage', 'gate_entries')
TABLES = (*STATE_TABLES.values(), *LEDGER_TABLES)
TRIAL_TABLES = ('trials', 'trial_events', 'trial_entries')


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


def _create_trial_tables(db):
    db.execute('''CREATE TABLE trials (
        scene TEXT PRIMARY KEY REFERENCES scenes(scene),
        status TEXT NOT NULL, data TEXT NOT NULL)''')
    db.execute('''CREATE TABLE trial_events (
        event_key TEXT PRIMARY KEY, scene TEXT NOT NULL, version INTEGER,
        payload TEXT NOT NULL, receipt TEXT,
        FOREIGN KEY(scene) REFERENCES scenes(scene))''')
    db.execute('''CREATE TABLE trial_entries (
        scene TEXT NOT NULL, version INTEGER NOT NULL, entity TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY(scene, version, entity),
        FOREIGN KEY(scene,version) REFERENCES versions(scene,version))''')


def schema(db, initialize=False):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == SCHEMA:
        return
    if version == 1:
        # Additive migration: existing laboratory scenes keep their old shape.
        _create_trial_tables(db)
        db.execute(f'PRAGMA user_version={SCHEMA}')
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
    _create_trial_tables(db)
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
                (name in ('gate', 'batches') and mode not in ('gate', 'run'))):
            continue
        rows = get_rows(db, table, scene, version)
        state[name] = rows['gate'] if name == 'gate' else rows
    return state


def facts(state, stages, legs, edges):
    rows = {table: state.get(name, {}) for name, table in STATE_TABLES.items()}
    rows['chambers'] = {'gate': state['gate']} if 'gate' in state else {}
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
        trial_command = type(event) is dict and event.get('kind') in (
            'trial_open', 'trial_tick', 'trial_close')
        if trial_command:
            trial_replay = _trial_event_row(db, key)
            if trial_replay:
                if trial_replay[0] != canonical(dict(mode=mode, event=event)):
                    raise Invalid('EVENT_CONFLICT', key)
                return json.loads(trial_replay[1])
        existing = db.execute('SELECT payload,receipt FROM versions WHERE event_key=?', (key,)).fetchone()
        payload = canonical(dict(mode=mode, event=event))
        if existing:
            if existing[0] != payload:
                raise Invalid('EVENT_CONFLICT', key)
            return json.loads(existing[1])
        if trial_command:
            return _write_trial(db, mode, event, key)
        trial = _load_trial(db, event.get('scene')) if event.get('scene') else None
        if trial is not None:
            _gate_normal_tick(trial, mode, event)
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
        if trial is not None and trial['status'] == 'SETTLED' and trial.get('permit_version') == version:
            trial['status'] = 'CLOSED'
            trial['permit'] = 'CONSUMED'
            _save_trial(db, trial)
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
        answer = dict(saved, state=state, config=config, event=payload['event'], key=key,
                      **({'lineage': lineage} if 'groups' in state else {}), ledger=ledger)
        if _has_trial(db, scene):
            answer['trial'] = trial_view(db, scene)
        return answer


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
        result = dict(code='AUDIT_OK', scene=scene, version=current, tick=current,
                      versions_checked=current + 1, totals=engine.conservation(config, state))
        if _has_trial(db, scene):
            result['trial'] = _audit_trial(db, mode, config, scene)
        return result


# --------------------------------------------------------------------------- #
# Flow-trial orders
# --------------------------------------------------------------------------- #

def _has_trial(db, scene):
    return db.execute('SELECT 1 FROM trials WHERE scene=?', (scene,)).fetchone() is not None


def _load_trial(db, scene):
    row = db.execute('SELECT data FROM trials WHERE scene=?', (scene,)).fetchone()
    return json.loads(row[0]) if row else None


def _save_trial(db, trial):
    db.execute('UPDATE trials SET status=?, data=? WHERE scene=?',
               (trial['status'], canonical(trial), trial['scene']))


def _trial_event_row(db, key):
    return db.execute('SELECT payload,receipt FROM trial_events WHERE event_key=?',
                      (key,)).fetchone()


def _synthetic_tick(scene, trial_version, key, op):
    actions = {}
    if op.get('observer'):
        actions[op['observer']] = 'REST'
    return dict(kind='tick', scene=scene, key=key, version=trial_version,
                tick=trial_version + 1, bypass=op['bypass'], high=0,
                action='WAIT', power='KEEP', merge=[], actions=actions)


def _trial_receipt(code, trial, version, extra=None):
    answer = dict(code=code, scene=trial['scene'], mode='run',
                  version=version, tick=version,
                  trial_status=trial['status'], beat=trial['beat_index'])
    if extra:
        answer.update(extra)
    return answer


def _write_trial(db, mode, event, key):
    kind = event['kind']
    if mode != 'run':
        raise Invalid('MODE_MISMATCH', 'mode')
    if kind == 'trial_open':
        return _trial_open(db, mode, event, key)
    if kind == 'trial_tick':
        return _trial_tick(db, event, key)
    return _trial_close(db, event, key)


def _trial_open(db, mode, event, key):
    declared, plan = flow_trial.validate_open(event)
    stored_mode, config, current = scene_record(db, event['scene'])
    if mode != stored_mode:
        raise Invalid('MODE_MISMATCH', 'mode')
    if _has_trial(db, event['scene']):
        raise Invalid('TRIAL_EXISTS', 'scene')
    if current + len(plan) + 1 > config['limit']:
        raise Invalid('TICK_LIMIT', 'beats')
    state = read_state(db, mode, event['scene'], current)
    # Membership gate is independent of version bookkeeping: it only answers
    # whether the declared set applies, never which combination is the real one.
    basis = flow_trial.check_start(config, state, event['swimmer'], declared)
    for options_ in plan:
        for op in options_:
            flow_trial.observer_check(state, event['swimmer'], op.get('observer'))
    if event['version'] != current:
        raise Invalid('VERSION_CONFLICT', 'version')
    frozen = flow_trial.freeze(state)
    snapshots = {pair: deepcopy(frozen) for pair in declared}
    trial = dict(scene=event['scene'], status='OPEN', start_version=current,
                 swimmer=event['swimmer'], candidates=[list(pair) for pair in declared],
                 plan=plan, basis=basis, snapshots={canonical(pair): snap
                                                    for pair, snap in snapshots.items()},
                 survivors=[list(pair) for pair in declared], beat_index=0,
                 history=[], conclusion=None, permit='NONE', permit_version=None,
                 open_key=key)
    feasible, choices, default = flow_trial.options(
        basis, plan, snapshots, event['swimmer'], tuple(declared), 0)
    if not feasible:
        raise Invalid('TRIAL_INFEASIBLE', 'beats')
    db.execute('INSERT INTO trials VALUES (?,?,?)',
               (trial['scene'], trial['status'], canonical(trial)))
    answer = _trial_receipt('TRIAL_OPENED', trial, current,
                            dict(query=flow_trial.plan_view(
                                basis, plan, snapshots, event['swimmer'],
                                tuple(declared), 0)))
    db.execute('INSERT INTO trial_events VALUES (?,?,?,?,?)',
               (key, trial['scene'], None, canonical(dict(mode=mode, event=event)),
                canonical(answer)))
    return answer


def _trial_tick(db, event, key):
    op = flow_trial.validate_tick(event)
    trial = _load_trial(db, event['scene'])
    if trial is None:
        raise Invalid('TRIAL_NOT_FOUND', 'scene')
    if trial['status'] not in flow_trial.OPEN_STATES:
        raise Invalid('TRIAL_NOT_OPEN', 'trial')
    expected_version = trial['start_version'] + trial['beat_index']
    if event['version'] != expected_version:
        raise Invalid('VERSION_CONFLICT', 'version')
    if event['tick'] != expected_version + 1:
        raise Invalid('TICK_CONFLICT', 'tick')
    plan, basis = trial['plan'], trial['basis']
    index = trial['beat_index']
    snapshots = flow_trial.decode_pairs(trial['snapshots'])
    survivors = flow_trial.ordered(tuple(tuple(pair) for pair in trial['survivors']))
    chosen = next((candidate for candidate in plan[index]
                   if flow_trial.same_operation(candidate, op)), None)
    if chosen is None:
        raise Invalid('TRIAL_OPTION', 'op')
    # Re-check feasibility at this exact known history before posting the tick.
    feasible, choices, default = flow_trial.options(
        basis, plan, snapshots, trial['swimmer'], survivors, index)
    if not any(flow_trial.same_operation(item['op'], op) for item in choices):
        raise Invalid('TRIAL_INFEASIBLE', 'op')
    # The real ledger settles water with the bench's true orifice parameters.
    synth = _synthetic_tick(trial['scene'], expected_version, key, chosen)
    validate('run', synth)
    config_row = db.execute('SELECT config FROM scenes WHERE scene=?',
                            (trial['scene'],)).fetchone()
    config = json.loads(config_row[0])
    state = read_state(db, 'run', trial['scene'], expected_version)
    stages, legs, edges = engine.advance('run', config, state, synth)
    version = expected_version + 1
    ledger_receipt = receipt('run', trial['scene'], version, config, state, stages)
    reading = None
    if chosen.get('observer'):
        reading = stages['fish']['actions'][chosen['observer']]['code']
        if reading not in flow_trial.OBSERVATION_CODES:
            raise Storage('TRIAL_READING')
    # Signing computation narrows candidates using the granted reading only.
    new_snapshots, new_survivors = flow_trial.step(
        basis, plan, snapshots, trial['swimmer'], survivors, index, chosen, reading)
    trial['snapshots'] = {canonical(pair): new_snapshots[pair] for pair in new_survivors}
    trial['survivors'] = [list(pair) for pair in new_survivors]
    trial['beat_index'] = index + 1
    record = dict(version=version, op=chosen, reading=reading,
                  survivors=[list(pair) for pair in new_survivors])
    last_beat = trial['beat_index'] == len(plan)
    if last_beat:
        conclusion = flow_trial.verdict(basis, new_snapshots, trial['swimmer'],
                                        new_survivors)
        if conclusion is None:  # pragma: no cover - feasibility guarantees this
            raise Storage('TRIAL_INDETERMINATE')
        trial['conclusion'] = conclusion
        trial['status'] = 'SETTLED'
        if conclusion == flow_trial.ALLOW:
            trial['permit'] = 'ISSUED'
            trial['permit_version'] = version + 1
        else:
            trial['permit'] = 'REFUSED'
        record['conclusion'] = conclusion
    else:
        trial['status'] = 'RUNNING'
    trial['history'].append(record)
    extra = dict(op=chosen, reading=reading,
                 survivors=[list(pair) for pair in new_survivors],
                 ledger=ledger_receipt)
    if last_beat:
        extra['conclusion'] = trial['conclusion']
        extra['permit'] = trial['permit']
    else:
        extra['query'] = flow_trial.plan_view(
            basis, plan, new_snapshots, trial['swimmer'], new_survivors,
            trial['beat_index'])
    trial_answer = _trial_receipt('TRIAL_COMMITTED', trial, version, extra)
    # Persist the ordinary ledger tick exactly like a normal run tick.
    db.execute('INSERT INTO versions VALUES (?,?,?,?,NULL)',
               (trial['scene'], version, key,
                canonical(dict(mode='run', event=synth))))
    rows = facts(state, stages, legs, edges)
    put_rows(db, 'water_entries', trial['scene'], version, rows.pop('water_entries'))
    for table_name, entities in rows.items():
        put_rows(db, table_name, trial['scene'], version, entities)
    db.execute('UPDATE versions SET receipt=? WHERE event_key=?',
               (canonical(ledger_receipt), key))
    db.execute('UPDATE scenes SET current=? WHERE scene=?',
               (version, trial['scene']))
    # Signing-side facts used by audit; no real flows or balances are copied.
    put_rows(db, 'trial_entries', trial['scene'], version,
             {'decision': {k: record[k] for k in ('op', 'reading', 'survivors')
                           if k in record}})
    _save_trial(db, trial)
    db.execute('INSERT INTO trial_events VALUES (?,?,?,?,?)',
               (key, trial['scene'], version,
                canonical(dict(mode='run', event=event)), canonical(trial_answer)))
    return trial_answer


def _trial_close(db, event, key):
    flow_trial.validate_close(event)
    trial = _load_trial(db, event['scene'])
    if trial is None:
        raise Invalid('TRIAL_NOT_FOUND', 'scene')
    if event['version'] != trial['start_version'] + trial['beat_index']:
        raise Invalid('VERSION_CONFLICT', 'version')
    if trial['status'] in flow_trial.OPEN_STATES:
        trial['status'] = 'CLOSED'
        trial['conclusion'] = trial['conclusion'] or 'WITHDRAWN'
        code = 'TRIAL_WITHDRAWN'
    elif trial['status'] == 'SETTLED':
        if trial['conclusion'] == flow_trial.ALLOW:
            raise Invalid('TRIAL_PERMIT_OPEN', 'trial')
        trial['status'] = 'CLOSED'
        code = 'TRIAL_CLOSED'
    else:
        raise Invalid('TRIAL_NOT_OPEN', 'trial')
    _save_trial(db, trial)
    answer = _trial_receipt(code, trial, event['version'], dict(conclusion=trial['conclusion']))
    db.execute('INSERT INTO trial_events VALUES (?,?,?,?,?)',
               (key, trial['scene'], None,
                canonical(dict(mode='run', event=event)), canonical(answer)))
    return answer


def _permit_event_match(trial, event):
    if trial['status'] != 'SETTLED' or trial['permit'] != 'ISSUED':
        return False
    if event.get('bypass', 0) != 0 or event.get('high', 0) != 0 \
            or event.get('merge', []) or event.get('action', 'WAIT') != 'WAIT' \
            or event.get('power', 'KEEP') != 'KEEP':
        return False
    actions = event.get('actions', {})
    if list(actions.items()) != [(trial['swimmer'], 'SWIM')]:
        return False
    # The permit names the exact ledger tick; its expected predecessor version
    # is tick-1, which the normal write path also re-checks against the scene.
    return (event['tick'] == trial['permit_version']
            and event.get('version') == trial['permit_version'] - 1)


def _gate_normal_tick(trial, mode, event):
    if mode != 'run' or event.get('kind') != 'tick':
        return
    if trial['status'] in flow_trial.OPEN_STATES:
        raise Invalid('TRIAL_OPEN', 'trial')
    if trial['status'] == 'SETTLED':
        # A permit is open: only the one predicted swim tick may pass.
        if not _permit_event_match(trial, event):
            if trial['conclusion'] == flow_trial.REJECT:
                raise Invalid('TRIAL_REJECTED', 'trial')
            raise Invalid('TRIAL_PERMIT', 'trial')
        return
    if trial['status'] == 'CLOSED':
        if trial['permit'] == 'ISSUED':
            # Defensive: an issued permit must be consumed, never bypassed.
            raise Invalid('TRIAL_PERMIT', 'trial')
        if trial['permit'] == 'CONSUMED':
            # The single permitted swim is spent. A second SWIM for the same
            # designated cohort cannot ride the old permit; other ordinary
            # operation resumes from the version actually left behind.
            if event.get('actions', {}).get(trial['swimmer']) == 'SWIM':
                raise Invalid('TRIAL_PERMIT_USED', 'trial')
        # CONSUMED with other actions, REFUSED after explicit close, or a
        # withdrawn order: ordinary operation resumes normally.


def trial_query(path, event):
    flow_trial.validate_query(event)
    with connect(path, 'ro') as db, transaction(db):
        schema(db)
        mode, config, current = scene_record(db, event['scene'])
        if mode != 'run':
            raise Invalid('MODE_MISMATCH', 'mode')
        trial = _load_trial(db, event['scene'])
        if trial is None:
            raise Invalid('TRIAL_NOT_FOUND', 'scene')
        if 'version' in event and event['version'] != current:
            raise Invalid('VERSION_CONFLICT', 'version')
        if trial['status'] not in flow_trial.OPEN_STATES:
            raise Invalid('TRIAL_NOT_OPEN', 'trial')
        snapshots = flow_trial.decode_pairs(trial['snapshots'])
        survivors = flow_trial.ordered(tuple(tuple(pair) for pair in trial['survivors']))
        answer = flow_trial.plan_query(trial['basis'], trial['plan'], snapshots,
                                       trial['swimmer'], survivors, trial['beat_index'])
        answer.update(scene=trial['scene'], version=current,
                      trial_status=trial['status'])
        return answer


def trial_view(db, scene):
    trial = _load_trial(db, scene)
    if trial is None:
        return None
    entries = [get_rows(db, 'trial_entries', scene, row['version'])
               for row in trial['history']]
    events = [dict(version=row[0], **json.loads(row[1])) for row in db.execute(
        'SELECT version,payload FROM trial_events WHERE scene=? ORDER BY rowid', (scene,))]
    return dict(status=trial['status'], swimmer=trial['swimmer'],
                candidates=trial['candidates'], plan=trial['plan'],
                start_version=trial['start_version'], beat=trial['beat_index'],
                conclusion=trial['conclusion'], permit=trial['permit'],
                permit_version=trial['permit_version'],
                readings=[{'version': row['version'],
                           **row_data['decision']}
                          for row, row_data in zip(trial['history'], entries)],
                events=events)


def _audit_trial(db, mode, config, scene):
    trial = _load_trial(db, scene)
    basis, plan = trial['basis'], trial['plan']
    # Replay every trial command from its raw stored payload.
    commands = db.execute(
        'SELECT event_key,payload FROM trial_events WHERE scene=? ORDER BY rowid',
        (scene,)).fetchall()
    current = trial['start_version']
    survivors = flow_trial.ordered(tuple(tuple(pair) for pair in trial['candidates']))
    frozen = flow_trial.freeze(read_state(db, mode, scene, trial['start_version']))
    snapshots = {pair: deepcopy(frozen) for pair in survivors}
    history_index = 0
    issued = refused = withdrawn = closed = False
    for key, payload in commands:
        event = json.loads(payload)['event']
        if event['kind'] == 'trial_open':
            declared, opened_plan = flow_trial.validate_open(event)
            compare(current, event['version'], current, 'trial_events', 'version')
            compare(trial['candidates'],
                    [list(pair) for pair in flow_trial.ordered(declared)],
                    current, 'trials', 'candidates')
            feasible, _choices, _default = flow_trial.options(
                basis, opened_plan, snapshots, trial['swimmer'], survivors, 0)
            if not feasible:  # pragma: no cover - rejected at open time
                raise Difference(current, 'trials', 'feasibility')
        elif event['kind'] == 'trial_tick':
            op = flow_trial.validate_tick(event)
            index = history_index
            compare(current, event['version'], current + 1, 'trial_events', 'version')
            chosen = next(candidate for candidate in plan[index]
                          if flow_trial.same_operation(candidate, op))
            synth = _synthetic_tick(scene, current, key, chosen)
            stored_payload = db.execute(
                'SELECT payload FROM versions WHERE scene=? AND version=?',
                (scene, current + 1)).fetchone()[0]
            compare(stored_payload,
                    canonical(dict(mode='run', event=synth)),
                    current + 1, 'versions', 'payload')
            real_receipt = json.loads(db.execute(
                'SELECT receipt FROM versions WHERE scene=? AND version=?',
                (scene, current + 1)).fetchone()[0])
            reading = None
            if chosen.get('observer'):
                reading = real_receipt['stages']['fish']['actions'][
                    chosen['observer']]['code']
            snapshots, survivors = flow_trial.step(
                basis, plan, snapshots, trial['swimmer'], survivors, index,
                chosen, reading)
            current += 1
            history_index += 1
            entry = get_rows(db, 'trial_entries', scene, current)['decision']
            compare(entry,
                    {'op': chosen, 'reading': reading,
                     'survivors': [list(pair) for pair in survivors]},
                    current, 'trial_entries', 'decision')
            compare(trial['history'][index]['survivors'],
                    [list(pair) for pair in survivors], current,
                    'trials', 'survivors')
            if index == len(plan) - 1:
                conclusion = flow_trial.verdict(
                    basis, snapshots, trial['swimmer'], survivors)
                compare(trial['conclusion'], conclusion, current,
                        'trials', 'conclusion')
                if conclusion == flow_trial.ALLOW:
                    issued = True
                    compare(trial['permit_version'], current + 1, current,
                            'trials', 'permit_version')
                else:
                    refused = True
        else:
            flow_trial.validate_close(event)
            compare(current, event['version'], current, 'trial_events', 'version')
            if trial['conclusion'] == 'WITHDRAWN':
                withdrawn = True
            else:
                closed = True
    compare(len(trial['history']), history_index, current, 'trials', 'history')
    expected_status = ('CLOSED' if (withdrawn or closed or issued
                                    or trial['permit'] == 'CONSUMED')
                       else trial['status'])
    compare(trial['status'], expected_status, current, 'trials', 'status')
    if issued and trial['permit'] == 'CONSUMED':
        # A used permit must be exactly one ordinary tick at the predicted version.
        swim = db.execute(
            'SELECT payload FROM versions WHERE scene=? AND version=?',
            (scene, trial['permit_version'])).fetchone()
        if swim is None:
            raise Difference(trial['permit_version'], 'trials', 'permit_version')
        compare(json.loads(swim[0])['event']['tick'], trial['permit_version'],
                trial['permit_version'], 'trials', 'permit')
    return dict(status=trial['status'], conclusion=trial['conclusion'],
                permit=trial['permit'], beats=history_index,
                survivors=[list(pair) for pair in survivors])
