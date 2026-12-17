"""Node startup must prove the account-bound Product commit before any new session."""
import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from native_harness_api.public_sfe_session import account_identity_digest
from native_harness_api.harness_registry import binding_for, make_recipe
from native_harness_api.stage_timing import trace_task
from native_harness_api.workbuddy_node_assets import ADAPTER_ID, HOST_ARGS, LEGACY_ADAPTER_ID, NODE_RELEASES, PIPE_ADAPTER_ID
from native_harness_api.workbuddy_node_session import WorkBuddyNodeSession
import public_harness_recover as recovery
import public_harness_runtime_assets as runtime_assets
from public_harness_models import ModelsOwnedSession
from test_public_sfe_session import wire, unpack, response, initialize, product, identity


class WorkBuddyNodeSessionTests(unittest.TestCase):
    def test_cli_reports_profile_reconciliation_as_success_without_claiming_task_release(self):
        class TTY(StringIO):
            def isatty(self):
                return True

        stdout, stdin, stderr = TTY(), TTY(), TTY()
        profile = Mock(state='execution_unknown', root=Path(r'C:\Profiles\workbuddy-managed-test'))
        with patch.object(recovery.sys, 'stdin', stdin), patch.object(recovery.sys, 'stdout', stdout), \
             patch.object(recovery.sys, 'stderr', stderr), \
             patch.object(recovery, 'verify_node_runtime_assets', return_value={}), \
             patch.object(recovery, 'open_profile', return_value=profile), \
             patch.object(recovery, 'known_account_fingerprint', return_value='a' * 64), \
             patch.object(recovery, 'recover', return_value='PROFILE_RECONCILED_TASK_UNCHANGED') as recover_call, \
             patch.object(recovery, 'hold_retained'):
            result = recovery.main('synthetic-assets', [
                '--profile', str(profile.root), '--known-target-config', 'synthetic-targets.json'])
        self.assertEqual(result, 0)
        self.assertIn('旧任务、账本和 journal 未核验、未释放', stdout.getvalue())
        self.assertEqual(recover_call.call_args.kwargs['expected_account_fingerprint'], 'a' * 64)

    def start(self, **kwargs):
        kwargs.setdefault('product_version', '5.11.3')
        peer = WorkBuddyNodeSession(deadline=100, clock=lambda: 0, **kwargs)
        messages = unpack(response(peer, unpack(peer.start())[0], initialize()))
        self.assertEqual([m['method'] for m in messages], ['initialized', 'product/read'])
        self.assertFalse(peer.ready)
        return peer, messages[1]

    @staticmethod
    def workbuddy_product(**changes):
        value = dict(product(), productVersion='5.11.3')
        value.update(changes)
        return value

    def notify(self, peer, method, params):
        return unpack(peer.receive(wire({'jsonrpc': '2.0', 'method': method, 'params': params})))

    def test_ready_from_explicit_account_and_product_reads_without_notifications(self):
        peer, read_product = self.start(expected_account_digest=None, capture_account=True)
        committed = self.workbuddy_product(generation=2, revision='synthetic-authenticated')
        read_account, = unpack(response(peer, read_product, committed))
        self.assertEqual(read_account['method'], 'account/read')
        status, = unpack(response(peer, read_account, identity()))
        self.assertEqual(status['method'], 'auth/status')
        response(peer, status, {'authenticated': True})
        self.assertTrue(peer.ready)
        self.assertEqual(peer.restored_digest, account_identity_digest(identity()['account']))

    def test_builtin_shells_are_denied_only_for_client_tools_on_supporting_sessions(self):
        key = 'codebuddy.ai/disallowedTools'
        for handoff_enabled, advertised in ((True, True), (True, False), (False, True)):
            with self.subTest(handoff=handoff_enabled, advertised=advertised):
                servers = [{'name': 'native_client_fixture', 'type': 'http', 'url': 'http://127.0.0.1:1/mcp'}]
                handoff = SimpleNamespace(servers=lambda: servers) if handoff_enabled else None
                peer = WorkBuddyNodeSession(deadline=100, clock=lambda: 0,
                                            expected_account_digest=None, capture_account=True,
                                            product_version='5.11.3', mcp_handoff=handoff)
                caps = {'agent': {'session': {'_meta': {key: {}}}}} if advertised else {}
                _, read_product = unpack(response(peer, unpack(peer.start())[0],
                                                  dict(initialize(), capabilities=caps)))
                read_account, = unpack(response(peer, read_product, self.workbuddy_product()))
                status, = unpack(response(peer, read_account, identity()))
                response(peer, status, {'authenticated': True})
                new, = unpack(peer.new_session('/synthetic/empty'))
                self.assertEqual(new['params']['mcpServers'], servers if handoff_enabled else [])
                if handoff_enabled and advertised:
                    self.assertEqual(new['params']['_meta'], {key: ['Bash', 'PowerShell']})
                else:
                    self.assertNotIn('_meta', new['params'])

    def test_named_pipe_initialize_traces_only_validated_durations(self):
        for trace_pipe, sdk_ms in ((False, 150.125), (True, 150.125), (True, True), (True, -1)):
            with self.subTest(trace_pipe=trace_pipe, sdk_ms=sdk_ms):
                peer = WorkBuddyNodeSession(deadline=100, clock=lambda: 0,
                                            expected_account_digest='0' * 64, trace_pipe=trace_pipe)
                stderr = StringIO()
                result = dict(initialize(), _meta={'native-harness/named-pipe-timing': {
                    'listener_ready_ms': 450, 'sdk_import_ms': 90, 'child_spawn_ms': 12.5,
                    'pipe_wait_ms': 320, 'sdk_handshake_ms': sdk_ms, 'other': 'PRIVATE'}})
                with patch('sys.stderr', stderr), trace_task('test-task', enabled=True):
                    messages = unpack(response(peer, unpack(peer.start())[0], result))
                self.assertEqual([message['method'] for message in messages], ['initialized', 'product/read'])
                rows = [json.loads(line) for line in stderr.getvalue().splitlines()]
                spans = [(row['stage'], row['elapsed_ms']) for row in rows if row['stage'].startswith('harness.pipe_')]
                expected = [('harness.pipe_listener_ready', 450), ('harness.pipe_sdk_import', 90),
                            ('harness.pipe_child_spawn', 12.5), ('harness.pipe_listener_wait', 320)] if trace_pipe else []
                if trace_pipe and sdk_ms == 150.125:
                    expected.append(('harness.pipe_sdk_handshake', 150.125))
                self.assertEqual(spans, expected)
                self.assertNotIn('PRIVATE', stderr.getvalue())

    def test_startup_notifications_match_the_explicit_reads(self):
        peer, read_product = self.start(expected_account_digest=None, capture_account=True)
        committed = self.workbuddy_product(generation=2, revision='synthetic-authenticated')
        self.assertEqual(self.notify(peer, 'account/updated', identity()), [])
        self.assertEqual(self.notify(peer, 'product/updated', committed), [])
        read_account, = unpack(response(peer, read_product, committed))
        status, = unpack(response(peer, read_account, identity()))
        response(peer, status, {'authenticated': True})
        self.assertTrue(peer.ready)

    def test_startup_product_update_adopts_new_official_snapshot(self):
        peer, read_product = self.start(expected_account_digest=None, capture_account=True)
        initial = self.workbuddy_product(generation=2, revision='synthetic-initial')
        read_account, = unpack(response(peer, read_product, initial))
        latest = self.workbuddy_product(generation=3, revision='synthetic-updated',
                                        productFeatures={'syntheticFeature': True})
        self.assertEqual(self.notify(peer, 'product/updated', latest), [])
        status, = unpack(response(peer, read_account, identity()))
        response(peer, status, {'authenticated': True})
        self.assertTrue(peer.ready)
        self.assertEqual(peer._product_revision, (3, 'synthetic-updated'))

    def test_product_update_after_readiness_still_fences_session(self):
        peer, read_product = self.start(expected_account_digest=None, capture_account=True)
        read_account, = unpack(response(peer, read_product, self.workbuddy_product(
            generation=2, revision='synthetic-initial')))
        status, = unpack(response(peer, read_account, identity()))
        response(peer, status, {'authenticated': True})
        latest = self.workbuddy_product(generation=3, revision='synthetic-updated')
        self.assertEqual(self.notify(peer, 'product/updated', latest), [])
        self.assertFalse(peer.ready)
        self.assertEqual(peer.failure_code, 'evidence_changed')

    def test_not_ready_rpc_error_keeps_only_official_safe_category(self):
        expected = account_identity_digest(identity()['account'])
        peer, product_req = self.start(expected_account_digest=expected)
        account_req, = unpack(response(peer, product_req, self.workbuddy_product()))
        auth_req, = unpack(response(peer, account_req, identity()))
        response(peer, auth_req, {'authenticated': True})
        session_req, = unpack(peer.new_session('/synthetic'))
        peer.receive(wire({'jsonrpc': '2.0', 'id': session_req['id'], 'error': {
            'code': -32002, 'message': 'Server not initialized',
            'data': {'message': 'PRIVATE', 'token': 'PRIVATE'}}}))
        self.assertEqual(peer.evidence()['first_failed_frame'], {
            'kind': 'rpc_error', 'method': 'session/new', 'rpc_error_code': -32002,
            'rpc_error_detail': 'server_not_initialized'})
        self.assertNotIn('PRIVATE', str(peer.evidence()))

        peer, req = self.start(expected_account_digest=expected)
        peer.receive(wire({'jsonrpc': '2.0', 'id': req['id'], 'error': {
            'code': -32002, 'message': 'PRIVATE vendor message'}}))
        self.assertEqual(peer.evidence()['first_failed_frame'], {
            'kind': 'rpc_error', 'method': 'product/read', 'rpc_error_code': -32002,
            'rpc_error_detail': 'other'})
        self.assertNotIn('PRIVATE', str(peer.evidence()))

    def test_not_ready_classifier_covers_fixed_official_error_messages(self):
        for message, expected in WorkBuddyNodeSession._NOT_READY_ERRORS.items():
            with self.subTest(expected=expected):
                self.assertEqual(WorkBuddyNodeSession._rpc_error_detail(
                    WorkBuddyNodeSession.__new__(WorkBuddyNodeSession), -32002, message), expected)
        self.assertEqual(WorkBuddyNodeSession._rpc_error_detail(
            WorkBuddyNodeSession.__new__(WorkBuddyNodeSession), -32002, 'PRIVATE'), 'other')
        self.assertIsNone(WorkBuddyNodeSession._rpc_error_detail(
            WorkBuddyNodeSession.__new__(WorkBuddyNodeSession), -32603, 'Server not initialized'))

    def test_session_creation_failure_keeps_sdk_category_before_prompt(self):
        peer, product_req = self.start(expected_account_digest=account_identity_digest(identity()['account']))
        account_req, = unpack(response(peer, product_req, self.workbuddy_product()))
        auth_req, = unpack(response(peer, account_req, identity()))
        response(peer, auth_req, {'authenticated': True})
        session_req, = unpack(peer.new_session('/synthetic'))
        self.assertEqual(unpack(peer.receive(wire({'jsonrpc': '2.0', 'id': session_req['id'], 'error': {
            'code': -32603, 'message': 'WorkBuddy Client request failed',
            'data': {'native-harness/error-source': 'sdk_exception',
                     'native-harness/system-code': 'EACCES', 'private': 'PRIVATE'},
        }}))), [])
        evidence = peer.evidence()
        self.assertEqual(evidence['first_failed_frame'], {
            'kind': 'rpc_error', 'method': 'session/new', 'rpc_error_code': -32603,
            'rpc_error_source': 'sdk_exception', 'rpc_system_code': 'EACCES',
        })
        self.assertTrue(evidence['session_new_intent_issued'])
        self.assertFalse(evidence['prompt_intent_issued'])
        self.assertFalse(evidence['session_id_observed'])
        self.assertFalse(evidence['session_close_acknowledged'])
        self.assertNotIn('PRIVATE', str(evidence))

    def test_product_auth_rejection_stops_before_session_new(self):
        peer, product_req = self.start(expected_account_digest=account_identity_digest(identity()['account']))
        account_req, = unpack(response(peer, product_req, self.workbuddy_product()))
        auth_req, = unpack(response(peer, account_req, identity()))
        frame = {'jsonrpc': '2.0', 'id': auth_req['id'], 'error': {
            'code': -32002, 'message': 'Managed Product authentication refresh failed'}}
        self.assertEqual(unpack(peer.receive(wire(frame))), [])
        self.assertFalse(peer.ready)
        evidence = peer.evidence()
        self.assertEqual(evidence['first_failed_frame'], {
            'kind': 'rpc_error', 'method': 'auth/status', 'rpc_error_code': -32002,
            'rpc_error_detail': 'managed_product_auth_refresh_failed',
        })
        self.assertFalse(evidence['session_new_intent_issued'])
        self.assertFalse(evidence['prompt_intent_issued'])

    def test_anonymous_product_and_changed_account_cannot_admit_session(self):
        expected = account_identity_digest(identity()['account'])
        for invalid in ('anonymous', 'different_account', 'auth_status_false', 'auth_status_invalid'):
            with self.subTest(invalid=invalid):
                peer, read_product = self.start(expected_account_digest=expected)
                read_account, = unpack(response(peer, read_product, self.workbuddy_product()))
                account_value = identity()
                if invalid == 'anonymous':
                    account_value = {'state': 'unauthenticated', 'mode': None, 'account': None}
                elif invalid == 'different_account':
                    account_value = dict(identity(), account={'id': 'other-synthetic-user'})
                requests = response(peer, read_account, account_value)
                if invalid in ('auth_status_false', 'auth_status_invalid'):
                    auth_status, = unpack(requests)
                    response(peer, auth_status, {'authenticated': False if invalid == 'auth_status_false' else 1})
                self.assertFalse(peer.ready)
                self.assertTrue(peer.failure_code)
                self.assertEqual(peer.new_session('/synthetic'), ())

    def test_signed_release_version_checked_in_product_read(self):
        for version in ('5.11.3', '5.9.3'):
            with self.subTest(version=version):
                peer, read_product = self.start(capture_account=True, expected_account_digest=None)
                ready = self.workbuddy_product(generation=2, productVersion=version)
                replies = unpack(response(peer, read_product, ready))
                if version == '5.11.3':
                    read_account, = replies
                    auth, = unpack(response(peer, read_account, identity()))
                    response(peer, auth, {'authenticated': True})
                self.assertEqual(peer.ready, version == '5.11.3')
                self.assertEqual(peer.failure_code, None if peer.ready else 'protocol')

    def test_failed_or_interrupted_process_with_verified_cleanup_releases_profile(self):
        for fault, expected in (('EXECUTION_UNCONFIRMED', 'ACCOUNT_OR_PRODUCT_NOT_READY'),
                                ('CANCEL_REQUESTED', 'RECOVERY_CANCELLED')):
            with self.subTest(fault=fault):
                profile = Mock(state='unknown_retained', root=Path('synthetic'))
                engine = Mock(_attempted=True)
                engine.run.return_value = {'fault': fault, 'cleanup_confirmed': False,
                    'cleanup': dict.fromkeys(('host_exited', 'owned_job_empty', 'handles_closed',
                                             'cleanup_complete', 'io_threads_stopped'), True)}
                assets = {'adapter_id': 'workbuddy.public-node.v1', 'host_node': 'node.exe',
                          'launcher': 'launcher.mjs', 'product_config': 'product.json',
                          'product_version': '5.9.3'}
                with patch.object(recovery, 'WorkBuddyRecoverySession', return_value=engine):
                    confirm = Mock()
                    self.assertEqual(recovery.recover(assets, profile, confirm), expected)
                profile.finish_recovery.assert_called_once_with(None)
                profile.close.assert_called_once()
                confirm.assert_not_called()

    def test_execution_unknown_reconciliation_matches_frozen_target_without_prompt(self):
        profile = Mock(state='execution_unknown', root=Path(r'C:\Profiles\workbuddy-managed-test'),
                       expected_account_digest=None)
        profile.environment.return_value = {}
        engine = Mock(_attempted=True, protocol=SimpleNamespace(ready=True, restored_digest='a' * 64))
        engine.run.return_value = {'fault':None, 'cleanup_confirmed':True,
            'cleanup':dict.fromkeys(('host_exited','owned_job_empty','handles_closed','cleanup_complete','io_threads_stopped'), True)}
        assets = {'adapter_id':ADAPTER_ID, 'host_node':'node.exe', 'launcher':'launcher.mjs',
                  'product_config':'product.json', 'product_version':'5.11.3'}
        confirm = Mock()
        with patch.object(recovery, 'WorkBuddyRecoverySession', return_value=engine), \
             patch.object(recovery, 'workbuddy_command', return_value=['synthetic.exe']):
            result = recovery.recover(assets, profile, confirm, expected_account_fingerprint='a' * 64)
        self.assertEqual(result, 'PROFILE_RECONCILED_TASK_UNCHANGED')
        profile.begin_recovery.assert_called_once_with(allow_execution_unknown=True)
        profile.finish_recovery.assert_called_once_with('a' * 64)
        confirm.assert_not_called()
        self.assertIsNone(engine.run.call_args.kwargs['model_id'])
        self.assertIsNone(engine.run.call_args.kwargs['prompt'])
        profile.close.assert_called_once()

    def test_execution_unknown_reconciliation_mismatch_keeps_profile_unknown(self):
        profile = Mock(state='execution_unknown', root=Path(r'C:\Profiles\workbuddy-managed-test'),
                       expected_account_digest=None)
        profile.environment.return_value = {}
        engine = Mock(_attempted=True, protocol=SimpleNamespace(ready=True, restored_digest='b' * 64))
        engine.run.return_value = {'fault':None, 'cleanup_confirmed':True,
            'cleanup':dict.fromkeys(('host_exited','owned_job_empty','handles_closed','cleanup_complete','io_threads_stopped'), True)}
        assets = {'adapter_id':ADAPTER_ID, 'host_node':'node.exe', 'launcher':'launcher.mjs',
                  'product_config':'product.json', 'product_version':'5.11.3'}
        with patch.object(recovery, 'WorkBuddyRecoverySession', return_value=engine), \
             patch.object(recovery, 'workbuddy_command', return_value=['synthetic.exe']):
            result = recovery.recover(assets, profile, Mock(), expected_account_fingerprint='a' * 64)
        self.assertEqual(result, 'ACCOUNT_NOT_CONFIRMED')
        profile.finish_recovery.assert_called_once_with(None)
        profile.close.assert_called_once()

    def test_execution_unknown_reconciliation_requires_frozen_binding(self):
        profile = Mock(state='execution_unknown', root=Path(r'C:\Profiles\workbuddy-managed-test'))
        with patch.object(recovery, 'WorkBuddyRecoverySession') as engine:
            self.assertEqual(recovery.recover({}, profile, Mock()), 'PROFILE_STATE_REFUSED')
        engine.assert_not_called()
        profile.close.assert_called_once()

    def test_recovery_failure_diagnostic_is_allowlisted_and_locates_setup_stage(self):
        profile = Mock(state='unknown_retained', root=Path(r'C:\Profiles\workbuddy-managed-test'))
        profile.environment.return_value = {}
        engine = Mock(_attempted=True, protocol=SimpleNamespace(
            ready=False,
            evidence=lambda: {'protocol_ready':False,'account_read_confirmed':True,
                'failure_code':'rpc_error','last_setup_step':'product/read',
                'first_failed_frame':{'kind':'rpc_error','method':'product/read','rpc_error_code':-32603},
                'private':'must-not-escape'}))
        engine.run.return_value = {'fault':None,'cleanup_confirmed':False,'natural_exit_zero':False,
            'cleanup':dict.fromkeys(('host_exited','owned_job_empty','handles_closed','cleanup_complete','io_threads_stopped'),True)}
        assets = {'adapter_id':ADAPTER_ID,'host_node':'node.exe','launcher':'launcher.mjs',
                  'product_config':'product.json','product_version':'5.11.3'}
        diagnostics = []
        with patch.object(recovery, 'WorkBuddyRecoverySession', return_value=engine), \
             patch.object(recovery, 'workbuddy_command', return_value=['synthetic.exe']):
            result = recovery.recover(assets, profile, Mock(), expected_account_fingerprint='a' * 64,
                                      diagnostic_sink=diagnostics.append)
        self.assertEqual(result, 'ACCOUNT_OR_PRODUCT_NOT_READY')
        self.assertEqual(diagnostics, [{'owned_fault':None,'protocol_failure':'rpc_error',
            'last_setup_step':'product/read','account_read_confirmed':True,'protocol_ready':False,
            'cleanup_confirmed':False,'natural_exit_zero':False,
            'cleanup':dict.fromkeys(('host_exited','owned_job_empty','handles_closed','cleanup_complete','io_threads_stopped'),True),
            'first_failed_frame':{'kind':'rpc_error','method':'product/read','rpc_error_code':-32603}}])
        profile.finish_recovery.assert_called_once_with(None)
        profile.close.assert_called_once()

    def test_recovery_diagnostic_preserves_fixed_io_fault(self):
        protocol = SimpleNamespace(evidence=lambda: {
            'protocol_ready':False,'account_read_confirmed':False,
            'failure_code':None,'last_setup_step':'initialize','private':'must-not-escape'})
        diagnostic = recovery.recovery_diagnostic(
            {'fault':'READ_FAILED','cleanup_confirmed':False,'natural_exit_zero':False,'cleanup':{}}, protocol)
        self.assertEqual(diagnostic['owned_fault'], 'READ_FAILED')
        self.assertIsNone(diagnostic['protocol_failure'])
        self.assertEqual(diagnostic['last_setup_step'], 'initialize')
        self.assertNotIn('private', diagnostic)

    def test_known_fingerprint_requires_exact_frozen_profile_target(self):
        digest = 'a' * 64
        root = r'C:\Profiles\workbuddy-managed-test'
        recipe = make_recipe(adapter_id=ADAPTER_ID, profile_path=root, profile_id='workbuddy-managed-test',
                             account_fingerprint=digest, native_model='deepseek-v4.1-flash',
                             public_alias='workbuddy-deepseek-v4-1-flash')
        target = {'recipe':recipe, 'binding':binding_for(recipe).wire(), 'assets_root':r'C:\Native\assets'}
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / 'windows-node.json'
            config.write_text(json.dumps({'targets':[target]}), encoding='utf-8')
            self.assertEqual(recovery.known_account_fingerprint(config, root), digest)
            self.assertIsNone(recovery.known_account_fingerprint(config, root + r'\other'))

    def test_interrupted_owned_run_returns_cleanup_facts(self):
        from native_harness_api.workbuddy_node_session import WorkBuddyRecoverySession
        transport = Mock()
        transport.start.side_effect = KeyboardInterrupt
        transport.observe.return_value = {'host_exited': True, 'owned_job_empty': True, 'host_exit_code': 1}
        transport.close.return_value = dict.fromkeys(
            ('host_exited', 'owned_job_empty', 'handles_closed', 'cleanup_complete'), True)
        session = WorkBuddyRecoverySession(transport, capture_account=True)
        result = session.run(['synthetic.exe'], Path('.'), {}, workspace='synthetic', model_id=None,
                             prompt=None, expected_account_digest=None, timeout=1, cleanup_timeout=.1)
        self.assertEqual(result['fault'], 'CANCEL_REQUESTED')
        self.assertTrue(result['cleanup']['cleanup_complete'])
        self.assertFalse(result['cleanup_confirmed'])

    def test_node_catalog_accepts_command_inventory_but_refuses_other_session_updates(self):
        engine = ModelsOwnedSession(Mock(), node_runtime=True)
        engine.protocol = Mock()
        engine.protocol.receive.return_value = ()
        engine._dispatch(wire({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
            'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': []}}}))
        self.assertIsNone(engine.fault)
        engine.protocol.receive.assert_called_once()
        engine._dispatch(wire({'jsonrpc': '2.0', 'method': 'session/update', 'params': {
            'update': {'sessionUpdate': 'config_option_update', 'configOptions': []}}}))
        self.assertEqual(engine.fault, 'CATALOG_CHANGED')

    def test_default_package_rejects_legacy_product_but_frozen_v1_config_accepts_it(self):
        pins = NODE_RELEASES[LEGACY_ADAPTER_ID][1]
        def check_path(path):
            if path.name.endswith('.declarations.zip'):
                raise FileNotFoundError
        with patch.object(runtime_assets, 'checked_local_path', return_value=Path('assets')), \
                patch.object(runtime_assets, 'tree_digest', side_effect=lambda path, **_: pins[path.name]), \
                patch.object(runtime_assets, 'regular', side_effect=check_path), \
                patch.object(runtime_assets, 'sha', return_value=pins['product_sha256']):
            with self.assertRaises(runtime_assets.AssetError):
                runtime_assets.verify_node_runtime_assets(Path('assets'))
            verified = runtime_assets.verify_node_runtime_assets(Path('assets'), adapter_id=LEGACY_ADAPTER_ID)
        self.assertEqual(verified['product_version'], '5.9.3')
        legacy = runtime_assets.workbuddy_command(verified)
        self.assertNotIn('--ide-name', legacy)
        self.assertEqual(runtime_assets.workbuddy_command(dict(verified, adapter_id=ADAPTER_ID)),
                         legacy + list(HOST_ARGS))
        command = runtime_assets.workbuddy_command(dict(verified, adapter_id=PIPE_ADAPTER_ID))
        self.assertEqual(Path(command[1]).name, 'workbuddy_named_pipe.mjs')
        self.assertEqual(command[2], legacy[1])
        self.assertNotIn('--stdio', command)
        self.assertEqual(command[-len(HOST_ARGS):], list(HOST_ARGS))
