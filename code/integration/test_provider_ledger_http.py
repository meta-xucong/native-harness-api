"""Native Ledger/Provider sockets and durable FakeHarness, never vendor execution."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from native_harness_api.adapters import FakeHarness
from native_harness_api.bridge_client import BridgeClient, NodeClient
from native_harness_api.contracts import Binding, digest
from native_harness_api.facade import Service
from native_harness_api.ledger_contract import HarnessConfig, HarnessBinding
from native_harness_api.ledger_http import LedgerHTTP
from native_harness_api.ledger_store import NativeLedger
from native_harness_api.node import Journal, NodePolicy, Runner
from native_harness_api.openai_provider import OpenAIProvider
from native_harness_api.public_sfe_adapter import PublicSfeAdapter
from native_harness_api.runtime import node_tick
from test_native_ledger_http import http_server
from test_public_sfe_adapter import success


class OpenAIProviderLedgerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.binding = Binding('fixture-binding', 1, 'synthetic-basic', 'fake-model')
        owner = ('fixture-tenant', 'fixture-principal')
        cfg = HarnessConfig(source_id='fixture-source', workspace_id='fixture-workspace',
            ledger_instance='fixture-ledger', node_id='fixture-node', executor_instance='fixture-executor',
            allowed_owners=(owner,), bindings=(HarnessBinding(**self.binding.wire()),), accepting_new=True)
        self.store = NativeLedger.initialize(root / 'ledger.sqlite', cfg)
        app = LedgerHTTP(self.store, 'fixture-bridge-source-token', 'fixture-bridge-node-token')
        url = self.stack.enter_context(http_server(app))
        self.bridge = BridgeClient(url, 'fixture-bridge-source-token', 'fixture-ledger')
        self.service = Service('fixture-source', self.bridge, {self.binding.model_alias: self.binding}, True, owner)
        self.token = 'fixture-native-provider-token'
        self.provider = OpenAIProvider({self.token:self.service}, mode='p1b_integration', wait_seconds=3, poll_seconds=.01)
        self.url = self.stack.enter_context(http_server(self.provider))
        self.fake = FakeHarness(root/'fake-native')
        self.runner = Runner(NodeClient(url, 'fixture-bridge-node-token'), Journal(root/'journal'), self.fake,
            policy=NodePolicy('fixture-source','fixture-ledger',frozenset({owner}),(self.binding,)))
        node_tick(self.runner)

    @contextmanager
    def pumping(self):
        stop, faults = threading.Event(), []
        def run():
            try:
                while not stop.wait(.01):
                    node_tick(self.runner)
            except Exception as exc:
                faults.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(faults, [])

    def connection(self):
        target = urlsplit(self.url)
        return HTTPConnection(target.hostname, target.port, timeout=6)

    def send(self, key=None, *, stream=False):
        conn = self.connection()
        headers = {'Authorization':'Bearer '+self.token, 'Content-Type':'application/json'}
        if key is not None:
            headers['Idempotency-Key'] = key
        body = {'model':'synthetic-basic', 'messages':[{'role':'user','content':'same prompt'}], 'stream':stream}
        if stream:
            body['stream_options'] = {'include_usage':True}
        conn.request('POST', '/v1/chat/completions', json.dumps(body), headers)
        return conn, conn.getresponse()

    def read(self, key=None, *, stream=False):
        conn, response = self.send(key, stream=stream)
        try:
            data = response.read().decode()
            return response.status, data if stream else json.loads(data)
        finally:
            response.close()
            conn.close()

    def test_fifth_event_lost_before_ledger_keeps_the_original_execution(self):
        self._check_fifth_event_timeout(committed_before_loss=False)

    def test_fifth_event_lost_ack_keeps_the_original_ledger_event(self):
        self._check_fifth_event_timeout(committed_before_loss=True)

    def _check_fifth_event_timeout(self, *, committed_before_loss):
        self.provider.wait_seconds = 6
        client = self.runner.client
        transport = client.http.opener.open
        send_event = client.event
        events = [{'type': 'native_status', 'state': 'running'},
                  *({'type': 'text_delta', 'text': piece} for piece in ('a', 'n', 's', 'wer')),
                  {'type': 'native_status', 'state': 'idle', 'stop_reason': 'end_turn'}]
        receipts = [threading.Event() for _ in events]
        native_calls, event_attempts, fifth_requests = [], [], []

        def lose_ack(request, **kwargs):
            if request.selector.endswith('/harness-event'):
                seq = json.loads(request.data)['event_seq']
                event_attempts.append(seq)
                if seq == 5:
                    fifth_requests.append((request.selector, request.data, kwargs['timeout']))
                    if len(fifth_requests) == 1:
                        if committed_before_loss:
                            with transport(request, **kwargs) as response:
                                self.assertEqual(response.status, 200)
                                response.read()
                        raise TimeoutError('fixture event ACK timed out')
            return transport(request, **kwargs)

        def acknowledge(task_id, claim_id, grant_id, seq, event):
            result = send_event(task_id, claim_id, grant_id, seq, event)
            receipts[seq-1].set()
            return result

        def invoke(**options):
            native_calls.append(1)
            for seq, event in enumerate(events):
                if not options['on_event'](event) or not receipts[seq].wait(1.5):
                    return {'fault': 'SYNTHETIC_EVENT_DELIVERY_STOP'}
            return success()

        self.runner.adapter = PublicSfeAdapter(self.fake.root, binding=self.binding, invoke=invoke)
        with (patch.object(client.http.opener, 'open', side_effect=lose_ack),
              patch.object(client, 'event', side_effect=acknowledge), self.pumping()):
            status, reply = self.read('ack-timeout', stream=True)

        self.assertEqual(status, 200)
        self.assertTrue(reply.endswith('data: [DONE]\n\n'), reply)
        chunks = [json.loads(line[6:]) for line in reply.splitlines() if line.startswith('data: {')]
        self.assertEqual(''.join(choice['delta'].get('content', '')
                                 for chunk in chunks for choice in chunk['choices']), 'answer')
        self.assertEqual(event_attempts, [1, 2, 3, 4, 5, 5, 6])
        self.assertEqual(fifth_requests[0], fifth_requests[1])
        self.assertEqual(fifth_requests[0][2], 5)
        self.assertEqual(native_calls, [1])
        finished, = self.runner.journal.records()
        self.assertTrue(finished['acknowledged'])
        self.assertEqual(finished['outcome'], 'succeeded')
        with closing(sqlite3.connect(self.store.path.as_uri() + '?mode=ro', uri=True)) as db:
            saved = db.execute('SELECT producer_seq FROM harness_events WHERE task_id=? AND producer_seq IS NOT NULL '
                               'ORDER BY seq', (finished['task_id'],)).fetchall()
        self.assertEqual(saved, [(seq,) for seq in range(1, 7)])

    def test_concurrent_observers_leave_node_store_capacity(self):
        entered, release = threading.Event(), threading.Event()
        original = self.store.get_task_by_origin
        def held_lookup(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("lookup was not released")
            return original(*args)
        self.store.get_task_by_origin = held_lookup
        heartbeat_started = threading.Event()
        heartbeat = self.runner.client.heartbeat
        def observed_heartbeat(*args):
            heartbeat_started.set()
            return heartbeat(*args)
        self.runner.client.heartbeat = observed_heartbeat
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(self.read, 'concurrent')
            try:
                self.assertTrue(entered.wait(5))
                with self.pumping():
                    self.assertTrue(heartbeat_started.wait(5))
                    others = [pool.submit(self.read, 'concurrent') for _ in range(3)]
                    for future in others:
                        status, body = future.result(timeout=3)
                        self.assertEqual(status, 409)
                        self.assertEqual(body['error']['code'], 'PROVIDER_BUSY')
                    release.set()
                    self.assertEqual(first.result(timeout=5)[0], 200)
            finally:
                release.set()
        self.assertEqual(self.fake.start_count, 1)
        self.assertEqual(self.read('concurrent')[0], 200)
        self.assertEqual(self.fake.start_count, 1)

    def test_occupied_slot_is_a_conflict_while_busy_or_available(self):
        release = threading.Event()
        stream = self.provider._stream

        def paused_observation(*args):
            frames = stream(*args)
            yield next(frames)
            if not release.wait(5):
                raise AssertionError('original observation was not released')
            yield from frames

        with patch.object(self.provider, '_stream', paused_observation):
            connection, response = self.send('occupied', stream=True)
            try:
                self.assertEqual(response.status, 200)
                self.assertIn(b'"role":"assistant"', response.readline())
                for state in ('busy', 'available'):
                    with self.subTest(state=state):
                        self.runner.client.heartbeat(state, [digest(self.binding.wire())])
                        status, body = self.read('rejected-' + state)
                        self.assertEqual(status, 409)
                        self.assertEqual(body['error']['code'], 'PROVIDER_BUSY')
                self.assertEqual(self.fake.start_count, 0)
                with self.pumping():
                    release.set()
                    self.assertTrue(response.read().endswith(b'data: [DONE]\n\n'))
                self.assertEqual(self.fake.start_count, 1)
                with self.pumping():
                    self.assertEqual(self.read('next')[0], 200)
                self.assertEqual(self.fake.start_count, 2)
            finally:
                release.set()
                response.close()
                connection.close()

    def test_bearer_without_private_headers_executes(self):
        with self.pumping():
            status, body = self.read('simple')
        self.assertEqual(status, 200)
        self.assertEqual(body['choices'][0]['message']['content'], 'Synthetic FakeHarness result')
        self.assertNotIn('usage', body)
        self.assertEqual(self.fake.start_count, 1)

    def test_direct_key_replays_with_binding_removed_and_admission_closed(self):
        with self.pumping():
            first = self.read('stable')
        self.provider.services[self.token] = replace(self.service, bindings={}, accepting_new=False)
        self.store.harness = replace(self.store.harness, accepting_new=False)
        self.assertEqual(self.read('stable'), first)
        self.assertEqual(self.fake.start_count, 1)
        status, body = self.read('different')
        self.assertEqual(status, 503)
        self.assertEqual(body['error']['code'], 'NEW_ADMISSION_DISABLED')

    def test_without_key_same_body_executes_twice(self):
        with self.pumping():
            first = self.read()
            second = self.read()
        self.assertEqual((first[0],second[0]), (200,200))
        self.assertNotEqual(first[1]['id'],second[1]['id'])
        self.assertEqual(self.fake.start_count, 2)

    def test_sse_done_and_unknown_usage_omitted(self):
        with self.pumping():
            status, wire = self.read('stream', stream=True)
        self.assertEqual(status,200)
        self.assertTrue(wire.endswith('data: [DONE]\n\n'))
        chunks = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith('data: ') and line != 'data: [DONE]']
        self.assertTrue(all('usage' not in chunk and 'error' not in chunk for chunk in chunks))
        self.assertEqual(''.join(c['choices'][0]['delta'].get('content','') for c in chunks), 'Synthetic FakeHarness result')
        self.assertEqual(chunks[-1]['choices'][0]['finish_reason'], 'stop')
        # Observation mode does not change execution identity.
        self.assertEqual(self.read('stream')[0],200)
        self.assertEqual(self.fake.start_count,1)

    def test_disconnect_only_stops_observation_then_same_key_reads_original(self):
        original_stream = self.provider._stream
        observation_closed = threading.Event()

        def observed_stream(*args):
            try:
                yield from original_stream(*args)
            finally:
                observation_closed.set()

        with patch.object(self.provider, '_stream', observed_stream):
            conn, response = self.send('disconnect', stream=True)
            try:
                self.assertEqual(response.status, 200)
                self.assertIn(b'"role":"assistant"', response.readline())
            finally:
                response.close()
                conn.close()
            self.assertEqual(self.fake.start_count, 0)
            self.assertEqual(node_tick(self.runner)['outcome'], 'succeeded')
            self.assertTrue(observation_closed.wait(5))
        self.assertEqual(self.read('disconnect')[0],200)
        self.assertEqual(node_tick(self.runner),{'outcome':'idle'})
        self.assertEqual(self.fake.start_count,1)

    def test_unknown_liveness_keeps_slot_quarantined(self):
        self.fake.mode = 'unknown_liveness'
        with self.pumping():
            self.assertEqual(self.read('uncertain')[0],200)
        self.assertEqual(node_tick(self.runner)['code'],'SLOT_QUARANTINED')
        self.provider.wait_seconds = 0
        self.assertNotEqual(self.read('another')[0],200)
        self.assertEqual(node_tick(self.runner)['code'],'SLOT_QUARANTINED')
        self.assertEqual(self.fake.start_count,1)


if __name__ == '__main__':
    unittest.main()
