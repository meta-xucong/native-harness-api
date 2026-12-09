"""Validated WorkBuddy counters and OpenAI-compatible terminal usage."""
import re

METERED_MODELS = frozenset({'deepseek-v4.1-flash', 'glm-5.3-flash'})
COUNTERS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
MAX_TOKENS = 2**53 - 1
MAX_USAGE_REQUESTS = 512
MAX_USAGE_WIRE_BYTES = 288 * MAX_USAGE_REQUESTS  # Compact JSON including record delimiters.
_RECEIPT_ID = re.compile(r'[0-9a-f]{64}')


def token_count(value):
    return type(value) is int and 0 <= value <= MAX_TOKENS


def _valid_counts(value):
    return (all(token_count(value[key]) for key in COUNTERS)
            and value['input_tokens'] + value['output_tokens'] <= MAX_TOKENS
            and value['cache_read_tokens'] + value['cache_write_tokens'] <= value['input_tokens'])


def measured_usage(value, *, model=None):
    required = {'state', *COUNTERS}
    if (type(value) is not dict or set(value) not in (required, required | {'requests'})
            or value['state'] != 'measured' or not _valid_counts(value)
            or value['input_tokens'] + value['output_tokens'] == 0):
        return False
    if 'requests' not in value:
        return True  # Older terminal results stored only the totals.
    receipts = value['requests']
    if type(receipts) is not list or not 1 <= len(receipts) <= MAX_USAGE_REQUESTS:
        return False
    ids, models = set(), set()
    for row in receipts:
        if type(row) is not dict or set(row) != {'request_evidence_id', 'response_model', *COUNTERS}:
            return False
        key, response = row['request_evidence_id'], row['response_model']
        if (type(key) is not str or not _RECEIPT_ID.fullmatch(key) or key in ids
                or type(response) is not str or response not in METERED_MODELS or not _valid_counts(row)):
            return False
        ids.add(key)
        models.add(response)
    return ((models == {model} if model is not None else len(models) == 1)
            and all(sum(row[key] for row in receipts) == value[key] for key in COUNTERS))


def openai_usage(value):
    prompt, output = value['input_tokens'], value['output_tokens']
    return {'prompt_tokens': prompt, 'completion_tokens': output, 'total_tokens': prompt + output,
            'prompt_tokens_details': {'cached_tokens': value['cache_read_tokens'],
                                      'cache_write_tokens': value['cache_write_tokens']}}
