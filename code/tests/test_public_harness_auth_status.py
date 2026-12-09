from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from native_harness_api.public_sfe_session import account_identity_digest
from public_harness_auth_status import AuthStatusProtocol, PIPE_ADAPTER_ID, bound_target
from test_public_sfe_session import identity, initialize, response, unpack, wire


SIGNED_OUT = {'state': 'unauthenticated', 'mode': None, 'account': None}


class AuthStatusTests(unittest.TestCase):
    def begin(self, account_value):
        peer = AuthStatusProtocol(deadline=100, clock=lambda: 0,
                                  expected_account_digest=account_identity_digest(identity()['account']))
        initialized, read = unpack(response(peer, unpack(peer.start())[0], initialize()))
        self.assertEqual([initialized['method'], read['method']], ['initialized', 'account/read'])
        request, = unpack(response(peer, read, account_value))
        self.assertEqual(request['method'], 'auth/status')
        return peer, request

    def test_checks_both_official_observations_without_creating_session(self):
        other = identity()
        other['account']['id'] = 'synthetic-other-account'
        for value, credentials, expected in (
            (identity(), True, 'signed_in'),
            (other, True, 'different_account'),
            (SIGNED_OUT, False, 'signed_out'),
            (identity(), False, 'inconsistent'),
            (SIGNED_OUT, True, 'inconsistent'),
        ):
            with self.subTest(expected=expected, credentials=credentials):
                peer, request = self.begin(value)
                self.assertEqual(unpack(response(peer, request, {'authenticated': credentials})), [])
                self.assertTrue(peer.ready)
                self.assertEqual(peer.status, expected)
                self.assertIsNotNone(peer.observed_at)
                self.assertFalse(peer.evidence()['session_new_intent_issued'])
                self.assertFalse(peer.evidence()['prompt_intent_issued'])

    def test_product_update_does_not_gate_status_and_account_change_invalidates_it(self):
        peer, request = self.begin(identity())
        for method, value in (('product/updated', {}), ('account/updated', identity())):
            self.assertEqual(unpack(peer.receive(wire(dict(jsonrpc='2.0', method=method, params=value)))), [])
            self.assertIsNone(peer.failure_code)
        self.assertEqual(unpack(peer.receive(wire(dict(jsonrpc='2.0', method='account/updated', params=SIGNED_OUT)))), [])
        response(peer, request, {'authenticated': True})
        self.assertFalse(peer.ready)
        self.assertEqual(peer.failure_code, 'evidence_changed')
        self.assertEqual(peer.account_change, ['signed_in', 'signed_out'])
        self.assertIsNone(peer.status)

    def test_rejects_invalid_auth_status(self):
        peer, request = self.begin(identity())
        response(peer, request, {'authenticated': 1})
        self.assertFalse(peer.ready)
        self.assertIsNone(peer.observed_at)

    def test_selects_agentserver_for_the_same_profile_without_mixing_accounts(self):
        agent_id = 'workbuddy.public-node.agentserver.v1'

        def target(adapter, root, fingerprint='bound-account'):
            return SimpleNamespace(assets_root=root, recipe={'adapter_id': adapter, 'profile_path': r'D:\fixture',
                                                              'account_fingerprint': fingerprint})

        original = target(PIPE_ADAPTER_ID, 'original assets')
        metered = target(agent_id, 'new assets')
        unrelated = target(agent_id, 'new assets', 'other account')
        with patch('public_harness_auth_status.AGENT_ADAPTER_ID', agent_id), \
                patch('public_harness_auth_status.SUPPORTED_ADAPTERS', {PIPE_ADAPTER_ID, agent_id}), \
                patch.object(Path, 'read_bytes', return_value=b'{"schema_version":2,"targets":[]}'), \
                patch('public_harness_auth_status.parse_targets') as parse:
            parse.return_value = [original]
            self.assertIs(bound_target(Path('fixture.json')), original)
            parse.return_value = [original, metered]
            self.assertIs(bound_target(Path('fixture.json')), metered)
            parse.return_value = [original, unrelated]
            self.assertIsNone(bound_target(Path('fixture.json')))
