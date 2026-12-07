"""Robust reset contracts for the standalone gate.

A reset contract spans a fixed number of future ticks.  Each tick announces a
list of candidate ``high`` requests; the actual request is revealed one tick
at a time and every combination of candidates must remain serviceable.  The
gate stays powered for the whole contract and only the contract may schedule
``WAIT`` or ``DRAIN``.  Non-zero requests keep using the original high-side
water path and must be delivered in full (``hydraulics.high_side``).  On a
zero-request tick the operator may additionally create room by moving W->H,
bounded by the per-tick allowance granted when the contract was opened.

The planner here is deterministic: the same revealed prefix always leads to
the same booked decision, so audit replay reproduces every ledger entry.
"""
from functools import lru_cache
from .hydraulics import high_side, transfer

POLICY = 'EARLIEST_RESET'
POLICY_RULE = ('minimize the worst-case tick that returns the gate to LOAD; '
               'among tied plans drain as much chamber water as possible, '
               'then create as little extra W->H room as possible')
INFEASIBLE = 10 ** 9


def _bounds(water):
    return {name: (water[name]['V'], water[name]['M']) for name in ('C', 'H', 'W')}


class Planner:
    """Backward feasibility search over a fixed candidate list."""

    def __init__(self, bounds, rule, candidates, relief):
        self.bounds, self.rule = bounds, rule
        self.candidates, self.relief = candidates, relief
        self.n = len(candidates)

    def _relief_values(self, c, h, w, need):
        """Relevant W->H room amounts: full enumeration when small, else kinks."""
        physical = min(self.relief, w, self.bounds['H'][1] - h)
        if physical <= 64:
            return tuple(range(physical + 1))
        space0 = self.bounds['W'][1] - w
        h_space = self.bounds['H'][1] - h
        kinks = {0, physical, need,
                 self.rule['Pdrain'] - space0,
                 (c - self.rule['Vload']) - space0}
        for cand in self.candidates:
            for x in cand:
                if x < 0:
                    # Enough H headroom must exist to receive the W->H delivery.
                    kinks.add(-x - h_space)
                elif x > 0:
                    # Enough W room must exist to receive the H->W delivery.
                    kinks.add(x - space0)
        return tuple(sorted(r for r in (min(physical, max(0, k)) for k in kinks)
                            if 0 <= r <= physical))

    @lru_cache(maxsize=None)
    def feasible(self, i, c, h, w):
        if i >= self.n:
            return c == self.rule['Vload']
        if any(not 0 <= vol <= self.bounds[name][1]
               for name, vol in (('C', c), ('H', h), ('W', w))):
            return False
        for x in self.candidates[i]:
            for action in self._actions(i, x, c, h, w):
                c2, h2, w2 = self._apply(x, c, h, w, *action)
                if self.feasible(i + 1, c2, h2, w2):
                    break
            else:
                return False
        return True

    def _actions(self, i, x, c, h, w):
        if x > 0:
            # Full H->W delivery is mandatory: H must hold x and W must have room.
            if h < x or (self.bounds['W'][1] - w) < x:
                return ()
            reliefs = (0,)
        elif x < 0:
            # Full W->H delivery is mandatory (the original high-side path).
            if w < -x or (self.bounds['H'][1] - h) < -x:
                return ()
            reliefs = (0,)
        else:
            # W must absorb future positive H->W deliveries and all chamber water
            # above Vload; future negative requests send W->H and give that space
            # back.  Relief only has to cover the net requirement beyond W's free
            # room, so every relevant kink is kept in _relief_values.
            net_incoming = (c - self.rule['Vload']
                            + sum(max(0, y) for cand in self.candidates[i + 1:] for y in cand)
                            - sum(max(0, -y) for cand in self.candidates[i + 1:] for y in cand))
            need = max(0, net_incoming - (self.bounds['W'][1] - w))
            reliefs = self._relief_values(c, h, w, need)
        actions = []
        for relief in reliefs:
            # The high-side leg settles first, then optional relief, then chamber
            # draining into whatever W room remains.
            w_after_leg = w + max(x, 0) - max(-x, 0) - relief
            room = self.bounds['W'][1] - w_after_leg
            maximum = min(self.rule['Pdrain'], c - self.rule['Vload'], max(0, room))
            for drain in sorted({0, maximum}):
                actions.append((relief, drain))
        return actions

    def _apply(self, x, c, h, w, relief, drain):
        h2, w2 = h, w
        if x == 0 and relief:
            h2 += relief
            w2 -= relief
        elif x > 0:
            h2 -= x
            w2 += x
        else:
            h2 += -x
            w2 -= -x
        return c - drain, h2, w2 + drain

    @lru_cache(maxsize=None)
    def finish(self, i, c, h, w):
        """Worst-case remaining ticks until LOAD under the booked policy."""
        if c == self.rule['Vload']:
            return 0
        if i >= self.n or not self.feasible(i, c, h, w):
            return INFEASIBLE
        worst = 0
        for x in self.candidates[i]:
            best = None
            for relief, drain in self._actions(i, x, c, h, w):
                c2, h2, w2 = self._apply(x, c, h, w, relief, drain)
                if not self.feasible(i + 1, c2, h2, w2):
                    continue
                score = (1 if drain else 0) + self.finish(i + 1, c2, h2, w2)
                if best is None or score < best[0]:
                    best = (score, relief, drain)
            worst = max(worst, best[0])
        return worst

    def decide(self, i, x, c, h, w):
        options = []
        for relief, drain in self._actions(i, x, c, h, w):
            c2, h2, w2 = self._apply(x, c, h, w, relief, drain)
            if not self.feasible(i + 1, c2, h2, w2):
                continue
            options.append((self.finish(i + 1, c2, h2, w2), -drain, relief, drain))
        if not options:
            return None
        _, _, relief, drain = min(options)
        return relief, drain


def _validate_spec(event):
    spec = event.get('reset')
    if not isinstance(spec, dict) or set(spec) != {'ticks', 'candidates', 'relief'}:
        return False
    ticks, candidates, relief = spec['ticks'], spec['candidates'], spec['relief']
    if (not isinstance(ticks, int) or not 1 <= ticks <= 6 or
            not isinstance(relief, int) or not 0 <= relief <= 1_000_000 or
            not isinstance(candidates, list) or len(candidates) != ticks):
        return False
    for cand in candidates:
        if (not isinstance(cand, list) or not 1 <= len(cand) <= 3 or
                any(not isinstance(x, int) or not -1_000_000 <= x <= 1_000_000
                    for x in cand) or len(set(cand)) != len(cand)):
            return False
    return True


def openable(water, rule, candidates, relief):
    planner = Planner(_bounds(water), rule, candidates, relief)
    c, h, w = (water[name]['V'] for name in ('C', 'H', 'W'))
    return planner.feasible(0, c, h, w), planner


def advance(state, config, event):
    """Process one contract tick; raises Invalid for every rejected tick."""
    from .input import Invalid
    water, gate = state['water'], state['gate']
    rule = config['gate']
    opening = 'reset' in event
    if opening:
        if not _validate_spec(event):
            raise Invalid('INVALID_INPUT', 'reset')
        if state.get('contracts'):
            raise Invalid('RESET_OPEN', 'reset')
        if gate['phase'] != 'RESET':
            raise Invalid('RESET_PHASE', gate['phase'])
        if gate['power'] != 'ON':
            raise Invalid('RESET_POWER', gate['power'])
        if event.get('power', 'KEEP') != 'KEEP' or event.get('action', 'WAIT') != 'WAIT' \
                or event.get('actions'):
            raise Invalid('RESET_CONTROL', 'reset')
        spec = event['reset']
        candidates, relief_limit = spec['candidates'], spec['relief']
        ok, planner = openable(water, rule, candidates, relief_limit)
        if not ok:
            raise Invalid('RESET_INFEASIBLE', 'reset')
        x = event.get('high', 0)
        if x not in candidates[0]:
            raise Invalid('RESET_CANDIDATE', 'high')
        contract_id = event['key']
        record = dict(id=contract_id, ticks=spec['ticks'], candidates=candidates,
                      relief_limit=relief_limit, policy=POLICY, rule=POLICY_RULE,
                      tick=1, remaining=spec['ticks'],
                      relief_used=0, drained=0, phase='ACTIVE')
        state.setdefault('contracts', {})[contract_id] = record
        contracts = state['contracts']
        gate['active_contract'] = contract_id
    else:
        contracts = state.get('contracts') or {}
        if not contracts:
            raise Invalid('RESET_OPEN', 'reset')
        if event.get('power', 'KEEP') != 'KEEP' or 'action' in event or event.get('actions'):
            raise Invalid('RESET_CONTROL', 'action')
        if gate['power'] != 'ON':
            raise Invalid('RESET_POWER', gate['power'])
        record = next(iter(contracts.values()))
        candidates, relief_limit = record['candidates'], record['relief_limit']
        i = record['tick'] - 1
        x = event.get('high', 0)
        if x not in candidates[i]:
            raise Invalid('RESET_CANDIDATE', 'high')
        planner = Planner(_bounds(water), rule, candidates, relief_limit)
        if not planner.feasible(i, *(water[name]['V'] for name in ('C', 'H', 'W'))):
            raise Invalid('RESET_INFEASIBLE', 'reset')
    i = record['tick']
    c, h, w = (water[name]['V'] for name in ('C', 'H', 'W'))
    relief, drain = planner.decide(i - 1, x, c, h, w)
    if relief is None:
        raise Invalid('RESET_INFEASIBLE', 'reset')
    before = dict(gate)
    balances_before = {name: water[name]['V'] for name in 'CHW'}
    if x:
        high = high_side(water, x)
        high_leg = dict(high)
    else:
        high = dict(request=0, signed_request=0, actual=0,
                    before={name: water[name]['V'] for name in ('H', 'W')},
                    after={name: water[name]['V'] for name in ('H', 'W')},
                    limits={}, binding=[], code='NO_REQUEST',
                    source=None, target=None)
        high_leg = None
    extra = None
    if relief:
        extra = transfer(water, 'W', 'H', relief)
    gate_leg = transfer(water, 'C', 'W', drain,
                        LOAD_VOLUME=water['C']['V'] - rule['Vload'])
    gate['phase'] = 'LOAD' if water['C']['V'] == rule['Vload'] else 'RESET'
    back_to_load = gate['phase'] == 'LOAD'

    record['tick'] += 1
    record['remaining'] -= 1
    record['relief_used'] += relief
    record['drained'] += drain
    closing = record['remaining'] == 0
    closed_snapshot = None
    if closing:
        record['phase'] = 'CLOSED'
        closed_snapshot = {record['id']: dict(record)}
        contracts.clear()
        gate.pop('active_contract', None)
    else:
        gate['active_contract'] = record['id']
    record['back_to_load'] = back_to_load
    stages = {
        'high': high,
        'gate': dict(request='DRAIN' if drain else 'WAIT', power_request=event.get('power', 'KEEP'),
                     before=before, after=gate.copy(),
                     balances_before=balances_before,
                     balances_after={name: water[name]['V'] for name in 'CHW'},
                     batch=gate['batch'], actual=drain, blocks=[],
                     transfer=gate_leg, extra_relief=extra,
                     code='DRAINED' if drain else 'WAIT',
                     contract=dict(id=record['id'], opening=opening, tick=i,
                                   remaining=record['remaining'],
                                   candidates=candidates, request=x,
                                   relief_limit=relief_limit, relief=relief,
                                   relief_used=record['relief_used'],
                                   drained=record['drained'],
                                   back_to_load=back_to_load,
                                   policy=POLICY, rule=POLICY_RULE,
                                   status=record['phase'])),
    }
    legs = {'high': high_leg} if high_leg else {}
    if extra:
        legs['relief'] = extra
    if drain:
        legs['gate'] = gate_leg
    return stages, legs, closed_snapshot
