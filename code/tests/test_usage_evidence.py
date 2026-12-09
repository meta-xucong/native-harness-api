import json
import unittest
from native_harness_api.usage_evidence import UsageEvidence
from tests import test_public_sfe_session as session_tests
from tests.test_public_sfe_session import event, unpack, response, text_event, terminal
from native_harness_api.beta15_reducer import REQUEST_ID
from native_harness_api.workbuddy_token_usage import measured_usage, openai_usage


def sample(fields=None, *, run='run', root='run', message='model-call', child=None):
    meta = {'codebuddy.ai/rootRequestId': root, 'codebuddy.ai/requestId': run,
            'codebuddy.ai/messageId': message, 'usage': {'input_tokens': 0, 'output_tokens': 5} if fields is None else fields}
    if child is not None:
        meta['codebuddy.ai/subagent'] = {'sessionId': child}
    return {'sessionId': 'root', 'update': {'sessionUpdate': 'usage_update', 'used': 99, 'size': 1000, '_meta': meta}}


def response_model(message, model, *, run='run', alias=False):
    key = 'codebuddy.ai/llmMessageId' if alias else 'codebuddy.ai/modelRequestId'
    return {'sessionId': 'root', 'update': {'sessionUpdate': 'agent_message', 'messageId': 'display-' + message,
            '_meta': {REQUEST_ID: run, key: message, 'codebuddy.ai/responseModelId': model}}}


class UsageEvidenceTests(unittest.TestCase):
    def summary(self, evidence, **kwargs):
        return evidence.summary('root', 'run', accepted=True, **kwargs)

    def test_agent_server_receipt_requires_the_same_run_and_explicit_response_model(self):
        model = 'deepseek-v4.1-flash'
        raw = {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15,
               'prompt_cache_miss_tokens': 6, 'prompt_cache_hit_tokens': 4, 'prompt_cache_write_tokens': 2}
        row = {'requestId': 'generation-a', 'responseModel': model, 'usage': raw}
        batch = {'sessionId': 'root', 'runId': 'run', 'requests': [row], 'terminal': {
            'inputTokens': 12, 'outputTokens': 3, 'totalTokens': 15, 'cachedReadTokens': 4}}
        evidence = UsageEvidence()
        receipt, = evidence.verified_agent_turn('root', 'run', model, batch)['requests']
        self.assertEqual((receipt['response_model'], receipt['cache_write_tokens']), (model, 2))
        for invalid in (
            None, dict(batch, runId='another-run'), dict(batch, sessionId='another-session'),
            dict(batch, requests=[dict(row, responseModel=None)]),
            dict(batch, requests=[dict(row, responseModel='glm-5.3-flash')]),
            dict(batch, requests=[row, row]),
        ):
            self.assertIsNone(evidence.verified_agent_turn('root', 'run', model, invalid))
        evidence.observe({'sessionId': 'root', 'update': {'sessionUpdate': 'state_update', 'state': 'idle',
                          'usage': {'inputTokens': 12, 'outputTokens': 3, 'totalTokens': 15, 'cachedWriteTokens': 0},
                          '_meta': {REQUEST_ID: 'run'}}})
        self.assertIsNone(evidence.verified_agent_turn('root', 'run', model, batch))

    def test_reconciles_raw_cache_hits_and_distinct_requests_against_terminal(self):
        e = UsageEvidence()
        model = 'deepseek-v4.1-flash'
        raw = {'prompt_tokens': 21539, 'completion_tokens': 3, 'total_tokens': 21542,
               'prompt_cache_miss_tokens': 18467, 'prompt_cache_hit_tokens': 3072,
               'prompt_cache_write_tokens': 0, 'prompt_tokens_details': {'cached_tokens': 3072},
               'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}
        first = sample(raw)
        e.observe(response_model('model-call', model))
        e.observe(first)
        e.observe(first)
        self.assertIsNone(e.verified_turn('root', 'run', model))
        second = sample(dict(raw, prompt_tokens=50, completion_tokens=2, total_tokens=52,
                             prompt_cache_miss_tokens=38, prompt_cache_hit_tokens=10, prompt_cache_write_tokens=2,
                             prompt_tokens_details={'cached_tokens': 10}, cache_creation_input_tokens=2), message='second')
        e.observe(second)
        idle = {'sessionId': 'root', 'update': {'sessionUpdate': 'state_update', 'state': 'idle',
                '_meta': {REQUEST_ID: 'run'}, 'usage': {'inputTokens': 21589, 'outputTokens': 5,
                'totalTokens': 21594, 'cachedReadTokens': 3082, 'cachedWriteTokens': 2}}}
        e.observe(idle)
        self.assertIsNone(e.verified_turn('root', 'run', model))
        # A response ID on another turn or a display message ID cannot fill this gap.
        e.observe(response_model('second', model, run='other'))
        e.observe(response_model('display-second', model))
        self.assertIsNone(e.verified_turn('root', 'run', model))
        e.observe(response_model('second', model, alias=True))
        measured = e.verified_turn('root', 'run', model)
        self.assertEqual({k: v for k, v in measured.items() if k != 'requests'}, dict(state='measured',
            input_tokens=21589, output_tokens=5, cache_read_tokens=3082, cache_write_tokens=2))
        self.assertEqual(sorted((r['input_tokens'], r['output_tokens'], r['cache_read_tokens'], r['cache_write_tokens'])
                                for r in measured['requests']), [(50, 2, 10, 2), (21539, 3, 3072, 0)])
        self.assertIsNone(e.verified_turn('root', 'other', model))
        e.observe(response_model('second', 'different-model'))
        self.assertIsNone(e.verified_turn('root', 'run', model))

    def test_request_model_alone_and_conflicting_correlation_cannot_price(self):
        e = UsageEvidence()
        model = 'glm-5.3-flash'
        e.observe(sample({'prompt_tokens': 10, 'completion_tokens': 1, 'total_tokens': 11,
                          'prompt_cache_miss_tokens': 10, 'prompt_cache_hit_tokens': 0, 'prompt_cache_write_tokens': 0}))
        e.observe({'sessionId': 'root', 'update': {'sessionUpdate': 'state_update', 'state': 'idle',
                  '_meta': {REQUEST_ID: 'run'}, 'usage': {'inputTokens': 10, 'outputTokens': 1, 'totalTokens': 11}}})
        requested_only = response_model('model-call', model)
        meta = requested_only['update']['_meta']
        meta['codebuddy.ai/requestModelId'] = meta.pop('codebuddy.ai/responseModelId')
        e.observe(requested_only)
        self.assertIsNone(e.verified_turn('root', 'run', model))
        conflicting = response_model('model-call', model)
        conflicting['update']['_meta']['codebuddy.ai/llmMessageId'] = 'another-generation'
        e.observe(conflicting)
        self.assertIsNone(e.verified_turn('root', 'run', model))
        self.assertIn('identity_conflict', self.summary(e)['issues'])

    def test_receipt_integrity_and_legacy_totals(self):
        model = 'deepseek-v4.1-flash'
        counts = dict(input_tokens=17, output_tokens=3, cache_read_tokens=4, cache_write_tokens=2)
        row = dict(request_evidence_id='a'*64, response_model=model, **counts)
        value = dict(state='measured', **counts, requests=[row])
        legacy = dict(state='measured', **counts)
        self.assertTrue(measured_usage(value, model=model))
        self.assertEqual(openai_usage(value), openai_usage(legacy))
        self.assertTrue(measured_usage(legacy, model=model))
        self.assertFalse(measured_usage(dict(value, input_tokens=18), model=model))
        self.assertFalse(measured_usage(dict(value, requests=[row, row]), model=model))
        self.assertFalse(measured_usage(value, model='glm-5.3-flash'))

    def test_duplicates_zero_and_no_invented_total_or_price(self):
        e = UsageEvidence()
        for _ in range(3): e.observe(sample())
        result = self.summary(e, terminal_observed=True)
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['coverage'], 'unproven')
        self.assertIsNone(result['total_usage'])
        self.assertFalse(result['billing_eligible'])
        self.assertEqual(len(result['records']), 1)
        self.assertEqual(result['records'][0]['native_fields'], {'input_tokens': 0, 'output_tokens': 5})
        self.assertEqual(result['records'][0]['duplicate_observations'], 2)
        self.assertNotIn('price', json.dumps(result))

    def test_root_child_same_message_and_foreign_scopes_isolate(self):
        e = UsageEvidence()
        e.observe(sample())
        e.observe(sample(run='child-run', child='child'))
        e.observe(sample(run='foreign', root='foreign', fields={'credit': 999}))
        result = self.summary(e)
        self.assertEqual(len(result['records']), 2)
        self.assertEqual({r['scope'] for r in result['records']}, {'root', 'subagent'})
        self.assertNotIn('999', json.dumps(result))
        self.assertNotIn('child-run', json.dumps(result))

    def test_child_cannot_impersonate_root_scope(self):
        e = UsageEvidence()
        e.observe(sample(run='child-run', child='root'))
        result = self.summary(e)
        self.assertEqual(result['records'], [])
        self.assertIn('identity_conflict', result['issues'])

    def test_scope_cost_context_idle_never_become_turn_tokens(self):
        e = UsageEvidence()
        e.observe({'sessionId': 'root', 'update': {'sessionUpdate': 'usage_update', 'used': 123,
                   'size': 1000, 'cost': {'amount': 88, 'currency': 'credits'}}})
        e.observe({'sessionId': 'root', 'update': {'sessionUpdate': 'state_update', 'state': 'idle',
                   'usage': {'inputTokens': 1234}}})
        result = self.summary(e, terminal_observed=True)
        self.assertEqual(result['state'], 'unknown')
        self.assertEqual(result['records'], [])
        self.assertIsNone(result['total_usage'])
        self.assertEqual(result['context_or_session_frames_ignored'], 1)

    def test_updates_enrich_but_conflicts_never_overwrite(self):
        e = UsageEvidence()
        e.observe(sample({'input_tokens': 2}))
        e.observe(sample({'input_tokens': 2, 'output_tokens': 3}))
        e.observe(sample({'input_tokens': 99, 'output_tokens': 3}))
        record = self.summary(e)['records'][0]
        self.assertEqual(record['native_fields'], {'input_tokens': 2, 'output_tokens': 3})
        self.assertIn('conflicting_revision', record['issues'])

    def test_missing_identity_invalid_fields_and_secrets_not_exposed(self):
        e = UsageEvidence()
        no_id = sample(); del no_id['update']['_meta']['codebuddy.ai/messageId']
        e.observe(no_id)
        e.observe(sample({'input_tokens': True, 'output_tokens': -1, 'credit': float('nan'),
                          'account': 123456789, 'secret': 'do-not-include', 'nested': {'password': 'do-not-include'}}))
        result = self.summary(e)
        self.assertIn('unattributed_usage', result['issues'])
        self.assertIn('invalid_counter', result['records'][0]['issues'])
        self.assertEqual(result['records'][0]['native_fields'], {})
        self.assertNotIn('123456789', json.dumps(result))
        self.assertNotIn('do-not-include', json.dumps(result))

    def test_budgets_and_copies_no_unbounded_evidence(self):
        e = UsageEvidence(max_records=1, max_events=2)
        e.observe(sample()); e.observe(sample(message='second')); e.observe(sample())
        result = self.summary(e)
        self.assertEqual(set(result['issues']), {'record_limit', 'event_limit', 'coverage_not_proven'})
        result['records'][0]['native_fields']['input_tokens'] = 999
        self.assertEqual(self.summary(e)['records'][0]['native_fields']['input_tokens'], 0)
        self.assertEqual(e.summary('root', 'run')['records'], [])

    def test_public_session_pre_ack_capture_no_execution_usage_change(self):
        p = session_tests.PublicSfeSessionTests().selected()
        req = unpack(p.prompt('synthetic only'))[0]
        original = sample()['update']; event(p, original)
        self.assertEqual(p.evidence()['metering_evidence']['records'], [])
        event(p, text_event()); event(p, terminal())
        response(p, req, {'messageId': 'input', '_meta': {REQUEST_ID: 'run'}})
        evidence = p.evidence()
        self.assertEqual(evidence['outcome'], 'succeeded')
        self.assertEqual(evidence['usage'], {'state': 'unknown'})
        self.assertEqual(evidence['metering_evidence']['state'], 'partial')
        self.assertEqual(evidence['metering_evidence']['records'][0]['native_fields']['input_tokens'], 0)
        self.assertFalse(evidence['metering_evidence']['billing_eligible'])
