"""Wire shapes for a WorkBuddy MCP proposal owned and executed by the client."""

import json
import re

from .errors import ChannelError

TOOLS_FIELD = 'workbuddy_client_tools'
PARENT_FIELD = 'workbuddy_tool_parent'
TOOL_REQUEST_FIELDS = {TOOLS_FIELD, PARENT_FIELD}
TOOL_ERRORS = {'CLIENT_TOOL_HANDOFF_MISSING', 'CLIENT_TOOL_HANDOFF_CONFLICT', 'CLIENT_TOOL_HANDOFF_INCOMPLETE',
               'CLIENT_TOOL_PERMISSION_DENIED'}
TOOL_NAME = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
LOCAL_CALL = re.compile(r'^call_native_(task_[0-9a-f]{32})(?:_([2-8]))?$')
MAX_TOOLS = 64
MAX_ARGUMENT_BYTES = 16 * 1024
MAX_TOOL_PROPOSALS = 8
TOOL_PERMISSION_REASONS = frozenset({'missing_tool_evidence', 'subject_mismatch', 'option_unavailable', 'outside_tool_scope'})


def tool_name(name):
    return isinstance(name, str) and TOOL_NAME.fullmatch(name) is not None


def client_call_id(task_id, index=0):
    value = 'call_native_' + task_id + ('' if index == 0 else '_' + str(index+1))
    if LOCAL_CALL.fullmatch(value) is None:
        raise ValueError('Tool proposal requires a durable Native task ID')
    return value


def client_call_task(call_id):
    match = LOCAL_CALL.fullmatch(call_id) if isinstance(call_id, str) else None
    return match[1] if match else None


def client_call_index(call_id):
    match = LOCAL_CALL.fullmatch(call_id) if isinstance(call_id, str) else None
    return int(match[2] or '1') - 1 if match else None


def valid_arguments(arguments):
    if not isinstance(arguments, dict):
        return False
    try:
        return len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode()) <= MAX_ARGUMENT_BYTES
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return False


def valid_call(call):
    return (isinstance(call, dict) and set(call) == {'name', 'arguments'}
            and tool_name(call['name']) and valid_arguments(call['arguments']))


def same_client_call(left, right):
    return (valid_call(left) and valid_call(right) and left['name'] == right['name']
            and _same_arguments(left['arguments'], right['arguments']))


def same_arguments(left, right):
    return valid_arguments(left) and valid_arguments(right) and _same_arguments(left, right)


def _same_arguments(left, right):
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if isinstance(a, dict):
            if not isinstance(b, dict) or a.keys() != b.keys():
                return False
            pending.extend((v, b[k]) for k, v in a.items())
        elif isinstance(a, list):
            if not isinstance(b, list) or len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif a is not b and (a != b or type(a) is bool or type(b) is bool):
            return False
    return True


def tool_list(tools):
    if (not isinstance(tools, list) or not 1 <= len(tools) <= MAX_TOOLS
            or any(not isinstance(t, dict) or set(t) != {'name', 'description', 'inputSchema'}
                   or not tool_name(t['name']) or not isinstance(t['description'], str)
                   or not isinstance(t['inputSchema'], dict) or t['inputSchema'].get('type') != 'object' for t in tools)):
        return False
    return len({t['name'] for t in tools}) == len(tools)


def valid_tool_request(value):
    return (isinstance(value, dict) and set(value) == {'required', 'tools'}
            and type(value['required']) is bool and tool_list(value['tools']))


def valid_parent(value):
    if type(value) is not dict or set(value) not in ({'id', 'call'}, {'id', 'call', 'previous'}):
        return False
    task, index = client_call_task(value['id']), client_call_index(value['id'])
    if task is None or not valid_call(value['call']):
        return False
    if index == 0:
        return 'previous' not in value
    previous = value.get('previous')
    return (type(previous) is list and len(previous) == index and all(
        type(item) is dict and set(item) == {'id', 'call'} and item['id'] == client_call_id(task, offset)
        and valid_call(item['call']) for offset,item in enumerate(previous)))


def allow_client_tools(request, call):
    tools = request.get(TOOLS_FIELD)
    parent = request.get(PARENT_FIELD)
    answered = [parent, *parent.get('previous', [])] if parent else []
    return (valid_call(call) and valid_tool_request(tools) and any(t['name'] == call['name'] for t in tools['tools'])
            and not any(same_client_call(p['call'], call) for p in answered))


def result_proposals(result):
    single, multiple = result.get('client_tool_call'), result.get('client_tool_calls')
    if multiple is not None:
        if (single is not None or type(multiple) is not list or not 2 <= len(multiple) <= MAX_TOOL_PROPOSALS
                or any(not valid_call(call) or any(same_client_call(call, old) for old in multiple[:index])
                       for index, call in enumerate(multiple))):
            raise ValueError('Invalid WorkBuddy client tool proposals')
        return multiple
    if single is None:
        return []
    if not valid_call(single):
        raise ValueError('Invalid WorkBuddy client tool proposal')
    return [single]


def normalize_tools(tools, choice, parallel):
    if type(parallel) is not bool:
        raise ChannelError('INVALID_TOOL_CHOICE', 400, param='parallel_tool_calls')
    if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
        raise ChannelError('INVALID_TOOLS', 400, param='tools')
    functions = []
    for item in tools:
        if not isinstance(item, dict) or set(item) != {'type', 'function'} or item.get('type') != 'function':
            raise ChannelError('UNSUPPORTED_TOOL_TYPE', 400, param='tools')
        fn = item['function']
        if not isinstance(fn, dict) or set(fn) - {'name', 'description', 'parameters', 'strict'}:
            raise ChannelError('INVALID_TOOLS', 400, param='tools')
        if fn.get('strict') is not None and fn['strict'] is not False:
            raise ChannelError('STRICT_TOOL_SCHEMA_UNSUPPORTED', 400, param='tools')
        schema = fn.get('parameters', {'type': 'object', 'properties': {}})
        functions.append({'name': fn.get('name'), 'description': fn.get('description', ''), 'inputSchema': schema})
    if functions and not tool_list(functions):
        raise ChannelError('INVALID_TOOLS', 400, param='tools')
    if choice == 'none':
        return None
    if choice in ('auto', 'required'):
        if not functions and choice == 'required':
            raise ChannelError('INVALID_TOOL_CHOICE', 400, param='tool_choice')
        return {'required': choice == 'required', 'tools': functions} if functions else None
    if (isinstance(choice, dict) and set(choice) == {'type', 'function'} and choice['type'] == 'function'
            and isinstance(choice['function'], dict) and set(choice['function']) == {'name'}):
        selected = [tool for tool in functions if tool['name'] == choice['function']['name']]
        if selected:
            return {'required': True, 'tools': selected}
    raise ChannelError('INVALID_TOOL_CHOICE', 400, param='tool_choice')
