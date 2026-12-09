"""Validated WorkBuddy counters and OpenAI-compatible terminal usage."""

METERED_MODELS = frozenset({'deepseek-v4.1-flash', 'glm-5.3-flash'})
COUNTERS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
MAX_TOKENS = 2**53 - 1


def token_count(value):
    return type(value) is int and 0 <= value <= MAX_TOKENS


def measured_usage(value):
    return (type(value) is dict and set(value) == {'state', *COUNTERS} and value['state'] == 'measured'
            and all(token_count(value[key]) for key in COUNTERS)
            and 0 < value['input_tokens'] + value['output_tokens'] <= MAX_TOKENS
            and value['cache_read_tokens'] + value['cache_write_tokens'] <= value['input_tokens'])


def openai_usage(value):
    prompt, output = value['input_tokens'], value['output_tokens']
    return {'prompt_tokens': prompt, 'completion_tokens': output, 'total_tokens': prompt + output,
            'prompt_tokens_details': {'cached_tokens': value['cache_read_tokens'],
                                      'cache_write_tokens': value['cache_write_tokens']}}
