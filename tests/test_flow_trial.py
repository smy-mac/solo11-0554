"""Flow-trial orders: planning, hidden-parameter narrowing, permits and audit.

These tests drive the public entry points (``store.write``, ``store.show``,
``store.audit``, ``store.trial_query`` and the CLI) and pin the worked example
from the specification: U starts at 10 L, D at 2 L, real orifice (2, 3),
declared (1, 3)/(2, 3)/(3, 3), two one-fish mica cohorts in D.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path

from fishway import flow_trial, store
from fishway.__main__ import main
from fishway.input import Invalid, canonical

WATER = {n: dict(z=0, A=1, M=20, V=v)
         for n, v in zip('DUCHW', (2, 10, 3, 10, 0))}
MICA = dict(Emax=5, B=1, a=1, Ldrift=3, J=1, Lcalm=1, R=2, Emin=2)
GATE = dict(Tin=0, Tout=0, N=4, F=2, Vload=3, Vtop=8, Pfill=4, Pdrain=2)
DECLARED = [dict(k=1, Qmax=3), dict(k=2, Qmax=3), dict(k=3, Qmax=3)]
PAIRS = [(1, 3), (2, 3), (3, 3)]
PLAN = [[dict(bypass=1), dict(bypass=3)], [dict(bypass=0, observer='i:o')]]


def create_event(scene, real=(2, 3)):
    return dict(kind='create', key=scene + '-create', scene=scene, limit=20,
                water=deepcopy(WATER), orifice=dict(k=real[0], Qmax=real[1]),
                types={'mica': deepcopy(MICA)},
                groups=[dict(id='s', type='mica', position='D', count=1, E=2),
                        dict(id='o', type='mica', position='D', count=1, E=4)],
                gate=deepcopy(GATE))


def open_event(scene, version=0, beats=None, candidates=None):
    return dict(kind='trial_open', key=scene + '-open', scene=scene,
                version=version, swimmer='i:s',
                candidates=deepcopy(candidates or DECLARED),
                beats=deepcopy(beats or PLAN))


def trial_tick(scene, n, op, key=None):
    return dict(kind='trial_tick', key=key or f'{scene}-t{n}', scene=scene,
                version=n - 1, tick=n, op=op)


def swim_tick(scene, n, key=None, group='i:s'):
    return dict(kind='tick', key=key or f'{scene}-swim{n}',
                scene=scene, version=n - 1, tick=n,
                actions={group: 'SWIM'})


class FlowTrial(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(root) / 'trial.sqlite'
        store.init(self.db)

    def write(self, event):
        return store.write(self.db, 'run', event)

    def open_order(self, scene='lab', **kwargs):
        self.write(create_event(scene))
        return self.write(open_event(scene, **kwargs))

    # ------------------------------------------------------------------ #
    # Planning query and the worked hydraulic example
    # ------------------------------------------------------------------ #

    def test_planning_offers_both_routes_with_stable_permit_first_default(self):
        opened = self.open_order()
        query = opened['query']
        self.assertTrue(query['feasible'])
        ops = [option['op'] for option in query['options']]
        self.assertEqual(ops, [dict(bypass=1), dict(bypass=3)])
        # Stable default basis: guaranteeing the permit wins, then smallest op.
        self.assertEqual(query['default'],
                         dict(op=dict(bypass=1), basis='PERMIT_CERTAIN'))
        permit_certain = {canonical(o['op']): o['permit_certain']
                          for o in query['options']}
        self.assertTrue(permit_certain[canonical(dict(bypass=1))])
        self.assertFalse(permit_certain[canonical(dict(bypass=3))])
        # The three-L route is still signable; its two readings map to the two
        # different conclusions, each determinate on its own branch.
        three = next(o for o in query['options'] if o['op'] == dict(bypass=3))
        self.assertEqual(set(three['readings']), {'NO_READING'})
        # Detail after the first beat is revealed only through the next query.

    def test_first_beat_orifice_is_three_under_every_hypothesis(self):
        self.open_order()
        receipt = self.write(trial_tick('lab', 1, dict(bypass=1)))
        # Real ledger settles with the bench's true (2, 3) parameters.
        self.assertEqual(receipt['ledger']['stages']['orifice']['q'], 3)
        self.assertIsNone(receipt['reading'])  # no observer -> no reading
        self.assertEqual(receipt['survivors'], [list(p) for p in PAIRS])
        # Every hidden hypothesis independently predicts q=3 on the first beat.
        with store.connect(self.db) as db:
            state = store.read_state(db, 'run', 'lab', 0)
        basis = flow_trial.check_start(create_event('lab'), state, 'i:s', PAIRS)
        snap = flow_trial.freeze(state)
        for pair in PAIRS:
            _new, q, reading = flow_trial.simulate(
                basis, deepcopy(snap), pair, dict(bypass=1))
            self.assertEqual((q, reading), (3, None))

    def test_route_one_litre_allows_third_beat_swim_with_u_at_four(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        second = self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        # Real parameters (2, 3) -> q=+2 on beat two, not calm for the observer.
        self.assertEqual(second['reading'], 'NOT_CALM')
        self.assertEqual(second['survivors'], [[2, 3], [3, 3]])
        self.assertEqual(second['conclusion'], 'ALLOW')
        self.assertEqual(second['permit'], 'ISSUED')
        self.assertEqual(second['ledger']['state']['water']['U']['V'], 4)
        # The predicted permit is the very next ledger tick.
        swam = self.write(swim_tick('lab', 3))
        self.assertEqual(swam['stages']['fish']['actions']['i:s']['code'], 'SWAM')
        self.assertEqual(swam['state']['groups']['i:s']['position'], 'U')

    def test_route_three_litre_rejects_after_not_calm_with_u_at_six(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=3)))
        second = self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        self.assertEqual(second['reading'], 'NOT_CALM')
        # Only (1, 3) is excluded; the other two need not be told apart.
        self.assertEqual(second['survivors'], [[2, 3], [3, 3]])
        self.assertEqual(second['conclusion'], 'REJECT')
        self.assertEqual(second['permit'], 'REFUSED')
        self.assertEqual(second['ledger']['state']['water']['U']['V'], 6)
        with self.assertRaisesRegex(Invalid, 'TRIAL_REJECTED'):
            self.write(swim_tick('lab', 3))
        # Explicitly end the order, then ordinary operation resumes.
        closed = self.write(dict(kind='trial_close', key='lab-close',
                                 scene='lab', version=2))
        self.assertEqual(closed['conclusion'], 'REJECT')
        resumed = self.write(dict(kind='tick', key='lab-resume', scene='lab',
                                  version=2, tick=3))
        self.assertEqual(resumed['version'], 3)

    def test_rested_branch_on_three_litre_route_would_allow(self):
        # Force the real parameters to (1, 3) so beat two reads RESTED.
        self.write(create_event('rested', real=(1, 3)))
        self.write(open_event('rested'))
        self.write(trial_tick('rested', 1, dict(bypass=3)))
        second = self.write(trial_tick('rested', 2, dict(bypass=0, observer='i:o')))
        self.assertEqual(second['reading'], 'RESTED')
        self.assertEqual(second['survivors'], [[1, 3]])
        self.assertEqual(second['conclusion'], 'ALLOW')

    def test_degenerate_plan_without_observer_is_refused_before_first_tick(self):
        self.write(create_event('deg'))
        # Only bypass 3 on beat one, no observer on beat two: all three can run
        # the experiment but no single swim conclusion can be issued.
        degenerate = [[dict(bypass=3)], [dict(bypass=0)]]
        with self.assertRaisesRegex(Invalid, 'TRIAL_INFEASIBLE'):
            self.write(open_event('deg', beats=degenerate))
        # Nothing was posted: the scene stays at its create version.
        self.assertEqual(store.show(self.db, 'deg')['version'], 0)

    # ------------------------------------------------------------------ #
    # Membership gate and input boundaries
    # ------------------------------------------------------------------ #

    def test_real_parameters_must_belong_to_declared_set(self):
        self.write(create_event('mem'))
        bad = open_event('mem', candidates=[dict(k=1, Qmax=3), dict(k=3, Qmax=3)])
        with self.assertRaisesRegex(Invalid, 'CANDIDATE_SET_MISMATCH'):
            self.write(bad)

    def test_observer_must_be_another_live_d_cohort(self):
        self.write(create_event('obs'))
        # The swimmer cannot also be the observer.
        bad = open_event('obs', beats=[[dict(bypass=1)],
                                       [dict(bypass=0, observer='i:s')]])
        with self.assertRaisesRegex(Invalid, 'INVALID_INPUT'):
            self.write(bad)
        # An unknown group reference is rejected by the strict contract.
        bad2 = open_event('obs', beats=[[dict(bypass=1)],
                                        [dict(bypass=0, observer='i:ghost')]])
        with self.assertRaisesRegex(Invalid, 'INVALID_INPUT'):
            self.write(bad2)

    def test_plan_limits_and_duplicate_candidates_rejected(self):
        self.write(create_event('lim'))
        too_many = [dict(k=k, Qmax=3) for k in range(1, 10)]
        with self.assertRaisesRegex(Invalid, 'INVALID_INPUT'):
            self.write(open_event('lim', candidates=too_many))
        duplicate = [dict(k=2, Qmax=3), dict(k=2, Qmax=3)]
        with self.assertRaisesRegex(Invalid, 'INVALID_INPUT'):
            self.write(open_event('lim', candidates=duplicate))
        five_beats = [[dict(bypass=0)] for _ in range(5)]
        with self.assertRaisesRegex(Invalid, 'INVALID_INPUT'):
            self.write(open_event('lim', beats=five_beats))

    # ------------------------------------------------------------------ #
    # Ledger isolation, idempotency and permit single-use
    # ------------------------------------------------------------------ #

    def test_normal_tick_mid_trial_is_blocked_and_changes_nothing(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        before = store.show(self.db, 'lab', version=1)
        with self.assertRaisesRegex(Invalid, 'TRIAL_OPEN'):
            # A swim not listed among the second-beat operations.
            self.write(swim_tick('lab', 2, key='rogue'))
        after = store.show(self.db, 'lab', version=1)
        self.assertEqual(canonical(before['state']), canonical(after['state']))
        # The planned observation beat still works and leaves (2,3)/(3,3).
        second = self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        self.assertEqual(second['survivors'], [[2, 3], [3, 3]])
        self.write(swim_tick('lab', 3))

    def test_repost_observation_returns_old_receipt_without_new_permit(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        observation = trial_tick('lab', 2, dict(bypass=0, observer='i:o'))
        first = self.write(observation)
        # Reopen the database (close/reopen) and resend the identical event.
        again = self.write(deepcopy(observation))
        self.assertEqual(again, first)
        self.assertEqual(again['conclusion'], 'ALLOW')
        # The single permit is still only good for one swim tick.
        self.write(swim_tick('lab', 3))
        with self.assertRaisesRegex(Invalid, 'TRIAL_PERMIT_USED'):
            self.write(swim_tick('lab', 4, key='lab-second-swim'))

    def test_permit_rejects_any_other_operation_at_predicted_tick(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        # A bypass request on the predicted swim tick is not the permitted event.
        with self.assertRaisesRegex(Invalid, 'TRIAL_PERMIT'):
            self.write(dict(kind='tick', key='lab-bypass', scene='lab',
                            version=2, tick=3, bypass=1))
        # A SWIM for a different cohort is also refused.
        with self.assertRaisesRegex(Invalid, 'TRIAL_PERMIT'):
            self.write(swim_tick('lab', 3, key='lab-other', group='i:o'))

    def test_withdrawn_order_resumes_normal_operation_and_cannot_be_reused(self):
        self.open_order()
        withdrawn = self.write(dict(kind='trial_close', key='lab-w',
                                    scene='lab', version=0))
        self.assertEqual(withdrawn['code'], 'TRIAL_WITHDRAWN')
        self.assertEqual(withdrawn['conclusion'], 'WITHDRAWN')
        resumed = self.write(dict(kind='tick', key='lab-n', scene='lab',
                                  version=0, tick=1))
        self.assertEqual(resumed['version'], 1)
        with self.assertRaisesRegex(Invalid, 'TRIAL_NOT_OPEN'):
            self.write(trial_tick('lab', 1, dict(bypass=1), key='late'))

    # ------------------------------------------------------------------ #
    # show, audit and CLI
    # ------------------------------------------------------------------ #

    def test_show_exposes_operations_readings_and_conclusion_only(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        view = store.show(self.db, 'lab')['trial']
        self.assertEqual(view['status'], 'SETTLED')
        self.assertEqual(view['conclusion'], 'ALLOW')
        self.assertEqual([r['reading'] for r in view['readings']],
                         [None, 'NOT_CALM'])
        # Signing-side records carry no real flows or per-pool balances.
        blob = canonical(view)
        self.assertNotIn('"q"', blob)
        self.assertNotIn('orifice', blob)

    def test_audit_recomputes_both_routes_from_raw_messages(self):
        for scene, first_op, conclusion, settle_u, final_u in [
                ('one', dict(bypass=1), 'ALLOW', 4, 7),
                ('three', dict(bypass=3), 'REJECT', 6, 6)]:
            self.write(create_event(scene))
            self.write(open_event(scene))
            self.write(trial_tick(scene, 1, first_op))
            settled = self.write(trial_tick(
                scene, 2, dict(bypass=0, observer='i:o')))
            # Water at the moment the order is signed.
            self.assertEqual(settled['ledger']['state']['water']['U']['V'],
                             settle_u)
            if conclusion == 'ALLOW':
                self.write(swim_tick(scene, 3))
            else:
                self.write(dict(kind='trial_close', key=scene + '-c',
                                scene=scene, version=2))
            report = store.audit(self.db, scene)
            self.assertEqual(report['code'], 'AUDIT_OK')
            self.assertEqual(report['trial']['conclusion'], conclusion)
            self.assertEqual(report['totals']['water'], 25)
            self.assertEqual(
                store.show(self.db, scene)['state']['water']['U']['V'], final_u)

    def test_audit_detects_tampered_signing_decision(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        with store.connect(self.db) as db:
            db.execute(
                "UPDATE trial_entries SET data=json_set(data,'$.reading','RESTED') "
                "WHERE scene='lab' AND entity='decision'")
        with self.assertRaises(store.Difference) as diff:
            store.audit(self.db, 'lab')
        self.assertEqual(diff.exception.detail['entity'], 'trial_entries')

    def test_query_endpoint_does_not_post_anything(self):
        opened = self.open_order()
        current = opened['version']
        answer = store.trial_query(self.db, dict(kind='trial_query', scene='lab'))
        self.assertTrue(answer['feasible'])
        self.assertEqual(answer['version'], current)
        # A stale expected version is rejected; no row is written.
        with self.assertRaisesRegex(Invalid, 'VERSION_CONFLICT'):
            store.trial_query(self.db, dict(kind='trial_query', scene='lab',
                                            version=current + 5))
        self.assertEqual(store.show(self.db, 'lab')['version'], current)

    def test_rechecks_starting_version_and_operation_when_posting_first_beat(self):
        self.open_order()
        # Re-verify the starting version on the actual tick.
        with self.assertRaisesRegex(Invalid, 'VERSION_CONFLICT'):
            self.write(dict(kind='trial_tick', key='stale', scene='lab',
                            version=9, tick=10, op=dict(bypass=1)))
        # An operation absent from the declared first-beat menu is refused.
        with self.assertRaisesRegex(Invalid, 'TRIAL_OPTION'):
            self.write(dict(kind='trial_tick', key='bad-op', scene='lab',
                            version=0, tick=1, op=dict(bypass=2)))
        # Nothing was posted, so the valid first beat still goes through once.
        self.write(trial_tick('lab', 1, dict(bypass=1)))

    def test_trial_commands_require_run_mode_and_existing_order(self):
        self.write(create_event('m'))
        with self.assertRaisesRegex(Invalid, 'TRIAL_NOT_FOUND'):
            self.write(dict(kind='trial_tick', key='x', scene='m', version=0,
                            tick=1, op=dict(bypass=1)))
        with self.assertRaisesRegex(Invalid, 'TRIAL_NOT_FOUND'):
            self.write(dict(kind='trial_close', key='y', scene='m', version=0))

    def test_signing_state_never_carries_real_orifice_or_flows(self):
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        self.write(trial_tick('lab', 2, dict(bypass=0, observer='i:o')))
        with store.connect(self.db) as db:
            blobs = [db.execute('SELECT data FROM trials').fetchone()[0]]
            blobs += [row[0] for row in db.execute('SELECT data FROM trial_entries')]
        for blob in blobs:
            self.assertNotIn('"q"', blob)
            self.assertNotIn('orifice', blob)
            self.assertNotIn('actual', blob)

    def test_second_beat_choices_follow_the_reading_already_seen(self):
        # After the one-litre first beat the next query still offers the
        # observer beat; the operator can adapt to the observed history.
        self.open_order()
        self.write(trial_tick('lab', 1, dict(bypass=1)))
        answer = store.trial_query(self.db, dict(kind='trial_query', scene='lab'))
        self.assertEqual(answer['beat'], 2)
        self.assertEqual(answer['survivors'], [list(p) for p in PAIRS])
        observer_ops = [o['op'] for o in answer['options']]
        self.assertIn(dict(bypass=0, observer='i:o'), observer_ops)

    def test_cli_trial_verbs_and_legacy_audit_unchanged(self):
        def cli(*args):
            stream = io.StringIO()
            with redirect_stdout(stream):
                status = main([*args, '--db', str(self.db)])
            return status, json.loads(stream.getvalue())

        def feed(verb, event):
            path = Path(self.db).parent / (event['key'] + '.json')
            path.write_text(json.dumps(event), encoding='utf-8')
            return cli(verb, '--input', str(path))

        status, _ = feed('run', create_event('cli'))
        self.assertEqual(status, 0)
        status, opened = feed('trial', open_event('cli'))
        self.assertEqual(status, 0)
        self.assertEqual(opened['code'], 'TRIAL_OPENED')
        status, one = feed('trial', trial_tick('cli', 1, dict(bypass=1)))
        self.assertEqual((status, one['code']), (0, 'TRIAL_COMMITTED'))
        status, two = feed('trial', trial_tick('cli', 2,
                                               dict(bypass=0, observer='i:o')))
        self.assertEqual((status, two['conclusion']), (0, 'ALLOW'))
        status, swam = feed('run', swim_tick('cli', 3))
        self.assertEqual(status, 0)
        self.assertEqual(swam['stages']['fish']['actions']['i:s']['code'], 'SWAM')
        status, report = cli('audit', '--scene', 'cli')
        self.assertEqual((status, report['code']), (0, 'AUDIT_OK'))
        # A scene without any trial order audits exactly the old way.
        status, _ = feed('run', create_event('plain'))
        status, plain = feed('run', dict(kind='tick', key='plain-t',
                                         scene='plain', version=0, tick=1))
        self.assertEqual(status, 0)
        status, legacy = cli('audit', '--scene', 'plain')
        self.assertEqual((status, legacy['code']), (0, 'AUDIT_OK'))
        self.assertNotIn('trial', legacy)


if __name__ == '__main__':
    unittest.main()
