"""Boundary tests for a proposal-only WorkBuddy MCP server."""

from email.message import Message
import unittest

from native_harness_api.errors import ChannelError
from native_harness_api.beta15_reducer import REQUEST_ID, SUBAGENT
from native_harness_api.public_sfe_adapter import PENDING, project_result
from native_harness_api.public_sfe_session import (TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS,
                                                   PublicSfeSession, account_identity_digest)
from native_harness_api.workbuddy_mcp_handoff import MCPHandoff
from native_harness_api.workbuddy_tool_contract import PARENT_FIELD, TOOLS_FIELD
from test_public_sfe_session import boot, catalog, event, identity, response, terminal, unpack, wire


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.contract = {'required': False, 'tools': [{'name': 'fixture', 'description': '',
                                                           'inputSchema': {'type': 'object'}}]}
        self.request = {TOOLS_FIELD: self.contract}
        self.handoff = MCPHandoff(self.request, self.contract)
        self.handoff.host = '127.0.0.1:12345'
        self.headers = Message()
        self.headers['Host'] = self.handoff.host
        self.headers['Authorization'] = 'Bearer ' + self.handoff.token

    def request_mcp(self, method, params=None):
        return self.handoff.handle('POST', '/mcp', self.headers, {'jsonrpc': '2.0', 'id': 1,
                                                                 'method': method, 'params': params or {}})[1]['result']

    def call(self, number):
        return self.request_mcp('tools/call', {'name': 'fixture', 'arguments': {'a': number}})

    def test_catalog_and_prompt_gate_the_proposal(self):
        self.assertTrue(self.call(2)['isError'])
        self.assertEqual(self.request_mcp('tools/list')['tools'], self.contract['tools'])
        self.assertTrue(self.call(2)['isError'])
        self.handoff.arm()
        self.assertFalse(self.call(2)['isError'])
        self.assertEqual(self.call(2), self.call(2.0))
        self.assertEqual(self.handoff.seal(), ({'name': 'fixture', 'arguments': {'a': 2}}, False, True))
        self.assertTrue(self.call(2)['isError'])

    def test_second_distinct_proposal_is_a_conflict(self):
        self.request_mcp('tools/list')
        self.handoff.arm()
        self.assertFalse(self.call(2)['isError'])
        self.assertTrue(self.call(3)['isError'])
        self.assertTrue(self.handoff.seal()[1])

    def test_already_answered_tool_is_not_proposed_again(self):
        self.request[PARENT_FIELD] = {'id': 'call_native_task_' + '1' * 32,
                                      'call': {'name': 'fixture', 'arguments': {'a': 2}}}
        self.request_mcp('tools/list')
        self.handoff.arm()
        self.assertTrue(self.call(2.0)['isError'])
        self.assertIsNone(self.handoff.seal()[0])

    def test_direct_advertisement_is_limited_to_a_small_single_tool_on_agentserver(self):
        self.assertNotIn('_meta', self.handoff.servers()[0])
        self.assertEqual(self.handoff.servers(agentserver=True)[0]['_meta'], {'defer_loading': False})
        self.request[PARENT_FIELD] = {'id': 'call_native_task_' + '1' * 32,
                                      'call': {'name': 'fixture', 'arguments': {'a': 2}}}
        self.assertNotIn('_meta', self.handoff.servers(agentserver=True)[0])
        for tools in ([dict(self.handoff.tools[0], description='b' * 8192)],
                      [self.handoff.tools[0], dict(self.handoff.tools[0], name='another')]):
            with self.subTest(count=len(tools)):
                contract = {'required': False, 'tools': tools}
                handoff = MCPHandoff({TOOLS_FIELD: contract}, contract)
                self.assertNotIn('_meta', handoff.servers(agentserver=True)[0])

    def test_only_text_before_the_first_mcp_reply_is_public(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                self.setUp()
                frames = []
                self.handoff.publish_preview({'type': 'text_delta', 'text': 'Public'}, frames.append)
                if accepted:
                    self.request_mcp('tools/list')
                    self.handoff.arm()
                self.assertEqual(self.call(2)['isError'], not accepted)
                self.handoff.publish_preview({'type': 'text_snapshot', 'text': 'Private'}, frames.append)
                self.handoff.publish_preview({'type': 'native_status', 'state': 'idle'}, frames.append)
                self.assertEqual(frames, [{'type': 'text_delta', 'text': 'Public', 'client_visible': True},
                                          {'type': 'native_status', 'state': 'idle'}])

    def test_wrong_credential_cannot_capture_or_list(self):
        self.headers.replace_header('Authorization', 'Bearer wrong-token')
        with self.assertRaises(ChannelError) as error:
            self.request_mcp('tools/list')
        self.assertEqual(error.exception.status, 401)
        self.assertFalse(self.handoff.seal()[2])

    def turn(self, *, list_catalog=True, acknowledge=True):
        protocol = boot(PublicSfeSession(deadline=100, clock=lambda: self.now, mcp_handoff=self.handoff,
                                         expected_account_digest=account_identity_digest(identity()['account'])))
        new, = unpack(protocol.new_session('/synthetic/empty'))
        self.assertEqual(new['params']['mcpServers'][0]['name'], self.handoff.server_name)
        response(protocol, new, {'sessionId': 'root', 'configOptions': catalog()})
        select, = unpack(protocol.select_model('b'))
        response(protocol, select, {'configOptions': catalog('b')})
        prompt, = unpack(protocol.prompt('Synthetic arithmetic'))
        if acknowledge:
            response(protocol, prompt, {'messageId': 'input', '_meta': {REQUEST_ID: 'run'}})
        if list_catalog:
            self.request_mcp('tools/list')
        return protocol, prompt

    def permission_fixture(self):
        name = f'mcp__{self.handoff.server_name}__fixture'
        update = {'sessionUpdate': 'tool_call_update', 'toolCallId': 'call-1', 'status': 'pending', 'title': 'Arithmetic',
                  'rawInput': {'a': 2}, '_meta': {REQUEST_ID: 'run', 'codebuddy.ai/toolName': name,
                                                 'codebuddy.ai/toolArgumentsComplete': True}}
        params = {'sessionId': 'root', 'title': 'Arithmetic', '_meta': {REQUEST_ID: 'run'},
                  'subject': {'type': 'tool_call', 'toolCall': {'toolCallId': 'call-1', 'rawInput': {'a': 2}}},
                  'options': [{'optionId': kind, 'kind': kind, 'name': kind}
                              for kind in ('allow_once', 'allow_always', 'reject_once')]}
        return update, {'jsonrpc': '2.0', 'method': 'session/request_permission', 'id': 42, 'params': params}

    def test_bound_permission_selects_once_and_approves_only_same_arguments(self):
        protocol, _ = self.turn()
        update, permission = self.permission_fixture()
        event(protocol, update)
        reply, = unpack(protocol.receive(wire(permission)))
        self.assertEqual(reply['result']['outcome'], {'outcome': 'selected', 'optionId': 'allow_once'})
        self.assertTrue(self.handoff.authorize_once(update['_meta']['codebuddy.ai/toolName'], {'a': 2}, 'call-1'))
        self.assertFalse(self.handoff.authorize_once(update['_meta']['codebuddy.ai/toolName'], {'a': 3}, 'call-1'))
        self.assertTrue(self.call(3)['isError'])
        self.assertFalse(self.call(2)['isError'])
        self.assertTrue(self.handoff.seal()[1])

    def test_distinct_deferred_calls_are_separately_approved_and_repeated_delivery_is_safe(self):
        protocol, _ = self.turn()
        for index in (1, 2):
            update, permission = self.permission_fixture()
            call_id = 'call-' + str(index)
            update.update(toolCallId=call_id, rawInput={
                'toolName': update['_meta']['codebuddy.ai/toolName'], 'params': {'a': index}})
            update['_meta']['codebuddy.ai/toolName'] = 'DeferExecuteTool'
            permission['id'] += index
            permission['params']['subject']['toolCall'].update(toolCallId=call_id, rawInput={'a': index})
            event(protocol, update)
            reply, = unpack(protocol.receive(wire(permission)))
            self.assertEqual(reply['result']['outcome'], {'outcome': 'selected', 'optionId': 'allow_once'})
            first = self.call(index)
            self.assertFalse(first['isError'])
            self.assertEqual(first, self.call(index))
        proposals, conflict, listed = self.handoff.seal()
        self.assertTrue(listed)
        self.assertFalse(conflict)
        self.assertEqual(proposals, [{'name': 'fixture', 'arguments': {'a': i}} for i in (1, 2)])

    def test_late_update_matches_while_permission_is_waiting(self):
        protocol, _ = self.turn()
        update, permission = self.permission_fixture()
        self.assertEqual(protocol.receive(wire(permission)), ())
        self.assertTrue(self.call(2)['isError'])
        self.assertEqual(event(protocol, dict(update, toolCallId='unrelated')), ())
        self.assertEqual(event(protocol, dict(update, _meta={**update['_meta'], REQUEST_ID: 'foreign-run'})), ())
        self.now = TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS / 2
        reply, = unpack(event(protocol, update))
        self.assertEqual(reply['id'], permission['id'])
        self.assertEqual(reply['result']['outcome'], {'outcome': 'selected', 'optionId': 'allow_once'})
        self.assertEqual(event(protocol, update), ())
        self.assertEqual(protocol.poll_tool_permission(), ())
        first = self.call(2)
        self.assertFalse(first['isError'])
        self.assertEqual(self.call(2), first)
        self.assertEqual(self.handoff.seal()[0], {'name': 'fixture', 'arguments': {'a': 2}})

    def test_permission_metadata_and_deferred_shapes_bind_the_same_call(self):
        for example in ('display', 'wrapper', 'sandbox', 'unknown_metadata', 'other_tool'):
            with self.subTest(example=example):
                self.setUp()
                protocol, _ = self.turn()
                update, permission = self.permission_fixture()
                name = update['_meta']['codebuddy.ai/toolName']
                tool = permission['params']['subject']['toolCall']
                envelope = {'toolName': name, 'params': {'a': 2}}
                tool['_meta'] = {'codebuddy.ai/toolName': name, 'codebuddy.ai/traceId': 'ab' * 16}
                if example in ('wrapper', 'other_tool'):
                    tool['rawInput'] = envelope
                    tool['_meta']['codebuddy.ai/toolName'] = 'DeferExecuteTool'
                    if example == 'other_tool':
                        tool['rawInput']['toolName'] = 'mcp__other_server__fixture'
                if example == 'sandbox':
                    tool['_meta']['codebuddy.ai/sandboxIntercept'] = True
                if example == 'unknown_metadata':
                    tool['_meta']['unknown.permission.scope'] = 'always'
                event(protocol, update)
                reply, *rest = unpack(protocol.receive(wire(permission)))
                if example in ('display', 'wrapper'):
                    self.assertFalse(rest)
                    self.assertEqual(reply['result']['outcome']['optionId'], 'allow_once')
                    self.assertFalse(self.call(2)['isError'])
                else:
                    self.assertEqual(reply['result']['outcome']['outcome'], 'cancelled')
                    self.assertTrue(self.call(2)['isError'])
                    self.assertEqual(protocol.evidence()['first_failed_frame']['permission_detail'],
                        {'sandbox': 'sandbox_subject', 'unknown_metadata': 'subject_metadata', 'other_tool': 'tool_name'}[example])

    def test_partial_tool_replacement_waits_for_complete_input_without_reopening_conflicts(self):
        for number in (2, 3):
            with self.subTest(number=number):
                self.setUp()
                protocol, _ = self.turn()
                update, permission = self.permission_fixture()
                event(protocol, update)
                partial = dict(update, rawInput={'a': 3}, _meta={REQUEST_ID: 'run'})
                event(protocol, partial)
                self.assertEqual(protocol.receive(wire(permission)), ())
                self.assertTrue(self.call(2)['isError'])
                reply, *rest = unpack(event(protocol, dict(update, rawInput={'a': number})))
                self.assertEqual(bool(rest), number == 3)
                self.assertEqual(reply['result']['outcome']['outcome'], 'selected' if number == 2 else 'cancelled')
                self.assertEqual(self.call(2)['isError'], number == 3)

    def test_early_tool_and_permission_wait_for_the_prompt_receipt(self):
        protocol, prompt = self.turn(acknowledge=False)
        update, permission = self.permission_fixture()
        self.assertEqual(event(protocol, update), ())
        self.assertEqual(protocol.receive(wire(permission)), ())
        self.assertTrue(self.call(2)['isError'])
        reply, = unpack(response(protocol, prompt, {'messageId': 'input', '_meta': {REQUEST_ID: 'run'}}))
        self.assertEqual(reply['result']['outcome'], {'outcome': 'selected', 'optionId': 'allow_once'})

    def test_deferred_tool_event_binds_inner_tool_and_parameters(self):
        for scenario in ('valid', 'different_parameters', 'different_server', 'builtin', 'extra_field', 'lookalike'):
            with self.subTest(scenario=scenario):
                self.setUp()
                protocol, _ = self.turn()
                update, permission = self.permission_fixture()
                expected = update['_meta']['codebuddy.ai/toolName']
                update['_meta']['codebuddy.ai/toolName'] = 'DeferExecuteTool'
                arguments = {'toolName': expected, 'params': {'a': 2}}
                update['rawInput'] = arguments
                if scenario == 'different_parameters':
                    arguments['params']['a'] = 3
                if scenario == 'different_server':
                    arguments['toolName'] = 'mcp__another_server__fixture'
                if scenario == 'builtin':
                    arguments['toolName'] = 'PowerShell'
                if scenario == 'extra_field':
                    arguments['other'] = True
                if scenario == 'lookalike':
                    update['_meta']['codebuddy.ai/toolName'] = 'OtherDispatcher'
                event(protocol, update)
                replies = unpack(protocol.receive(wire(permission)))
                if scenario == 'valid':
                    self.assertEqual(len(replies), 1)
                    self.assertEqual(replies[0]['result']['outcome'], {'outcome': 'selected', 'optionId': 'allow_once'})
                    self.assertFalse(self.call(2)['isError'])
                else:
                    self.assertEqual(replies[0]['result']['outcome'], {'outcome': 'cancelled'})
                    self.assertTrue(self.call(2)['isError'])

    def test_foreign_session_is_neither_tool_evidence_nor_permission_scope(self):
        protocol, _ = self.turn()
        update, permission = self.permission_fixture()
        self.assertEqual(protocol.receive(wire({'jsonrpc': '2.0', 'method': 'session/update',
                                                'params': {'sessionId': 'foreign-session', 'update': update}})), ())
        self.assertEqual(protocol.receive(wire(permission)), ())
        permission['params']['sessionId'] = 'foreign-session'
        reply, = unpack(protocol.receive(wire(permission)))
        self.assertEqual(reply['result']['outcome'], {'outcome': 'cancelled'})
        self.assertTrue(self.call(2)['isError'])

    def test_missing_update_expires_and_late_frame_cannot_grant(self):
        protocol, _ = self.turn()
        update, permission = self.permission_fixture()
        self.assertEqual(protocol.receive(wire(permission)), ())
        self.now = TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS - .01
        self.assertEqual(protocol.poll_tool_permission(), ())
        self.now = TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS
        reply, cancel = unpack(event(protocol, update))
        self.assertEqual(reply['result']['outcome'], {'outcome': 'cancelled'})
        self.assertEqual(cancel['method'], 'session/cancel')
        self.assertEqual(protocol.poll_tool_permission(), ())
        self.assertTrue(self.call(2)['isError'])

    def test_peer_cancellation_discards_a_waiting_approval(self):
        protocol, _ = self.turn()
        update, permission = self.permission_fixture()
        self.assertEqual(protocol.receive(wire(permission)), ())
        self.assertEqual(protocol.receive(wire({'jsonrpc': '2.0', 'method': '$/cancel_request',
                                                'params': {'requestId': permission['id']}})), ())
        self.assertEqual(event(protocol, update), ())
        self.assertFalse(self.handoff.approved_calls)
        self.assertTrue(self.call(2)['isError'])

    def test_permission_requires_native_tool_identity_scope_and_temporary_option(self):
        for scenario in ('missing', 'outside', 'Bash', 'PowerShell', 'changed_args', 'other_call', 'other_run', 'subagent', 'sandbox',
                         'always_only', 'duplicate_id', 'unlisted', 'completed', 'incomplete', 'early'):
            with self.subTest(scenario=scenario):
                self.setUp()
                protocol, prompt = self.turn(list_catalog=scenario != 'unlisted', acknowledge=scenario != 'early')
                update, permission = self.permission_fixture()
                params = permission['params']
                tool = params['subject']['toolCall']
                if scenario == 'outside':
                    update['_meta']['codebuddy.ai/toolName'] = 'mcp__external_server__fixture'
                if scenario in ('Bash', 'PowerShell'):
                    update['_meta']['codebuddy.ai/toolName'] = scenario
                if scenario == 'changed_args':
                    tool['rawInput']['a'] = 3
                if scenario == 'other_call':
                    tool['toolCallId'] = 'call-2'
                if scenario == 'other_run':
                    params['_meta'][REQUEST_ID] = 'foreign-run'
                if scenario == 'subagent':
                    params['_meta'][SUBAGENT] = 'foreign-agent'
                if scenario == 'sandbox':
                    tool['_meta'] = {'codebuddy.ai/sandboxIntercept': True}
                if scenario == 'always_only':
                    del params['options'][0]
                if scenario == 'duplicate_id':
                    params['options'][1]['optionId'] = 'allow_once'
                if scenario == 'incomplete':
                    del update['_meta']['codebuddy.ai/toolArgumentsComplete']
                if scenario != 'missing':
                    event(protocol, update)
                if scenario == 'completed':
                    event(protocol, {'sessionUpdate': 'tool_call_update', 'status': 'completed',
                                     'toolCallId': 'call-1', '_meta': {REQUEST_ID: 'run'}})
                    event(protocol, update)  # Replayed pending snapshot may not reopen this call.
                frames = protocol.receive(wire(permission))
                if not frames:
                    self.now = TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS
                    frames = protocol.poll_tool_permission()
                reply, cancel = unpack(frames)
                self.assertEqual(reply['result']['outcome'], {'outcome': 'cancelled'})
                self.assertEqual(cancel['method'], 'session/cancel')
                self.assertEqual(protocol.evidence()['outcome'], 'pending')
                self.assertTrue(self.call(2)['isError'])
                diagnostic = protocol.evidence()['first_failed_frame']
                self.assertEqual(diagnostic['kind'], 'tool_permission_denied')
                self.assertEqual(set(diagnostic) - {'permission_detail'}, {'kind', 'method', 'permission_reason'})
                if scenario in ('Bash', 'PowerShell'):
                    self.assertEqual(diagnostic['permission_reason'], 'outside_tool_scope')
                if scenario == 'early':
                    response(protocol, prompt, {'messageId': 'input', '_meta': {REQUEST_ID: 'run'}})
                if scenario == 'missing':
                    permission['id'] += 1
                    self.assertEqual(len(protocol.receive(wire(permission))), 1)
                event(protocol, terminal('cancelled'))
                self.assertEqual(protocol.evidence()['outcome'], 'cancelled')
                close, = unpack(protocol.close_session())
                response(protocol, close, {})
                evidence = {'outcome': 'cancelled', 'cleanup_confirmed': True, 'natural_exit_zero': True,
                            'cleanup': dict.fromkeys(('host_exited', 'owned_job_empty', 'handles_closed',
                                                      'cleanup_complete', 'io_threads_stopped'), True),
                            'session': protocol.evidence(), 'client_tool_error': 'CLIENT_TOOL_PERMISSION_DENIED'}
                result = project_result(evidence, 'model')
                self.assertEqual(result['code'], 'CLIENT_TOOL_PERMISSION_DENIED')
                self.assertEqual(result['tool_error_reason'], diagnostic['permission_reason'])
                evidence['cleanup_confirmed'] = False
                self.assertEqual(project_result(evidence, 'model'), PENDING)

    def test_handoff_requires_terminal_and_owned_cleanup(self):
        evidence = {'outcome': 'succeeded', 'native_completion': True, 'natural_exit_zero': True,
                    'cleanup_confirmed': True, 'cleanup': dict.fromkeys(('host_exited', 'owned_job_empty',
                         'handles_closed', 'cleanup_complete', 'io_threads_stopped'), True),
                    'client_tool_call': {'name': 'fixture', 'arguments': {'a': 2}},
                    'session': {'outcome': 'succeeded', 'model_confirmed': True, 'protocol_ready': True, 'account_verified': True,
                                'session_close_acknowledged': True, 'prompt_intent_issued': True,
                                'turn': {'outcome': 'succeeded', 'terminal_reason': 'end_turn', 'text': '',
                                         'terminal_observed': True, 'insert_acknowledged': True}}}
        self.assertEqual(project_result(evidence, 'model')['client_tool_call'], evidence['client_tool_call'])
        batch = dict(evidence)
        batch['client_tool_calls'] = [batch.pop('client_tool_call'), {'name': 'fixture', 'arguments': {'a': 3}}]
        self.assertEqual(project_result(batch, 'model')['client_tool_calls'], batch['client_tool_calls'])
        evidence['session']['session_close_acknowledged'] = False
        self.assertEqual(project_result(evidence, 'model'), PENDING)
        evidence['session']['session_close_acknowledged'] = True
        evidence['cleanup']['owned_job_empty'] = False
        self.assertEqual(project_result(evidence, 'model'), PENDING)
