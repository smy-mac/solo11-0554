"""Acceptance tests for the optional marked-fish diversion drill.

Covers the two arrangements from the task brief (mixed merge -> both batches
to the river giving (4 fish, upper bound 1); kept groups -> first batch to the
observation tank and second to the river giving (2 fish, upper bound 0)),
real two-batch submission with a database reopen, the cap-zero rejection and
tank-full follow-up, the read-only rehearsal enumeration and its attached
submittable sheets, plus the joint max-flow accounting.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fishway import routing, store
from fishway.__main__ import main
from fishway.input import Invalid, load, validate

FIXTURE_CREATE = Path(__file__).resolve().parents[1] / 'fixtures' / 'run' / 'outlet-level' / '00.json'


def base_create():
    return json.loads(FIXTURE_CREATE.read_text(encoding='utf-8'))


def drill_create(scene, mark_limit=1, observe_capacity=2, marked=None):
    event = base_create()
    event.update(scene=scene, key=f'{scene}-0', limit=20)
    event['groups'] = [
        {'id': 'a', 'type': 'mica', 'position': 'U', 'count': 1, 'E': 4},
        {'id': 'b', 'type': 'mica', 'position': 'U', 'count': 4, 'E': 4},
    ]
    event['routing'] = {
        'marked': marked or {'a': 1, 'b': 0},
        'mark_limit': mark_limit,
        'observe_capacity': observe_capacity,
    }
    return event


def event(n, scene, **controls):
    return dict(kind='tick', scene=scene, key=f'{scene}-{n}', version=n - 1, tick=n, **controls)


def acceptance_sheet():
    """Eight-tick sheet with the three choice slots from the acceptance brief."""
    return {'ticks': [
        {'tick': 1, 'action': 'ADMIT', 'merge': ['i:a', 'i:b'], 'merge_choice': True},
        {'tick': 2, 'action': 'FILL'},
        {'tick': 3, 'action': 'RELEASE', 'route_choice': True},
        {'tick': 4, 'action': 'DRAIN'},
        {'tick': 5, 'action': 'DRAIN'},
        {'tick': 6, 'action': 'ADMIT'},
        {'tick': 7, 'action': 'FILL', 'high': -4},
        {'tick': 8, 'action': 'RELEASE', 'route_choice': True},
    ]}


class RoutingDrill(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / 'lab.sqlite'
        store.init(self.db)
        self.events_dir = self.root / 'events'
        self.events_dir.mkdir()

    def write_create(self, scene='drill', **kwargs):
        create = drill_create(scene, **kwargs)
        return store.write(self.db, 'run', create)

    def cli(self, *argv):
        stream = io.StringIO()
        with redirect_stdout(stream):
            status = main([*argv, '--db', str(self.db)])
        return status, json.loads(stream.getvalue())

    def write_cli_event_file(self, index, payload):
        path = self.events_dir / f'{index:02d}.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    # ------------------------------------------------------------------ #
    # Rehearsal: both non-dominated plans must be returned together
    # ------------------------------------------------------------------ #
    def test_rehearsal_returns_both_acceptance_plans_and_readonly(self):
        scene = 'reh-accept'
        self.write_create(scene)
        sheet = acceptance_sheet()

        result = store.rehearse(self.db, scene, 0, sheet)
        self.assertEqual(result['code'], 'REHEARSE_OK')
        self.assertEqual((result['choices'], result['paths_total']), (3, 8))
        # The two double-observation assignments cannot finish (tank capacity 2).
        self.assertEqual(result['paths_feasible'], 6)

        pairs = [(a['river'], a['mark_upper']) for a in result['arrangements']]
        self.assertEqual(pairs, [(4, 1), (2, 0)])

        mixed, kept = result['arrangements']
        self.assertEqual(mixed['id'], 'A1')
        self.assertEqual([(c['tick'], c['choice']) for c in mixed['choices']],
                         [(1, 'merge'), (3, 'river'), (8, 'river')])
        self.assertEqual((mixed['observation'], mixed['observation_capacity']), (0, 2))
        self.assertEqual([(c['tick'], c['choice']) for c in kept['choices']],
                         [(1, 'skip_merge'), (3, 'observe'), (8, 'river')])
        self.assertEqual((kept['river'], kept['mark_upper'], kept['observation']), (2, 0, 2))

        # Every attached sheet is a complete, strict-valid submission sheet
        # numbered against the requested base version.
        for plan in result['arrangements']:
            self.assertEqual(len(plan['sheet']), 8)
            for i, ev in enumerate(plan['sheet']):
                validate('run', ev)
                self.assertEqual((ev['kind'], ev['version'], ev['tick']),
                                 ('tick', i, i + 1))
                self.assertRegex(ev['key'], r'^[A-Za-z0-9_-]{1,48}$')

        # Rehearsal is read-only: the library is still at the create version.
        self.assertEqual(store.show(self.db, scene)['version'], 0)

        # Submitting the mixed (4,1) sheet reproduces the headline arrangement.
        for ev in mixed['sheet']:
            receipt = store.write(self.db, 'run', ev)
        self.assertEqual(receipt['stages']['gate']['code'], 'RELEASED')
        self.assertEqual(receipt['totals']['fish'],
                         {'D': 0, 'U': 1, 'C': 0, 'OUT': 4, 'O': 0})
        shown = store.show(self.db, scene)
        self.assertEqual(shown['version'], 8)
        self.assertEqual(shown['routing']['river']['fish'], 4)
        self.assertEqual(shown['routing']['observation']['occupied'], 0)
        self.assertEqual(shown['routing']['decisions'][-1]['cumulative_upper'], 1)
        audit = store.audit(self.db, scene)
        self.assertEqual(audit['code'], 'AUDIT_OK')
        self.assertEqual(audit['versions_checked'], 9)

    def test_kept_groups_plan_sheet_submits_on_fresh_library(self):
        scene = 'reh-kept'
        db2 = self.root / 'lab2.sqlite'
        store.init(db2)
        store.write(db2, 'run', drill_create(scene))
        result = store.rehearse(db2, scene, 0, acceptance_sheet())
        kept = result['arrangements'][1]
        self.assertEqual((kept['river'], kept['mark_upper']), (2, 0))

        receipt = None
        for ev in kept['sheet']:
            receipt = store.write(db2, 'run', ev)
        self.assertEqual(receipt['totals']['fish'],
                         {'D': 0, 'U': 1, 'C': 0, 'OUT': 2, 'O': 2})
        shown = store.show(db2, scene)
        book = shown['routing']
        self.assertEqual(book['river']['fish'], 2)
        self.assertEqual(book['observation']['occupied'], 2)
        # Recompute the cumulative upper bound from the saved provenance.
        with store.connect(db2, 'ro') as dbc:
            state = store.read_state(dbc, 'run', scene, 8)
        upper = routing.cumulative_upper_bound(
            state['groups'], state['routing'], list(state['routing']['river_groups']))
        self.assertEqual(upper, 0)
        self.assertEqual(store.audit(db2, scene)['code'], 'AUDIT_OK')

    def test_rehearse_cli_with_sheet_file(self):
        scene = 'reh-cli'
        self.write_create(scene)
        sheet_path = self.root / 'sheet.json'
        sheet_path.write_text(json.dumps(acceptance_sheet()), encoding='utf-8')
        status, output = self.cli('rehearse', '--scene', scene, '--version', '0',
                                  '--input', str(sheet_path))
        self.assertEqual(status, 0, output)
        self.assertEqual(output['code'], 'REHEARSE_OK')
        self.assertEqual([(a['river'], a['mark_upper']) for a in output['arrangements']],
                         [(4, 1), (2, 0)])

    def test_choice_limit_is_twelve(self):
        scene = 'reh-too-many'
        self.write_create(scene)
        sheet = {'ticks': [{'action': 'WAIT', 'route_choice': True} for _ in range(13)]}
        with self.assertRaisesRegex(Invalid, 'TOO_MANY_CHOICES'):
            store.rehearse(self.db, scene, 0, sheet)
        self.assertEqual(store.show(self.db, scene)['version'], 0)

    # ------------------------------------------------------------------ #
    # Real mixed-river operation sheet, first batch, reopen, second batch
    # ------------------------------------------------------------------ #
    def test_mixed_river_sheet_run_in_two_batches_with_reopen(self):
        scene = 'mix-river'
        events = [drill_create(scene)]
        events += [
            event(1, scene, action='ADMIT', merge=['i:a', 'i:b']),
            event(2, scene, action='FILL'),
            event(3, scene, action='RELEASE', route='river'),
            event(4, scene, action='DRAIN'),
            event(5, scene, action='DRAIN'),
            event(6, scene, action='ADMIT'),
            event(7, scene, action='FILL', high=-4),
            event(8, scene, action='RELEASE', route='river'),
        ]
        paths = [self.write_cli_event_file(i, payload) for i, payload in enumerate(events)]

        outputs = []
        for i, path in enumerate(paths[:4]):  # create + first batch (ticks 1-3)
            status, output = self.cli('run', '--input', str(path))
            self.assertEqual(status, 0, output)
            outputs.append(output)

        # Reopen the library and verify the first batch's destination, batch
        # and adjudicated upper bound survived the connection boundary.
        reopened = store.show(self.db, scene, 3)
        self.assertEqual(reopened['version'], 3)
        self.assertEqual(reopened['key'], f'{scene}-3')
        first = reopened['routing']['batches'][f'{scene}-1']
        self.assertEqual((first['destination'], first['count'], first['cumulative_upper']),
                         ('river', 2, 1))
        self.assertEqual(reopened['routing']['river']['fish'], 2)
        self.assertEqual(reopened['state']['batches'][f'{scene}-1'],
                         {'status': 'CLOSED', 'admitted': 2, 'released': 2,
                          'destination': 'river', 'mark_upper': 1})
        self.assertEqual(
            reopened['ledger']['gate_entries']['releases:1']['destination'], 'river')
        with store.connect(self.db, 'ro') as dbc:
            self.assertEqual(
                dbc.execute('SELECT current FROM scenes WHERE scene=?', (scene,)).fetchone()[0], 3)

        for path in paths[4:]:  # second batch (ticks 4-8), fresh CLI connection each
            status, output = self.cli('run', '--input', str(path))
            self.assertEqual(status, 0, output)
            outputs.append(output)

        # Each batch's own decision upper bound is one, and the joint
        # cumulative upper bound after the second release stays one.
        self.assertEqual(outputs[3]['stages']['gate']['routing']['cumulative_upper'], 1)
        final_gate = outputs[8]['stages']['gate']
        self.assertEqual(final_gate['code'], 'RELEASED')
        self.assertEqual(final_gate['routing']['cumulative_upper'], 1)
        self.assertEqual(final_gate['routing']['river_fish_total'], 4)
        self.assertEqual(outputs[8]['totals']['fish'],
                         {'D': 0, 'U': 1, 'C': 0, 'OUT': 4, 'O': 0})
        self.assertEqual(tuple(outputs[8]['state']['water'][name]['V'] for name in 'DUCHW'),
                         (4, 4, 8, 8, 0))
        self.assertEqual(outputs[8]['totals']['water'], 24)

        latest = store.show(self.db, scene)
        self.assertEqual(latest['version'], 8)
        self.assertEqual(latest['routing']['river']['fish'], 4)
        self.assertEqual(latest['routing']['observation']['occupied'], 0)
        self.assertEqual(set(latest['routing']['batches']), {f'{scene}-1', f'{scene}-6'})
        for batch_id in (f'{scene}-1', f'{scene}-6'):
            batch = latest['state']['batches'][batch_id]
            self.assertEqual(batch['status'], 'CLOSED')
            self.assertEqual((batch['admitted'], batch['released']), (2, 2))
            self.assertEqual((batch['destination'], batch['mark_upper']), ('river', 1))
        # Every saved version can be opened and the records recompute.
        for version in range(9):
            self.assertEqual(store.show(self.db, scene, version)['version'], version)
        audit = store.audit(self.db, scene)
        self.assertEqual(audit['code'], 'AUDIT_OK')
        self.assertEqual(audit['versions_checked'], 9)
        self.assertEqual(audit['totals']['water'], 24)
        self.assertEqual(audit['totals']['fish']['OUT'], 4)

    # ------------------------------------------------------------------ #
    # License cap zero: river rejected, observation completes, tank full
    # ------------------------------------------------------------------ #
    def test_cap_zero_river_blocked_then_observation_then_tank_full(self):
        scene = 'cap-zero'
        self.write_create(scene, mark_limit=0, observe_capacity=2)

        def write(n, **controls):
            return store.write(self.db, 'run', event(n, scene, **controls))

        write(1, action='ADMIT', merge=['i:a', 'i:b'])
        write(2, action='FILL')
        blocked = write(3, action='RELEASE', route='river')
        gate3 = blocked['stages']['gate']
        self.assertEqual(gate3['code'], routing.MARK_LIMIT)
        self.assertEqual(gate3['blocks'], [routing.MARK_LIMIT])
        self.assertFalse(gate3['routing']['accepted'])
        self.assertEqual((gate3['routing']['cumulative_upper'], gate3['routing']['mark_limit']),
                         (1, 0))
        # Fish stay in the gate, the batch stays open and the chamber stays READY.
        self.assertEqual(blocked['totals']['fish']['C'], 2)
        self.assertEqual(blocked['state']['gate']['phase'], 'READY')
        self.assertEqual(blocked['state']['gate']['batch'], f'{scene}-1')
        self.assertEqual(blocked['state']['batches'][f'{scene}-1'],
                         {'status': 'OPEN', 'admitted': 2, 'released': 0})
        self.assertEqual(store.show(self.db, scene)['version'], 3)

        observed = write(4, action='RELEASE', route='observe')
        self.assertEqual(observed['stages']['gate']['code'], 'RELEASED')
        self.assertTrue(observed['stages']['gate']['routing']['accepted'])
        self.assertEqual(observed['totals']['fish']['O'], 2)
        self.assertEqual(observed['totals']['fish']['OUT'], 0)
        self.assertEqual(observed['state']['gate']['phase'], 'RESET')
        self.assertEqual(observed['state']['batches'][f'{scene}-1']['destination'], 'observe')

        write(5, action='DRAIN')
        drained = write(6, action='DRAIN')
        self.assertEqual(drained['state']['gate']['phase'], 'LOAD')
        self.assertEqual(tuple(drained['state']['water'][name]['V'] for name in 'CW'), (4, 4))

        admitted2 = write(7, action='ADMIT')
        self.assertEqual(admitted2['stages']['gate']['code'], 'ADMITTED')
        self.assertEqual(admitted2['state']['gate']['batch'], f'{scene}-7')
        filled2 = write(8, action='FILL', high=-4)
        self.assertEqual(filled2['stages']['gate']['code'], 'FILLED')
        self.assertEqual(tuple(filled2['state']['water'][name]['V'] for name in 'CHW'),
                         (8, 8, 0))

        full = write(9, action='RELEASE', route='observe')
        gate9 = full['stages']['gate']
        self.assertEqual(gate9['code'], routing.OBSERVE_CAPACITY)
        self.assertEqual(gate9['blocks'], [routing.OBSERVE_CAPACITY])
        self.assertFalse(gate9['routing']['accepted'])
        self.assertEqual(gate9['routing']['observation_free'], 0)
        self.assertEqual(gate9['routing']['requested'], 2)
        # Second batch remains in the gate and the first batch keeps the tank.
        self.assertEqual(full['totals']['fish']['C'], 2)
        self.assertEqual(full['totals']['fish']['O'], 2)
        self.assertEqual(full['state']['gate']['phase'], 'READY')
        self.assertEqual(full['state']['gate']['batch'], f'{scene}-7')
        self.assertEqual(full['state']['batches'][f'{scene}-7'],
                         {'status': 'OPEN', 'admitted': 2, 'released': 0})
        shown = store.show(self.db, scene)
        self.assertEqual(shown['routing']['observation']['occupied'], 2)
        self.assertEqual(shown['routing']['river']['fish'], 0)
        self.assertEqual(store.audit(self.db, scene)['code'], 'AUDIT_OK')
        self.assertEqual(store.audit(self.db, scene)['versions_checked'], 10)

    def test_rejected_route_tick_keeps_posted_water_and_commit(self):
        scene = 'reject-water'
        self.write_create(scene, mark_limit=0)
        store.write(self.db, 'run', event(1, scene, action='ADMIT', merge=['i:a', 'i:b']))
        store.write(self.db, 'run', event(2, scene, action='FILL'))
        rejected = store.write(self.db, 'run',
                               event(3, scene, action='RELEASE', route='river', bypass=1))
        gate = rejected['stages']['gate']
        self.assertEqual(gate['code'], routing.MARK_LIMIT)
        # The bypass transfer in the same tick was actually posted and booked.
        bypass = rejected['stages']['bypass']
        self.assertEqual((bypass['request'], bypass['actual']), (1, 1))
        self.assertEqual(rejected['state']['water']['U']['V'], 3)
        self.assertEqual(rejected['state']['water']['W']['V'], 1)
        self.assertEqual(rejected['version'], 3)
        shown = store.show(self.db, scene, 3)
        self.assertEqual(shown['ledger']['water_entries']['bypass']['actual'], 1)
        decision = shown['routing']['decisions'][-1]
        self.assertEqual((decision['accepted'], decision['destination'],
                           decision['cumulative_upper']), (False, 'river', 1))
        self.assertEqual(store.audit(self.db, scene)['code'], 'AUDIT_OK')

    # ------------------------------------------------------------------ #
    # Joint accounting unit checks and legacy compatibility
    # ------------------------------------------------------------------ #
    def test_joint_upper_bound_respects_split_coupling(self):
        groups = {
            'i:a': {'count': 1, 'active': False},
            'i:b': {'count': 4, 'active': False},
            'merged': {'count': 5, 'active': False},
            'batch1': {'count': 2, 'active': True},
            'remainder': {'count': 3, 'active': False},
            'batch2': {'count': 2, 'active': True},
            'last': {'count': 1, 'active': True},
        }
        book = {
            'policy': {'root_marks': {'i:a': 1, 'i:b': 0},
                       'mark_limit': 1, 'observe_capacity': 2},
            'edges': [
                {'parent': 'i:a', 'child': 'merged', 'action': 'merge'},
                {'parent': 'i:b', 'child': 'merged', 'action': 'merge'},
                {'parent': 'merged', 'child': 'batch1', 'action': 'split'},
                {'parent': 'merged', 'child': 'remainder', 'action': 'split'},
                {'parent': 'remainder', 'child': 'batch2', 'action': 'split'},
                {'parent': 'remainder', 'child': 'last', 'action': 'split'},
            ],
        }
        ub = lambda query: routing.cumulative_upper_bound(groups, book, query)
        self.assertEqual(ub(['batch1']), 1)
        self.assertEqual(ub(['batch2']), 1)
        # Both batches together can still hold at most the single shared mark.
        self.assertEqual(ub(['batch1', 'batch2']), 1)
        self.assertEqual(ub(['batch1', 'batch2', 'last']), 1)

        kept_groups = {
            'i:a': {'count': 1, 'active': True},
            'i:b': {'count': 4, 'active': False},
            'b1': {'count': 1, 'active': True},
            'bremain': {'count': 3, 'active': False},
            'b2': {'count': 2, 'active': True},
            'blast': {'count': 1, 'active': True},
        }
        kept_book = {
            'policy': {'root_marks': {'i:a': 1, 'i:b': 0},
                       'mark_limit': 1, 'observe_capacity': 2},
            'edges': [
                {'parent': 'i:b', 'child': 'b1', 'action': 'split'},
                {'parent': 'i:b', 'child': 'bremain', 'action': 'split'},
                {'parent': 'bremain', 'child': 'b2', 'action': 'split'},
                {'parent': 'bremain', 'child': 'blast', 'action': 'split'},
            ],
        }
        ubk = lambda query: routing.cumulative_upper_bound(kept_groups, kept_book, query)
        # The marked singleton a is known exactly and sits in observation;
        # every b descendant is known unmarked.
        self.assertEqual(ubk(['b2']), 0)
        self.assertEqual(ubk(['i:a']), 1)
        self.assertEqual(ubk(['i:a', 'b2']), 1)

    def test_route_and_config_aliases_are_accepted(self):
        self.assertEqual(routing.normalize_route('RIVER'), routing.RIVER)
        self.assertEqual(routing.normalize_route('TANK'), routing.OBSERVE)
        self.assertEqual(routing.normalize_route('河道'), routing.RIVER)
        self.assertIsNone(routing.normalize_route(None))
        with self.assertRaises(Invalid):
            routing.normalize_route('weird')
        scene = 'aliases'
        create = base_create()
        create.update(scene=scene, key=f'{scene}-0')
        create['groups'] = [
            {'id': 'a', 'type': 'mica', 'position': 'U', 'count': 1, 'E': 4},
            {'id': 'b', 'type': 'mica', 'position': 'U', 'count': 4, 'E': 4},
        ]
        create['drill'] = {'marks': {'a': 1, 'b': 0}, 'mark_quota': 0,
                           'tank_capacity': 2}
        store.write(self.db, 'run', create)
        policy = store.show(self.db, scene, 0)['routing']['policy']
        self.assertEqual(policy['marked'], {'a': 1, 'b': 0})
        self.assertEqual(policy['mark_limit'], 0)
        self.assertEqual(policy['observe_capacity'], 2)

    def test_legacy_run_scene_has_no_routing_format(self):
        create = base_create()
        scene = 'outlet-level'
        create.update(scene=scene, key='outlet-level-0')
        store.write(self.db, 'run', create)
        sequence = [
            event(1, scene, action='ADMIT'),
            event(2, scene, action='FILL'),
            event(3, scene, action='RELEASE'),
        ]
        receipts = [store.write(self.db, 'run', ev) for ev in sequence]
        final = receipts[-1]
        self.assertEqual(final['stages']['gate']['code'], 'RELEASED')
        self.assertNotIn('routing', final['stages']['gate'])
        self.assertNotIn('routing', final['state'])
        self.assertEqual(set(final['totals']['fish']), {'D', 'U', 'C', 'OUT'})
        shown = store.show(self.db, scene)
        self.assertNotIn('routing', shown)
        self.assertEqual(store.audit(self.db, scene)['code'], 'AUDIT_OK')

    def test_sheet_loader_rejects_duplicate_and_float(self):
        with self.assertRaisesRegex(Invalid, 'DUPLICATE_FIELD'):
            load(io.StringIO('{"ticks": {"a": 1, "a": 2}}'))
        with self.assertRaisesRegex(Invalid, 'INVALID_NUMBER'):
            load(io.StringIO('{"ticks": [{"tick": 1.5}]}'))
        # A bare list sheet is accepted and yields no choice slots.
        parsed, slots = routing.parse_sheet([{'action': 'WAIT'}])
        self.assertEqual((len(parsed), len(slots)), (1, 0))
        with self.assertRaises(Invalid):
            routing.parse_sheet({'not_ticks': []})


if __name__ == '__main__':
    unittest.main()
