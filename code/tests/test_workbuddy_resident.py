"""Resident lifecycle tests use only synthetic listeners, profiles and tasks."""
from contextlib import redirect_stderr
from io import BytesIO, StringIO
from itertools import chain, repeat
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from native_harness_api.workbuddy_resident import ResidentWorkBuddy, project_resident_result
from native_harness_api.workbuddy_chat import CLI_OUTPUT_ENV
from native_harness_api.node import Journal, Runner
from native_harness_api.stage_timing import timed_stage, trace_task
from native_harness_api.windows_job import WindowsJobError
from test_node import Client, policy


def result():
    return {'fault': None, 'cleanup_confirmed': True, 'natural_exit_zero': True,
            'cleanup': dict.fromkeys(('host_exited', 'owned_job_empty', 'handles_closed',
                                     'cleanup_complete', 'io_threads_stopped'), True),
            'session': {'protocol_ready': True, 'account_verified': True, 'prompt_intent_issued': False,
                        'model_confirmed': True, 'session_close_acknowledged': True}}


class ResidentTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'workspace').mkdir()
        self.profile = Mock(root=self.root, state='authenticated_confirmed', expected_account_digest='a' * 64)
        self.profile.begin_node_execution.side_effect = self.begin_execution
        self.profile.execution_workspace.return_value = self.root / 'workspace'
        target = SimpleNamespace(recipe={'profile_path': str(self.root), 'profile_id': self.root.name,
                                         'account_fingerprint': 'a' * 64}, binding=SimpleNamespace(native_model='fixture-a'))
        self.resident = ResidentWorkBuddy(target, cleanup_timeout=.04)
        self.host = Mock(pid=23, stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
        self.host.census.return_value = (frozenset({(23, 55)}), 1)
        self.host.observe.side_effect = lambda: {'host_exited': self.host.stdin.closed,
            'owned_job_empty': self.host.stdin.closed, 'host_exit_code': 0}
        self.host.close.return_value = {'owned_job_empty': True, 'cleanup_complete': True}
        self.engine = Mock()
        self.engine.run.side_effect = lambda *args, **kw: result()
        self.warmup = Mock()
        self.warmup.run.return_value = result()
        self.warmup.transport.observe.return_value = {'cleanup_complete': True}
        self.startup_session_created = False
        self.assets = ({'host_node': 'node.exe', 'product_version': '5.11.3'},
                       ['node.exe', 'relay.mjs', 'launcher.mjs'])
        self.addCleanup(self.resident.close)

    @staticmethod
    def begin_execution(_, before_mark):
        before_mark()
        return {'PATH': 'test'}

    def start(self):
        def warmup(_, *, on_ready, **kwargs):
            def run(*args, **options):
                value = self.warmup.run.return_value
                if value['session']['account_verified'] is True:
                    on_ready(self.warmup.protocol)
                    self.startup_session_created = True
                return value
            self.warmup.run.side_effect = run
            return self.warmup

        with (patch.object(self.resident, '_verify_assets', return_value=self.assets) as verify,
              patch.object(self.resident, 'STARTUP_QUIET_SECONDS', 0),
              patch('native_harness_api.workbuddy_resident._tools',
                    return_value=(None, None, Mock(return_value=self.profile))),
              patch('native_harness_api.workbuddy_resident.SupervisedACPTransport',
                    side_effect=[self.host, Mock()]) as transport,
              patch('native_harness_api.workbuddy_resident.WorkBuddyWarmupSession', side_effect=warmup)):
            self.resident.prepare()
        verify.assert_called_once_with()
        self.assertEqual(transport.call_count, 2)
        self.host.start.assert_called_once()
        self.warmup.run.assert_called_once()
        self.assertIsNone(self.warmup.run.call_args.kwargs['prompt'])
        self.assertEqual(self.warmup.run.call_args.kwargs['model_id'], 'fixture-a')

    def turn(self, model):
        with (patch.object(self.resident, '_verify_assets', return_value=self.assets) as verify,
              patch('native_harness_api.workbuddy_resident.WorkBuddyNodeOwnedSession', return_value=self.engine),
              self.resident.prepare_task()):
            value = self.resident.invoke(execution_timeout=42, model_id=model,
                                         messages=[{'role': 'user', 'content': 'fixture'}])
        verify.assert_not_called()
        return value

    def test_two_independent_models_share_one_listener_and_profile_lock(self):
        self.start()
        self.assertIsNone(self.turn('fixture-a')['fault'])
        self.resident.prepare()
        self.assertIsNone(self.turn('fixture-b')['fault'])
        self.host.start.assert_called_once()
        calls = [call.kwargs for call in self.engine.run.call_args_list]
        self.assertEqual([call['model_id'] for call in calls], ['fixture-a', 'fixture-b'])
        self.assertNotEqual(calls[0]['workspace'], calls[1]['workspace'])
        self.assertEqual(self.profile.execution_workspace.call_count, 2)
        self.profile.verify.assert_not_called()
        self.profile.close.assert_not_called()
        token_file = self.resident.token_file
        self.assertTrue(self.resident.close())
        self.profile.finish_execution.assert_called_once_with(cleanup_confirmed=True)
        self.assertFalse(token_file.exists())

    def test_compatible_limits_share_the_same_effective_host(self):
        self.resident = ResidentWorkBuddy(self.resident.target, cleanup_timeout=.04, warm_output_tokens=128000)
        self.addCleanup(self.resident.close)
        self.start()
        self.assertEqual(self.host.start.call_args.args[2][CLI_OUTPUT_ENV], '100000')
        with self.resident.prepare_task(max_output_tokens=128000):
            self.assertEqual(self.resident.max_output_tokens, 100000)
        self.host.start.assert_called_once()

        def check_restart():
            self.assertTrue(self.host.stdin.closed)
            self.assertEqual(self.resident.max_output_tokens, 4)
            self.assertFalse(self.resident.ready)
            raise RuntimeError('fixture stops after verified rotation')

        with patch.object(self.resident, 'prepare', side_effect=check_restart), self.assertRaisesRegex(RuntimeError, 'verified rotation'):
            with self.resident.prepare_task(max_output_tokens=4):
                self.fail('Work must wait for the restarted host')

    def use_center(self):
        address = 'center-address'
        center = Mock(exited=Event())
        center.start.return_value = address
        center.healthy.return_value = center.close.return_value = True
        self.resident.borrow_center = True
        self.warmup.protocol.verified_uid = 'fixture-account'
        binding = patch('native_harness_api.workbuddy_resident.WorkBuddySandboxCenter', return_value=center)
        return center, binding

    def test_center_binds_after_account_verification_and_closes_after_listener(self):
        center, factory = self.use_center()

        def bind(uid):
            self.assertEqual(uid, 'fixture-account')
            self.assertFalse(self.startup_session_created)

        center.bind.side_effect = bind
        with factory:
            self.start()
        self.assertIsNone(self.warmup.protocol.verified_uid)
        self.assertEqual(self.host.start.call_args.args[2]['SANDBOX_CENTER_IPC_ADDRESS'], 'center-address')
        self.assertIsNone(self.turn('fixture-a')['fault'])
        self.assertTrue(self.resident.ready)
        def close(_):
            self.host.close.assert_called_once()
            self.profile.close.assert_not_called()
            return True
        center.close.side_effect = close
        self.assertTrue(self.resident.close())
        center.close.assert_called_once()

    def test_unverified_account_never_binds_center(self):
        center, factory = self.use_center()
        self.warmup.run.return_value['session']['account_verified'] = False
        with factory, self.assertRaisesRegex(RuntimeError, 'NOT_READY'):
            self.start()
        center.bind.assert_not_called()
        self.assertFalse(self.startup_session_created)
        center.close.assert_called_once()
        self.assertFalse(self.resident.ready)

    def test_center_start_failure_cleans_its_job_before_any_listener(self):
        center, factory = self.use_center()
        center.start.side_effect = RuntimeError('CENTER_OFFLINE')
        with factory, self.assertRaisesRegex(RuntimeError, 'CENTER_OFFLINE'):
            self.start()
        self.host.start.assert_not_called()
        center.close.assert_called_once()
        self.assertFalse(self.resident.ready)

    def test_center_loss_during_task_cancels_and_preserves_unknown(self):
        center, factory = self.use_center()
        with factory:
            self.start()

        def lose_center(*args, cancellation, **kwargs):
            self.assertFalse(cancellation.is_set())
            center.exited.set()
            self.assertTrue(cancellation.is_set())
            return result()

        self.engine.run.side_effect = lose_center
        value = self.turn('fixture-a')
        self.assertEqual(value['fault'], 'RESIDENT_WORKBUDDY_SANDBOX_CENTER_LOST')
        self.assertEqual(project_resident_result(value, 'fixture-a')['outcome'], 'pending')
        self.assertFalse(self.resident.ready)
        center.close.assert_called_once()

    def test_center_loss_before_relay_never_launches_task(self):
        center, factory = self.use_center()
        with factory:
            self.start()
        with (patch.object(self.resident, '_verify_assets', return_value=self.assets),
              patch('native_harness_api.workbuddy_resident.WorkBuddyNodeOwnedSession') as engine,
              self.resident.prepare_task()):
            center.healthy.return_value = False
            value = self.resident.invoke(execution_timeout=42, model_id='fixture-a',
                                         messages=[{'role': 'user', 'content': 'fixture'}])
        engine.assert_not_called()
        self.assertEqual(project_resident_result(value, 'fixture-a')['code'], 'PRE_PROMPT_ABORTED')

    def test_close_ack_waits_for_task_descendant(self):
        self.start()
        baseline = self.resident.baseline
        self.host.census.side_effect = [(baseline, 1), (baseline, 1), (baseline | {(79, 123)}, 2), (baseline, 2)]
        self.assertIsNone(self.turn('fixture-a')['fault'])
        self.assertTrue(self.resident.ready)
        self.host.close.assert_not_called()

    def test_lingering_descendant_requires_whole_listener_stop(self):
        self.start()
        baseline = self.resident.baseline
        self.host.census.side_effect = chain([(baseline, 1), (baseline, 1)], repeat((baseline | {(79, 123)}, 2)))
        output = StringIO()
        with redirect_stderr(output), trace_task('fixture-task', enabled=True):
            self.assertIsNone(self.turn('fixture-a')['fault'])
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        decision = next(row for row in rows if row['stage'] == 'workbuddy.resident_job_census'
                        and row['phase'] == 'post_turn' and row['event'] == 'end')
        self.assertEqual((decision['decision'], decision['active_count'], decision['job_total']),
                         ('additional_processes', 2, 2))
        self.assertEqual(set(decision), {'type', 'task_id', 'stage', 'event', 'time_utc', 'phase',
                                         'elapsed_ms', 'raised', 'decision', 'active_count', 'job_total',
                                         'baseline_count'})
        self.assertTrue(any(row['stage'] == 'workbuddy.resident_retire' and row['event'] == 'end'
                            for row in rows))
        self.host.close.assert_called_once()
        self.assertFalse(self.resident.ready)

    def test_nonzero_host_exit_leaves_original_task_uncertain(self):
        self.start()
        with (patch.object(self.resident, '_verify_assets', return_value=self.assets),
              patch('native_harness_api.workbuddy_resident.WorkBuddyNodeOwnedSession', return_value=self.engine),
              self.resident.prepare_task()):
            self.host.census.side_effect = [(self.resident.baseline, 1), (frozenset(), 2)]
            self.host.observe.return_value = {'host_exited': True, 'owned_job_empty': True, 'host_exit_code': 1}
            self.host.observe.side_effect = None
            value = self.resident.invoke(execution_timeout=42, model_id='fixture-a',
                                         messages=[{'role': 'user', 'content': 'fixture'}])
        self.assertEqual(value['fault'], 'RESIDENT_WORKBUDDY_CLEANUP_UNCONFIRMED')
        self.profile.quarantine.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, 'CLEANUP_UNCONFIRMED'):
            self.resident.prepare()

    def test_journal_recovery_does_not_start_listener(self):
        client = Client(tasks=[])
        resident = Mock()
        runner = Runner(client, Journal(self.root / 'journal'), Mock(), policy=policy(), resident=resident)
        self.assertEqual(runner.run_once(allow_new=False)['outcome'], 'idle')
        resident.prepare.assert_not_called()
        client.next_task = Mock()
        resident.prepare.side_effect = RuntimeError('not ready')
        with self.assertRaisesRegex(RuntimeError, 'not ready'):
            runner.run_once(report_readiness=True)
        client.next_task.assert_not_called()

    def test_listener_preparation_can_be_traced_before_any_task_offer(self):
        resident = Mock()

        def prepare():
            with timed_stage('workbuddy.resident_start'):
                pass

        resident.prepare.side_effect = prepare
        runner = Runner(Client(tasks=[]), Journal(self.root / 'journal'), Mock(), policy=policy(), resident=resident)
        runner.trace_timing = True
        output = StringIO()
        with redirect_stderr(output):
            self.assertEqual(runner.run_once()['outcome'], 'idle')
        begin, end = map(json.loads, output.getvalue().splitlines())
        self.assertIsNone(begin['task_id'])
        self.assertEqual(end['stage'], 'workbuddy.resident_start')
        self.assertIsNone(end['task_id'])

    def test_listener_loss_during_poll_does_not_consume_start_grant(self):
        client = Client()
        client.heartbeat = Mock()
        resident = Mock()
        resident.prepare_task.side_effect = RuntimeError('listener stopped')
        runner = Runner(client, Journal(self.root / 'journal'), Mock(), policy=policy(), resident=resident)
        with self.assertRaisesRegex(RuntimeError, 'listener stopped'):
            runner.run_once(report_readiness=True)
        self.assertEqual(client.next_calls, 1)
        self.assertEqual(client.claim_calls, 0)
        self.assertEqual(client.starts, 0)
        self.assertEqual(client.heartbeat.call_args.args, ('attention', []))

    def test_startup_process_tracking_fault_never_becomes_ready(self):
        baseline = frozenset({(23, 55)})
        self.host.census.side_effect = [(baseline, 1), WindowsJobError('PROCESS_TRACKING_UNCONFIRMED')]
        output = StringIO()
        with redirect_stderr(output), trace_task('fixture-task', enabled=True):
            with self.assertRaisesRegex(RuntimeError, 'STARTUP_JOB_UNCONFIRMED'):
                self.start()
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        decision = next(row for row in rows if row['stage'] == 'workbuddy.resident_job_census' and row['event'] == 'end')
        self.assertEqual((decision['phase'], decision['decision'], decision['active_count']),
                         ('startup', 'tracking_unconfirmed', None))
        self.assertFalse(self.resident.ready)
        self.host.close.assert_called_once()

    def test_unclosed_warmup_relay_retains_profile_even_after_listener_stops(self):
        self.warmup.run.return_value = dict(result(), cleanup_confirmed=False)
        self.warmup.transport.observe.return_value = {'cleanup_complete': False}
        engines, profiles = [], []
        with (patch('native_harness_api.workbuddy_resident._QUARANTINED_ENGINES', engines),
              patch('native_harness_api.workbuddy_resident._QUARANTINED_PROFILES', profiles)):
            with self.assertRaisesRegex(RuntimeError, 'NOT_READY'):
                self.start()
        self.host.close.assert_called_once()
        self.profile.quarantine.assert_called_once()
        self.profile.close.assert_not_called()
        self.assertEqual(engines, [self.warmup])
        self.assertEqual(profiles, [self.profile])
        self.assertTrue(self.resident.blocked)

    def test_post_grant_scope_drift_never_starts_relay(self):
        self.start()
        with (patch.object(self.resident, '_verify_assets', return_value=self.assets),
              patch('native_harness_api.workbuddy_resident.WorkBuddyNodeOwnedSession') as engine,
              self.resident.prepare_task()):
            self.host.census.return_value = (self.resident.baseline | {(79, 123)}, 2)
            value = self.resident.invoke(execution_timeout=42, model_id='fixture-a',
                                         messages=[{'role': 'user', 'content': 'fixture'}])
        engine.assert_not_called()
        self.assertEqual(project_resident_result(value, 'fixture-a')['code'], 'PRE_PROMPT_ABORTED')
        self.assertEqual(project_resident_result({'stopped_before_relay': False}, 'fixture-a')['outcome'], 'pending')
