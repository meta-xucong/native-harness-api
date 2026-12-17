"""Native ledger event-format compatibility; all tasks are temporary fixtures."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message as HTTPMessage
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from native_harness_api.ledger_contract import (
    ClientRequest, HarnessBinding, HarnessConfig, HarnessCreate, Identity, InvokeRequest,
    Message, SourceScope, digest,
)
from native_harness_api.ledger_store import NativeLedger
from native_harness_api.ledger_http import LedgerHTTP
from native_harness_api.bridge_client import BridgeClient, HTTPTransport, NodeClient
from native_harness_api.contracts import Binding, MAX_REQUEST_BYTES, TASK_WAIT_MS, canonical, envelope
from native_harness_api.contracts import Identity as RequestIdentity
from native_harness_api.errors import ChannelError
from native_harness_api.facade import Service
from native_harness_api.ledger_events import MAX_TEXT_BYTES
from native_harness_api.native_trial_runtime import NativeTrialConfig
from native_harness_api.node import Journal, NodePolicy, Runner
from native_harness_api.openai_provider import OpenAIProvider, normalize_provider_request
from native_harness_api.public_sfe_adapter import DurableNativeAdapter, project_workbuddy_node_result
from native_harness_api.workbuddy_chat import MAX_WORKBUDDY_HTTP_BYTES, MAX_WORKBUDDY_REQUEST_BYTES
from native_harness_api.workbuddy_node_assets import AGENT_ADAPTER_ID
from public_harness_runtime_assets import AssetError
from tests.fakes.server import running


class NativeLedgerEventFormatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.binding = HarnessBinding(binding_id='binding', revision=1,
                                      model_alias='workbuddy-test', native_model='real-test-model')
        self.config = HarnessConfig(source_id='source', workspace_id='workspace', ledger_instance='ledger',
                                    node_id='node', executor_instance='executor',
                                    allowed_owners=(('tenant','principal'),), bindings=(self.binding,),
                                    accepting_new=True, execution_mode='workbuddy_local_trial')
        self.ledger = NativeLedger.initialize(Path(self.temp.name) / 'ledger.sqlite3', self.config,
                                              clock=lambda: 1000)
        self.scope = SourceScope('source','workspace')
        self.ledger.report_harness_heartbeat(self.scope,'node','executor',{
            'state':'available','binding_digests':[digest(self.binding.wire())]})

    def task_payload(self, operation):
        identity=Identity(source='source',tenant='tenant',principal='principal',operation=operation)
        message=Message(role='user',content='synthetic only')
        client=ClientRequest(model=self.binding.model_alias,messages=[message],stream=False,n=1)
        request=InvokeRequest(binding=self.binding,messages=[message],client_request=client)
        return HarnessCreate(schema_version='harness.invoke.v1',origin_key='h_'+digest(identity.model_dump()),
                              identity=identity,request_digest=digest(client.model_dump()),
                              ledger_instance='ledger',request=request).model_dump()

    def started_task(self, operation):
        task=self.ledger.create_harness_task(self.scope,self.task_payload(operation))
        claim=self.ledger.claim(self.scope,task['remote_task_id'],'node','executor')
        grant=self.ledger.start(self.scope,task['remote_task_id'],claim['claim_id'],'node','executor')
        return task['remote_task_id'],claim['claim_id'],grant['start_grant_id']

    def event(self, task, claim, grant, seq, kind, text, version=1):
        return self.ledger.report_harness_event(self.scope,task,'node','executor',{
            'claim_id':claim,'start_grant_id':grant,'event_seq':seq,'event_schema_version':version,
            'event':{'type':kind,'text':text}})

    def test_client_preview_is_durable_in_v2_and_v1_snapshots_keep_the_old_shape(self):
        task, claim, grant = self.started_task('tool-preview')
        payload = {'claim_id': claim, 'start_grant_id': grant, 'event_seq': 1, 'event_schema_version': 2,
                   'event': {'type': 'text_snapshot', 'text': 'public', 'client_visible': True}}
        self.ledger.report_harness_event(self.scope, task, 'node', 'executor', payload)
        page = self.ledger.harness_events(self.scope, task, format='v2')
        self.assertEqual(page['events'][-1]['data'], {'text': 'public', 'client_visible': True})
        legacy = self.ledger.harness_events(self.scope, task, format='v1')
        self.assertEqual(legacy['events'][-1]['data'], {'text': 'public'})

    def test_asset_rejection_releases_slot_with_original_grant_even_after_lost_ack(self):
        root = Path(self.temp.name)
        binding = Binding(**self.binding.wire())
        request, _ = normalize_provider_request({
            'model': binding.model_alias, 'messages': [{'role': 'user', 'content': 'fixture'}],
            'tools': [{'type': 'function', 'function': {'name': 'example'}}],
        }, workbuddy_chat=True, workbuddy_client_tools=True)
        identity = RequestIdentity('source', 'tenant', 'principal', 'asset-reject')
        task = self.ledger.create_harness_task(self.scope, envelope(identity, request, binding, 'ledger'))
        task_id = task['remote_task_id']
        profile = Mock(root=root, state='authenticated_confirmed')
        evidence = root / 'evidence'
        evidence.mkdir()
        policy = NodePolicy('source', 'ledger', frozenset({('tenant', 'principal')}),
                            (binding,), mode='workbuddy_local_trial')
        with running(LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')) as url:
            config = NativeTrialConfig(source='source', ledger_instance='ledger', bridge_url=url,
                                       binding=binding, owner=('tenant', 'principal'),
                                       assets_root=root / 'assets', profile_root=root, data_dir=root / 'control',
                                       workbuddy_node_adapter=AGENT_ADAPTER_ID)
            adapter = DurableNativeAdapter(evidence, binding=binding,
                                           resolve=lambda _: (config.invoke, project_workbuddy_node_result))
            node = NodeClient(url, 'node-secret-123456')
            bridge = BridgeClient(url, 'source-secret-123456', 'ledger')
            result = node.result

            def lose_ack(*args):
                result(*args)
                raise OSError('fixture ACK lost')

            tools = (None, None, Mock(return_value=profile))
            with patch('native_harness_api.native_trial_runtime._tools', return_value=tools), \
                 patch('public_harness_runtime_assets.verify_node_runtime_assets',
                       side_effect=AssetError('NODE_RUNTIME_TREE_MISMATCH')) as verify, \
                 patch('native_harness_api.workbuddy_node_session.WorkBuddyNodeOwnedSession') as engine:
                runner = Runner(node, Journal(root / 'journal'), adapter, policy=policy)
                with patch.object(node, 'result', side_effect=lose_ack):
                    self.assertEqual(runner.run_once()['code'], 'RESULT_UPLOAD_PENDING')
                original = runner.journal.get(task_id)
                self.assertFalse(original.get('acknowledged'))
                self.assertEqual(bridge.task(task_id)['result']['code'], 'PRE_PROMPT_ABORTED')
                recovered = Runner(node, Journal(root / 'journal'), adapter, policy=policy)
                self.assertEqual(recovered.run_once(allow_new=False), original['result'])
                current = recovered.journal.get(task_id)
                self.assertEqual(current['grant'], original['grant'])
                self.assertTrue(current['acknowledged'])
                verify.assert_called_once()
                engine.assert_not_called()
            profile.close.assert_called_once()
            profile.begin_node_execution.assert_not_called()
            self.assertFalse((root / 'workspace').exists())
            self.assertEqual(bridge.capabilities()['queue']['active_tasks'], 0)
            next_task = self.ledger.create_harness_task(self.scope, self.task_payload('following'))
            self.assertEqual(node.next_task().task_id, next_task['remote_task_id'])
        with adapter._connect() as db:
            row = db.execute('SELECT grant_id,first_failed_frame FROM protocol_diagnostics').fetchone()
        self.assertEqual(row, (original['grant']['start_grant_id'], canonical({
            'kind': 'asset_verification_failed', 'code': 'NODE_RUNTIME_TREE_MISMATCH',
        })))

    def test_agentserver_product_rejection_completes_original_grant_without_a_session(self):
        root = Path(self.temp.name)
        (root / 'workspace').mkdir()
        evidence_root = root / 'evidence'
        evidence_root.mkdir()
        binding = Binding(**self.binding.wire())
        task = self.ledger.create_harness_task(self.scope, self.task_payload('product-gate'))
        task_id = task['remote_task_id']
        policy = NodePolicy('source', 'ledger', frozenset({('tenant', 'principal')}),
                            (binding,), mode='workbuddy_local_trial')
        profile = Mock(root=root, state='authenticated_confirmed', expected_account_digest='a' * 64)
        profile.begin_node_execution.return_value = {'DISABLE_TELEMETRY': '1'}
        frame = {'kind': 'rpc_error', 'method': 'auth/status', 'rpc_error_code': -32002,
                 'rpc_error_detail': 'managed_product_auth_refresh_failed'}
        observation = {
            'fault': 'TURN_NOT_COMPLETED', 'launch_attempted': True, 'natural_exit_zero': True,
            'cleanup_confirmed': True,
            'cleanup': {key: True for key in ('host_exited', 'owned_job_empty', 'handles_closed',
                                               'cleanup_complete', 'io_threads_stopped')},
            'session': {'turn': None, 'prompt_intent_issued': False, 'session_new_intent_issued': False,
                        'session_id_observed': False, 'session_close_acknowledged': False,
                        'last_setup_step': 'auth/status', 'failure_code': 'rpc_error', 'first_failed_frame': frame},
        }
        with running(LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')) as url:
            config = NativeTrialConfig(source='source', ledger_instance='ledger', bridge_url=url,
                                       binding=binding, owner=('tenant', 'principal'),
                                       assets_root=root / 'assets', profile_root=root, data_dir=root / 'control',
                                       workbuddy_node_adapter=AGENT_ADAPTER_ID)
            adapter = DurableNativeAdapter(evidence_root, binding=binding,
                                           resolve=lambda _: (config.invoke, project_workbuddy_node_result))
            node = NodeClient(url, 'node-secret-123456')
            bridge = BridgeClient(url, 'source-secret-123456', 'ledger')
            runner = Runner(node, Journal(root / 'journal'), adapter, policy=policy)
            tools = (None, None, Mock(return_value=profile))
            assets = {'host_node': root / 'node.exe', 'product_version': '5.11.3'}
            with patch('native_harness_api.native_trial_runtime._tools', return_value=tools), \
                 patch('public_harness_runtime_assets.verify_node_runtime_assets', return_value=assets), \
                 patch('public_harness_runtime_assets.workbuddy_command', return_value=['fixture']), \
                 patch('native_harness_api.workbuddy_node_session.WorkBuddyNodeOwnedSession') as owned:
                owned.return_value.run.return_value = observation
                receipt = runner.run_once()
                self.assertEqual(owned.return_value.run.call_args.args[2]['NATIVE_HARNESS_REQUIRE_PRODUCT_READY'], '1')
                owned.return_value.run.assert_called_once()
            self.assertEqual(receipt['code'], 'PRE_PROMPT_ABORTED')
            self.assertEqual(receipt['outcome'], 'failed')
            saved = runner.journal.get(task_id)
            self.assertTrue(saved['acknowledged'])
            result = bridge.task(task_id)
            self.assertEqual(result['start_grant_id'], saved['grant']['start_grant_id'])
            self.assertEqual(result['result'], receipt)
            self.assertEqual(bridge.capabilities()['queue']['active_tasks'], 0)
            self.assertEqual(runner.run_once(allow_new=False), {'outcome': 'idle'})
        with adapter._connect() as db:
            recorded, = db.execute('SELECT first_failed_frame FROM protocol_diagnostics').fetchone()
        self.assertIn('"managed_product_auth_refresh_failed"', recorded)
        self.assertIn('"session_new_intent_issued":false', recorded)

    def test_old_v1_snapshot_replays_in_both_read_formats(self):
        task,claim,grant=self.started_task('legacy')
        self.event(task,claim,grant,1,'text_snapshot','old task')
        v1=self.ledger.harness_events(self.scope,task,after=0,limit=8)
        v2=self.ledger.harness_events(self.scope,task,after=0,limit=8,format='v2')
        self.assertEqual(v1['schema_version'],'native-events-v1')
        self.assertEqual(v2['schema_version'],'native-events-v2')
        self.assertEqual(v1['events'],v2['events'])
        self.assertEqual(v1['events'][-1]['data'],{'text':'old task'})

    def test_v2_delta_requires_v2_reads_and_preserves_cursor(self):
        task,claim,grant=self.started_task('delta')
        self.event(task,claim,grant,1,'text_delta','first ',version=2)
        self.event(task,claim,grant,2,'text_delta','feedback',version=2)
        full=self.ledger.harness_events(self.scope,task,after=0,limit=8,format='v2')
        deltas=[event for event in full['events'] if event['type']=='text_delta']
        self.assertEqual([event['data']['text'] for event in deltas],['first ','feedback'])
        resumed=self.ledger.harness_events(self.scope,task,after=deltas[0]['seq'],limit=8,format='v2')
        self.assertEqual(resumed['events'][0]['data'],{'text':'feedback'})
        with self.assertRaises(ChannelError) as caught:
            self.ledger.harness_events(self.scope,task,after=0,limit=8)
        self.assertEqual(caught.exception.code,'event_schema_upgrade_required')

    def test_v1_cannot_upload_delta(self):
        task,claim,grant=self.started_task('bad-v1')
        with self.assertRaises(ChannelError) as caught:
            self.event(task,claim,grant,1,'text_delta','x')
        self.assertEqual(caught.exception.code,'invalid_harness_event')

    def test_non_idle_status_cannot_claim_terminal_reason(self):
        task,claim,grant=self.started_task('bad-status')
        with self.assertRaises(ChannelError) as caught:
            self.ledger.report_harness_event(self.scope,task,'node','executor',{
                'claim_id':claim,'start_grant_id':grant,'event_seq':1,
                'event':{'type':'native_status','state':'running','stop_reason':'end_turn'}})
        self.assertEqual(caught.exception.code,'invalid_harness_event')

    def test_native_http_source_route_accepts_v2_format(self):
        task,claim,grant=self.started_task('http')
        self.event(task,claim,grant,1,'text_delta','via http',version=2)
        http=LedgerHTTP(self.ledger,'source-secret-123456','node-secret-123456')
        path=f'/bridge/v1/tasks/{task}/harness-events?after=0&limit=8&format=v2'
        self.assertTrue(http.accepts_query('GET',path))
        headers=HTTPMessage(); headers['Authorization']='Bearer source-secret-123456'
        status,page,_=http.handle('GET',path,headers,None)
        self.assertEqual(status,200)
        self.assertEqual(page['schema_version'],'native-events-v2')

    def test_workbuddy_chat_fits_request_budget_even_with_duplicated_wire_messages(self):
        history = [{'role': 'system', 'content': 'Example DSH instructions.'},
                   {'role': 'user', 'content': '测试记录' * 65000},
                   {'role': 'assistant', 'content': 'Prior response.'},
                   {'role': 'user', 'content': 'Please continue.'}]
        request, stream = normalize_provider_request({
            'model': self.binding.model_alias, 'messages': history, 'stream': True,
            'max_completion_tokens': 128000,
            'tools': [{'type': 'function', 'function': {'name': 'example', 'parameters': {'type': 'object'}}}],
        }, workbuddy_chat=True, workbuddy_client_tools=True)
        identity = RequestIdentity('source', 'tenant', 'principal', 'long-chat')
        payload = envelope(identity, request, Binding(**self.binding.wire()), 'ledger')
        self.assertTrue(stream)
        self.assertGreater(len(canonical(request).encode()), 750 * 1024)
        self.assertLess(len(canonical(request).encode()), MAX_WORKBUDDY_REQUEST_BYTES)
        self.assertGreater(len(canonical(payload).encode()), MAX_REQUEST_BYTES)
        http = LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')
        self.assertLess(len(canonical(payload).encode()), http.max_body_bytes)
        headers = HTTPMessage()
        headers['Authorization'] = 'Bearer source-secret-123456'
        status, task, _ = http.handle('POST', '/bridge/v1/tasks', headers, payload)
        self.assertEqual(status, 200)
        self.assertEqual(task['request']['client_request'], request)
        self.assertEqual(task['request_digest'], payload['request_digest'])
        _, replay, _ = http.handle('GET', '/bridge/v1/tasks/by-origin/' + identity.origin_key, headers, None)
        self.assertEqual(replay['remote_task_id'], task['remote_task_id'])

    def test_large_openai_request_crosses_http_and_is_readable_by_the_node(self):
        payload = {'model': self.binding.model_alias, 'max_completion_tokens': 128000,
                   'messages': [{'role': 'system', 'content': 'DSH instructions.'},
                                {'role': 'user', 'content': '文档😀' * 78000},
                                {'role': 'assistant', 'content': 'Previous reply.'},
                                {'role': 'user', 'content': 'Continue.'}]}
        self.assertGreater(len(canonical(payload).encode()), MAX_REQUEST_BYTES)
        expected, _ = normalize_provider_request(payload, workbuddy_chat=True)
        with running(LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')) as ledger_url:
            binding = Binding(**self.binding.wire())
            bridge = BridgeClient(ledger_url, 'source-secret-123456', 'ledger')
            service = Service('source', bridge, {binding.model_alias: binding}, True, ('tenant', 'principal'))
            token = 'fixture-provider-token'
            app = OpenAIProvider({token: service}, mode='workbuddy_local_trial',
                                 wait_seconds=0, workbuddy_chat=True)
            self.assertEqual(app.max_body_bytes, MAX_WORKBUDDY_HTTP_BYTES)
            with running(app) as provider_url:
                client = HTTPTransport(provider_url, token)
                with self.assertRaises(ChannelError) as accepted:
                    client.request('POST', '/v1/chat/completions', payload,
                                   extra_headers={'Idempotency-Key': 'fixture-large'})
            self.assertEqual(accepted.exception.code, 'TASK_WAIT_TIMEOUT')
            self.assertIs(accepted.exception.accepted, True)
            offer = NodeClient(ledger_url, 'node-secret-123456').next_task()
            self.assertEqual(offer.task['request']['client_request'], expected)
            self.assertEqual(bridge.lookup(offer.task['origin_key'])['remote_task_id'], offer.task_id)

    def test_oversized_normalized_request_is_rejected_before_creating_task(self):
        identity = RequestIdentity('source', 'tenant', 'principal', 'oversized-chat')
        request = {'model': self.binding.model_alias, 'stream': False, 'n': 1,
                   'messages': [{'role': 'user', 'content': 'x'}]}
        request['messages'][0]['content'] += 'x' * (
            MAX_WORKBUDDY_REQUEST_BYTES - len(canonical(request).encode())
        )
        exact = envelope(RequestIdentity('source', 'tenant', 'principal', 'exact-boundary'),
                         request, Binding(**self.binding.wire()), 'ledger')
        accepted = self.ledger.create_harness_task(self.scope, exact)
        self.assertEqual(accepted['request_digest'], exact['request_digest'])
        request['messages'][0]['content'] += 'x'
        payload = envelope(identity, request, Binding(**self.binding.wire()), 'ledger')
        with self.assertRaises(ChannelError) as error:
            self.ledger.create_harness_task(self.scope, payload)
        self.assertEqual((error.exception.status, error.exception.code, error.exception.accepted),
                         (413, 'BODY_TOO_LARGE', False))
        with self.assertRaises(ChannelError) as not_found:
            self.ledger.get_task_by_origin(self.scope, identity.origin_key)
        self.assertEqual(not_found.exception.status, 404)

    def test_waiting_node_wakes_after_committed_task(self):
        http = LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')
        node = HTTPMessage()
        node['Authorization'] = 'Bearer node-secret-123456'
        source = HTTPMessage()
        source['Authorization'] = 'Bearer source-secret-123456'
        _, receipt, _ = http.handle('POST', '/bridge/node/v1/harness-heartbeat', node,
                                    {'state': 'available', 'binding_digests': [digest(self.binding.wire())]})
        self.assertEqual(receipt['native_task_wait_ms'], TASK_WAIT_MS)
        node['X-Native-Task-Wait-Ms'] = str(TASK_WAIT_MS)
        path = '/bridge/node/v1/tasks/next'
        entered = Event()
        original = http._task_ready.wait

        def observing_wait(timeout):
            entered.set()
            return original(timeout)

        with patch.object(http._task_ready, 'wait', side_effect=observing_wait), ThreadPoolExecutor(1) as pool:
            future = pool.submit(http.handle, 'GET', path, node, None)
            self.assertTrue(entered.wait(1))
            _, task, _ = http.handle('POST', '/bridge/v1/tasks', source, self.task_payload('wake-fixture'))
            self.assertEqual(future.result(1)[:2], (200, {'task_id': task['remote_task_id']}))

    def test_legacy_and_invalid_wait_headers(self):
        http = LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')
        node = HTTPMessage()
        node['Authorization'] = 'Bearer node-secret-123456'
        path = '/bridge/node/v1/tasks/next'
        with patch.object(http._task_ready, 'wait') as wait:
            self.assertEqual(http.handle('GET', path, node, None)[:2], (200, {'task_id': None}))
            node['X-Native-Task-Wait-Ms'] = str(TASK_WAIT_MS + 1)
            with self.assertRaises(ChannelError) as caught:
                http.handle('GET', path, node, None)
            self.assertEqual(caught.exception.status, 400)
        wait.assert_not_called()

    def test_cumulative_delta_text_limit_recovers_legacy_projection(self):
        task,claim,grant=self.started_task('text-limit')
        self.event(task,claim,grant,1,'text_snapshot','a'*(MAX_TEXT_BYTES-1),version=1)
        with self.ledger._transaction() as con:
            con.execute('UPDATE harness_event_state SET text_bytes=NULL WHERE task_id=?',(task,))
        self.event(task,claim,grant,2,'text_delta','b',version=2)
        with self.assertRaises(ChannelError) as caught:
            self.event(task,claim,grant,3,'text_delta','c',version=2)
        self.assertEqual(caught.exception.code,'harness_text_limit')
        self.event(task,claim,grant,3,'text_snapshot','replacement',version=2)
        with self.ledger._connection() as con:
            state=con.execute('SELECT text_bytes,next_node_seq FROM harness_event_state WHERE task_id=?',(task,)).fetchone()
        self.assertEqual(tuple(state),(len('replacement'),4))

    def test_additive_text_state_migration_preserves_old_events(self):
        task,claim,grant=self.started_task('column-migration')
        self.event(task,claim,grant,1,'text_snapshot','preserved')
        old_page=self.ledger.harness_events(self.scope,task,after=0,limit=8,format='v2')
        with self.ledger._connection() as con, con:
            con.execute('ALTER TABLE harness_event_state DROP COLUMN text_bytes')
        migrated=NativeLedger(self.ledger.path,self.config,clock=lambda:1000)
        new_page=migrated.harness_events(self.scope,task,after=0,limit=8,format='v2')
        self.assertEqual(new_page,old_page)
        migrated.report_harness_event(self.scope,task,'node','executor',{
            'claim_id':claim,'start_grant_id':grant,'event_seq':2,'event_schema_version':2,
            'event':{'type':'text_delta','text':' still'}})
        with migrated._connection() as con:
            state=con.execute('SELECT text_bytes FROM harness_event_state WHERE task_id=?',(task,)).fetchone()
        self.assertEqual(state['text_bytes'],len('preserved still'))


if __name__ == '__main__':
    unittest.main()
