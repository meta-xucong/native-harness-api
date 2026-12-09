"""Verify model-request identities from an isolated official SDK run."""

import argparse
import json
from pathlib import Path

from native_harness_api.usage_evidence import UsageEvidence


def reconcile(observation):
    assert observation['reason'] == 'completed'
    session = observation['session']
    run = observation['run']
    terminal, = observation['terminal']
    assert terminal['run'] == run and terminal['reason'] == 'completed'
    raw_calls = {}
    for frame in observation['raw']:
        assert frame['session'] == session and frame['run'] == run and frame.get('parent') is None
        generation = frame['generation']
        assert type(generation) is str and generation
        call = raw_calls.setdefault(generation, {'models': set(), 'usage': None, 'closed': False})
        assert not call['closed'], 'model stream emitted a frame after its terminal event'
        if frame['type'] == 'response_done':
            call['closed'] = True
            continue
        assert frame['type'] == 'model' and frame['source'] == 'openai-chat-completions'
        model = frame.get('model')
        if model is not None:
            assert type(model) is str and model.strip() == model and model
            call['models'].add(model)
        if 'usage' in frame:
            assert call['usage'] in (None, frame['usage']), 'native usage changed for one model request'
            call['usage'] = frame['usage']
    assert raw_calls
    receipts = []
    for generation, call in raw_calls.items():
        assert call['closed'] and type(call['usage']) is dict
        raw = call['usage'].copy()
        details = raw.pop('prompt_tokens_details', {})
        if 'cached_tokens' in details:
            raw['prompt_tokens_details.cached_tokens'] = details['cached_tokens']
        counts = UsageEvidence._partition(raw)
        assert counts is not None
        models = call['models']
        receipt = {'model_request_id': generation, 'counts': counts, 'native_usage': call['usage']}
        if len(models) == 1:
            receipt.update(state='verified', response_model=next(iter(models)))
        else:
            receipt.update(state='unknown', reason='response_model_missing' if not models else 'response_model_conflict')
        receipts.append(receipt)
    partitioned = tuple(map(sum, zip(*(receipt['counts'] for receipt in receipts))))
    full, output, read, write = partitioned
    terminal_usage = terminal['usage']
    assert (terminal_usage['inputTokens'], terminal_usage['outputTokens'], terminal_usage['cachedReadTokens'],
            terminal_usage['totalTokens']) == (full, output, read, full + output)
    assert terminal_usage.get('cachedWriteTokens', write) == write
    return receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('observations', type=Path)
    parser.add_argument('output_dir', type=Path)
    args = parser.parse_args()
    cases = json.loads(args.observations.read_text(encoding='utf-8'))
    assert [case['scenario'] for case in cases] == ['same', 'missing', 'late', 'conflict', 'tool']
    dispositions = {'same': 'verified', 'missing': 'response_model_missing', 'late': 'verified',
                    'conflict': 'response_model_conflict', 'tool': 'verified'}
    summary = {}
    for case in cases:
        name = case['scenario']
        observation = case['observation']
        receipts = reconcile(observation)
        assert [receipt['model_request_id'] for receipt in receipts] == [call['request_id'] for call in case['requests']]
        assert all(r.get('reason', r['state']) == dispositions[name] for r in receipts)
        assert observation['text'] == '42'
        if name == 'tool':
            assert observation['executions'] == 1
            assert len(receipts) == 2 and receipts[0]['model_request_id'] != receipts[1]['model_request_id']
            assert all(receipt['response_model'] == 'deepseek-v4.1-flash' for receipt in receipts)
            assert [r['counts'] for r in receipts] == [(12, 3, 4, 2), (15, 2, 4, 1)]
            assert case['requests'][0]['tool_offered'] and not case['requests'][0]['tool_result']
            assert case['requests'][1]['tool_result'] == [
                {'role': 'tool', 'tool_call_id': 'fixture-call-id', 'content': '42'}]
            (args.output_dir / 'sdk-tool-receipts.json').write_text(json.dumps(receipts, indent=2), encoding='utf-8')
        else:
            assert len(receipts) == 1 and receipts[0]['counts'] == (12, 3, 4, 2)
            assert observation['executions'] == 0
            if name in ('same', 'late'):
                assert receipts[0]['response_model'] == case['requests'][0]['request_model']
            if name == 'late':
                assert 'model' not in observation['raw'][0]
        summary[name] = {'disposition': dispositions[name], 'receipts': receipts}
    (args.output_dir / 'reconciled.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print('PASS: SDK request IDs equal HTTP request IDs; same, missing, late, conflict and two tool legs')


if __name__ == '__main__':
    main()
