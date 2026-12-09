from pathlib import Path
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener
import json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from native_harness_api.http_server import make_server
from workbuddy_auth_console import WorkBuddyAuthConsole


class WorkBuddyAuthConsoleTests(unittest.TestCase):
    def setUp(self):
        self.token = 'test-loopback-credential'
        self.controller = SimpleNamespace(node=Mock(), ui_token=self.token, state='error', fatal_cleanup=False)
        self.vendor_state = 'signed_in'
        self.allow_read = Event()
        self.reads = []

        def read(kind, cancel):
            self.reads.append(kind)
            if not self.allow_read.wait(2):
                return {'status': 'unavailable'}
            if self.vendor_state == 'disconnected':
                return {'status': 'unavailable'}
            return {'status': self.vendor_state, 'observed_at': time.time()}

        app = SimpleNamespace(handle=lambda *_: (200, {'node_state': self.controller.state}, {}))

        def read_profile(target, cancel, *, profile_access):
            with profile_access() as allowed:
                if not allowed:
                    return {'status': 'unavailable', 'reason': 'PROBE_DEFERRED'}
                return read('profile', cancel)

        with patch('workbuddy_auth_console.bound_target', return_value=SimpleNamespace(recipe={'account_fingerprint': 'fake'})):
            self.console = WorkBuddyAuthConsole(app, self.controller, Path('fixture'),
                resident_reader=lambda wire, fingerprint, cancel: read(wire[0], cancel),
                profile_reader=read_profile)
        self.server = make_server(self.console)
        self.http = Thread(target=self.server.serve_forever, daemon=True)
        self.http.start()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.allow_read.set()
        self.console.close()
        self.server.shutdown()
        self.server.server_close()
        self.http.join()

    def get(self, route='/api/workbuddy-auth', *, auth=True):
        address = 'http://127.0.0.1:' + str(self.server.server_port) + route
        headers = {'Authorization': 'Bearer ' + self.token} if auth else {}
        with build_opener(ProxyHandler({})).open(Request(address, headers=headers), timeout=2) as result:
            return json.load(result)

    def sample(self, expected):
        end = time.monotonic() + 2
        while time.monotonic() < end:
            value = self.get()
            if value['status'] == expected and self.console.worker is None:
                return value
            time.sleep(.01)
        self.fail('Missing WorkBuddy observation ' + expected)

    def test_cold_query_single_flight_and_reconnect(self):
        with self.assertRaises(HTTPError) as caught:
            self.get(auth=False)
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.get('/api/nodes'), {'node_state': 'error'})
        self.assertEqual(self.get()['status'], 'checking')
        self.assertEqual(self.get('/api/workbuddy-auth/refresh')['status'], 'checking')
        self.allow_read.set()
        online = self.sample('signed_in')
        self.assertEqual(self.reads, ['profile'])
        self.assertEqual(online['last_verified_at'], online['observed_at'])
        self.assertGreater(online['expires_at'], online['observed_at'])
        self.vendor_state = 'disconnected'
        self.get('/api/workbuddy-auth/refresh')
        disconnected = self.sample('unavailable')
        self.assertEqual(disconnected['last_verified_at'], online['observed_at'])
        self.assertNotIn('observed_at', disconnected)
        self.vendor_state = 'signed_out'
        self.get('/api/workbuddy-auth/refresh')
        recovered = self.sample('signed_out')
        self.assertGreaterEqual(recovered['observed_at'], online['observed_at'])
        self.assertEqual(self.get('/api/nodes'), {'node_state': 'error'})

    def test_resident_replacement_discards_old_result_without_opening_profile(self):
        self.controller.state = 'working'
        old = object()
        resident = SimpleNamespace(ready=True, blocked=False, host=old, token_file=Path('fixture/token'),
                                   relay_command='old-owner', relay_env={})
        self.controller.node.node.runner.return_value = SimpleNamespace(resident=resident, close=lambda: None)
        runner = self.controller.node.runner()
        self.assertEqual(self.get()['status'], 'checking')
        resident.host = object()
        resident.relay_command = 'new-owner'
        self.vendor_state = 'different_account'
        self.allow_read.set()
        observed = self.sample('different_account')
        self.assertEqual(self.reads, ['old-owner', 'new-owner'])
        self.assertEqual(observed['observed_at'], observed['last_verified_at'])
        resident.ready = False
        self.assertEqual(self.get()['status'], 'unavailable')
        runner.close()
        self.assertEqual(self.reads, ['old-owner', 'new-owner'])

    def attach_per_task(self, start):
        self.controller.state = 'ready'
        self.controller.node.node.runner.return_value = SimpleNamespace(resident=None,
            adapter=SimpleNamespace(start=start), close=lambda: None)
        runner = self.controller.node.runner()
        self.addCleanup(runner.close)
        return runner

    def test_per_task_node_queries_while_ready_and_keeps_fresh_read_while_busy(self):
        self.attach_per_task(lambda: None)
        self.allow_read.set()
        observed = self.sample('signed_in')
        self.assertEqual(self.reads, ['profile'])
        self.controller.state = 'working'
        fresh = self.get('/api/workbuddy-auth/refresh')
        self.assertEqual(fresh['observed_at'], observed['observed_at'])
        self.assertEqual(fresh['status'], 'signed_in')
        self.assertEqual(self.reads, ['profile'])
        with self.console.lock:
            self.console.observation['expires_at'] = 0
        self.assertEqual(self.get()['status'], 'unavailable')
        self.controller.state = 'ready'
        self.vendor_state = 'signed_out'
        self.get('/api/workbuddy-auth/refresh')
        self.sample('signed_out')
        self.assertEqual(self.reads, ['profile', 'profile'])

    def test_queued_task_cancels_probe_and_waits_for_profile_release(self):
        entered, cancelled, release, task_started = (Event() for _ in range(4))
        self.addCleanup(release.set)

        def reader(_target, cancellation, *, profile_access):
            with profile_access() as allowed:
                if not allowed:
                    return {'status': 'unavailable', 'reason': 'PROBE_DEFERRED'}
                entered.set()
                if cancellation.wait(2):
                    cancelled.set()
                    release.wait(2)
                return {'status': 'signed_out', 'observed_at': time.time()}

        runner = self.attach_per_task(task_started.set)
        self.console.read_profile = reader
        self.assertEqual(self.get()['status'], 'checking')
        self.assertTrue(entered.wait(1))
        self.controller.state = 'working'
        task = Thread(target=runner.adapter.start, daemon=True)
        task.start()
        try:
            self.assertTrue(cancelled.wait(1))
            self.assertFalse(task_started.is_set())
        finally:
            release.set()
            task.join(2)
        self.assertTrue(task_started.is_set())
        unavailable = self.sample('unavailable')
        self.assertNotIn('last_verified_at', unavailable)

    def test_task_runs_while_probe_is_still_reading_assets(self):
        scan_started, finish_scan, native_read, task_started = (Event() for _ in range(4))

        def reader(_target, _cancellation, *, profile_access):
            scan_started.set()
            if finish_scan.wait(2):
                with profile_access() as allowed:
                    if allowed:
                        native_read.set()
            return {'status': 'unavailable', 'reason': 'PROBE_DEFERRED'}

        runner = self.attach_per_task(task_started.set)
        self.console.read_profile = reader
        self.assertEqual(self.get()['status'], 'checking')
        self.assertTrue(scan_started.wait(1))
        self.controller.state = 'working'
        task = Thread(target=runner.adapter.start, daemon=True)
        task.start()
        try:
            self.assertTrue(task_started.wait(1))
        finally:
            finish_scan.set()
            task.join(2)
        self.sample('unavailable')
        self.assertFalse(native_read.is_set())
