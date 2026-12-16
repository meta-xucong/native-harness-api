"""Native SFE evidence adapter for Bridge Runner; never a queue or retry engine.

The caller supplies the reviewed launch/account/profile owner as ``invoke``.
This component does not discover software, authenticate, approve tools or enable
production routing. SQLite records only one-shot intent and sanitized evidence.
"""
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import stat

from .native_live_events import LiveEventPump
from .contracts import Binding, MAX_RESULT_BYTES, canonical, digest, identifier, normalize_request, pre_prompt_abort_result
from .public_sfe_session import safe_failed_frame
from .stage_timing import timed_stage
from .workbuddy_chat import OUTPUT_LIMIT_FIELD
from .workbuddy_mcp_handoff import MCPHandoff
from .workbuddy_tool_contract import TOOLS_FIELD, TOOL_ERRORS, TOOL_PERMISSION_REASONS, result_proposals
from .workbuddy_token_usage import METERED_MODELS, measured_usage

PENDING = {'outcome': 'pending', 'liveness': 'unknown', 'code': 'EXECUTION_UNCERTAIN'}


class WorkBuddyAssetRejected(RuntimeError):
    """Raised by the WorkBuddy verifier before any per-task native launch."""

    def __init__(self, error):
        self.code = ('NODE_RUNTIME_TREE_MISMATCH' if error.args == ('NODE_RUNTIME_TREE_MISMATCH',)
                     else 'ASSET_VERIFICATION_FAILED')
        super().__init__(self.code)


def _owned_cleanup_confirmed(value):
    cleanup = value.get('cleanup')
    return (value.get('cleanup_confirmed') is True and value.get('natural_exit_zero') is True
            and type(cleanup) is dict and all(cleanup.get(key) is True for key in
                ('host_exited', 'owned_job_empty', 'handles_closed', 'cleanup_complete', 'io_threads_stopped')))


def _execution_diagnostic(value):
    session = value.get('session') if type(value) is dict else None
    if type(session) is not dict:
        return None
    diagnostic = safe_failed_frame(session.get('first_failed_frame'))
    if diagnostic and diagnostic.get('kind') == 'rpc_error':
        method = diagnostic.get('method')
        product_gate = method == 'auth/status' and diagnostic.get('rpc_error_detail') in (
            'managed_product_auth_refresh_failed', 'managed_product_not_ready')
        opened = session.get('session_new_intent_issued')
        if (method == 'session/new' or product_gate) and session.get('prompt_intent_issued') is False and type(opened) is bool:
            diagnostic['pre_prompt_stop'] = {
                'prompt_intent_issued': False,
                'session_new_intent_issued': opened,
                'owned_cleanup_confirmed': _owned_cleanup_confirmed(value),
            }
            for field in ('session_id_observed', 'session_close_acknowledged'):
                if type(session.get(field)) is bool:
                    diagnostic['pre_prompt_stop'][field] = session[field]
    return diagnostic


def project_workbuddy_node_result(value, model):
    """Project a known pre-prompt stop from this owned invocation's full evidence."""
    if (type(value) is dict and value.get('fault') == 'TURN_NOT_COMPLETED'
            and value.get('launch_attempted') is True and _owned_cleanup_confirmed(value)):
        session = value.get('session')
        if (type(session) is dict and session.get('prompt_intent_issued') is False
                and 'turn' in session and session['turn'] is None):
            opened = session.get('session_new_intent_issued')
            if type(opened) is bool and session.get('session_close_acknowledged') is opened:
                return pre_prompt_abort_result(opened)
    result = project_result(value, model)
    if result['outcome'] == 'succeeded' and model in METERED_MODELS:
        usage = value['session'].get('usage')
        if measured_usage(usage):
            result['usage'] = usage
    return result


def project_result(value, model):
    """Require terminal, model and full owned-lifecycle evidence independently."""
    if type(value) is not dict or value.get('fault') is not None:
        return dict(PENDING)
    session = value.get('session')
    if (type(session) is not dict or session.get('fault') is not None or session.get('model_confirmed') is not True or
            session.get('protocol_ready') is not True or session.get('account_verified') is not True or
            session.get('failure_code') is not None):
        return dict(PENDING)
    turn = session.get('turn')
    if (type(turn) is not dict or turn.get('fault') is not None or
            turn.get('insert_acknowledged') is not True or turn.get('terminal_observed') is not True):
        return dict(PENDING)
    outcome = turn.get('outcome')
    reasons = {'succeeded': ('end_turn', 'refusal', 'max_tokens'),
               'failed': ('error', '_codebuddy.ai/error', 'max_tokens'), 'cancelled': ('cancelled',)}
    if (type(outcome) is not str or outcome not in reasons or turn.get('terminal_reason') not in reasons[outcome]
            or value.get('outcome') != outcome or session.get('outcome') != outcome):
        return dict(PENDING)
    if not _owned_cleanup_confirmed(value):
        return dict(PENDING)
    if turn['terminal_reason'] == 'error' and session.get('session_close_acknowledged') is not True:
        return dict(PENDING)
    try:
        proposals = result_proposals(value)
    except ValueError:
        return dict(PENDING)
    tool_error = value.get('client_tool_error')
    if proposals or tool_error is not None:
        if (session.get('session_close_acknowledged') is not True or session.get('prompt_intent_issued') is not True
                or (proposals and (outcome != 'succeeded' or turn['terminal_reason'] != 'end_turn'))
                or (tool_error is not None and tool_error not in TOOL_ERRORS)):
            return dict(PENDING)
    content = turn.get('text')
    if type(content) is not str:
        return dict(PENDING)
    try:
        if len(content.encode('utf8')) > MAX_RESULT_BYTES:
            return dict(PENDING)
    except UnicodeError:
        return dict(PENDING)
    if outcome == 'succeeded' and not content.strip() and not proposals and tool_error is None:
        return dict(PENDING)
    result = {'outcome': outcome, 'liveness': 'stopped_confirmed',
              'output_blocks': [{'type': 'refusal' if turn['terminal_reason'] == 'refusal' else 'text', 'text': content}] if outcome == 'succeeded' else [],
              'native_completion': {'confirmed': True},
              'model_evidence': {'selected': model, 'reported': model}, 'usage': {'state': 'unknown'}}
    if turn['terminal_reason'] == 'max_tokens' and outcome == 'succeeded':
        result['native_completion']['stop_reason'] = 'max_tokens'
    if outcome == 'failed':
        result['code'] = 'NATIVE_EMPTY_RESULT' if turn['terminal_reason'] == 'max_tokens' else 'NATIVE_FAILED'
    if tool_error is not None:
        result.update(outcome='failed', output_blocks=[], code=tool_error)
        reason = (session.get('first_failed_frame') or {}).get('permission_reason')
        if tool_error == 'CLIENT_TOOL_PERMISSION_DENIED' and reason in TOOL_PERMISSION_REASONS:
            result['tool_error_reason'] = reason
    elif proposals:
        field = 'client_tool_call' if len(proposals) == 1 else 'client_tool_calls'
        result.update(output_blocks=[])
        result[field] = proposals[0] if len(proposals) == 1 else proposals
    return result


class DurableNativeAdapter:
    synthetic = False
    supports_live_events = True

    def __init__(self, root, *, binding=None, bindings=None, resolve, event_horizon=120):
        if (binding is None) == (bindings is None):
            raise ValueError('Explicit binding or bindings required')
        approved = (binding,) if bindings is None else bindings
        if (type(approved) is not tuple or not 1 <= len(approved) <= 32 or
                any(type(b) is not Binding for b in approved) or not callable(resolve) or
                len({b.model_alias for b in approved}) != len(approved) or
                len({b.binding_id for b in approved}) != len(approved)):
            raise ValueError('Explicit unique bindings and invocation owner required')
        self.root = Path(root)
        if not self.root.is_absolute():
            raise ValueError('Existing dedicated absolute evidence directory required')
        self.db = self.root / 'sfe-evidence.sqlite'
        self._check_storage()
        self.bindings, self.resolve = approved, resolve
        self._retained_event_pumps = []
        self.event_horizon = event_horizon
        with self._connect() as con:
            con.execute('CREATE TABLE IF NOT EXISTS evidence (grant_id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL, request_hash TEXT NOT NULL, result TEXT)')

    def _check_storage(self):
        for path in (self.root, *self.root.parents):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Unsafe evidence directory')
        for suffix in ('', '-journal', '-wal', '-shm'):
            path = Path(str(self.db) + suffix)
            try: info = path.lstat()
            except FileNotFoundError: continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    getattr(info, 'st_file_attributes', 0) & 0x400):
                raise ValueError('Unsafe evidence file')

    @contextmanager
    def _connect(self):
        self._check_storage()
        con = sqlite3.connect(self.db, timeout=5)
        con.execute('PRAGMA synchronous=FULL')
        try:
            with con: yield con
        finally: con.close()

    def _identity(self, task, grant, *, require_current=True):
        task_id = identifier(task['remote_task_id'])
        grant_id = identifier(grant['start_grant_id'])
        frozen = task['request']
        request = normalize_request(frozen['client_request'])
        binding = Binding(**frozen['binding'])
        if ((require_current and binding not in self.bindings) or request['model'] != binding.model_alias or
                frozen['messages'] != request['messages'] or digest(request) != task['request_digest']):
            raise ValueError('Task binding/request mismatch')
        if len(request['messages']) != 1 or request['messages'][0]['role'] != 'user':
            raise ValueError('Native local trial supports exactly one user message')
        # Include owner/ledger routing in the immutable execution identity.
        request_hash = digest({'request': request, 'binding': binding.wire(),
                               'identity': task['identity'], 'ledger': task['ledger_instance']})
        return task_id, grant_id, request_hash, request

    def start(self, task, grant, *, publish_event=None):
        task, grant = copy.deepcopy(task), copy.deepcopy(grant)
        task_id, grant_id, fingerprint, request = self._identity(task, grant)
        # Select both functions from the same immutable binding before intent.
        # Recovery below never resolves a current target or loads a vendor.
        with timed_stage('adapter.resolve_target'):
            invoke, projector = self.resolve(Binding(**task['request']['binding']))
        with timed_stage('adapter.intent_persist'), self._connect() as con:
            # BEGIN IMMEDIATE serializes cross-process admission before native IO.
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT task_id,request_hash,result FROM evidence WHERE grant_id=?', (grant_id,)).fetchone()
            if row is not None:
                if row[:2] != (task_id, fingerprint): raise ValueError('Execution identity conflict')
                return json.loads(row[2]) if row[2] is not None else dict(PENDING)
            con.execute('INSERT INTO evidence VALUES(?,?,?,NULL)', (grant_id, task_id, fingerprint))
        # Committed intent survives every exception, interruption or process loss.
        # No exception message or raw vendor evidence is persisted or forwarded.
        pump = None
        diagnostic = None
        try:
            if publish_event is not None:
                pump = LiveEventPump(publish_event, horizon=self.event_horizon)
                self._retained_event_pumps.append(pump)
            model = task['request']['binding']['native_model']
            options = {} if pump is None else {'on_event': pump.enqueue, 'cancellation': pump.failed}
            if OUTPUT_LIMIT_FIELD in request:
                options['max_output_tokens'] = request[OUTPUT_LIMIT_FIELD]
            tool_contract = request.get(TOOLS_FIELD)
            if tool_contract is None:
                evidence = invoke(model_id=model, messages=request['messages'], **options)
            else:
                with MCPHandoff(request, tool_contract).serve() as handoff:
                    if pump is not None:
                        options['on_event'] = lambda event: handoff.publish_preview(event, pump.enqueue)
                    evidence = invoke(model_id=model, messages=request['messages'], mcp_handoff=handoff, **options)
                    proposal, conflict, listed = handoff.seal()
                if type(evidence) is dict:
                    turn = (evidence.get('session') or {}).get('turn') or {}
                    if (evidence.get('session') or {}).get('client_tool_permission_denied') is True:
                        evidence['client_tool_error'] = 'CLIENT_TOOL_PERMISSION_DENIED'
                    elif turn.get('terminal_reason') == 'end_turn':
                        if conflict:
                            evidence['client_tool_error'] = 'CLIENT_TOOL_HANDOFF_CONFLICT'
                        elif proposal is not None:
                            evidence['client_tool_calls' if isinstance(proposal, list) else 'client_tool_call'] = proposal
                        elif handoff.required or not listed or not turn.get('text', '').strip():
                            evidence['client_tool_error'] = 'CLIENT_TOOL_HANDOFF_MISSING'
                    elif turn.get('terminal_reason') == 'max_tokens' and (proposal is not None or handoff.required):
                        evidence['client_tool_error'] = 'CLIENT_TOOL_HANDOFF_INCOMPLETE'
            diagnostic = _execution_diagnostic(evidence)
            result = projector(evidence, model)
        except WorkBuddyAssetRejected as error:
            # The invocation stopped inside asset verification and released its
            # profile lock. No session, prompt or owned process was created.
            diagnostic = {'kind': 'asset_verification_failed', 'code': error.code}
            result = pre_prompt_abort_result(False)
        except Exception:
            result = dict(PENDING)
        if pump is not None:
            completion = result.get('native_completion') if isinstance(result, dict) else None
            terminal_verified = (isinstance(completion, dict) and completion.get('confirmed') is True
                                 and result.get('liveness') == 'stopped_confirmed'
                                 and result.get('outcome') in ('succeeded', 'failed', 'cancelled'))
            # A verified result stays provisional until the original event
            # worker finishes. The transport still has its per-request timeout.
            with timed_stage('adapter.event_drain', terminal_verified=terminal_verified):
                delivery_confirmed = pump.finish(timeout=None) if terminal_verified else pump.finish()
            if not delivery_confirmed:
                result = dict(PENDING)
            if not pump.thread.is_alive():
                self._retained_event_pumps.remove(pump)
        with self._connect() as con:
            updated = con.execute('UPDATE evidence SET result=? WHERE grant_id=? AND result IS NULL',
                                  (canonical(result), grant_id))
            if diagnostic is not None and updated.rowcount:
                # Local-only and additive. Old result rows and reconciliation stay unchanged.
                con.execute('CREATE TABLE IF NOT EXISTS protocol_diagnostics '
                            '(grant_id TEXT PRIMARY KEY, first_failed_frame TEXT NOT NULL)')
                con.execute('INSERT INTO protocol_diagnostics VALUES(?,?)', (grant_id, canonical(diagnostic)))
        return result

    def reconcile(self, task, grant):
        task_id, grant_id, fingerprint, _ = self._identity(task, grant, require_current=False)
        with self._connect() as con:
            row = con.execute('SELECT task_id,request_hash,result FROM evidence WHERE grant_id=?', (grant_id,)).fetchone()
        if row is None: return None
        if row[:2] != (task_id, fingerprint): raise ValueError('Execution identity conflict')
        return json.loads(row[2]) if row[2] is not None else dict(PENDING)


class PublicSfeAdapter(DurableNativeAdapter):
    """Compatibility wrapper: unchanged WorkBuddy evidence and storage contract."""
    def __init__(self, root, *, binding=None, bindings=None, invoke, event_horizon=120):
        if not callable(invoke):
            raise ValueError('Invocation owner required')
        self.invoke = invoke
        super().__init__(root, binding=binding, bindings=bindings,
                         resolve=lambda binding: (invoke, project_result),
                         event_horizon=event_horizon)
