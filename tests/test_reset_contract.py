"""Reset-contract robust planning, booking, replay and audit coverage."""
import copy
import tempfile
import unittest
from pathlib import Path

from fishway import store
from fishway.input import Invalid
from fishway.reset_contract import POLICY, Planner
from tests.test_lab import fixture


def volumes(result, order='CHW'):
    return tuple(result['state']['water'][name]['V'] for name in order)


class ResetContract(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(root) / 'reset.sqlite'
        store.init(self.db)
        events = copy.deepcopy(fixture('gate', 'gate-drain-full'))
        events[0]['water']['H']['M'] = 12  # H capacity 12 L per the exercise
        self.scene = 'reset-exercise'
        for event in events[:4]:  # create, admit, fill, release
            event['scene'] = self.scene
            event['key'] = event['key'].replace('gate-drain-full', self.scene)
            store.write(self.db, 'gate', event)
        released = store.show(self.db, self.scene)
        self.assertEqual(volumes(released), (8, 8, 20))
        self.assertEqual(released['state']['gate']['phase'], 'RESET')
        self.assertEqual(released['totals']['fish'], {'U': 0, 'C': 0, 'OUT': 2})

    def write(self, n, key=None, **controls):
        event = dict(kind='tick', scene=self.scene, key=key or f'{self.scene}-{n}',
                     version=n - 1, tick=n, **controls)
        return store.write(self.db, 'gate', event)

    def open_contract(self, key, candidates, relief=4, n=4, high=0):
        return store.write(self.db, 'gate', dict(
            kind='tick', scene=self.scene, key=key, version=n - 1, tick=n, high=high,
            reset=dict(ticks=len(candidates), candidates=candidates, relief=relief)))

    def test_planner_decisions_match_the_worked_branches(self):
        rule = dict(Vload=4, Pdrain=2)
        bounds = {'C': (8, 20), 'H': (8, 12), 'W': (20, 20)}
        contract_one = Planner(bounds, rule, [[0], [0, -2], [0]], 4)
        self.assertTrue(contract_one.feasible(0, 8, 8, 20))
        # Earliest-reset policy: book 2 L relief plus a 2 L drain on the first tick.
        self.assertEqual(contract_one.decide(0, 0, 8, 8, 20), (2, 2))
        # Both second-tick revelations keep a completion path.
        for x in (0, -2):
            state = contract_one._apply(0, 8, 8, 20, 2, 2)
            self.assertTrue(contract_one.feasible(1, *state))
            self.assertIsNotNone(contract_one.decide(1, x, *state))
        # Granting all 4 L up front leaves no H room to absorb a -2 revelation.
        greedy = Planner(bounds, rule, [[0], [0, -2], [0]], 4)
        c1, h1, w1 = greedy._apply(0, 8, 8, 20, 4, 2)
        self.assertFalse(greedy.feasible(1, c1, h1, w1))
        # A -4 revelation is itself serviceable from a standing start.
        self.assertTrue(Planner(bounds, rule, [[0], [0, -4], [0]], 4).feasible(0, 8, 8, 20))
        # The ambiguous second ticket is not signable even though each branch alone is.
        self.assertFalse(Planner(bounds, rule, [[0], [2, -4], [0]], 4).feasible(0, 8, 8, 20))
        self.assertTrue(Planner(bounds, rule, [[0], [2], [0]], 4).feasible(0, 8, 8, 20))
        self.assertEqual(Planner(bounds, rule, [[0], [2], [0]], 4).decide(0, 0, 8, 8, 20), (4, 2))
        self.assertTrue(Planner(bounds, rule, [[0], [-4], [0]], 4).feasible(0, 8, 8, 20))
        self.assertEqual(Planner(bounds, rule, [[0], [-4], [0]], 4).decide(0, 0, 8, 8, 20), (0, 0))

    def test_signable_contract_runs_every_branch_and_audits(self):
        opening = self.open_contract('contract-open', [[0], [0, -2], [0]])
        gate = opening['stages']['gate']
        self.assertEqual(gate['code'], 'DRAINED')
        self.assertEqual((gate['contract']['relief'], gate['actual']), (2, 2))
        self.assertEqual(gate['contract']['remaining'], 2)
        self.assertEqual(gate['contract']['policy'], POLICY)
        self.assertFalse(gate['contract']['back_to_load'])
        self.assertEqual(volumes(opening), (6, 10, 20))
        self.assertEqual(opening['state']['gate']['active_contract'], 'contract-open')
        for x in (0, -2):
            with self.subTest(branch=x):
                db = self._branch_database()
                second = store.write(db, 'gate', dict(
                    kind='tick', scene=self.scene, key='branch-t2', version=4, tick=5, high=x))
                contract = second['stages']['gate']['contract']
                if x == 0:
                    self.assertEqual((contract['relief'], second['stages']['gate']['actual']), (2, 2))
                    self.assertTrue(contract['back_to_load'])
                    self.assertEqual(volumes(second), (4, 12, 20))
                else:
                    # The -2 W->H delivery itself frees W room, letting this tick
                    # drain the remaining 2 L and return straight to LOAD.
                    self.assertEqual((contract['relief'], second['stages']['gate']['actual']), (0, 2))
                    self.assertTrue(contract['back_to_load'])
                    self.assertEqual(volumes(second), (4, 12, 20))
                third = store.write(db, 'gate', dict(
                    kind='tick', scene=self.scene, key='branch-t3', version=5, tick=6))
                final = third['stages']['gate']['contract']
                self.assertEqual(final['status'], 'CLOSED')
                self.assertEqual(final['remaining'], 0)
                self.assertEqual(volumes(third), (4, 12, 20))
                self.assertEqual(third['state']['gate']['phase'], 'LOAD')
                self.assertNotIn('active_contract', third['state']['gate'])
                self.assertEqual(third['totals']['fish'], {'U': 0, 'C': 0, 'OUT': 2})
                audit = store.audit(db, self.scene)
                self.assertEqual(audit['code'], 'AUDIT_OK')
                self.assertEqual(audit['totals']['water'], 36)

    def _released_database(self):
        # A fresh database stopped right after the release, at version 3.
        root = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(root) / 'branch.sqlite'
        store.init(db)
        events = copy.deepcopy(fixture('gate', 'gate-drain-full'))
        events[0]['water']['H']['M'] = 12
        for event in events[:4]:
            event['scene'] = self.scene
            event['key'] = event['key'].replace('gate-drain-full', self.scene)
            store.write(db, 'gate', event)
        return db

    def _branch_database(self):
        db = self._released_database()
        store.write(db, 'gate', dict(
            kind='tick', scene=self.scene, key='contract-open', version=3, tick=4,
            reset=dict(ticks=3, candidates=[[0], [0, -2], [0]], relief=4)))
        return db

    def test_unsignable_contract_does_not_advance_version(self):
        before = store.show(self.db, self.scene)
        with self.assertRaisesRegex(Invalid, 'RESET_INFEASIBLE'):
            self.open_contract('bad-open', [[0], [2, -4], [0]])
        after = store.show(self.db, self.scene)
        self.assertEqual(after['version'], before['version'])
        self.assertEqual(volumes(after), (8, 8, 20))
        self.assertEqual(after['state']['gate']['phase'], 'RESET')
        self.assertNotIn('active_contract', after['state']['gate'])
        self.assertEqual(after['state']['contracts'], {})

    def test_out_of_list_request_rejects_then_replay_keeps_receipt(self):
        self.open_contract('exercise-open', [[0], [0, -2], [0]])
        # Close and reopen the database before the pending second tick.
        snapshot = store.show(self.db, self.scene)
        self.assertEqual(snapshot['version'], 4)
        outside = dict(kind='tick', scene=self.scene, key='outside', version=4, tick=5, high=-1)
        with self.assertRaisesRegex(Invalid, 'RESET_CANDIDATE'):
            store.write(self.db, 'gate', outside)
        unchanged = store.show(self.db, self.scene)
        self.assertEqual(unchanged['version'], 4)
        self.assertEqual(volumes(unchanged), (6, 10, 20))
        self.assertEqual(unchanged['state']['gate']['active_contract'], 'exercise-open')
        # The listed request is then accepted at the same pending tick.
        second = self.write(5, key='listed', high=-2)
        self.assertEqual(second['version'], 5)
        self.assertEqual(volumes(second), (4, 12, 20))
        self.assertEqual(second['state']['gate']['phase'], 'LOAD')
        third = self.write(6, key='finish')
        self.assertEqual(volumes(third), (4, 12, 20))
        self.assertEqual(third['state']['gate']['phase'], 'LOAD')
        # Re-sending the identical opening event returns the stored receipt,
        # without moving any additional water or advancing the version.
        replay = copy.deepcopy(store.show(self.db, self.scene, 4)['event'])
        repeated = store.write(self.db, 'gate', replay)
        self.assertEqual(repeated['version'], 4)
        self.assertEqual(volumes(repeated), (6, 10, 20))
        self.assertEqual(repeated['stages']['gate']['contract']['relief'], 2)
        self.assertEqual(store.show(self.db, self.scene)['version'], 6)
        self.assertEqual(store.audit(self.db, self.scene)['code'], 'AUDIT_OK')

    def test_early_load_still_runs_remaining_ticks_and_books_relief_leg(self):
        self.open_contract('early-open', [[0], [0, -2], [0]])
        # The -2 branch returns to LOAD on tick 2; tick 3 must still be processed.
        second = self.write(5, key='early-t2', high=-2)
        self.assertEqual(second['state']['gate']['phase'], 'LOAD')
        self.assertIn('active_contract', second['state']['gate'])
        third = self.write(6, key='early-t3')
        gate3 = third['stages']['gate']
        self.assertEqual(gate3['code'], 'WAIT')
        self.assertEqual(gate3['actual'], 0)
        self.assertEqual(gate3['contract']['relief'], 0)
        self.assertEqual(gate3['contract']['status'], 'CLOSED')
        self.assertEqual(volumes(third), (4, 12, 20))
        # The opening tick booked a separate relief (W->H) water leg.
        opening_ledger = store.show(self.db, self.scene, 4)['ledger']['water_entries']
        self.assertIn('relief', opening_ledger)
        self.assertEqual((opening_ledger['relief']['source'],
                          opening_ledger['relief']['target'],
                          opening_ledger['relief']['actual']), ('W', 'H', 2))

    def test_receipt_fields_and_show_progress(self):
        self.open_contract('progress-open', [[0], [0, -2], [0]])
        second = self.write(5, key='progress-t2', high=-2)
        contract = second['stages']['gate']['contract']
        for field in ('tick', 'remaining', 'relief', 'relief_used', 'drained',
                      'back_to_load', 'policy', 'rule', 'candidates', 'request', 'status'):
            self.assertIn(field, contract)
        self.assertEqual(contract['tick'], 2)
        self.assertEqual(contract['remaining'], 1)
        self.assertEqual(second['stages']['gate']['actual'], 2)
        shown = store.show(self.db, self.scene)
        self.assertEqual(shown['contracts']['progress-open']['tick'], 3)
        self.assertEqual(shown['state']['gate']['active_contract'], 'progress-open')
        self.assertTrue(shown['ledger']['water_entries'])
        self.write(6, key='progress-t3')
        closed = store.show(self.db, self.scene)
        self.assertEqual(closed['state']['gate']['phase'], 'LOAD')
        self.assertEqual(closed['state']['contracts'], {})
        self.assertTrue(any(entity.startswith('closed:')
                            for entity in closed['closed_contracts']))

    def test_contract_controls_are_restricted(self):
        self.open_contract('control-open', [[0], [0, -2], [0]])
        with self.assertRaisesRegex(Invalid, 'RESET_CONTROL'):
            self.write(5, key='no-admit', action='ADMIT')
        with self.assertRaisesRegex(Invalid, 'RESET_CONTROL'):
            self.write(5, key='no-power', power='OFF')
        # A second contract cannot be opened while one is still active.
        with self.assertRaisesRegex(Invalid, 'RESET_OPEN'):
            store.write(self.db, 'gate', dict(
                kind='tick', scene=self.scene, key='second-open', version=4, tick=5,
                reset=dict(ticks=1, candidates=[[0]], relief=0)))
        # run mode does not accept the gate-only reset field.
        with self.assertRaises(Invalid):
            from fishway.input import validate
            validate('run', dict(kind='tick', scene='x', key='x', version=0, tick=1, reset={}))

    def test_invalid_contract_specs_are_rejected(self):
        for bad in (
            dict(ticks=0, candidates=[[0]], relief=0),
            dict(ticks=2, candidates=[[0]], relief=0),
            dict(ticks=2, candidates=[[0], [0, 1, 2, 3]], relief=0),
            dict(ticks=1, candidates=[[0]], relief=-1),
            dict(ticks=7, candidates=[[0]] * 7, relief=0),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Invalid):
                    store.write(self.db, 'gate', dict(
                        kind='tick', scene=self.scene, key=f'bad-{id(bad)}',
                        version=3, tick=4, reset=bad))

    def test_single_known_branches_book_the_statement_paths(self):
        for branch, first in ((2, (4, 2)), (-4, (0, 0))):
            with self.subTest(branch=branch):
                db = self._released_database()
                opening = store.write(db, 'gate', dict(
                    kind='tick', scene=self.scene, key=f'single-{branch}', version=3, tick=4,
                    reset=dict(ticks=3, candidates=[[0], [branch], [0]], relief=4)))
                self.assertEqual((opening['stages']['gate']['contract']['relief'],
                                  opening['stages']['gate']['actual']), first)
                middle = store.write(db, 'gate', dict(
                    kind='tick', scene=self.scene, key=f'single-{branch}-t2',
                    version=4, tick=5, high=branch))
                last = store.write(db, 'gate', dict(
                    kind='tick', scene=self.scene, key=f'single-{branch}-t3',
                    version=5, tick=6))
                self.assertEqual(volumes(last), (4, 12, 20))
                self.assertEqual(last['state']['gate']['phase'], 'LOAD')
                self.assertEqual(store.audit(db, self.scene)['code'], 'AUDIT_OK')


if __name__ == '__main__':
    unittest.main()
