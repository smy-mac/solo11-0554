"""Strict parser and mode-specific event contract."""
import json
import re
from fractions import Fraction

LIMIT = 1_000_000
BODIES = {'water': 'DUW', 'fish': '', 'gate': 'CHW', 'run': 'DUCHW'}
ID = r'[A-Za-z0-9_-]{1,48}'


class Invalid(ValueError):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code, self.field = code, field


def require(ok, field):
    if not ok:
        raise Invalid('INVALID_INPUT', field)


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise Invalid('DUPLICATE_FIELD', key)
        result[key] = value
    return result


def reject_number(value):
    raise Invalid('INVALID_NUMBER', value)


def load(stream):
    return json.load(stream, object_pairs_hook=pairs, parse_float=reject_number,
                     parse_constant=reject_number)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                      allow_nan=False)


def fields(value, required=(), optional=(), label='event'):
    require(type(value) is dict, label)
    missing = set(required) - value.keys()
    extra = value.keys() - (set(required) | set(optional))
    require(not (missing or extra), f'{label}.{min(missing | extra)}' if missing or extra else label)


def integer(value, label, low=0, high=LIMIT):
    require(type(value) is int and low <= value <= high, label)


def identifier(value, label, pattern=ID):
    require(type(value) is str and re.fullmatch(pattern, value, re.ASCII), label)


def parameters(value, positive, nonnegative, label):
    fields(value, positive + nonnegative, label=label)
    for name, number in value.items():
        integer(number, f'{label}.{name}', int(name in positive))


def validate(mode, event):
    require(mode in BODIES, 'mode')
    require(type(event) is dict, 'event')
    kind = event.get('kind')
    require(kind in ('create', 'tick'), 'kind')
    common = ['kind', 'scene', 'key']
    (create if kind == 'create' else tick)(mode, event, common)
    identifier(event['scene'], 'scene')
    identifier(event['key'], 'key')


def create(mode, e, required):
    required = required + ['limit']
    optional = []
    if BODIES[mode]:
        required += ['water']
    if mode in ('water', 'run'):
        required += ['orifice']
    if mode != 'water':
        required += ['types', 'groups']
    if mode in ('gate', 'run'):
        required += ['gate']
    if mode == 'gate':
        required += ['u_level']
    if mode == 'run':
        optional += ['routing', 'drill', 'marked', 'marks', 'marked_counts', 'mark_counts',
                     'marked_fish', 'mark_limit', 'mark_quota', 'marked_limit', 'mark_cap',
                     'quota', 'observe_capacity', 'observation_capacity', 'tank_capacity',
                     'holding_capacity']
    fields(e, required, optional=optional)
    integer(e['limit'], 'limit', 1, 10000)
    if 'water' in e:
        fields(e['water'], BODIES[mode], label='water')
        for name, body in e['water'].items():
            fields(body, ('z', 'A', 'M', 'V'), label=name)
            integer(body['z'], name + '.z', -LIMIT)
            for key in ('A', 'M'):
                integer(body[key], name + '.' + key, 1)
            integer(body['V'], name + '.V', 0, body['M'])
    if 'orifice' in e:
        parameters(e['orifice'], ('k', 'Qmax'), (), 'orifice')
    if 'gate' in e:
        g = e['gate']
        parameters(g, ('N', 'F', 'Vload', 'Vtop', 'Pfill', 'Pdrain'), ('Tin', 'Tout'), 'gate')
        c = e['water']['C']
        require(g['Vload'] == c['V'] < g['Vtop'] <= c['M'], 'gate.Vload/Vtop')
    if 'u_level' in e:
        value = e['u_level']
        if type(value) is int:
            integer(value, 'u_level', -LIMIT, 2 * LIMIT)
        else:
            identifier(value, 'u_level', r'-?[0-9]{1,13}/[1-9][0-9]{0,6}')
            level = Fraction(value)
            require(-LIMIT <= level <= 2 * LIMIT and level.denominator <= LIMIT, 'u_level')
    if 'types' in e:
        require(type(e['types']) is dict, 'types')
        for name, traits in e['types'].items():
            identifier(name, 'type')
            parameters(traits, ('Emax', 'B', 'Ldrift', 'R'), ('a', 'J', 'Lcalm', 'Emin'), name)
            require(traits['Lcalm'] < traits['Ldrift'] and traits['Emin'] <= traits['Emax'], name)
        require(type(e['groups']) is list, 'groups')
        seen = set()
        total = 0
        for group in e['groups']:
            fields(group, ('id', 'type', 'position', 'count', 'E'), label='group')
            identifier(group['id'], 'group.id')
            identifier(group['type'], 'group.type')
            require(group['id'] not in seen and group['type'] in e['types'], 'group reference')
            seen.add(group['id'])
            require(group['position'] in (('U',) if mode == 'gate' else ('D', 'U')), 'group.position')
            integer(group['count'], 'count', 1, 10000)
            total += group['count']
            integer(group['E'], 'E', 0, e['types'][group['type']]['Emax'])
        require(total <= 10000, 'groups.total')


def reference(value):
    identifier(value, 'group reference', rf'(?:i:{ID}|e:{ID}:(?:split|merge):[1-9][0-9]*)')


def tick(mode, e, required):
    required = required + ['version', 'tick'] + (['q'] if mode == 'fish' else [])
    optional = {'water': ['bypass'], 'fish': ['actions', 'merge'],
                'gate': ['high', 'actions', 'power', 'action'],
                'run': ['bypass', 'high', 'actions', 'merge', 'power', 'action',
                        'route', 'destination']}[mode]
    fields(e, required, optional)
    integer(e['version'], 'version', 0, 10000)
    integer(e['tick'], 'tick', 1, 10000)
    for name in ('q', 'bypass', 'high'):
        if name in e:
            integer(e[name], name, 0 if name == 'bypass' else -LIMIT)
    require(e.get('power', 'KEEP') in ('KEEP', 'ON', 'OFF'), 'power')
    require(e.get('action', 'WAIT') in ('WAIT', 'ADMIT', 'FILL', 'RELEASE', 'DRAIN'), 'action')
    route = e.get('route', e.get('destination'))
    if route is not None:
        require(type(route) is str and route.strip().lower() in
                ('river', 'r', 'out', 'channel', '河道',
                 'observe', 'observation', 'tank', 'holding', 'hold', 'o', '留观', '槽'),
                'route')
    actions = e.get('actions', {})
    require(type(actions) is dict, 'actions')
    for group, action in actions.items():
        reference(group)
        require(action in (('REST', 'HOLD') if mode == 'gate' else ('SWIM', 'REST', 'HOLD')), 'actions')
    merge = e.get('merge', [])
    require(type(merge) is list and len(merge) in (0, 2), 'merge')
    for group in merge:
        reference(group)
