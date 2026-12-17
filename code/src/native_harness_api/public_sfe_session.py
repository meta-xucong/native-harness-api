"""IO-free public beta16 outer Harness wire; single authorized local attempt.

Source: pinned @tencent-ai/agent-harness 0.2.0-beta.16 lib/client/client.js
(9ad4535f109270b404ed393d3774e41eb61babee5b68caa817399235a45c9984),
lib/auth/schemas.d.ts, lib/product/schemas.d.ts, lib/protocol/acp-v2.js.
The owner must validate the vendor/transport, authorize local execution, persist
intent before sending, and own bounded pipes/deadlines/EOF/Job cleanup. This
module never logs in, reads credentials, retries, or proves process quiescence.
"""
import json
import hashlib
import math
import re
import time
from .beta15_reducer import ContractError, REQUEST_ID, ROOT_ID, SUBAGENT, TURN_STOP_REASONS, WORK_STATES, check, snapshot
from .beta15_session import FrameDecodeError, SessionCoordinator, decode_frame
from .beta16_events import Beta16EventProjector, ProjectionError
from .usage_evidence import UsageEvidence
from .workbuddy_chat import MAX_WORKBUDDY_PROMPT_FRAME_BYTES, MAX_WORKBUDDY_REQUEST_BYTES
from .workbuddy_tool_contract import same_arguments, valid_arguments


_FRAME_KINDS = ('invalid_frame', 'invalid_utf8', 'invalid_json', 'invalid_frame_structure', 'invalid_jsonrpc_version',
                'invalid_response', 'unknown_response', 'invalid_request',
                'invalid_notification', 'rpc_error', 'prompt_ack_missing_fields', 'interaction_refused',
                'tool_permission_denied', 'evidence_changed', 'frame_limit')
_FRAME_METHODS = ('initialize', 'product/read', 'account/read', 'auth/status', 'auth/logout', 'session/new',
                  'session/set_config_option', 'session/prompt', 'session/close', 'session/update',
                  'elicitation/create', 'session/request_permission', 'account/updated',
                  'product/updated', 'mcpServer/startupStatus/updated', '$/cancel_request')
_RPC_ERROR_DETAILS = ('server_not_initialized', 'workspace_product_changed',
                      'workspace_product_lease_stale', 'product_transition_failed',
                      'harness_shutting_down', 'product_auth_changed',
                      'product_lifecycle_unavailable', 'product_projection_unavailable',
                      'managed_product_not_ready', 'managed_product_auth_refresh_failed', 'product_provision_required',
                      'external_product_provision_unavailable', 'product_provision_in_progress',
                      'product_provision_reservation_stale', 'acp_agent_profile_not_initialized',
                      'private_acp_state_not_ready', 'session_boundary_not_ready',
                      'session_mcp_state_not_ready', 'subagent_state_not_ready',
                      'host_operation_outcome_unknown', 'other')
_RPC_ERROR_SOURCES = ('sdk_coded_error', 'sdk_exception')
_RPC_SYSTEM_CODES = ('EACCES', 'EPERM', 'ENOENT', 'EIO', 'EPIPE', 'ECONNRESET', 'ETIMEDOUT',
                     'ERR_MODULE_NOT_FOUND', 'ERR_INVALID_ARG_TYPE')
_PROMPT_ACK_FIELDS = ('messageId', '_meta', '_meta.' + REQUEST_ID)
_SESSION_UPDATE_TYPES = ('agent_message', 'agent_message_chunk', 'agent_thought', 'agent_thought_chunk',
                         'available_commands_update', 'config_option_update', 'notice', 'plan_update',
                         'session_info_update', 'state_update', 'subagent_update', 'tool_call_update',
                         'tool_call_content_chunk', 'usage_update', 'user_message', 'user_message_chunk',
                         '_codebuddy.ai/error')
_UPDATE_STAGES = ('envelope', 'projection', 'coordinator', 'turn_reducer')
_TOOL_NAME = 'codebuddy.ai/toolName'
_TOOL_ARGUMENTS_COMPLETE = 'codebuddy.ai/toolArgumentsComplete'
_DEFERRED_TOOL = 'DeferExecuteTool'
TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS = 1.0
_TOOL_UPDATE_TYPES = ('tool_call', 'tool_call_update')
_PERMISSION_REASONS = ('missing_tool_evidence', 'subject_mismatch', 'option_unavailable', 'outside_tool_scope')
_PERMISSION_DETAILS = ('turn_identity', 'subject_shape', 'subject_metadata', 'sandbox_subject',
                       'tool_update_conflict_or_terminal', 'deferred_envelope', 'tool_name', 'tool_arguments')
_TOOL_DISPLAY_METADATA = ('codebuddy.ai/traceId', 'codebuddy.ai/timestamp')


def safe_failed_frame(value):
    """Project an allowlisted diagnostic without frame text or wire identifiers."""
    if type(value) is not dict or value.get('kind') not in _FRAME_KINDS:
        return None
    result = {'kind': value['kind']}
    if value.get('method') in _FRAME_METHODS:
        result['method'] = value['method']
    if result['kind'] == 'rpc_error':
        code = value.get('rpc_error_code')
        if type(code) is int and abs(code) <= (1 << 53) - 1:
            result['rpc_error_code'] = code
        detail = value.get('rpc_error_detail')
        if detail in _RPC_ERROR_DETAILS:
            result['rpc_error_detail'] = detail
        source = value.get('rpc_error_source')
        if source in _RPC_ERROR_SOURCES:
            result['rpc_error_source'] = source
            system_code = value.get('rpc_system_code')
            if source == 'sdk_exception' and system_code in _RPC_SYSTEM_CODES:
                result['rpc_system_code'] = system_code
    if result['kind'] == 'prompt_ack_missing_fields':
        fields = value.get('missing_fields')
        if type(fields) in (list, tuple):
            result['missing_fields'] = [field for field in _PROMPT_ACK_FIELDS if field in fields]
    if result['kind'] == 'tool_permission_denied' and value.get('permission_reason') in _PERMISSION_REASONS:
        result['permission_reason'] = value['permission_reason']
        if value.get('permission_detail') in _PERMISSION_DETAILS:
            result['permission_detail'] = value['permission_detail']
    if result['kind'] == 'invalid_notification' and result.get('method') == 'session/update':
        stage = value.get('update_stage')
        if stage in _UPDATE_STAGES:
            result['update_stage'] = stage
            kind = value.get('update_type')
            result['update_type'] = kind if kind in _SESSION_UPDATE_TYPES else 'other'
            state = value.get('state_update')
            if kind == 'state_update' and isinstance(state, dict):
                result['state_update'] = {
                    'state': state['state'] if state.get('state') in (*WORK_STATES, 'missing') else 'other',
                    'stop_reason': (state['stop_reason'] if state.get('stop_reason') in (*TURN_STOP_REASONS, 'missing')
                                    else 'other'),
                    'has_request_id': state.get('has_request_id') is True,
                    'after_terminal': state.get('after_terminal') is True,
                }
    return result


def _missing_prompt_ack_fields(result):
    if type(result) is not dict:
        return ()
    missing = ['messageId'] if 'messageId' not in result else []
    if '_meta' not in result:
        missing.append('_meta')
    elif type(result['_meta']) is dict and REQUEST_ID not in result['_meta']:
        missing.append('_meta.' + REQUEST_ID)
    return missing


def _session_update_type(params):
    update = params.get('update') if type(params) is dict else None
    return update.get('sessionUpdate') if type(update) is dict else None


def keys(v, required, optional=()):
    return type(v) is dict and set(required) <= v.keys() <= set(required) | set(optional)


def meta(v):
    return '_meta' not in v or v['_meta'] is None or type(v['_meta']) is dict


def string(v):
    return type(v) is str and 0 < len(v) <= 4096


def root_turn_metadata(value, run):
    return (type(value) is dict and string(run) and value.get(REQUEST_ID) == run
            and value.get(ROOT_ID, run) == run and SUBAGENT not in value)


def _resolved_client_tool(name, arguments):
    if name == _DEFERRED_TOOL:
        if not keys(arguments, ('toolName', 'params')):
            return None
        name, arguments = arguments['toolName'], arguments['params']
    if not string(name) or name == _DEFERRED_TOOL or not valid_arguments(arguments):
        return None
    return {'name': name, 'arguments': arguments}


def product(v, *, version='5.9.3'):
    required = ('state', 'mode', 'generation', 'revision', 'productName', 'applicationName',
                'productVersion', 'networkEnvironment', 'deploymentType', 'defaultFolderName',
                'freshness', 'links', 'productFeatures', 'featureToggles')
    return (keys(v, required, ('_meta',)) and meta(v) and v['state'] == 'ready'
            and v['mode'] == 'managed' and v['productName'] == v['applicationName'] == 'WorkBuddy'
            and v['productVersion'] == version and type(v['generation']) in (int, float)
            and string(v['revision']) and v['freshness'] in ('fresh', 'cached', 'degraded')
            and all(v[k] is None or type(v[k]) is str for k in ('networkEnvironment', 'deploymentType', 'defaultFolderName'))
            and keys(v['links'], (), ('documentation', 'home', 'privacy', 'support', 'terms'))
            and all(type(x) is str for x in v['links'].values())
            and all(type(v[k]) is dict and all(type(x) is bool for x in v[k].values())
                    for k in ('productFeatures', 'featureToggles')))


def account(v):
    if not (keys(v, ('state', 'mode', 'account'), ('_meta',)) and meta(v)
            and v['state'] == 'authenticated' and v['mode'] == 'managed'):
        return False
    a = v['account']
    if not (keys(a, ('id',), ('displayName', 'avatarUrl', 'authMethodId', 'organization', 'department', 'providerIdentity')) and string(a['id'])):
        return False
    for key in ('displayName', 'avatarUrl', 'authMethodId', 'department'):
        if a.get(key) is not None and type(a[key]) is not str:
            return False
    org = a.get('organization')
    if org is not None and not (keys(org, ('id',), ('displayName',)) and string(org['id'])
                              and (org.get('displayName') is None or type(org['displayName']) is str)):
        return False
    p = a.get('providerIdentity')
    if 'providerIdentity' in a and not (keys(p, ('accountType',), ('idp', 'oneidAccountId'))
                                      and all(type(x) is str for x in p.values())):
        return False
    return True


def account_identity_digest(identity):
    """Versioned stable account binding, not authentication or a secret.

    Input is account identity (not account/read snapshot). Unknown fields,
    credentials and malformed/null providerIdentity are rejected. Display values
    are validated but excluded; absent optional stable fields normalize to null.
    """
    identity = snapshot(identity, 65536)[0]
    check(account({'state': 'authenticated', 'mode': 'managed', 'account': identity}))
    def bounded(v):
        if type(v) is str:
            return len(v) <= 4096
        if type(v) is dict:
            return all(bounded(x) for x in v.values())
        return v is None
    check(bounded(identity))
    provider = identity.get('providerIdentity')
    if provider is not None:
        check(all(k not in provider or string(provider[k]) for k in ('idp', 'oneidAccountId')))
    stable = dict(id=identity['id'], authMethodId=identity.get('authMethodId'),
                  organizationId=(identity.get('organization') or {}).get('id'),
                  providerIdentity=provider)
    try:
        raw = json.dumps(stable, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    except (ValueError, UnicodeError, TypeError):
        raise ContractError('PUBLIC_ACCOUNT_IDENTITY_REJECTED') from None
    return hashlib.sha256(b'native-harness-public-account-v1\0' + raw).hexdigest()


class PublicSfeSession:
    """Serialized state machine. All outputs are intents, not sent commands.

    receive accepts one bounded complete UTF-8 JSON frame (newline optional).
    Returned tuples contain encoded NDJSON frames. Account identity is discarded.
    Session methods are explicit so the owner can persist each intent first.
    """

    RETAIN_LATE_SESSION_FOR_CLOSE = False

    def __init__(self, *, deadline, expected_account_digest, clock=time.monotonic, max_frames=65536,
                 max_bytes=64 * 1024 * 1024, on_event=None, mcp_handoff=None):
        check(type(max_frames) is int and 0 < max_frames <= 65536)
        check(type(max_bytes) is int and 0 < max_bytes <= 64 * 1024 * 1024)
        check(type(expected_account_digest) is str and re.fullmatch(r'[0-9a-f]{64}', expected_account_digest) is not None)
        self.expected_account_digest = expected_account_digest
        self.mcp_handoff = mcp_handoff
        self.coordinator = SessionCoordinator(deadline=deadline, clock=clock, on_event=on_event,
                                              reducer_max_events=max_frames, reducer_max_bytes=max_bytes,
                                              client_tools=mcp_handoff is not None,
                                              prompt_max_chars=MAX_WORKBUDDY_REQUEST_BYTES,
                                              prompt_max_frame_bytes=MAX_WORKBUDDY_PROMPT_FRAME_BYTES)
        self.projector = Beta16EventProjector(max_events=max_frames, max_bytes=max_bytes)
        self.usage_evidence = UsageEvidence(max_events=max_frames)
        self.max_frames, self.max_bytes = max_frames, max_bytes
        self.frames_received = self.bytes_received = self.frames_sent = 0
        self.failure_code = None
        self._first_failed_frame = None
        self._mcp_tool_updates = {}
        self._waiting_tool_permission = None
        self._tool_permission_denied = False
        self._started = self._ready = self._account = False
        self._next = 1
        self._pending = {}

    @property
    def ready(self):
        return self._ready and not self.failure_code and not self.coordinator.fault

    def fail(self, reason='transport'):
        if not self.failure_code:
            self.failure_code = reason if reason in ('timeout', 'eof', 'transport', 'protocol', 'interaction_refused',
                'evidence_changed', 'limit', 'rpc_error', 'prompt_ack_missing_fields') else 'transport'
        self._ready = False
        self.coordinator.disconnect()
        return ()

    def _fail_frame(self, kind, method=None, *, reason='protocol', **details):
        if self._first_failed_frame is None:
            self._first_failed_frame = safe_failed_frame(dict(kind=kind, method=method, **details))
        return self.fail(reason)

    def _rpc_error_detail(self, code, message):
        return None

    def tick(self):
        if not self.coordinator.tick():
            self.fail('timeout')
        return not self.failure_code

    def _emit(self, v):
        self.frames_sent += 1
        check(self.frames_sent <= 32)
        is_prompt = v.get('method') == 'session/prompt'
        raw = json.dumps(v, ensure_ascii=not is_prompt, allow_nan=False, separators=(',', ':')).encode() + b'\n'
        check(len(raw) <= (MAX_WORKBUDDY_PROMPT_FRAME_BYTES if is_prompt else 262144))
        return raw

    def _request(self, method, params, inner=None):
        number = self._next
        self._next += 1
        self._pending[number] = (method, inner)
        return self._emit(dict(jsonrpc='2.0', id=number, method=method, params=params))

    def start(self):
        try:
            check(not self._started and self.tick())
            self._started = True
            return (self._request('initialize', dict(protocolVersion=1,
                clientInfo=dict(name='native-harness-local-session', version='1'),
                capabilities=dict(agent=dict(elicitation=dict(form={}, url={})),
                                  config=dict(warning={}), account=dict(mode='managed'), product=dict(mode='managed')))),)
        except (ContractError, ValueError):
            return self.fail('protocol')

    def _command(self, method, *args, cleanup=False):
        try:
            check(self._started and (cleanup or self.ready and self.tick()))
            intent = getattr(self.coordinator, method)(*args)
            if 'id' in intent:
                return (self._request(intent['method'], intent['params'], intent['id']),)
            return (self._emit({'jsonrpc': '2.0', **intent}),)
        except (ContractError, ValueError):
            return self.fail('protocol')

    def new_session(self, cwd):
        return self._command('new_session', cwd, self.mcp_handoff.servers()) if self.mcp_handoff else self._command('new_session', cwd)
    def select_model(self, model_id): return self._command('select_model', model_id)
    def prompt(self, text):
        frames = self._command('prompt', text)
        if frames and self.mcp_handoff:
            self.mcp_handoff.arm()
        return frames
    def cancel(self):
        pending = self._finish_tool_permission('missing_tool_evidence', cancel_turn=False)
        return (*pending, *self._command('cancel', cleanup=True))
    def close_session(self): return self._command('close_session', cleanup=True)

    def _after_initialize(self, result):
        return (self._request('product/read', {}),)

    def _check_product(self, value):
        check(product(value))

    def _check_account(self, value):
        check(account(value) and account_identity_digest(value['account']) == self.expected_account_digest)

    def _check_auth_status(self, authenticated):
        check(authenticated is True)

    def receive(self, frame):
        kind, method = 'invalid_frame_structure', None
        v = None
        try:
            check(self._started)
            self.frames_received += 1
            check(type(frame) is bytes)
            self.bytes_received += len(frame)
            if self.frames_received > self.max_frames or self.bytes_received > self.max_bytes:
                return self._fail_frame('frame_limit', reason='limit')
            v = decode_frame(frame)
            if v.get('jsonrpc') != '2.0':
                return self._fail_frame('invalid_jsonrpc_version')
            if 'method' in v:
                kind = 'invalid_request' if 'id' in v else 'invalid_notification'
                method = v['method']
                return self._incoming(v)
            kind = 'invalid_response'
            check(type(v.get('id')) is int)
            entry = self._pending.get(v['id'])
            if entry is None:
                return self._fail_frame('unknown_response')
            method, inner = entry
            if 'error' in v:
                check(keys(v, ('jsonrpc', 'id', 'error')) and keys(v['error'], ('code', 'message'), ('data',)))
                error = v['error']
                check(type(error['code']) is int and type(error['message']) is str)
                self._pending.pop(v['id'])
                details = {'rpc_error_code': error['code']}
                detail = self._rpc_error_detail(error['code'], error['message'])
                if detail is not None:
                    details['rpc_error_detail'] = detail
                data = error.get('data')
                if type(data) is dict:
                    details['rpc_error_source'] = data.get('native-harness/error-source')
                    details['rpc_system_code'] = data.get('native-harness/system-code')
                return self._fail_frame('rpc_error', method, reason='rpc_error', **details)
            check(keys(v, ('jsonrpc', 'id', 'result')))
            self._pending.pop(v['id'])
            if inner is not None:
                late_session = (self.RETAIN_LATE_SESSION_FOR_CLOSE and method == 'session/new'
                                and self.failure_code in (None, 'timeout'))
                check(method == 'session/close' or not self.failure_code or late_session)
                self.coordinator.response({'id': inner, 'result': v['result']},
                                          retain_late_session_for_close=late_session)
                if self.coordinator.fault and not self.failure_code:
                    if self.coordinator.fault == 'TIMEOUT':
                        return self.fail('timeout' if late_session else 'protocol')
                    if method == 'session/prompt':
                        missing = _missing_prompt_ack_fields(v['result'])
                        if missing:
                            return self._fail_frame('prompt_ack_missing_fields', method,
                                                    reason='prompt_ack_missing_fields', missing_fields=missing)
                        reducer = self.coordinator.reducer
                        if self.coordinator.fault == 'TURN_INDETERMINATE' and reducer.fault != 'INVALID_ACK':
                            return self._fail_frame('invalid_notification', 'session/update',
                                                    update_stage='turn_reducer',
                                                    update_type=reducer.failed_update_kind,
                                                    state_update=reducer.failed_state_update)
                    return self._fail_frame(kind, method)
                return self.poll_tool_permission() if method == 'session/prompt' else ()
            check(not self.failure_code and self.tick())
            r = v['result']
            if method == 'initialize':
                check(keys(r, ('protocolVersion', 'serverInfo', 'capabilities', 'authMethods'), ('_meta',)) and meta(r))
                check(type(r['protocolVersion']) is int and r['protocolVersion'] == 1)
                info = r['serverInfo']
                check(keys(info, ('name', 'version'), ('title',)) and info['name'] == '@genie/agent-harness' and string(info['version']))
                check('title' not in info or type(info['title']) is str)
                check(type(r['capabilities']) is dict and r['authMethods'] == [{'description': None, 'methodId': 'workbuddy-desktop', 'name': 'TencentCloud', 'type': 'agent'}])
                return (self._emit(dict(jsonrpc='2.0', method='initialized', params={})), *self._after_initialize(r))
            if method == 'product/read':
                self._check_product(r)
                return (self._request('account/read', {}),)
            if method == 'account/read':
                self._check_account(r)
                self._account = True
                return (self._request('auth/status', {}),)
            if method != 'auth/status':
                return self._other_bootstrap_response(method, r)
            check(keys(r, ('authenticated',), ('message', '_meta')) and meta(r)
                  and type(r['authenticated']) is bool and (r.get('message') is None or type(r['message']) is str))
            self._check_auth_status(r['authenticated'])
            return self._after_auth_status()
        except FrameDecodeError as failure:
            return self._fail_frame(failure.kind)
        except (ContractError, ProjectionError, ValueError, TypeError, OverflowError, RecursionError):
            if kind == 'invalid_notification' and method == 'session/update':
                return self._fail_frame(kind, method, update_stage='envelope',
                                        update_type=_session_update_type(v.get('params')))
            return self._fail_frame(kind, method)

    def _after_auth_status(self):
        self._ready = True
        return ()

    def _other_bootstrap_response(self, method, result):
        check(False)

    def _incoming(self, v):
        if v['method'] == '$/cancel_request':
            check(keys(v, ('jsonrpc', 'method', 'params')) and keys(v['params'], ('requestId',), ('_meta',))
                  and meta(v['params']))
            request_id = v['params']['requestId']
            check(request_id is None or type(request_id) in (str, int)
                  or type(request_id) is float and math.isfinite(request_id))
            if (self._waiting_tool_permission is not None and type(request_id) is int
                    and request_id == self._waiting_tool_permission[0]):
                self._waiting_tool_permission = None
                self.mcp_handoff.seal()
            return ()
        if 'id' in v:
            check(keys(v, ('jsonrpc', 'id', 'method', 'params')) and type(v['id']) is int
                  and 0 <= v['id'] <= 2147483647 and type(v['params']) is dict)
            check(v['method'] in ('elicitation/create', 'session/request_permission'))
            if (v['method'] == 'session/request_permission' and self.mcp_handoff and self.ready
                    and self.tick() and self.coordinator.phase == 'running'
                    and v['params'].get('sessionId') == self.coordinator.session_id):
                return self._tool_permission(v['id'], v['params'])
            result = {'action': 'cancel'} if v['method'] == 'elicitation/create' else {'outcome': {'outcome': 'cancelled'}}
            response = self._emit(dict(jsonrpc='2.0', id=v['id'], result=result))
            self._fail_frame('interaction_refused', v['method'], reason='interaction_refused')
            return (response,)
        check(keys(v, ('jsonrpc', 'method', 'params')))
        if self.mcp_handoff and v['method'] == 'mcpServer/startupStatus/updated':
            params = v['params']
            check(keys(params, ('threadId', 'name', 'status', 'error', 'failureReason'))
                  and (params['threadId'] is None or string(params['threadId'])) and string(params['name'])
                  and params['status'] in ('starting', 'ready', 'failed', 'cancelled')
                  and (params['error'] is None or type(params['error']) is str and len(params['error']) <= 4096)
                  and params['failureReason'] in (None, 'reauthenticationRequired'))
            return ()  # Display-only notice. The authenticated MCP catalog supplies readiness evidence.
        if v['method'] in ('account/updated', 'product/updated'):
            return self._fail_frame('evidence_changed', v['method'], reason='evidence_changed')
        check(not self.failure_code and self.ready and v['method'] == 'session/update' and self.tick())
        params = v['params']
        update_type = _session_update_type(params)
        try:
            projected = self.projector.project(params)
        except ProjectionError:
            return self._fail_frame('invalid_notification', v['method'], update_stage='projection',
                                    update_type=update_type)
        self.usage_evidence.observe(params)
        if projected is not None:
            self.coordinator.update(projected)
            if self.coordinator.fault:
                stage = 'turn_reducer' if self.coordinator.fault == 'TURN_INDETERMINATE' else 'coordinator'
                reducer = self.coordinator.reducer
                return self._fail_frame('invalid_notification', v['method'], update_stage=stage,
                                        update_type=update_type,
                                        state_update=reducer.failed_state_update if reducer is not None else None)
            if self.mcp_handoff and self.coordinator.phase == 'running':
                self._remember_tool_call(projected)
        return self.poll_tool_permission()

    def _remember_tool_call(self, event):
        update = event['update']
        if (event['sessionId'] != self.coordinator.session_id or update['sessionUpdate'] not in _TOOL_UPDATE_TYPES
                or not string(update.get('toolCallId'))):
            return
        metadata = update.get('_meta')
        if type(metadata) is not dict:
            return
        event_run = metadata.get(REQUEST_ID)
        if not root_turn_metadata(metadata, self.coordinator.reducer.run_id or event_run):
            return
        key = (event_run, update['toolCallId'])
        prior = self._mcp_tool_updates.get(key)
        if prior is None and key in self._mcp_tool_updates:
            return  # A settled or conflicting call cannot return to pending.
        name = metadata.get(_TOOL_NAME)
        blocked = bool(update.get('locations') or metadata.get('codebuddy.ai/sandboxIntercept'))
        if blocked or update.get('status') not in (None, 'pending'):
            self._mcp_tool_updates[key] = None
            return
        if metadata.get(_TOOL_ARGUMENTS_COMPLETE) is not True:
            if prior is not None and 'rawInput' in update:
                snapshot = _resolved_client_tool(name or prior['name'], update['rawInput'])
                if (metadata.get(_TOOL_ARGUMENTS_COMPLETE) is False or snapshot is None
                        or snapshot['name'] != prior['name']
                        or not same_arguments(snapshot['arguments'], prior['arguments'])):
                    # Wait for complete input after a partial replacement.
                    prior['ready'] = False
            return
        if 'rawInput' not in update:
            # Sparse notifications are supplemental and cannot supply new approval evidence.
            return
        if not string(name) or update.get('status') is None and prior is None:
            if prior is not None:
                prior['ready'] = False
            return
        call = _resolved_client_tool(name, update['rawInput'])
        if (call is None or update.get('name') not in (None, name, call['name'])
                or prior is not None and (call['name'] != prior['name']
                    or not same_arguments(call['arguments'], prior['arguments']))):
            self._mcp_tool_updates[key] = None
            return
        self._mcp_tool_updates[key] = {**call, 'ready': True}

    def _permission_rejection(self, params):
        run = self.coordinator.reducer.run_id
        subject = params.get('subject')
        tool = subject.get('toolCall') if type(subject) is dict and subject.get('type') == 'tool_call' else None
        metadata = params.get('_meta')
        identity = metadata.get(REQUEST_ID) if type(metadata) is dict else None
        if not root_turn_metadata(metadata, run or identity):
            return 'subject_mismatch', 'turn_identity'
        if type(tool) is not dict or not string(tool.get('toolCallId')) or not valid_arguments(tool.get('rawInput')):
            return 'subject_mismatch', 'subject_shape'
        tool_meta = tool.get('_meta')
        if tool.get('locations') or isinstance(tool_meta, dict) and tool_meta.get('codebuddy.ai/sandboxIntercept'):
            return 'subject_mismatch', 'sandbox_subject'
        if tool_meta is not None and (not keys(tool_meta, (_TOOL_NAME,), _TOOL_DISPLAY_METADATA)
                or not string(tool_meta[_TOOL_NAME])):
            return 'subject_mismatch', 'subject_metadata'
        options = params.get('options')
        if (type(options) is not list or not 1 <= len(options) <= 32
                or not all(type(option) is dict and string(option.get('optionId')) for option in options)
                or sum(option.get('kind') == 'allow_once' for option in options) != 1
                or [option.get('kind') for option in options if option['optionId'] == 'allow_once'] != ['allow_once']):
            return 'option_unavailable', None
        # The SDK may omit the name from the permission request. Require
        # independent, complete evidence from the same WorkBuddy turn.
        key = (run, tool['toolCallId'])
        if key not in self._mcp_tool_updates:
            return 'missing_tool_evidence', None
        update = self._mcp_tool_updates[key]
        if update is None:
            return 'subject_mismatch', 'tool_update_conflict_or_terminal'
        if not update['ready']:
            return 'missing_tool_evidence', None
        declared_names = [name for name in (tool.get('name'), (tool_meta or {}).get(_TOOL_NAME)) if name is not None]
        args = tool['rawInput']
        if _DEFERRED_TOOL in declared_names:
            resolved = _resolved_client_tool(_DEFERRED_TOOL, args)
            if resolved is None:
                return 'subject_mismatch', 'deferred_envelope'
            args = resolved['arguments']
            declared_names = [resolved['name'] if name == _DEFERRED_TOOL else name for name in declared_names]
        if any(name != update['name'] for name in declared_names):
            return 'subject_mismatch', 'tool_name'
        if not same_arguments(args, update['arguments']):
            return 'subject_mismatch', 'tool_arguments'
        if not self.mcp_handoff.authorize_once(update['name'], args, tool['toolCallId']):
            return 'outside_tool_scope', None
        return None, None

    def _tool_permission(self, rpc_id, params):
        if self._waiting_tool_permission is not None:
            pending_id = self._waiting_tool_permission[0]
            frames = self._finish_tool_permission('outside_tool_scope')
            return frames if rpc_id == pending_id else (*frames, self._permission_reply(rpc_id, 'outside_tool_scope'))
        if self._tool_permission_denied:
            return (self._permission_reply(rpc_id, 'outside_tool_scope'),)
        self.mcp_handoff.require_permission()
        deadline = self.coordinator.clock() + TOOL_PERMISSION_EVIDENCE_WAIT_SECONDS
        self._waiting_tool_permission = (rpc_id, params, deadline)
        return self.poll_tool_permission()

    def poll_tool_permission(self):
        if self._waiting_tool_permission is None:
            return ()
        _, params, expires = self._waiting_tool_permission
        if not self.ready or self.coordinator.phase != 'running' or self.coordinator.reducer.cancel_requested:
            return self._finish_tool_permission('missing_tool_evidence', cancel_turn=False)
        if self.coordinator.clock() >= expires:
            return self._finish_tool_permission('missing_tool_evidence')
        reason, detail = self._permission_rejection(params)
        return () if reason == 'missing_tool_evidence' else self._finish_tool_permission(reason, detail=detail)

    def _permission_reply(self, rpc_id, reason):
        result = {'outcome': 'cancelled'} if reason else {'outcome': 'selected', 'optionId': 'allow_once'}
        return self._emit(dict(jsonrpc='2.0', id=rpc_id, result={'outcome': result}))

    def _finish_tool_permission(self, reason, *, detail=None, cancel_turn=True):
        if self._waiting_tool_permission is None:
            return ()
        rpc_id, _, _ = self._waiting_tool_permission
        self._waiting_tool_permission = None
        response = self._permission_reply(rpc_id, reason)
        if reason is None:
            return (response,)
        self._tool_permission_denied = True
        self.mcp_handoff.seal()
        if self._first_failed_frame is None:
            self._first_failed_frame = safe_failed_frame({'kind': 'tool_permission_denied',
                'method': 'session/request_permission', 'permission_reason': reason, 'permission_detail': detail})
        # The reverse reply does not close the turn. Wait for this turn's own
        # terminal update and insertion receipt before reporting a final error.
        return (response, *(self._command('cancel', cleanup=True) if cancel_turn else ()))

    def evidence(self):
        result = self.coordinator.evidence()
        reducer = self.coordinator.reducer
        result['metering_evidence'] = self.usage_evidence.summary(
            self.coordinator.session_id, None if reducer is None else reducer.run_id,
            accepted=reducer is not None and reducer.insert_acknowledged,
            terminal_observed=reducer is not None and reducer.evidence()['terminal_observed'])
        result.update(protocol_ready=self.ready, account_verified=self.ready and self._account,
                      failure_code=self.failure_code, frames_received=self.frames_received,
                      bytes_received=self.bytes_received, frames_sent=self.frames_sent,
                      owned_cleanup_confirmed=False)
        if self._first_failed_frame is not None:
            result['first_failed_frame'] = safe_failed_frame(self._first_failed_frame)
        if self._tool_permission_denied:
            result['client_tool_permission_denied'] = True
        return result
