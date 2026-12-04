import io
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

from fishway import chamber, cohorts, engine, hydraulics, store
from fishway.__main__ import main
from fishway.demo import FIXTURES, events
from fishway.input import Invalid, load


def fixture(mode, name):
    return list(events(FIXTURES / mode / name))


def tick(scene, n, **controls):
    return dict(kind='tick', scene=scene, key=f'{scene}-{n}', version=n-1, tick=n, **controls)


def volumes(result, order):
    return tuple(result['state']['water'][name]['V'] for name in order)


class Lab(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(root) / 'lab.sqlite'
        store.init(self.db)

    def write(self, mode, event, fault=None):
        return store.write(self.db, mode, event, fault)

    def play(self, mode, name):
        result = [self.write(mode, event) for event in fixture(mode, name)]
        self.assertEqual(store.audit(self.db, name)['versions_checked'], len(result))
        return result

    def test_bypass_swim_split_and_controls(self):
        for name, expected, water, code, energy in [
            ('bypass-open', (0,1,1), (5,3,3,10,2), 'ADMITTED', 0),
            ('bypass-closed', (0,2,0), (5,5,3,10,0), 'INLET_LEVEL', 0),
            ('bypass-tired', (2,0,0), (5,3,3,10,2), 'NO_CANDIDATES', 3),
        ]:
            with self.subTest(scene=name):
                _, r = self.play('run', name)
                self.assertEqual(volumes(r, 'DUCHW'), water)
                self.assertEqual(r['totals']['water'], 23)
                self.assertEqual(tuple(r['totals']['fish'][p] for p in 'DUC'), expected)
                self.assertEqual(r['stages']['orifice']['q'], 3)
                action = r['stages']['fish']['actions']['i:a']
                self.assertEqual((action['cost'], action['after']['E']), (4, energy))
                self.assertEqual(r['stages']['gate']['code'], code)
                state = store.show(self.db, name)
                self.assertEqual(len(state['lineage']), 2 if name == 'bypass-open' else 0)
                if name == 'bypass-open':
                    loaded = state['ledger']['gate_entries']['loads:1']
                    self.assertEqual((loaded['parent'], loaded['loaded'], loaded['count']),
                                     ('i:a', 'e:bypass-open-1:split:1', 1))
                    self.assertFalse(state['state']['groups']['i:a']['active'])

    def test_outlet_ebb_blocks_and_recovery_releases_batch_only(self):
        for mode, name, order, total in [('run', 'outlet-ebb', 'DUCHW', 24),
                                          ('gate', 'gate-ebb', 'CHW', 16)]:
            _, admitted, filled, blocked, released = self.play(mode, name)
            self.assertEqual(admitted['stages']['gate']['actual'], 2)
            self.assertEqual(filled['stages']['gate']['actual'], 4)
            self.assertEqual(filled['state']['gate']['phase'], 'READY')
            self.assertEqual(volumes(blocked, order)[-3:], (8,5,3))
            self.assertEqual(blocked['totals']['water'], total)
            self.assertEqual(blocked['stages']['gate']['blocks'], ['OUTLET_LEVEL'])
            self.assertEqual(blocked['stages']['gate']['difference'], '3')
            self.assertEqual(blocked['totals']['fish']['C'], 2)
            self.assertEqual(blocked['stages']['gate']['actual'], 0)
            self.assertEqual(volumes(released, order)[-3:], (8,8,0))
            self.assertEqual(released['state']['gate']['phase'], 'RESET')
            self.assertEqual(released['state']['batches'][name+'-1'],
                             {'status':'CLOSED', 'admitted':2, 'released':2})
            self.assertEqual((released['totals']['fish']['OUT'], released['totals']['fish']['U']), (2,3))
        for mode, name in [('run', 'outlet-level'), ('gate', 'gate-level')]:
            self.assertEqual(self.play(mode, name)[-1]['stages']['gate']['code'], 'RELEASED')

    def test_power_rollback_same_key_and_drain(self):
        create, admit, fill, off, restore, release, drain = fixture('run', 'power-recovery')
        for event in (create, admit, fill):
            self.write('run', event)
        stopped = self.write('run', off)
        self.assertEqual(volumes(stopped, 'CH'), (6,10))
        self.assertEqual(stopped['stages']['gate']['code'], 'POWER_OFF')
        self.assertEqual(stopped['state']['gate']['phase'], 'FILLING')

        def interrupt(stage):
            if stage == 'after_water_entries':
                raise sqlite3.OperationalError('injected interruption')

        with self.assertRaises(sqlite3.OperationalError):
            self.write('run', restore, interrupt)
        saved = store.show(self.db, create['scene'])
        self.assertEqual((saved['version'], saved['state']['gate']['power']), (3, 'OFF'))
        with store.connect(self.db) as db:
            for table in ('versions', *store.TABLES):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table} WHERE version=4').fetchone()[0], 0)
        self.assertEqual(store.audit(self.db, create['scene'])['version'], 3)
        resumed = self.write('run', restore)
        self.assertEqual(self.write('run', restore), resumed)
        self.assertEqual(volumes(resumed, 'CH'), (8,8))
        self.assertEqual(resumed['state']['gate']['power'], 'ON')
        self.assertEqual(resumed['state']['gate']['phase'], 'READY')
        self.assertEqual(resumed['totals']['fish']['C'], 2)
        self.assertEqual(self.write('run', release)['stages']['gate']['actual'], 2)
        r = self.write('run', drain)
        self.assertEqual(volumes(r, 'CW'), (6,2))
        self.assertEqual(r['state']['gate']['phase'], 'RESET')
        self.assertEqual(store.audit(self.db, create['scene'])['totals']['water'], 24)

    def test_recovery_pool_full_then_drains_to_load(self):
        results = self.play('gate', 'gate-drain-full')
        blocked = results[4]
        self.assertEqual(blocked['stages']['gate']['code'], 'RECOVERY_FULL')
        self.assertEqual(blocked['stages']['gate']['actual'], 0)
        self.assertEqual(blocked['state']['gate']['phase'], 'RESET')
        self.assertEqual(volumes(results[5], 'CW'), (6,20))
        self.assertEqual(volumes(results[6], 'CHW'), (4,12,20))
        self.assertEqual(results[6]['state']['gate']['phase'], 'LOAD')
        self.assertEqual(results[6]['totals']['water'], 36)

    def test_water_reverse_fraction_zero_capacity_and_binding_ties(self):
        result = self.play('water', 'water-reverse')[-1]
        self.assertEqual(volumes(result, 'DUW'), (4,6,0))
        self.assertEqual(result['stages']['orifice']['q'], -2)
        result = self.play('water', 'water-full')[-1]
        self.assertEqual(volumes(result, 'DUW'), (5,5,20))
        self.assertEqual(result['stages']['bypass']['binding'], ['TARGET_SPACE'])
        self.assertEqual(self.play('water', 'water-equal')[-1]['stages']['orifice']['code'], 'EQUAL_HEAD')
        for name, d, u, head, reason in [
            ('fraction', dict(z=-1,A=2,M=20,V=2), dict(z=0,A=3,M=20,V=1), '1/3', 'HEAD_LIMIT'),
            ('full', dict(z=-20,A=1,M=20,V=20), dict(z=2,A=1,M=20,V=8), '10', 'TARGET_SPACE'),
            ('dry', dict(z=0,A=1,M=20,V=0), dict(z=4,A=1,M=20,V=0), '4', 'SOURCE_STOCK'),
        ]:
            e = fixture('water', 'water-reverse')[0]
            e.update(scene=name, key=name, water=dict(e['water'], D=d, U=u))
            self.write('water', e)
            r = self.write('water', tick(name, 1))['stages']['orifice']
            self.assertEqual((r['head'], r['q']), (head, 0))
            self.assertIn(reason, r['binding'])
        e = fixture('gate', 'gate-level')[0]
        e.update(scene='tie', key='tie')
        e['water']['H']['V'], e['water']['W']['V'] = 2,18
        self.write('gate', e)
        r = self.write('gate', tick('tie', 1, high=3, power='OFF'))
        self.assertEqual(r['stages']['high']['binding'], ['SOURCE_STOCK', 'TARGET_SPACE'])
        self.assertEqual(volumes(r, 'HW'), (0,20))

    def test_fish_rest_drift_and_merge(self):
        for name, code, position, energy in [('fish-calm','RESTED','D',5),
                                             ('fish-fast','NOT_CALM','D',4),
                                             ('fish-drift','DRIFT','D',3)]:
            r = self.play('fish', name)[-1]
            self.assertEqual(r['stages']['fish']['actions']['i:a']['code'], code)
            g = r['state']['groups']['i:a']
            self.assertEqual((g['position'], g['E']), (position, energy))
        e = fixture('fish', 'fish-calm')[0]
        e.update(scene='merge', key='merge')
        e['groups'].append(dict(e['groups'][0], id='b', E=5, count=3))
        self.write('fish', e)
        pair = ['i:a', 'i:b']
        r = self.write('fish', tick('merge', 1, q=0, merge=pair))
        self.assertEqual(r['stages']['fish']['merge']['code'], 'MERGE_ENERGY')
        r = self.write('fish', tick('merge', 2, q=-1, merge=pair, actions={'i:a':'REST'}))
        child = r['state']['groups']['e:merge-2:merge:1']
        self.assertEqual((child['count'],child['E']), (5,5))
        self.assertEqual(len(store.show(self.db, 'merge')['lineage']), 2)
        with self.assertRaisesRegex(Invalid, 'GROUP_UNAVAILABLE'):
            self.write('fish', tick('merge', 3, q=0, actions={'i:a':'REST'}))
        self.assertEqual(store.audit(self.db, 'merge')['version'], 2)

    def test_gate_wait_energy_and_all_release_blocks(self):
        e = fixture('gate','gate-level')[0]
        e.update(scene='energy', key='energy')
        e['groups'][0].update(E=0,count=2)
        self.write('gate', e)
        bad = self.write('gate', tick('energy', 1, power='OFF', action='RELEASE'))
        self.assertEqual(bad['stages']['gate']['blocks'],
                         ['POWER_OFF','RELEASE_PHASE','NOT_TOP_VOLUME','OUTLET_LEVEL'])
        with self.assertRaisesRegex(Invalid, 'CONTROL_POSITION'):
            self.write('gate', tick('energy', 2, actions={'i:a':'REST'}))
        r = self.write('gate', tick('energy', 2, power='ON', action='ADMIT'))
        self.assertEqual(r['state']['groups']['i:a']['position'], 'C')
        r = self.write('gate', tick('energy', 3, action='FILL', actions={'i:a':'REST'}))
        self.assertEqual(r['stages']['fish']['actions']['i:a']['code'], 'CHAMBER_BUSY')
        r = self.write('gate', tick('energy', 4, action='RELEASE', high=1, power='OFF'))
        self.assertEqual(r['stages']['gate']['blocks'], ['POWER_OFF','OUTLET_LEVEL','LOW_RELEASE_ENERGY'])
        r = self.write('gate', tick('energy', 5, high=-1, actions={'i:a':'REST'}))
        self.assertEqual((r['state']['groups']['i:a']['E'], r['state']['gate']['power']), (2,'OFF'))
        r = self.write('gate', tick('energy', 6, action='RELEASE', power='ON'))
        self.assertEqual(r['stages']['gate']['actual'], 2)
        with self.assertRaisesRegex(Invalid, 'GROUP_UNAVAILABLE'):
            self.write('gate', tick('energy', 7, actions={'i:a':'HOLD'}))
        self.assertEqual(store.audit(self.db, 'energy')['version'], 6)

    def test_second_admit_reuses_batch_and_restarts_after_reset(self):
        e = fixture('run', 'outlet-level')[0]
        e.update(scene='cycles', key='cycles')
        e['groups'][0]['count'] = 1
        e['groups'].extend([dict(e['groups'][0], id='b', position='D'),
                            dict(e['groups'][0], id='c', position='D', E=0)])
        self.write('run', e)
        first = self.write('run', tick('cycles', 1, action='ADMIT'))
        self.assertEqual(first['stages']['gate']['batch'], 'cycles-1')
        second = self.write('run', tick('cycles', 2, action='ADMIT', actions={'i:b': 'SWIM'}))
        self.assertEqual(second['stages']['gate']['batch'], 'cycles-1')
        self.assertEqual(second['state']['batches']['cycles-1']['admitted'], 2)
        self.assertEqual(second['state']['groups']['i:b']['E'], 3)
        for n, action in enumerate(('FILL', 'RELEASE', 'DRAIN', 'DRAIN'), 3):
            drained = self.write('run', tick('cycles', n, action=action))
        self.assertEqual(drained['state']['gate'], dict(phase='LOAD', power='ON', batch=None))
        self.assertEqual(drained['state']['batches']['cycles-1']['released'], 2)
        empty = self.write('run', tick('cycles', 7, action='FILL'))
        self.assertEqual(empty['stages']['gate']['code'], 'EMPTY_CHAMBER')
        self.write('run', tick('cycles', 8, actions={'i:c': 'REST'}))
        restarted = self.write('run', tick('cycles', 9, action='ADMIT', actions={'i:c': 'SWIM'}))
        self.assertEqual(restarted['state']['gate']['batch'], 'cycles-9')
        self.assertEqual(restarted['state']['batches']['cycles-9']['admitted'], 1)
        self.assertEqual(store.audit(self.db, 'cycles')['version'], 9)

    def test_gate_missing_supply_and_ascii_batch_order(self):
        e = fixture('gate','gate-level')[0]
        e.update(scene='supply', key='supply')
        e['water']['H']['V'], e['water']['W']['V'] = 0,12
        e['groups'][0].update(count=2)
        e['groups'].append(dict(e['groups'][0], id='Z', count=1))
        self.write('gate', e)
        r = self.write('gate', tick('supply', 1, action='ADMIT'))
        self.assertEqual([x['parent'] for x in r['stages']['gate']['loads']], ['i:Z','i:a'])
        self.assertEqual(self.write('gate', tick('supply', 2, action='ADMIT'))['stages']['gate']['code'], 'NO_CAPACITY')
        r = self.write('gate', tick('supply', 3, action='FILL'))
        self.assertEqual((r['stages']['gate']['code'], r['state']['gate']['phase']), ('NO_SUPPLY','FILLING'))
        self.assertEqual(self.write('gate', tick('supply', 4, action='ADMIT'))['stages']['gate']['code'], 'ADMIT_PHASE')
        r = self.write('gate', tick('supply', 5, action='FILL', high=-12))
        self.assertEqual((volumes(r, 'CHW'), r['state']['gate']['phase']), ((8,8,0),'READY'))
        self.assertEqual(store.audit(self.db, 'supply')['version'], 5)

    def test_two_connections_and_lost_receipt(self):
        create, event = fixture('water','water-reverse')
        self.write('water', create)
        barrier = threading.Barrier(2)

        def worker(key):
            barrier.wait(timeout=5)
            try:
                return self.write('water', dict(event, key=key))['code']
            except Invalid as exc:
                return exc.code

        with ThreadPoolExecutor(2) as threads:
            self.assertCountEqual(threads.map(worker, ('race-a','race-b')), ['COMMITTED','VERSION_CONFLICT'])
        event = tick(create['scene'], 2)

        def lose(stage):
            if stage == 'after_commit':
                raise RuntimeError('lost receipt')

        with self.assertRaisesRegex(RuntimeError, 'lost receipt'):
            self.write('water', event, lose)
        r = self.write('water', dict(reversed(list(event.items()))))
        self.assertEqual((r['version'], volumes(r, 'DU')), (2, (6,4)))
        with self.assertRaisesRegex(Invalid, 'EVENT_CONFLICT'):
            self.write('water', dict(event, bypass=1))
        self.assertEqual(store.audit(self.db, create['scene'])['versions_checked'], 3)

    def test_input_and_version_boundaries(self):
        for raw, code in [(' {"q":0,"q":1}', 'DUPLICATE_FIELD'), ('{"q":0.0}', 'INVALID_NUMBER'),
                          ('{"q":NaN}', 'INVALID_NUMBER')]:
            with self.assertRaisesRegex(Invalid, code):
                load(io.StringIO(raw))
        e = fixture('fish','fish-calm')[0]
        e['limit'] = 1
        self.write('fish', e)
        for mode, controls, code in [('fish', {'q':True}, 'INVALID_INPUT'),
                                     ('fish', {'q':1_000_001}, 'INVALID_INPUT'),
                                     ('fish', {'q':0,'bypass':0}, 'INVALID_INPUT'),
                                     ('fish', {'q':0,'actions':{'i:missing':'HOLD'}}, 'GROUP_UNAVAILABLE'),
                                     ('water', {}, 'MODE_MISMATCH')]:
            with self.assertRaisesRegex(Invalid, code):
                self.write(mode, tick(e['scene'], 1, **controls))
        good = tick(e['scene'], 1, q=0)
        with self.assertRaisesRegex(Invalid, 'TICK_CONFLICT'):
            self.write('fish', dict(good,tick=2))
        self.write('fish', good)
        with self.assertRaisesRegex(Invalid, 'TICK_LIMIT'):
            self.write('fish', tick(e['scene'], 2, q=0))
        self.assertEqual(store.show(self.db, e['scene'], 0)['version'], 0)
        self.assertEqual(store.audit(self.db, e['scene'])['version'], 1)

    def test_audit_pinpoints_state_and_ledger_tampering(self):
        self.play('run','bypass-open')
        self.play('water','water-reverse')
        with store.connect(self.db) as db:
            db.execute("UPDATE water_bodies SET data=json_set(data,'$.V',9) WHERE scene='water-reverse' AND entity='U' AND version=1")
            db.execute("UPDATE water_entries SET data=json_set(data,'$.actual',1) WHERE scene='bypass-open' AND entity='bypass'")
        for name, table, field in [('water-reverse','water_bodies','U.V'),
                                   ('bypass-open','water_entries','bypass.actual')]:
            with self.assertRaises(store.Difference) as diff:
                store.audit(self.db, name)
            self.assertEqual(diff.exception.detail, dict(version=1, entity=table, field=field))

    def test_cli_demo_replay_and_schema_errors(self):
        def cli(*args):
            stream = io.StringIO()
            with redirect_stdout(stream):
                status = main([*args, '--db', str(self.db)])
            return status, json.loads(stream.getvalue())
        self.assertEqual(cli('init')[0], 0)
        first = cli('demo')
        self.assertEqual(first[0], 0)
        self.assertEqual(len(first[1]['experiments']), 15)
        self.assertEqual(cli('demo'), first)
        self.assertEqual(cli('show','--scene','power-recovery','--version','3')[1]['state']['gate']['power'], 'OFF')
        self.assertEqual(cli('audit','--scene','power-recovery')[1]['versions_checked'], 7)
        self.assertEqual(cli('show','--scene','missing')[0], 2)
        with store.connect(self.db) as db:
            db.execute('PRAGMA user_version=77')
        self.assertEqual(cli('init'), (3, {'code':'STORAGE_ERROR','detail':'UNKNOWN_SCHEMA_VERSION:77'}))

    def test_imports_resolve_to_this_workspace(self):
        expected = Path(__file__).resolve().parents[1] / 'fishway'
        for module in (hydraulics, cohorts, chamber, engine, store):
            print(f'{module.__name__}.__file__={module.__file__}', flush=True)
            self.assertEqual(Path(module.__file__).resolve().parent, expected)
