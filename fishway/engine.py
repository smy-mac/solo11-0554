"""Advance a single immutable-input experiment by one second."""
from copy import deepcopy
from . import chamber, cohorts, hydraulics, reset_contract


def initial(config):
    state = {}
    if 'water' in config:
        state['water'] = deepcopy(config['water'])
    if 'groups' in config:
        state['groups'] = {f"i:{g['id']}": dict(g, active=True) for g in config['groups']}
        for group in state['groups'].values():
            del group['id']
    if 'gate' in config:
        state.update(gate=dict(phase='LOAD', power='ON', batch=None), batches={}, contracts={})
    return state


def advance(mode, config, state, event):
    stages, legs, edges = {}, {}, []
    q = event.get('q', 0)
    gate = state.get('gate')
    if mode == 'gate' and ('reset' in event or (gate and gate.get('active_contract'))):
        stages, legs, closed = reset_contract.advance(state, config, event)
        if closed is not None:
            stages['gate']['closed_contract'] = closed
        return stages, legs, []
    if 'groups' in state:
        cohorts.validate_references(mode, state['groups'], event)
        lineage = cohorts.Lineage(event['key'], state['groups'], edges)
    if mode in ('gate', 'run'):
        stages['high'] = legs['high'] = hydraulics.high_side(state['water'], event.get('high', 0))
    if mode in ('water', 'run'):
        stages['orifice'] = legs['orifice'] = hydraulics.orifice(state['water'], **config['orifice'])
        q = stages['orifice']['q']
        stages['bypass'] = legs['bypass'] = hydraulics.transfer(state['water'], 'U', 'W', event.get('bypass', 0))
    if 'groups' in state:
        stages['fish'] = cohorts.advance(mode, state['groups'], config['types'], lineage, event, q)
        if mode == 'fish':
            stages['fish']['q'] = q
    if 'gate' in state:
        stages['gate'] = chamber.advance(state, config, lineage, event)
        if 'transfer' in stages['gate'] and stages['gate']['actual']:
            legs['gate'] = stages['gate']['transfer']
    return stages, legs, edges


def conservation(config, state):
    result = {}
    if 'water' in state:
        total = sum(b['V'] for b in state['water'].values())
        result['water'] = total
        if total != sum(b['V'] for b in config['water'].values()) or any(
                not 0 <= b['V'] <= b['M'] for b in state['water'].values()):
            raise RuntimeError('WATER_CONSERVATION')
    if 'groups' in state:
        groups = [g for g in state['groups'].values() if g['active']]
        counts = {p: sum(g['count'] for g in groups if g['position'] == p)
                  for p in (('D', 'U', 'C', 'OUT') if 'gate' in state else ('D', 'U'))
                  if p != 'D' or 'u_level' not in config}
        result['fish'] = counts
        if sum(counts.values()) != sum(g['count'] for g in config['groups']) or any(
                not 0 <= g['E'] <= config['types'][g['type']]['Emax'] for g in groups):
            raise RuntimeError('FISH_CONSERVATION')
    if 'gate' in state:
        batches = state['batches']
        open_batches = {key for key, b in batches.items() if b['status'] == 'OPEN'}
        batch = state['gate']['batch']
        if (open_batches != ({batch} if batch else set()) or
                sum(b['released'] for b in batches.values()) != counts['OUT'] or
                any(b['admitted'] != b['released'] for b in batches.values() if b['status'] == 'CLOSED') or
                (batches[batch]['admitted'] if batch else 0) != counts['C']):
            raise RuntimeError('BATCH_CONSERVATION')
    return result
