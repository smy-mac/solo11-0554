"""Cohort actions and lineage shared by the fish and gate experiments."""
from .input import Invalid


def active(groups, position=None):
    return sorted(key for key, g in groups.items() if g['active'] and
                  (g['position'] == position if position else g['position'] != 'OUT'))


class Lineage:
    def __init__(self, key, groups, edges):
        self.key, self.groups, self.edges = key, groups, edges
        self.serial = 0

    def derive(self, action, parents, position, count):
        self.serial += 1
        key = f'e:{self.key}:{action}:{self.serial}'
        group = self.groups[parents[0]]
        self.groups[key] = dict(type=group['type'], E=group['E'], position=position,
                                count=count, active=True)
        for parent in parents:
            self.groups[parent]['active'] = False
            self.edges.append(dict(parent=parent, child=key, action=action))
        return key


def validate_references(mode, groups, event):
    for key in list(event.get('actions', {})) + event.get('merge', []):
        group = groups.get(key)
        if not group or not group['active'] or group['position'] == 'OUT':
            raise Invalid('GROUP_UNAVAILABLE', key)
        if mode == 'gate' and group['position'] != 'C':
            raise Invalid('CONTROL_POSITION', key)


def move(group, traits, requested, q, gate_action):
    position, energy = group['position'], group['E']
    result = dict(request=requested, before=dict(position=position, E=energy), code='HOLD')
    if position == 'U' and q >= traits['Ldrift']:
        group.update(position='D', E=max(0, energy - traits['J']))
        result.update(code='DRIFT', threshold=traits['Ldrift'], loss=energy - group['E'])
    elif requested == 'SWIM':
        if position != 'D':
            result['code'] = 'SWIM_POSITION'
        else:
            cost = traits['B'] + traits['a'] * max(0, q)
            result['cost'] = cost
            if energy >= cost:
                group.update(position='U', E=energy - cost)
                result['code'] = 'SWAM'
            else:
                result['code'] = 'LOW_SWIM_ENERGY'
    elif requested == 'REST':
        if position == 'C' and gate_action != 'WAIT':
            result['code'] = 'CHAMBER_BUSY'
        elif position != 'C' and abs(q) > traits['Lcalm']:
            result.update(code='NOT_CALM', threshold=traits['Lcalm'])
        else:
            group['E'] = min(traits['Emax'], energy + traits['R'])
            result.update(code='RESTED', recovered=group['E'] - energy)
    result['after'] = dict(position=group['position'], E=group['E'])
    return result


def merge(groups, lineage, pair):
    if not pair:
        return dict(code='NO_MERGE')
    left, right = (groups[key] for key in pair)
    if pair[0] == pair[1]:
        code = 'MERGE_SAME_GROUP'
    elif left['position'] != right['position'] or left['position'] not in ('D', 'U'):
        code = 'MERGE_POSITION'
    elif left['type'] != right['type']:
        code = 'MERGE_TYPE'
    elif left['E'] != right['E']:
        code = 'MERGE_ENERGY'
    else:
        child = lineage.derive('merge', pair, left['position'], left['count'] + right['count'])
        return dict(code='MERGED', parents=pair, child=child, count=groups[child]['count'])
    return dict(code=code, parents=pair)


def advance(mode, groups, types, lineage, event, q):
    positions = ('C',) if mode == 'gate' else ('D', 'U', 'C')
    starting = [key for key in active(groups) if groups[key]['position'] in positions]
    actions = event.get('actions', {})
    results = {}
    for key in starting:
        group = groups[key]
        results[key] = move(group, types[group['type']], actions.get(key, 'HOLD'), q,
                            event.get('action', 'WAIT'))
    outcome = dict(actions=results)
    if mode != 'gate':
        outcome['merge'] = merge(groups, lineage, event.get('merge', []))
    return outcome
