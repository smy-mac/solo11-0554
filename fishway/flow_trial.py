"""Flow-trial order: epistemic planning over a declared set of orifice parameters.

The signing side never sees the real flow meter. It only knows the frozen
starting state, the actual trial operations it requested and the action codes
it was allowed to observe. Every declared parameter combination is advanced
independently with its own previous pools, and a route is signable only when
the surviving combinations agree on the next-beat swim verdict.
"""
from copy import deepcopy
import json

from . import engine
from .input import Invalid, fields, identifier, integer, reference, require

MAX_COMBINATIONS, MAX_TICKS, MAX_OPTIONS = 8, 4, 4
OBSERVER_REST = 'REST'
ALLOW, REJECT = 'ALLOW', 'REJECT'
# Stable preference basis returned by the planning query.
PERMIT_CERTAIN, DETERMINATE = 'PERMIT_CERTAIN', 'DETERMINATE'
OBSERVATION_CODES = ('RESTED', 'NOT_CALM')
OPEN_STATES = ('OPEN', 'RUNNING')


# --------------------------------------------------------------------------- #
# Strict input contract
# --------------------------------------------------------------------------- #

def combination(value, label):
    fields(value, ('k', 'Qmax'), label=label)
    integer(value['k'], label + '.k', 1)
    integer(value['Qmax'], label + '.Qmax', 1)
    return value['k'], value['Qmax']


def operation(value, label):
    fields(value, ('bypass',), ('observer',), label=label)
    integer(value['bypass'], label + '.bypass', 0)
    if 'observer' in value:
        reference(value['observer'])
    return dict(value)


def validate_open(event):
    fields(event, ('kind', 'scene', 'key', 'version', 'swimmer', 'candidates', 'beats'),
           label='trial')
    identifier(event['scene'], 'scene')
    identifier(event['key'], 'key')
    integer(event['version'], 'version', 0, 10000)
    reference(event['swimmer'])
    pairs = event['candidates']
    require(type(pairs) is list and 1 <= len(pairs) <= MAX_COMBINATIONS, 'candidates')
    declared = []
    for i, item in enumerate(pairs):
        pair = combination(item, f'candidates[{i}]')
        require(pair not in declared, 'candidates')
        declared.append(pair)
    beats = event['beats']
    require(type(beats) is list and 1 <= len(beats) <= MAX_TICKS, 'beats')
    plan = []
    for i, options in enumerate(beats):
        require(type(options) is list and 1 <= len(options) <= MAX_OPTIONS, f'beats[{i}]')
        choices, seen = [], set()
        for j, item in enumerate(options):
            op = operation(item, f'beats[{i}][{j}]')
            stamp = (op['bypass'], op.get('observer'))
            require(stamp not in seen, f'beats[{i}][{j}]')
            seen.add(stamp)
            choices.append(op)
        plan.append(choices)
    return declared, plan


def validate_tick(event):
    fields(event, ('kind', 'scene', 'key', 'version', 'tick', 'op'), label='trial')
    identifier(event['scene'], 'scene')
    identifier(event['key'], 'key')
    integer(event['version'], 'version', 0, 10000)
    integer(event['tick'], 'tick', 1, 10000)
    return operation(event['op'], 'op')


def validate_close(event):
    fields(event, ('kind', 'scene', 'key', 'version'), label='trial')
    identifier(event['scene'], 'scene')
    identifier(event['key'], 'key')
    integer(event['version'], 'version', 0, 10000)


def validate_query(event):
    fields(event, ('kind', 'scene'), ('version',), label='trial')
    identifier(event['scene'], 'scene')
    if 'version' in event:
        integer(event['version'], 'version', 0, 10000)


# --------------------------------------------------------------------------- #
# Frozen start and simulated tick per hidden parameter combination
# --------------------------------------------------------------------------- #

def check_start(config, state, swimmer, declared):
    """Order membership gate. Only the boolean leaves this function.

    The returned basis deliberately excludes the real orifice parameters:
    the signing side advances every hypothesis with its own declared
    combination and never carries the bench's true (k, Qmax) into its state.
    """
    groups = state['groups']
    swimmer_group = groups.get(swimmer)
    require(swimmer_group is not None and swimmer_group['active']
            and swimmer_group['position'] == 'D', 'swimmer')
    real_pair = (config['orifice']['k'], config['orifice']['Qmax'])
    if real_pair not in declared:
        raise Invalid('CANDIDATE_SET_MISMATCH', 'candidates')
    return {'types': deepcopy(config['types'])}


def observer_check(state, swimmer, observer):
    if observer is None:
        return None
    group = state['groups'].get(observer)
    require(group is not None and group['active'] and group['position'] == 'D'
            and observer != swimmer, 'observer')
    return observer


def freeze(state):
    return {'water': deepcopy(state['water']), 'groups': deepcopy(state['groups'])}


def _sim_config(basis, pair):
    return {'orifice': {'k': pair[0], 'Qmax': pair[1]}, 'types': basis['types']}

def _sim_event(key, op, observer):
    actions = {}
    if observer:
        actions[observer] = OBSERVER_REST
    return dict(key=key, bypass=op['bypass'], high=0, action='WAIT',
                power='KEEP', merge=[], actions=actions)


def simulate(basis, snapshot, pair, op, key='trial-sim'):
    """Advance one combination one tick; returns (new snapshot, q, reading).

    The swimmer always HOLDs; an observer (if any) RESTs and only its
    RESTED/NOT_CALM code leaves the simulation.
    """
    state = deepcopy(snapshot)
    observer = op.get('observer')
    event = _sim_event(key, op, observer)
    stages, _, _ = engine.advance('run', _sim_config(basis, pair), state, event)
    q = stages['orifice']['q']
    reading = None
    if observer:
        reading = stages['fish']['actions'][observer]['code']
        if reading not in OBSERVATION_CODES:  # pragma: no cover - REST in D only
            raise Invalid('TRIAL_STATE', reading)
    return freeze(state), q, reading


def predicted_swim(basis, snapshot, swimmer, pair):
    """The predicted swim tick carries no bypass and no other control."""
    state = deepcopy(snapshot)
    event = dict(key='trial-swim', bypass=0, high=0, action='WAIT',
                 power='KEEP', merge=[], actions={swimmer: 'SWIM'})
    stages, _, _ = engine.advance('run', _sim_config(basis, pair), state, event)
    return stages['fish']['actions'][swimmer]['code'] == 'SWAM'


def verdict(basis, snapshots, swimmer, survivors):
    outcomes = {pair: predicted_swim(basis, snapshots[pair], swimmer, pair)
                for pair in survivors}
    if all(outcomes.values()):
        return ALLOW
    if not any(outcomes.values()):
        return REJECT
    return None


# --------------------------------------------------------------------------- #
# Epistemic feasibility search
# --------------------------------------------------------------------------- #

def pair_key(pair):
    # Keep parameter tuples as whole elements: plain sorted() would flatten them.
    return list(pair)


def ordered(pairs):
    return tuple(sorted(pairs, key=pair_key))


def decode_pairs(rows):
    """Rebuild tuple-keyed maps/lists after a JSON canonical round trip."""
    return {tuple(json.loads(pair)): snapshot for pair, snapshot in rows.items()}


def _partition(basis, snapshots, survivors, op):
    buckets, detail = {}, {}
    for pair in survivors:
        new_snapshot, _q, reading = simulate(basis, snapshots[pair], pair, op)
        buckets.setdefault(reading, {})[pair] = new_snapshot
        detail[pair] = reading
    return buckets, detail


def can_finish(basis, plan, snapshots, swimmer, survivors, next_beat, target=None):
    """AND/OR search over the remaining plan beats.

    ``next_beat`` is the index of the first beat still to be played; the
    snapshots already reflect every beat before it. An option works only when
    every reading it can produce still admits a continuation. When ``target``
    is given, every reachable leaf must carry exactly that conclusion; without
    a target each leaf only has to be determinate (ALLOW or REJECT).
    """
    if not survivors:
        return False
    if next_beat >= len(plan):
        answer = verdict(basis, snapshots, swimmer, survivors)
        return answer is not None and (target is None or answer == target)
    for op in plan[next_beat]:
        buckets, _detail = _partition(basis, snapshots, survivors, op)
        if all(can_finish(basis, plan, bucket_snapshots, swimmer,
                          ordered(bucket_snapshots), next_beat + 1, target)
               for _reading, bucket_snapshots in buckets.items()):
            return True
    return False

def _option_key(option):
    return (option['op']['bypass'], option['op'].get('observer') or '')


def options(basis, plan, snapshots, swimmer, survivors, beat_index):
    """Feasible choices for the pending beat ``beat_index``, default first.

    An option is feasible when every reading it can produce still leads to a
    determinate conclusion (ALLOW or REJECT); the conclusion handed to the
    operator follows the reading actually observed. ``permit_certain`` marks
    the stronger case where every reading independently yields ALLOW, so the
    order can promise the swim no matter what is observed.
    """
    result = []
    for op in plan[beat_index]:
        buckets, _detail = _partition(basis, snapshots, survivors, op)
        readings = {}
        for reading, bucket in buckets.items():
            bucket_pairs = ordered(bucket)
            # Bucket state already consumed beat_index; continuation starts
            # at the next beat and only has to reach some determinate leaf.
            if not can_finish(basis, plan, bucket, swimmer, bucket_pairs,
                              beat_index + 1):
                break
            certain_allow = can_finish(basis, plan, bucket, swimmer, bucket_pairs,
                                       beat_index + 1, ALLOW)
            certain_reject = can_finish(basis, plan, bucket, swimmer, bucket_pairs,
                                        beat_index + 1, REJECT)
            readings[reading or 'NO_READING'] = {
                'survivors': [list(pair) for pair in bucket_pairs],
                'conclusion': ALLOW if certain_allow else REJECT,
            }
        else:
            permit_certain = all(item['conclusion'] == ALLOW for item in readings.values())
            result.append(dict(op=op, permit_certain=permit_certain, readings=readings))
    feasible = bool(result)
    # Stable default basis: prefer routes that guarantee the permit, then the
    # lexicographically smallest operation so the query never drifts.
    result.sort(key=lambda item: (not item['permit_certain'], _option_key(item)))
    default = result[0] if result else None
    return feasible, result, default


def plan_query(basis, plan, snapshots, swimmer, survivors, beat_index):
    survivors = ordered(survivors)
    feasible, choices, default = options(basis, plan, snapshots, swimmer,
                                         survivors, beat_index)
    answer = dict(code='TRIAL_QUERY', feasible=feasible, beat=beat_index + 1,
                  survivors=[list(pair) for pair in survivors], options=[])
    if default:
        answer['default'] = dict(op=default['op'],
                                 basis=PERMIT_CERTAIN if default['permit_certain'] else DETERMINATE)
    for item in choices:
        answer['options'].append(dict(op=item['op'],
                                      permit_certain=item['permit_certain'],
                                      readings=item['readings']))
    return answer


def plan_view(basis, plan, snapshots, swimmer, survivors, beat_index):
    """Stable, receipt-safe projection of the planning query (no simulated
    intermediates: the signing side never stores guessed flows or balances)."""
    query = plan_query(basis, plan, snapshots, swimmer, survivors, beat_index)
    return {key: query[key] for key in ('feasible', 'beat', 'survivors', 'options', 'default')
            if key in query}


def step(basis, plan, snapshots, swimmer, survivors, beat_index, op, actual_reading):
    """Commit one planned operation against the reading reality granted.

    The signing computation only consumes the observed action code; real
    flows and pool balances never enter the narrowing.
    """
    require(op in plan[beat_index], 'op')
    new_snapshots, narrowed = {}, set()
    for pair in survivors:
        snapshot, _q, reading = simulate(basis, snapshots[pair], pair, op)
        new_snapshots[pair] = snapshot
        if reading == actual_reading:
            narrowed.add(pair)
    require(narrowed, 'TRIAL_READING')
    return new_snapshots, ordered(narrowed)


def same_operation(chosen, op):
    return chosen['bypass'] == op['bypass'] and chosen.get('observer') == op.get('observer')
