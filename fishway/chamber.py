"""Single-chamber cycle and fish batch accounting."""
from fractions import Fraction
from . import routing
from .cohorts import active
from .hydraulics import balance, level, transfer


def admit(state, config, lineage, event, inside, result):
    water, groups, gate = state['water'], state['groups'], state['gate']
    rule = config['gate']
    u = level(water['U']) if 'U' in water else Fraction(config['u_level'])
    c = level(water['C'])
    remaining = max(0, min(rule['N'], water['C']['V'] // rule['F']) - inside)
    result.update(levels={'U': str(u), 'C': str(c)}, difference=str(abs(u-c)),
                  tolerance=rule['Tin'], capacity=remaining)
    candidates = active(groups, 'U')
    if gate['phase'] != 'LOAD':
        return 'ADMIT_PHASE'
    if abs(u-c) > rule['Tin']:
        return 'INLET_LEVEL'
    if not remaining:
        return 'NO_CAPACITY'
    if not candidates:
        return 'NO_CANDIDATES'
    if gate['batch'] is None:
        gate['batch'] = event['key']
        state['batches'][gate['batch']] = dict(status='OPEN', admitted=0, released=0)
    batch = state['batches'][gate['batch']]
    result['loads'] = []
    for key in candidates:
        if not remaining:
            break
        group = groups[key]
        count = min(remaining, group['count'])
        if count == group['count']:
            group['position'] = 'C'
            loaded = key
        else:
            loaded = lineage.derive('split', [key], 'C', count)
            lineage.derive('split', [key], 'U', group['count'] - count)
        result['loads'].append(dict(parent=key, loaded=loaded, count=count, batch=gate['batch']))
        remaining -= count
        batch['admitted'] += count
        result['actual'] += count
    return 'ADMITTED'


def release(state, config, occupants, result, event=None, lineage=None):
    water, groups, gate = state['water'], state['groups'], state['gate']
    rule = config['gate']
    h, c = level(water['H']), level(water['C'])
    low = {key: dict(E=groups[key]['E'], minimum=config['types'][groups[key]['type']]['Emin'])
           for key in occupants if groups[key]['E'] < config['types'][groups[key]['type']]['Emin']}
    result.update(levels={'H': str(h), 'C': str(c)}, difference=str(abs(h-c)),
                  tolerance=rule['Tout'], low_energy=low)
    checks = [('POWER_OFF', gate['power'] == 'OFF'), ('RELEASE_PHASE', gate['phase'] != 'READY'),
              ('NOT_TOP_VOLUME', water['C']['V'] != rule['Vtop']),
              ('OUTLET_LEVEL', abs(h-c) > rule['Tout']), ('LOW_RELEASE_ENERGY', bool(low))]
    result['blocks'] = [code for code, failed in checks if failed]
    if result['blocks']:
        return result['blocks'][0]
    verdict = routing.evaluate(state, event or {}, occupants, result, lineage)
    if verdict is not None:
        blocked_code, info = verdict
        result['routing'] = info
        if blocked_code is not None:
            return blocked_code
        route = info['destination']
    else:
        route = routing.RIVER
    # Route tokens name the destination; group positions use the bench's
    # position codes: river handover -> OUT, observation tank -> O.
    target_position = 'O' if route == routing.OBSERVE else 'OUT'
    batch_id = gate['batch']
    batch = state['batches'][batch_id]
    result['releases'] = []
    drill = state.get('routing') is not None
    for key in occupants:
        group = groups[key]
        group['position'] = target_position
        result['actual'] += group['count']
        row = dict(group=key, count=group['count'], batch=batch_id)
        if drill:
            row['destination'] = route
        result['releases'].append(row)
    batch.update(status='CLOSED', released=result['actual'])
    if state.get('routing'):
        routing.commit(state['routing'], batch_id, route, occupants, result['actual'],
                       result['routing'], event or {})
        batch['destination'] = route
        batch['mark_upper'] = result['routing'].get('cumulative_upper')
    gate.update(phase='RESET', batch=None)
    return 'RELEASED'


def pump(state, rule, action, inside, result):
    water, gate = state['water'], state['gate']
    volume = water['C']['V']
    if action == 'FILL':
        if gate['phase'] not in ('LOAD', 'FILLING'):
            return 'FILL_PHASE'
        if not inside:
            return 'EMPTY_CHAMBER'
        leg = transfer(water, 'H', 'C', rule['Pfill'], TOP_VOLUME=rule['Vtop'] - volume)
        gate['phase'] = 'READY' if water['C']['V'] == rule['Vtop'] else 'FILLING'
        code = 'FILLED' if leg['actual'] else 'NO_SUPPLY'
    else:
        if gate['phase'] != 'RESET':
            return 'DRAIN_PHASE'
        leg = transfer(water, 'C', 'W', rule['Pdrain'], LOAD_VOLUME=volume - rule['Vload'])
        gate['phase'] = 'LOAD' if water['C']['V'] == rule['Vload'] else 'RESET'
        code = 'DRAINED' if leg['actual'] else 'RECOVERY_FULL'
    result.update(transfer=leg, actual=leg['actual'])
    return code


def advance(state, config, lineage, event):
    water, gate, groups = state['water'], state['gate'], state['groups']
    action, power = event.get('action', 'WAIT'), event.get('power', 'KEEP')
    names = {'ADMIT': ('U', 'C'), 'FILL': ('H', 'C'), 'RELEASE': ('C', 'H'),
             'DRAIN': ('C', 'W'), 'WAIT': ('C',)}[action]
    names = [name for name in names if name in water]
    result = dict(request=action, power_request=power, before=gate.copy(),
                  balances_before=balance(water, *names), actual=0, blocks=[])
    if power != 'KEEP':
        gate['power'] = power
    occupants = active(groups, 'C')
    inside = sum(groups[key]['count'] for key in occupants)
    if action == 'WAIT':
        code = 'WAIT'
    elif action == 'RELEASE':
        code = release(state, config, occupants, result, event, lineage)
    elif gate['power'] == 'OFF':
        code = 'POWER_OFF'
    elif action == 'ADMIT':
        code = admit(state, config, lineage, event, inside, result)
    else:
        code = pump(state, config['gate'], action, inside, result)
    if code not in ('WAIT', 'ADMITTED', 'FILLED', 'RELEASED', 'DRAINED') and not result['blocks']:
        result['blocks'] = [code]
    return dict(result, code=code, after=gate.copy(), batch=gate['batch'] or result['before']['batch'],
                balances_after=balance(water, *names))
