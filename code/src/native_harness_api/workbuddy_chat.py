"""Chat Completions inputs with a documented WorkBuddy CLI representation."""

import json
import re

from .errors import ChannelError
from .workbuddy_tool_contract import MAX_ARGUMENT_BYTES, client_call_id, client_call_index, client_call_task, valid_call

OUTPUT_LIMIT_FIELD = "workbuddy_max_output_tokens"
MAX_REQUESTED_OUTPUT = 2**31 - 1
# Two copies of a 768 KiB request plus metadata fit the existing Ledger
# submission body limit, while leaving the SDK's 4 MiB message cap intact.
MAX_WORKBUDDY_REQUEST_BYTES = 768 * 1024
MAX_WORKBUDDY_HTTP_BYTES = 1024 * 1024
# The canonical request budget already accounts for JSON escaping of the text.
# The prompt frame needs room for its own RPC and session fields.
MAX_WORKBUDDY_PROMPT_FRAME_BYTES = MAX_WORKBUDDY_REQUEST_BYTES + 4096
CLI_OUTPUT_CEILING = 100_000
CLI_OUTPUT_ENV = "CODEBUDDY_CODE_MAX_OUTPUT_TOKENS"
DSH_WAIT_STATUS = "[Native Harness 状态] 正在等待 WorkBuddy 返回。"
_ZONE = r"[A-Za-z0-9_+/-]{1,64}"
_DSH_TIME = re.compile(
    r"Time sampled while preparing turn [0-9]{1,9}, step [0-9]{1,9}: "
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?"
    rf"(?:Z|[+-][0-9]{{2}}:[0-9]{{2}})\[{_ZONE}\]\n"
    r"Browser time zone for this request: "
    rf"(?:{_ZONE}\. Interpret otherwise-unqualified dates and times in this zone\.|"
    rf"(?:unavailable|mixed \[\"{_ZONE}\"(?:,\"{_ZONE}\")*\])\. "
    r"Ask the user to clarify otherwise-unqualified dates and times\.)\n"
    r"Elapsed since the preceding step context: "
    r"(?:unavailable|(?:[0-9]{1,9}d )?(?:[0-9]{1,9}h )?(?:[0-9]{1,9}m )?[0-9]{1,9}s)\."
)


def _dsh_time_tail(history):
    if len(history) < 2 or history[-2]['role'] != 'tool' or history[-1]['role'] != 'user':
        return False
    text = history[-1].get('content')
    if not isinstance(text, str) or len(text) > 2048:
        return False
    if text.startswith('<system-reminder>\n') and text.endswith('\n</system-reminder>'):
        text = text[len('<system-reminder>\n'):-len('\n</system-reminder>')]
    return _DSH_TIME.fullmatch(text) is not None


def without_dsh_tool_time_context(request):
    """Compare an already bound continuation without its refreshed DSH time note."""
    if 'workbuddy_tool_parent' not in request or len(request['messages']) != 1:
        return request
    message = request['messages'][0]
    instruction, separator, encoded = message['content'].partition('\n')
    if not separator:
        return request
    try:
        history = json.loads(encoded)
    except ValueError:
        return request
    if (not isinstance(history, list) or not all(isinstance(item, dict) and 'role' in item for item in history)
            or not _dsh_time_tail(history) or history[-2].get('tool_call_id') != request['workbuddy_tool_parent']['id']):
        return request
    from .contracts import canonical
    return {**request, 'messages': [{**message, 'content': instruction + '\n' + canonical(history[:-1])}]}


def effective_output_limit(limit):
    return None if limit is None else min(limit, CLI_OUTPUT_CEILING)


def workbuddy_output_environment(environ, limit):
    if limit is not None:
        environ = {**environ, CLI_OUTPUT_ENV: str(effective_output_limit(limit))}
    return environ


def text_content(content, *, empty=False):
    if isinstance(content, list):
        if not content or any(not isinstance(p, dict) or set(p) != {"type", "text"}
                              or p["type"] != "text" or not isinstance(p["text"], str) for p in content):
            raise ChannelError("NON_TEXT_CONTENT_UNSUPPORTED", 400, param="messages")
        content = "".join(p["text"] for p in content)
    if not isinstance(content, str) or (not empty and not content.strip()):
        raise ChannelError("INVALID_CONTENT", 400, param="messages")
    return content


def history_tool_call(item):
    if (not isinstance(item, dict) or set(item) != {'id', 'type', 'function'} or item['type'] != 'function'
            or not isinstance(item['id'], str) or not 1 <= len(item['id']) <= 128
            or not isinstance(item['function'], dict) or set(item['function']) != {'name', 'arguments'}):
        raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
    fn = item['function']
    if not isinstance(fn['arguments'], str) or len(fn['arguments'].encode()) > MAX_ARGUMENT_BYTES:
        raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
    from .contracts import parse_json

    try:
        call = {'name': fn['name'], 'arguments': parse_json(fn['arguments'].encode(), MAX_ARGUMENT_BYTES)}
    except ChannelError:
        raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages') from None
    if not valid_call(call):
        raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
    return item['id'], call


def text_history(messages, *, client_tools=False, dsh_time_context=False):
    if not isinstance(messages, list) or not 1 <= len(messages) <= 256:
        raise ChannelError("INVALID_MESSAGES", 400, param="messages")
    history, pending, seen, answered = [], {}, set(), {}
    parent = None
    for message in messages:
        if not isinstance(message, dict) or not {'role', 'content'} <= set(message):
            raise ChannelError("INVALID_MESSAGE", 400, param="messages")
        role, content = message["role"], message["content"]
        if role == 'assistant':
            # A readback can use a different client from the original DSH stream.
            # Only our exact wait markers are excluded from execution identity.
            reasoning = message.get('reasoning_content')
            if isinstance(reasoning, str) and reasoning.strip() and all(
                    line == DSH_WAIT_STATUS for line in reasoning.strip().splitlines() if line):
                message = {key: value for key, value in message.items() if key != 'reasoning_content'}
        if pending and role != 'tool':
            raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
        parent = None
        if client_tools and role == 'assistant' and set(message) == {'role', 'content', 'tool_calls'}:
            tools = message['tool_calls']
            if not isinstance(tools, list) or not 1 <= len(tools) <= 64:
                raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
            for item in tools:
                call_id, call = history_tool_call(item)
                if call_id in seen:
                    raise ChannelError('DUPLICATE_TOOL_HISTORY', 400, param='messages')
                seen.add(call_id)
                pending[call_id] = call
            history.append({**message, 'content': None if content is None else text_content(content, empty=True)})
            continue
        if client_tools and role == 'tool' and set(message) == {'role', 'content', 'tool_call_id'}:
            call_id = message['tool_call_id']
            if not isinstance(call_id, str) or call_id not in pending:
                raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
            parent = {'id': call_id, 'call': pending.pop(call_id)}
            answered[call_id] = parent
            history.append({**message, 'content': text_content(content, empty=True)})
            continue
        if set(message) != {'role', 'content'}:
            raise ChannelError('INVALID_MESSAGE', 400, param='messages')
        if type(role) is not str or role not in {"system", "developer", "user", "assistant"}:
            raise ChannelError("ROLE_NOT_SUPPORTED", 400, param="messages")
        history.append({"role": role, "content": text_content(content)})
    if pending:
        raise ChannelError('INVALID_TOOL_HISTORY', 400, param='messages')
    trailing_note = dsh_time_context and _dsh_time_tail(history)
    if trailing_note:
        parent = answered[history[-2]['tool_call_id']]
    if history[-1]["role"] == 'tool' or trailing_note:
        task, index = client_call_task(parent['id']), client_call_index(parent['id'])
        if task is None:
            raise ChannelError('UNKNOWN_CLIENT_TOOL_CALL', 400, param='messages')
        if index:
            previous = [answered.get(client_call_id(task, offset)) for offset in range(index)]
            if any(item is None for item in previous):
                raise ChannelError('CLIENT_TOOL_RESULT_MISMATCH', 409, accepted=False, param='messages')
            parent = dict(parent, previous=previous)
    elif history[-1]["role"] != "user":
        raise ChannelError("LAST_MESSAGE_MUST_BE_USER", 400, param="messages")
    return history, parent
