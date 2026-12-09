"""Native ledger event-format compatibility; all tasks are temporary fixtures."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message as HTTPMessage
from pathlib import Path
from threading import Event
from unittest.mock import patch

from native_harness_api.ledger_contract import (
    ClientRequest, HarnessBinding, HarnessConfig, HarnessCreate, Identity, InvokeRequest,
    Message, SourceScope, digest,
)
from native_harness_api.ledger_store import NativeLedger
from native_harness_api.ledger_http import LedgerHTTP
from native_harness_api.contracts import Binding, MAX_REQUEST_BYTES, TASK_WAIT_MS, canonical, envelope
from native_harness_api.contracts import Identity as RequestIdentity
from native_harness_api.errors import ChannelError
from native_harness_api.ledger_events import MAX_TEXT_BYTES
from native_harness_api.openai_provider import normalize_provider_request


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
                   {'role': 'user', 'content': '测试记录' * 3200},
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
        self.assertLess(len(canonical(request).encode()), MAX_REQUEST_BYTES)
        self.assertGreater(len(canonical(payload).encode()), MAX_REQUEST_BYTES)
        http = LedgerHTTP(self.ledger, 'source-secret-123456', 'node-secret-123456')
        headers = HTTPMessage()
        headers['Authorization'] = 'Bearer source-secret-123456'
        status, task, _ = http.handle('POST', '/bridge/v1/tasks', headers, payload)
        self.assertEqual(status, 200)
        self.assertEqual(task['request']['client_request'], request)
        self.assertEqual(task['request_digest'], payload['request_digest'])
        _, replay, _ = http.handle('GET', '/bridge/v1/tasks/by-origin/' + identity.origin_key, headers, None)
        self.assertEqual(replay['remote_task_id'], task['remote_task_id'])

    def test_oversized_normalized_request_is_rejected_before_creating_task(self):
        identity = RequestIdentity('source', 'tenant', 'principal', 'oversized-chat')
        request = {'model': self.binding.model_alias, 'stream': False, 'n': 1,
                   'messages': [{'role': 'user', 'content': '测试' * 12000}]}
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
