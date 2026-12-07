"""Optional synthetic diversion drill for the ``run`` workbench.

The drill keeps a *synthetic* mark accounting layer that is independent of
species and stamina.  A create event opts in by carrying a ``routing``
(or ``drill``) block::

    "routing": {
      "marked": {"a": 1, "b": 0},   # exact marked fish in each initial group
      "mark_limit": 1,              # whole-session cap on marked river entry
      "observe_capacity": 2         # observation tank capacity in fish
    }

The provenance graph (merge/split edges from :mod:`fishway.cohorts`) carries
mark-flow constraints.  For a release to the river the answer is the maximum
number of marked fish that can simultaneously sit in *all already river-bound
groups plus the proposed batch* under one feasible allocation.  That joint
optimum is an integer max-flow on the provenance graph; summing per-batch
upper bounds would count the same marked fish twice.
"""
import sys
from copy import deepcopy
from pathlib import Path

from .input import Invalid, integer

sys.setrecursionlimit(1_000_000)

RIVER = 'river'
OBSERVE = 'observe'
ROUTES = (RIVER, OBSERVE)

# Stable reason codes surfaced in gate receipts.
MARK_LIMIT = 'MARK_LIMIT'
OBSERVE_CAPACITY = 'OBSERVE_CAPACITY'
ROUTE_REQUIRED = 'ROUTE_REQUIRED'
TOO_MANY_CHOICES = 'TOO_MANY_CHOICES'

CHOICE_LIMIT = 12

_MARKED_KEYS = ('marked', 'marks', 'marked_counts', 'mark_counts',
                'marked_fish', 'tags', 'markers')
_LIMIT_KEYS = ('mark_limit', 'mark_quota', 'marked_limit', 'mark_cap',
               'marked_cap', 'quota', 'max_marked', 'marked_total_limit')
_CAP_KEYS = ('observe_capacity', 'observation_capacity', 'tank_capacity',
             'holding_capacity', 'observe_tank_capacity', 'observe_tank',
             'observation_tank_capacity')
_ROUTE_ALIASES = {
    'river': RIVER, 'r': RIVER, 'out': RIVER, 'channel': RIVER,
    '河道': RIVER,
    'observe': OBSERVE, 'observation': OBSERVE, 'tank': OBSERVE,
    'holding': OBSERVE, 'hold': OBSERVE, 'o': OBSERVE,
    '留观': OBSERVE, '槽': OBSERVE,
}


class _Flow:
    """Tiny integer Dinic max-flow; edges are ``[to, residual, reverse_index]``."""

    def __init__(self, n):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add(self, u, v, capacity):
        if not capacity:
            return
        forward = [v, int(capacity), len(self.graph[v])]
        backward = [u, 0, len(self.graph[u])]
        self.graph[u].append(forward)
        self.graph[v].append(backward)

    def max_flow(self, source, sink):
        total = 0
        inf = 10 ** 18
        while True:
            level = [-1] * self.n
            level[source] = 0
            queue = [source]
            head = 0
            while head < len(queue):
                u = queue[head]
                head += 1
                for v, capacity, _ in self.graph[u]:
                    if capacity > 0 and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[sink] < 0:
                return total
            next_edge = [0] * self.n

            def dfs(u, pushed):
                if u == sink:
                    return pushed
                while next_edge[u] < len(self.graph[u]):
                    edge = self.graph[u][next_edge[u]]
                    v, capacity, reverse_index = edge
                    if capacity > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(pushed, capacity))
                        if sent:
                            edge[1] -= sent
                            self.graph[v][reverse_index][1] += sent
                            return sent
                    next_edge[u] += 1
                return 0

            while True:
                pushed = dfs(source, inf)
                if not pushed:
                    break
                total += pushed


def _first(mapping, keys):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def normalize_route(value):
    """Normalize a destination marker; ``None`` means no destination given."""
    if value is None:
        return None
    if type(value) is not str:
        raise Invalid('INVALID_INPUT', 'route')
    normalized = _ROUTE_ALIASES.get(value.strip().lower())
    if normalized is None:
        raise Invalid('INVALID_INPUT', 'route')
    return normalized


def extract_policy(event):
    """Return the normalized drill policy for a create event, or ``None``.

    The drill is opt-in: ordinary ``run`` creates carry none of the routing
    fields and keep the legacy format and behaviour.
    """
    if type(event) is not dict or event.get('kind') != 'create':
        return None
    raw = event.get('routing')
    if raw is None:
        raw = event.get('drill')
    if raw is None:
        flat = {key: event[key] for key in (*_MARKED_KEYS, *_LIMIT_KEYS, *_CAP_KEYS)
                if key in event}
        raw = flat or None
    if raw is None:
        return None
    if type(raw) is not dict:
        raise Invalid('INVALID_INPUT', 'routing')

    marked_raw = _first(raw, _MARKED_KEYS)
    if marked_raw is None:
        raise Invalid('INVALID_INPUT', 'routing.marked')
    if type(marked_raw) is not dict or not marked_raw:
        raise Invalid('INVALID_INPUT', 'routing.marked')

    groups = {g['id']: g for g in event.get('groups', [])}
    marked = {}
    for gid, count in marked_raw.items():
        if type(gid) is not str or not gid:
            raise Invalid('INVALID_INPUT', 'routing.marked')
        clean = gid[2:] if gid.startswith('i:') else gid
        if clean not in groups:
            raise Invalid('GROUP_UNAVAILABLE', gid)
        if type(count) is not int or isinstance(count, bool) or not (0 <= count <= groups[clean]['count']):
            raise Invalid('INVALID_INPUT', f'routing.marked.{gid}')
        marked[clean] = count

    limit = _first(raw, _LIMIT_KEYS)
    if limit is None:
        raise Invalid('INVALID_INPUT', 'routing.mark_limit')
    integer(limit, 'routing.mark_limit', 0, 1_000_000)

    capacity = _first(raw, _CAP_KEYS)
    if capacity is None:
        raise Invalid('INVALID_INPUT', 'routing.observe_capacity')
    integer(capacity, 'routing.observe_capacity', 0, 1_000_000)

    return {
        'marked': marked,
        'root_marks': {f'i:{gid}': count for gid, count in marked.items()},
        'mark_limit': limit,
        'observe_capacity': capacity,
    }


def new_book(policy):
    """Mutable per-scene routing ledger carried in versioned state."""
    return {
        'policy': policy,
        'edges': [],
        'river_groups': [],
        'tank_groups': [],
        'river_fish': 0,
        'tank_fish': 0,
        'batches': {},
        'decisions': [],
    }


def sync_edges(book, edges):
    """Merge the current tick's provenance edges into the routing book."""
    if not book:
        return
    for edge in edges or []:
        book['edges'].append({'parent': edge['parent'], 'child': edge['child'],
                              'action': edge['action']})


def cumulative_upper_bound(groups, book, query, extra_edges=()):
    """Max marked count jointly feasible for every group key in ``query``.

    Builds the mark-flow network over the provenance DAG: exact root supplies
    are the configured initial marked counts, provenance edges carry the
    cohort fish counts as capacities, and only the query groups drain to the
    sink.  The Q-only max flow is exactly the optimum of the full fixed-supply
    allocation (verified against a lower-bound circulation oracle on random
    merge/split graphs).
    """
    query = [key for key in query if key in groups and groups[key].get('active', True)]
    if not query:
        return 0
    keys = list(groups.keys())
    index = {key: i for i, key in enumerate(keys)}
    source = len(keys)
    sink = source + 1
    flow = _Flow(len(keys) + 2)

    for root, marks in book['policy'].get('root_marks', {}).items():
        if marks and root in index:
            flow.add(source, index[root], marks)

    for edge in (*book.get('edges', ()), *extra_edges):
        parent, child = edge['parent'], edge['child']
        if parent in index and child in index:
            capacity = min(groups[parent]['count'], groups[child]['count'])
            flow.add(index[parent], index[child], capacity)

    for key in query:
        flow.add(index[key], sink, groups[key]['count'])

    return flow.max_flow(source, sink)


def _decision(event, batch_id, route, occupants, inside, upper, accepted, code=None):
    return {
        'version': event.get('version', 0) + 1 if isinstance(event.get('version'), int) else None,
        'tick': event.get('tick'),
        'batch': batch_id,
        'destination': route,
        'groups': list(occupants),
        'count': inside,
        'cumulative_upper': upper,
        'mark_limit': None,  # filled by caller
        'accepted': accepted,
        **({'blocks': [code]} if code else {}),
    }


def evaluate(state, event, occupants, result, lineage=None):
    """Adjudicate a physical-check-passing RELEASE for the drill.

    Returns ``None`` when the scene has no drill book (legacy release).
    On rejection returns ``(reason_code, info)`` and appends the blocking
    code to ``result['blocks']``; on acceptance returns ``(None, info)``.
    The caller performs the actual group handover and then calls
    :func:`commit`.
    """
    book = state.get('routing')
    if book is None:
        return None
    route = normalize_route(event.get('route', event.get('destination')))
    if route not in ROUTES:
        raise Invalid(ROUTE_REQUIRED, 'route')

    groups = state['groups']
    inside = sum(groups[key]['count'] for key in occupants)
    batch_id = state['gate']['batch']
    policy = book['policy']
    extra = list(lineage.edges) if lineage is not None else ()

    if route == RIVER:
        query = [*book['river_groups'], *occupants]
        upper = cumulative_upper_bound(groups, book, query, extra)
        accepted = upper <= policy['mark_limit']
        info = {
            'destination': RIVER,
            'cumulative_upper': upper,
            'mark_limit': policy['mark_limit'],
            'river_fish_total': book['river_fish'] + inside,
            'observation_fish_total': book['tank_fish'],
            'observation_capacity': policy['observe_capacity'],
            'query_groups': query,
            'accepted': accepted,
        }
        record = _decision(event, batch_id, RIVER, occupants, inside, upper, accepted,
                           None if accepted else MARK_LIMIT)
        record['mark_limit'] = policy['mark_limit']
        book['decisions'].append(record)
        if not accepted:
            result['blocks'].append(MARK_LIMIT)
            return MARK_LIMIT, info
        return None, info

    free = policy['observe_capacity'] - book['tank_fish']
    accepted = inside <= free
    info = {
        'destination': OBSERVE,
        'cumulative_upper': None,
        'mark_limit': policy['mark_limit'],
        'river_fish_total': book['river_fish'],
        'observation_fish_total': book['tank_fish'] + inside if accepted else book['tank_fish'],
        'observation_capacity': policy['observe_capacity'],
        'observation_free': free,
        'requested': inside,
        'accepted': accepted,
    }
    record = _decision(event, batch_id, OBSERVE, occupants, inside, None, accepted,
                       None if accepted else OBSERVE_CAPACITY)
    record['mark_limit'] = policy['mark_limit']
    record['observe_capacity'] = policy['observe_capacity']
    record['observation_free'] = free
    book['decisions'].append(record)
    if not accepted:
        result['blocks'].append(OBSERVE_CAPACITY)
        return OBSERVE_CAPACITY, info
    return None, info


def commit(book, batch_id, route, occupants, inside, info, event):
    """Record a successful whole-batch handover in the routing book."""
    book['batches'][batch_id] = {
        'destination': route,
        'count': inside,
        'cumulative_upper': info.get('cumulative_upper'),
        'version': event.get('version', 0) + 1 if isinstance(event.get('version'), int) else None,
        'tick': event.get('tick'),
        'groups': list(occupants),
    }
    if route == RIVER:
        book['river_groups'].extend(occupants)
        book['river_fish'] += inside
    else:
        book['tank_groups'].extend(occupants)
        book['tank_fish'] += inside
    # The matching accepted decision was appended by evaluate; mark its totals.
    for record in reversed(book['decisions']):
        if record.get('batch') == batch_id and record.get('accepted'):
            record['river_fish_total'] = book['river_fish']
            record['observation_fish_total'] = book['tank_fish']
            break


def public_book(book):
    """JSON-safe read model for ``show``."""
    if not book:
        return None
    return {
        'policy': book['policy'],
        'river': {'fish': book['river_fish'], 'groups': list(book['river_groups']),
                  'batches': {k: v for k, v in book['batches'].items()
                              if v['destination'] == RIVER}},
        'observation': {'occupied': book['tank_fish'],
                        'capacity': book['policy']['observe_capacity'],
                        'groups': list(book['tank_groups']),
                        'batches': {k: v for k, v in book['batches'].items()
                                    if v['destination'] == OBSERVE}},
        'batches': deepcopy(book['batches']),
        'decisions': deepcopy(book['decisions']),
    }


# ---------------------------------------------------------------------------
# Read-only rehearsal of an ordered operation sheet
# ---------------------------------------------------------------------------

_CONTROL_KEYS = ('action', 'power', 'high', 'bypass', 'actions', 'merge', 'route',
                 'destination')
_MERGE_MARKERS = ('merge_choice', 'choose_merge', 'merge_optional', 'optional_merge')
_ROUTE_MARKERS = ('route_choice', 'destination_choice', 'choose_route',
                  'route_optional', 'optional_route')


def _sheet_ticks(raw):
    if isinstance(raw, list):
        return raw
    if type(raw) is dict:
        for key in ('ticks', 'events', 'operations', 'sheet', 'steps'):
            if isinstance(raw.get(key), list):
                return raw[key]
    raise Invalid('INVALID_INPUT', 'sheet')


def parse_sheet(raw):
    """Validate a rehearsal sheet and return ``(ticks, slots)``.

    A slot is ``(tick_index, kind, payload)`` where kind is ``'merge'`` with
    payload the two group ids or ``'route'`` with no payload.  At most
    :data:`CHOICE_LIMIT` slots are allowed.
    """
    ticks = _sheet_ticks(raw)
    if not ticks:
        raise Invalid('INVALID_INPUT', 'sheet.ticks')
    slots = []
    parsed = []
    for i, tick in enumerate(ticks):
        if type(tick) is not dict:
            raise Invalid('INVALID_INPUT', f'sheet.ticks[{i}]')
        item = {'index': i, 'tick': tick, 'merge_pair': None, 'route_slot': False,
                'fixed_route': None, 'fixed_merge': None}

        merge_value = tick.get('merge', [])
        merge_pair = None
        merge_is_choice = False
        for marker in _MERGE_MARKERS:
            if tick.get(marker) is True:
                merge_is_choice = True
        if isinstance(merge_value, list) and len(merge_value) == 2 and \
                all(type(x) is str for x in merge_value):
            merge_pair = list(merge_value)
            if tick.get('merge_choice') is True or tick.get('choose_merge') is True:
                merge_is_choice = True
        elif isinstance(merge_value, dict):
            pair = _first(merge_value, ('pair', 'ids', 'groups', 'merge'))
            if isinstance(pair, list) and len(pair) == 2:
                merge_pair = list(pair)
            if merge_value.get('choice') is True or merge_value.get('optional') is True \
                    or merge_value.get('choices'):
                merge_is_choice = True
        elif isinstance(tick.get('merge_choice'), list) and len(tick['merge_choice']) == 2:
            merge_pair = list(tick['merge_choice'])
            merge_is_choice = True

        if merge_is_choice:
            if merge_pair is None:
                raise Invalid('INVALID_INPUT', f'sheet.ticks[{i}].merge_choice')
            item['merge_pair'] = merge_pair
            slots.append((i, 'merge', merge_pair))
        elif isinstance(merge_value, list) and len(merge_value) == 2:
            item['fixed_merge'] = merge_pair

        route_marker = any(tick.get(marker) is True for marker in _ROUTE_MARKERS)
        route_value = tick.get('route', tick.get('destination'))
        route_is_choice = route_marker
        if isinstance(route_value, dict):
            if route_value.get('choice') is True or route_value.get('optional') is True \
                    or route_value.get('choices'):
                route_is_choice = True
            fixed = normalize_route(route_value.get('value') or route_value.get('route'))
            if fixed is not None:
                item['fixed_route'] = fixed
        elif route_value is not None and not route_is_choice:
            item['fixed_route'] = normalize_route(route_value)
        if route_is_choice:
            item['route_slot'] = True
            slots.append((i, 'route', None))

        parsed.append(item)

    if len(slots) > CHOICE_LIMIT:
        raise Invalid(TOO_MANY_CHOICES, f'{len(slots)}>{CHOICE_LIMIT}')
    return parsed, slots


def _resolved_event(scene, mask, slot_bits, item, base_version, path_id):
    """Build the concrete tick event for one enumeration path."""
    tick = item['tick']
    event = {'kind': 'tick', 'scene': scene,
             'key': f'rh-{path_id:04d}-t{item["index"] + 1}',
             'version': base_version + item['index'],
             'tick': base_version + item['index'] + 1}
    for key in _CONTROL_KEYS:
        if key in tick and key not in ('merge', 'route', 'destination'):
            event[key] = deepcopy(tick[key])
    if 'action' not in event:
        event['action'] = 'WAIT'

    merge_bit = slot_bits.get((item['index'], 'merge'))
    if item['merge_pair'] is not None and merge_bit is not None:
        # bit value 0 -> perform the sheet merge; 1 -> skip it
        event['merge'] = item['merge_pair'] if merge_bit == 0 else []
    elif item['fixed_merge'] is not None:
        event['merge'] = item['fixed_merge']
    route_bit = slot_bits.get((item['index'], 'route'))
    if item['route_slot'] and route_bit is not None:
        # bit value 0 -> river; 1 -> observation
        event['route'] = RIVER if route_bit == 0 else OBSERVE
    elif item['fixed_route'] is not None:
        event['route'] = item['fixed_route']
    return event


def _path_completed(stages, item, event):
    gate = stages.get('gate') or {}
    action = event.get('action', 'WAIT')
    if action == 'ADMIT' and gate.get('code') != 'ADMITTED':
        return False, f"ADMIT:{gate.get('code')}"
    if action == 'FILL' and gate.get('code') != 'FILLED':
        return False, f"FILL:{gate.get('code')}"
    if action == 'DRAIN' and gate.get('code') != 'DRAINED':
        return False, f"DRAIN:{gate.get('code')}"
    if action == 'RELEASE' and gate.get('code') != 'RELEASED':
        return False, f"RELEASE:{gate.get('code')}"
    fish = stages.get('fish') or {}
    merge_stage = fish.get('merge')
    wants_merge = bool(event.get('merge'))
    if wants_merge and (not merge_stage or merge_stage.get('code') != 'MERGED'):
        return False, f"MERGE:{(merge_stage or {}).get('code')}"
    return True, None


def rehearse_sheet(config, base_state, raw_sheet, base_version=0):
    """Enumerate all choice assignments and return the non-dominated plans.

    Fully read-only with respect to the library: every path runs on a deep
    copy of ``base_state`` through the same :func:`fishway.engine.advance`
    rule path used by real submissions.
    """
    from . import engine  # local import avoids an import cycle at module load

    parsed, slots = parse_sheet(raw_sheet)
    scene = config['scene']
    k = len(slots)
    total_paths = 1 << k
    feasible = []

    # slot position by tick index for bit assignment
    for mask in range(total_paths):
        state = deepcopy(base_state)
        slot_bits = {}
        choices_made = []
        for position, (tick_index, kind, payload) in enumerate(slots):
            bit_value = (mask >> position) & 1
            slot_bits[(tick_index, kind)] = bit_value
            if kind == 'merge':
                choices_made.append({'tick': parsed[tick_index]['tick'].get('tick', tick_index + 1),
                                     'choice': 'merge' if bit_value == 0 else 'skip_merge',
                                     'pair': payload})
            else:
                choices_made.append({'tick': parsed[tick_index]['tick'].get('tick', tick_index + 1),
                                     'choice': RIVER if bit_value == 0 else OBSERVE})
        failure = None
        stages_trace = []
        for item in parsed:
            event = _resolved_event(scene, mask, slot_bits, item, base_version, mask)
            try:
                stages, _legs, _edges = engine.advance('run', config, state, event)
            except Invalid as exc:
                failure = f'{item["index"] + 1}:{exc.code}'
                break
            ok, reason = _path_completed(stages, item, event)
            stages_trace.append({'tick': event['tick'], 'action': event.get('action'),
                                 'code': (stages.get('gate') or {}).get('code'),
                                 'route': event.get('route')})
            if not ok:
                failure = reason
                break
        if failure is not None:
            continue

        book = state.get('routing')
        if book is None:
            # Drill sheet against a non-drill scene: nothing to compare.
            continue
        river = book['river_fish']
        upper = cumulative_upper_bound(state['groups'], book, list(book['river_groups']))
        sheet_events = []
        for item in parsed:
            ev = _resolved_event(scene, mask, slot_bits, item, base_version, mask)
            # Re-key the attached sheet with stable, submission-legal keys.
            ev['key'] = f'{scene[:20]}-rp{mask:04d}-t{item["index"] + 1}'
            sheet_events.append(ev)
        feasible.append({
            'mask': mask,
            'choices': choices_made,
            'river': river,
            'mark_upper': upper,
            'observation': book['tank_fish'],
            'observation_capacity': book['policy']['observe_capacity'],
            'decisions': deepcopy(book['decisions']),
            'trace': stages_trace,
            'sheet': sheet_events,
        })

    # Collapse identical objective pairs, keeping the first enumeration path
    # (mask order puts the sheet's primary option first: merge then river).
    by_pair = {}
    for path in feasible:
        pair = (path['river'], path['mark_upper'])
        by_pair.setdefault(pair, path)

    pairs = list(by_pair.values())
    frontier = []
    for candidate in pairs:
        cr, cu = candidate['river'], candidate['mark_upper']
        dominated = False
        for other in pairs:
            or_, ou = other['river'], other['mark_upper']
            if other is candidate:
                continue
            if or_ >= cr and ou <= cu and (or_ > cr or ou < cu):
                dominated = True
                break
        if not dominated:
            frontier.append(candidate)
    frontier.sort(key=lambda p: (-p['river'], p['mark_upper'], p['mask']))

    arrangements = []
    for order, path in enumerate(frontier, 1):
        arrangements.append({
            'id': f'A{order}',
            'river': path['river'],
            'mark_upper': path['mark_upper'],
            'observation': path['observation'],
            'observation_capacity': path['observation_capacity'],
            'choices': path['choices'],
            'decisions': path['decisions'],
            'sheet': path['sheet'],
        })
    return {
        'code': 'REHEARSE_OK',
        'scene': scene,
        'base_version': base_version,
        'choices': k,
        'paths_total': total_paths,
        'paths_feasible': len(feasible),
        'arrangements': arrangements,
    }


def rehearse(db, scene, version, sheet):
    """Convenience entry point accepting a sheet dict or a JSON path."""
    from .input import load
    from . import store
    if isinstance(sheet, (str, Path)):
        with open(sheet, encoding='utf-8') as stream:
            sheet = load(stream)
    return store.rehearse(db, scene, version, sheet)
