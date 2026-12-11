"""Self-authored outer wire peer. Never imports vendor or uses account services."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

MODE = os.environ.get('SFE_FIXTURE_MODE', 'success')
CURRENT = 'synthetic-a'
SESSION = os.environ.get('SFE_FIXTURE_SESSION_ID', 'synthetic-root')
META = {'codebuddy.ai/requestId': 'synthetic-run'}
FRAME_ERRORS = {
    'node_invalid_utf8': b'PRIVATE\xff',
    'node_invalid_json': b'{"PRIVATE":',
    'node_invalid_frame_structure': b'[{"jsonrpc":"2.0","result":"PRIVATE"}]',
    'node_invalid_jsonrpc_version': b'{"jsonrpc":"PRIVATE","result":{}}',
}

def emit(value):
    sys.stdout.write(json.dumps({'jsonrpc': '2.0', **value}, separators=(',', ':')) + '\n')
    sys.stdout.flush()

def catalog():
    names = ('synthetic-a', 'synthetic-b', 'fixture-deepseek', 'deepseek-v4.1-flash') if MODE == 'node_client_tool' else ('synthetic-a', 'synthetic-b')
    return [{'configId': 'model', 'name': 'Model', 'type': 'select', 'currentValue': CURRENT,
             'options': [{'value': name, 'name': name} for name in names]}]

def update(kind, **extra):
    emit({'method': 'session/update', 'params': {'sessionId': SESSION,
          'update': {'sessionUpdate': kind, '_meta': META, **extra}}})

ACCOUNT = {'state': 'authenticated', 'mode': 'managed',
           'account': {'id': 'synthetic-account', 'authMethodId': 'workbuddy-desktop'}}
PRODUCT = {'state': 'ready', 'mode': 'managed', 'generation': 1, 'revision': 'fixture',
           'productName': 'WorkBuddy', 'applicationName': 'WorkBuddy', 'productVersion': '5.9.3',
           'networkEnvironment': None, 'deploymentType': None, 'defaultFolderName': None,
           'freshness': 'fresh', 'links': {}, 'productFeatures': {}, 'featureToggles': {}}
NODE = MODE.startswith('node_')
if NODE:
    PRODUCT['generation'] = 2
BOOTSTRAP_DELAY = {'initialize': .03, 'product/read': .08, 'account/read': .12, 'auth/status': .05}

prompt_seen = False
fixture_mcp = None
fixture_approval_id = 500
fixture_permission_denied = False


def fixture_call(*, answered, catalog_only=False):
    subprocess.run([os.environ['NATIVE_FIXTURE_NODE'], str(Path(__file__).with_name('workbuddy_client_tool_fixture.mjs'))],
                   input=json.dumps({'server': fixture_mcp, 'answered': answered, 'catalogOnly': catalog_only}),
                   text=True, check=True, timeout=12)


def tool_terminal(*, answered):
    if CURRENT != 'deepseek-v4.1-flash':
        update('state_update', state='idle', stopReason='end_turn')
        return
    receipt_file = os.environ.get('NATIVE_FIXTURE_SDK_RECEIPTS')
    if receipt_file:
        first, second = json.loads(Path(receipt_file).read_text(encoding='utf-8'))
        receipt = second if answered else first
        if receipt['state'] != 'verified' or receipt['response_model'] != CURRENT:
            raise RuntimeError('UNVERIFIED_SDK_FIXTURE_RECEIPT')
        counters = [receipt['counts']]
        records = [(receipt['model_request_id'], receipt['response_model'], receipt['native_usage'])]
    else:
        counters = [(15, 2, 4, 1)] if answered else [(7, 1, 1, 0), (3, 1, 2, 1), (2, 1, 1, 1)]
        records = [('synthetic-model-call-' + str(i), CURRENT,
                    dict(prompt_tokens=full, completion_tokens=output, total_tokens=full+output,
                         prompt_cache_hit_tokens=read, prompt_cache_miss_tokens=full-read-write,
                         prompt_cache_write_tokens=write, cache_read_input_tokens=0,
                         prompt_tokens_details={'cached_tokens': read}))
                   for i, (full, output, read, write) in enumerate(counters)]
    for i, (generation, response_model, raw) in enumerate(records):
        update('agent_message', messageId='synthetic-display-' + str(i),
               _meta={**META, 'codebuddy.ai/modelRequestId': generation,
                      'codebuddy.ai/requestModelId': 'fixture-vendor-request-alias',
                      'codebuddy.ai/llmMessageId': generation, 'codebuddy.ai/responseModelId': response_model})
        meta = {**META, 'codebuddy.ai/messageId': generation, 'usage': raw}
        update('usage_update', used=1000, size=10000, _meta=meta)
        update('usage_update', used=1000, size=10000, _meta=meta)
    full, output, read, write = map(sum, zip(*counters))
    update('state_update', state='idle', stopReason='end_turn', usage=dict(inputTokens=full,
           outputTokens=output, totalTokens=full+output, cachedReadTokens=read, cachedWriteTokens=write))


for line in sys.stdin.buffer:
    request = json.loads(line)
    method = request.get('method')
    if MODE == 'node_client_tool' and method is None and request.get('id') == fixture_approval_id:
        if fixture_permission_denied:
            if request.get('result') != {'outcome': {'outcome': 'cancelled'}}:
                raise RuntimeError('FIXTURE_PERMISSION_NOT_DENIED')
            continue  # Receive session/cancel before emitting the native terminal.
        if request.get('result') != {'outcome': {'outcome': 'selected', 'optionId': 'allow_once'}}:
            raise RuntimeError('FIXTURE_PERMISSION_NOT_GRANTED')
        fixture_call(answered=False)
        tool_terminal(answered=False)
        continue
    if MODE == 'node_timed_bootstrap' and method in BOOTSTRAP_DELAY:
        time.sleep(BOOTSTRAP_DELAY[method])
    if MODE == 'node_late_session' and method in ('session/set_config_option', 'session/prompt'):
        raise RuntimeError('EXECUTION_AFTER_DEADLINE')
    result = {}
    if method == 'initialize':
        if MODE == 'init_hang':
            time.sleep(30)
        result = {'protocolVersion': 1, 'serverInfo': {'name': '@genie/agent-harness', 'version': '0.2.0-beta.16'},
                  'capabilities': {}, 'authMethods': [{'description': None, 'methodId': 'workbuddy-desktop', 'name': 'TencentCloud', 'type': 'agent'}]}
    elif method == 'initialized':
        if NODE:
            emit({'method': 'account/updated', 'params': ACCOUNT})
            if MODE != 'node_product_timeout':
                emit({'method': 'product/updated', 'params': PRODUCT})
        continue
    elif method == 'product/read':
        if MODE == 'node_product_timeout':
            continue
        result = PRODUCT
    elif method == 'account/read':
        result = ACCOUNT
        if MODE == 'anonymous':
            result = {'state': 'unauthenticated', 'mode': None, 'account': None}
    elif method == 'auth/status':
        result = {'authenticated': True}
    elif method == 'session/new':
        if MODE == 'node_session_timeout':
            continue
        if MODE == 'node_late_session':
            time.sleep(1.6)
        if MODE == 'node_client_tool':
            fixture_mcp, = request['params']['mcpServers']
            emit({'method': 'mcpServer/startupStatus/updated', 'params': {'threadId': SESSION, 'name': fixture_mcp['name'],
                  'status': 'starting', 'error': None, 'failureReason': None}})
        result = {'sessionId': SESSION, 'configOptions': catalog()}
    elif method == 'session/set_config_option':
        if MODE == 'node_model_timeout':
            continue
        if MODE != 'wrong_model':
            CURRENT = request['params']['value']
        result = {'configOptions': catalog()}
    elif method == 'session/prompt':
        if prompt_seen:
            raise RuntimeError('DUPLICATE_PROMPT')
        prompt_seen = True
        if MODE == 'large_prompt' and request['params']['prompt'] != [
                {'type': 'text', 'text': '中文😀"' * 65000}]:
            raise RuntimeError('LARGE_PROMPT_CHANGED')
        if MODE in FRAME_ERRORS:
            sys.stdout.buffer.write(FRAME_ERRORS[MODE] + b'\n')
            sys.stdout.buffer.flush()
            continue
        if MODE == 'node_rpc_error':
            emit({'id': request['id'], 'error': {'code': -32603, 'message': 'PRIVATE message', 'data': 'PRIVATE data'}})
            continue
        if MODE == 'node_missing_ack_fields':
            emit({'id': request['id'], 'result': {'messageId': 'PRIVATE input', '_meta': {}}})
            continue
        if MODE == 'node_control_notification':
            # Same number as our peer's prompt, in the opposite RPC direction.
            emit({'method': '$/cancel_request', 'params': {'requestId': request['id']}})
        if MODE == 'orphan':
            marker = Path.cwd() / 'synthetic-orphan.ready'
            subprocess.Popen([sys.executable, '-c', 'import pathlib,time,sys;pathlib.Path(sys.argv[1]).write_text("ready");time.sleep(30)', str(marker)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0))
            until = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < until:
                time.sleep(.01)
        if MODE == 'bad_frame':
            sys.stdout.write('{"jsonrpc":"2.0","id":1,"id":2}\n'); sys.stdout.flush()
        if MODE == 'oversized':
            sys.stdout.write('x' * 300000 + '\n'); sys.stdout.flush()
        if MODE == 'stderr_overflow':
            sys.stderr.write('PRIVATE' * 12000); sys.stderr.flush()
        emit({'method': 'session/update', 'params': {'sessionId': SESSION, 'update': {'sessionUpdate': 'usage_update', 'used': 0, 'size': 100}}})
        if MODE == 'node_client_tool':
            prompt = request['params']['prompt'][0]['text']
            history = json.loads(prompt.split('\n', 1)[1])
            answered = history[-1]['role'] == 'tool'
            fixture_permission_denied = history[-1].get('content') == 'Request fixture_tool in the denial fixture'
            if answered:
                fixture_call(answered=True)
                finish = history[-1]['content']
                update('agent_message_chunk', messageId='synthetic-answer', content={'type': 'text', 'text': finish})
                tool_terminal(answered=True)
            else:
                fixture_call(answered=False, catalog_only=True)
                emit({'id': request['id'], 'result': {'messageId': 'synthetic-input', '_meta': META}})
                qualified = f"mcp__{fixture_mcp['name']}__fixture_tool"
                arguments = {'a': 2}
                emit({'method': 'session/request_permission', 'id': fixture_approval_id, 'params': {
                    'sessionId': SESSION, 'title': 'Arithmetic', '_meta': META,
                    'subject': {'type': 'tool_call', 'toolCall': {'toolCallId': 'synthetic-tool',
                                                                  'title': 'Arithmetic', 'rawInput': arguments}},
                    'options': [{'optionId': kind, 'name': kind, 'kind': kind}
                                for kind in ('allow_once', 'allow_always', 'reject_once')]}})
                if not fixture_permission_denied:
                    update('tool_call_update', toolCallId='synthetic-tool', title='Arithmetic', status='pending',
                           rawInput={'toolName': qualified, 'params': arguments},
                           _meta={**META, 'codebuddy.ai/toolName': 'DeferExecuteTool',
                                  'codebuddy.ai/toolArgumentsComplete': True})
                continue
        elif MODE != 'ack_only':
            for _ in range(4000 if MODE == 'long_burst' else 1):
                update('agent_message_chunk', messageId='synthetic-answer', content={'type': 'text', 'text': 'x'*16 if MODE == 'long_burst' else 'synthetic answer'})
            update('state_update', state='idle', stopReason='end_turn')
        result = {'messageId': 'synthetic-input', '_meta': META}
    elif method == 'session/cancel':
        update('state_update', state='idle', stopReason='cancelled')
        continue
    elif method == 'session/close':
        if MODE == 'node_late_session' and request['params']['sessionId'] != SESSION:
            raise RuntimeError('CLOSED_WRONG_SESSION')
        if MODE == 'close_hang':
            continue
    else:
        raise RuntimeError('UNEXPECTED_METHOD')
    emit({'id': request['id'], 'result': result})
# No shim/close: actual stdin EOF is the only normal process shutdown signal.
if MODE == 'late_conflict':
    update('state_update', state='idle', stopReason='cancelled')
if MODE == 'shutdown_hang':
    time.sleep(30)
if MODE == 'exit_nonzero':
    sys.exit(7)
