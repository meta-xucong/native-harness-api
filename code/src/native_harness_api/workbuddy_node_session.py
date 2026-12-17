"""Managed beta16 startup over the separately packaged Node application."""
import time

from .beta15_reducer import check
from .public_sfe_session import PublicSfeSession, account, account_identity_digest, keys, product
from .public_sfe_owned_session import PublicSfeOwnedSession
from .stage_timing import begin_stage, end_stage, record_stage


_DISALLOWED_TOOLS = 'codebuddy.ai/disallowedTools'


class WorkBuddyNodeSession(PublicSfeSession):
    RETAIN_LATE_SESSION_FOR_CLOSE = True
    _BOOTSTRAP_REQUESTS = ('initialize', 'product/read', 'account/read', 'auth/status')
    _SETUP_REQUESTS = (*_BOOTSTRAP_REQUESTS, 'session/new', 'session/set_config_option')
    _NOT_READY_ERRORS = {
        'Server not initialized': 'server_not_initialized',
        'Workspace Product changed during request admission': 'workspace_product_changed',
        'Workspace Product lease is stale': 'workspace_product_lease_stale',
        'Product generation transition failed; restart Agent Harness': 'product_transition_failed',
        'Agent Harness is shutting down': 'harness_shutting_down',
        'Product state changed while Agent work depended on the prior authentication; restart Agent Harness': 'product_auth_changed',
        'Product lifecycle is unavailable': 'product_lifecycle_unavailable',
        'Product projection is unavailable': 'product_projection_unavailable',
        'Managed Product is not ready for this connection profile': 'managed_product_not_ready',
        'Managed Product authentication refresh failed': 'managed_product_auth_refresh_failed',
        'Managed Product startup failed': 'managed_product_not_ready',
        'Product provisioning is required for the current Account binding': 'product_provision_required',
        'External Product provisioning is unavailable': 'external_product_provision_unavailable',
        'Product provisioning is already in progress': 'product_provision_in_progress',
        'Product provision reservation is no longer current': 'product_provision_reservation_stale',
        'ACP v2 Agent profile is not initialized': 'acp_agent_profile_not_initialized',
        'Private ACP v2 child is no longer active': 'private_acp_state_not_ready',
        'Private ACP v2 reverse request arrived before the session response boundary committed': 'private_acp_state_not_ready',
        'Private live update arrived outside the replay response boundary': 'private_acp_state_not_ready',
        'Session MCP attachment is not materialized': 'session_mcp_state_not_ready',
        'Session MCP integration is unavailable': 'session_mcp_state_not_ready',
        'Session attachment is closed': 'session_boundary_not_ready',
        'Session delivery generation changed': 'session_boundary_not_ready',
        'Session response boundary is still pending': 'session_boundary_not_ready',
        'Cannot commit a Subagent attachment rebind while subagent/read replay is active': 'subagent_state_not_ready',
        'Cannot commit a failed Subagent replay transaction': 'subagent_state_not_ready',
        'Cannot commit a root replay while subagent/read replay is active': 'subagent_state_not_ready',
        'Cannot rebind a root session while subagent/read replay is active': 'subagent_state_not_ready',
        'Cannot replay a root session while subagent/read replay is active': 'subagent_state_not_ready',
        'Cannot reset a root session while replay is active': 'subagent_state_not_ready',
        'Subagent replay transaction is failed': 'subagent_state_not_ready',
        'Subagent response boundary changed before it could be read': 'subagent_state_not_ready',
        'CodeBuddy Host operation outcome is unknown': 'host_operation_outcome_unknown',
        'Workspace Product provisioning is unavailable': 'product_provision_required',
    }

    def __init__(self, *, expected_account_digest, capture_account=False, retain_verified_uid=False, product_version='5.9.3',
                 trace_pipe=False, **kwargs):
        super().__init__(expected_account_digest='0' * 64 if capture_account else expected_account_digest, **kwargs)
        self._capture_account = capture_account
        self._retain_verified_uid = retain_verified_uid
        self.identity = None
        self.verified_uid = None
        self.restored_digest = None
        self._product_revision = None
        self._restoring = False
        self._last_setup_step = 'launch'
        self._product_version = product_version
        self._trace_pipe = trace_pipe
        self._session_new_intent_issued = False
        self._bootstrap_timing = None
        self._agent_metering = False
        self._agent_usage = None
        self._agent_usage_received = False
        self._session_tool_denial_supported = False

    def _request(self, method, params, inner=None):
        if method in self._SETUP_REQUESTS:
            self._last_setup_step = method
        if method == 'session/new':
            self._session_new_intent_issued = True
            if self.mcp_handoff is not None and self._session_tool_denial_supported:
                # A downstream terminal request must use the client's MCP tool,
                # never the WorkBuddy host's own shell.
                params = {**params, '_meta': {_DISALLOWED_TOOLS: ['Bash', 'PowerShell']}}
        frame = super()._request(method, params, inner)
        if method in self._BOOTSTRAP_REQUESTS:
            # The next bootstrap request is constructed only after the prior
            # response passes its current-session checks in PublicSfeSession.
            self._end_bootstrap_timing()
            self._bootstrap_timing = begin_stage('harness.bootstrap_rpc', method=method)
        return frame

    def _end_bootstrap_timing(self, *, raised=False):
        end_stage(self._bootstrap_timing, raised=raised)
        self._bootstrap_timing = None

    def new_session(self, cwd):
        if self._agent_metering and self.mcp_handoff is not None:
            return self._command('new_session', cwd, self.mcp_handoff.servers(agentserver=True))
        return super().new_session(cwd)

    def receive(self, frame):
        reply = super().receive(frame)
        if self.ready and self._bootstrap_timing is not None:
            self._end_bootstrap_timing()
        return reply

    def fail(self, reason='transport'):
        self._end_bootstrap_timing(raised=True)
        return super().fail(reason)

    def _rpc_error_detail(self, code, message):
        if code != -32002:
            return None
        return self._NOT_READY_ERRORS.get(message, 'other')

    def _after_initialize(self, result):
        self._agent_metering = (result.get('_meta') or {}).get('native-harness/agent-metering') == 'v1'
        setup = result['capabilities']
        for key in ('agent', 'session', '_meta'):
            setup = setup.get(key) if isinstance(setup, dict) else None
        self._session_tool_denial_supported = isinstance(setup, dict) and setup.get(_DISALLOWED_TOOLS) == {}
        if self._trace_pipe:
            timing = (result.get('_meta') or {}).get('native-harness/named-pipe-timing')
            if type(timing) is dict:
                for field, stage in (('listener_ready_ms', 'harness.pipe_listener_ready'),
                                     ('sdk_import_ms', 'harness.pipe_sdk_import'),
                                     ('child_spawn_ms', 'harness.pipe_child_spawn'),
                                     ('pipe_wait_ms', 'harness.pipe_listener_wait'),
                                     ('sdk_handshake_ms', 'harness.pipe_sdk_handshake')):
                    elapsed = timing.get(field)
                    if type(elapsed) in (int, float) and 0 <= elapsed <= 3600000:
                        record_stage(stage, elapsed_ms=elapsed)
        # Read the managed state directly. The updated notifications describe
        # commits; they are not a startup snapshot and may not be published
        # when the existing account is already present.
        self._restoring = True
        return (self._request('product/read', {}),)

    def _incoming(self, value):
        if self._agent_metering and value['method'] == 'native-harness/agentUsage' and 'id' not in value:
            if self._agent_usage_received:
                self._agent_usage = None
            else:
                self._agent_usage_received = True
                self._agent_usage = value.get('params')
            return ()
        if self._restoring and not self.ready and value['method'] in ('account/updated', 'product/updated'):
            check(keys(value, ('jsonrpc', 'method', 'params')) and self.tick())
            payload = value['params']
            if value['method'] == 'account/updated':
                self._accept_account(payload)
            else:
                # The pinned Harness schema defines product/updated as a
                # complete, secret-free snapshot. During startup it can carry
                # a newer committed Product than the earlier product/read;
                # validate and adopt that snapshot before readiness. Once
                # ready, the base session still fences any Product update.
                self._check_product(payload, accept_revision_change=True)
            return ()
        return super()._incoming(value)

    def _check_product(self, value, *, accept_revision_change=False):
        check(product(value, version=self._product_version))
        revision = value['generation'], value['revision']
        check(self._product_revision is None or revision == self._product_revision or accept_revision_change)
        self._product_revision = revision

    def _accept_account(self, value):
        check(account(value))
        digest = account_identity_digest(value['account'])
        if self.restored_digest is not None:
            check(digest == self.restored_digest)
            return
        check(self._capture_account or digest == self.expected_account_digest)
        self.restored_digest = digest
        if self._retain_verified_uid and digest == self.expected_account_digest:
            self.verified_uid = value['account']['id']
        if self._capture_account:
            who = value['account']
            self.identity = (who['id'], who.get('displayName'), (who.get('organization') or {}).get('id'))

    def _check_account(self, value):
        self._accept_account(value)

    @property
    def awaiting_session_new(self):
        return any(method == 'session/new' for method, _ in self._pending.values())

    def evidence(self):
        result = {**super().evidence(), 'last_setup_step': self._last_setup_step,
                  'account_read_confirmed': self._account,
                  'session_id_observed': self.coordinator.session_id is not None,
                  'session_new_intent_issued': self._session_new_intent_issued}
        reducer = self.coordinator.reducer
        if (reducer is not None and reducer.insert_acknowledged and result['model_confirmed']
                and result['session_close_acknowledged'] and result['outcome'] == 'succeeded'
                and result['turn']['terminal_observed']):
            identity = self.coordinator.session_id, reducer.run_id, self.coordinator.model.current
            usage = (self.usage_evidence.verified_agent_turn(*identity, self._agent_usage)
                     if self._agent_metering else self.usage_evidence.verified_turn(*identity))
            if usage is not None:
                result['usage'] = usage
        return result


class WorkBuddyNodeOwnedSession(PublicSfeOwnedSession):
    def __init__(self, transport, *, product_version='5.9.3', trace_pipe=False):
        super().__init__(transport)
        self.product_version = product_version
        self.trace_pipe = trace_pipe

    def _make_protocol(self, **kwargs):
        return WorkBuddyNodeSession(product_version=self.product_version, trace_pipe=self.trace_pipe, **kwargs)

    def _begin_close(self, deadline):
        self.protocol._end_bootstrap_timing(raised=True)
        if (self.protocol.awaiting_session_new and not self.protocol.tick()
                and self.protocol.failure_code == 'timeout'):
            # Leave the second half of the remaining grace for session/close and EOF.
            wait_until = (time.monotonic() + deadline) / 2
            self._pump_until(lambda: not self.protocol.awaiting_session_new, wait_until, honor_turn=False)
        super()._begin_close(deadline)


class WorkBuddyRecoverySession(WorkBuddyNodeOwnedSession):
    REPORT_INTERRUPTION = True

    def __init__(self, transport, *, capture_account, retain_verified_uid=False, product_version='5.9.3'):
        super().__init__(transport, product_version=product_version)
        self.capture_account = capture_account
        self.retain_verified_uid = retain_verified_uid

    def _make_protocol(self, **kwargs):
        return super()._make_protocol(capture_account=self.capture_account,
                                      retain_verified_uid=self.retain_verified_uid, **kwargs)

    def _stages(self, workspace, model_id, prompt):
        return [(self.protocol.start, lambda: self.protocol.ready)]


class WorkBuddyWarmupSession(WorkBuddyNodeOwnedSession):
    """Open and close an empty session through the official managed protocol."""

    def __init__(self, transport, *, on_ready, retain_verified_uid, product_version):
        super().__init__(transport, product_version=product_version, trace_pipe=True)
        self.on_ready = on_ready
        self.retain_verified_uid = retain_verified_uid

    def _make_protocol(self, **kwargs):
        return super()._make_protocol(retain_verified_uid=self.retain_verified_uid, **kwargs)

    def _stages(self, workspace, model_id, prompt):
        if prompt is not None:
            raise ValueError('Warmup does not accept a prompt')
        bootstrap, create, select, _ = super()._stages(workspace, model_id, prompt)
        open_session, created = create

        def after_bootstrap():
            self.on_ready(self.protocol)
            return open_session()

        return [bootstrap, (after_bootstrap, created), select]
