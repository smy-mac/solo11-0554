"""Exact water levels and conservative paired transfers."""
from fractions import Fraction


def level(body):
    return body['z'] + Fraction(body['V'], body['A'])


def balance(water, *names):
    return {name: water[name]['V'] for name in names}


def transfer(water, source, target, request, **limits):
    before = balance(water, source, target)
    if 'SOURCE_STOCK' not in limits:
        limits['SOURCE_STOCK'] = before[source]
    if 'TARGET_SPACE' not in limits:
        limits['TARGET_SPACE'] = water[target]['M'] - before[target]
    actual = min(request, *limits.values())
    water[source]['V'] -= actual
    water[target]['V'] += actual
    return dict(source=source, target=target, request=request, actual=actual,
                before=before, after=balance(water, source, target), limits=limits,
                binding=[name for name, limit in limits.items() if request and limit == actual],
                code='NO_REQUEST' if not request else 'CLIPPED' if actual < request else 'OK')


def high_side(water, request):
    source, target = ('W', 'H') if request < 0 else ('H', 'W')
    decision = transfer(water, source, target, abs(request))
    return dict(decision, signed_request=request)


def orifice(water, k, Qmax):
    levels = {name: str(level(water[name])) for name in ('D', 'U')}
    head = level(water['U']) - level(water['D'])
    if not head:
        amounts = balance(water, 'D', 'U')
        return dict(q=0, actual=0, request=Qmax, before=amounts, after=amounts,
                    levels=levels, head='0', limits={'HEAD_LIMIT': 0}, binding=['HEAD_LIMIT'], code='EQUAL_HEAD')
    source, target = ('U', 'D') if head > 0 else ('D', 'U')
    decision = transfer(water, source, target, Qmax, HEAD_LIMIT=int(k * abs(head)))
    return dict(decision, q=decision['actual'] * (1 if head > 0 else -1), levels=levels, head=str(head))
