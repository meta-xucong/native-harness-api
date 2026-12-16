"""Per-turn MCP catalog and proposal receiver. The client owns tool execution."""

from contextlib import contextmanager
import hmac
from secrets import token_hex
from threading import Lock, Thread

from .contracts import canonical
from .errors import ChannelError
from .http_server import bearer, make_server
from .workbuddy_tool_contract import MAX_TOOL_PROPOSALS, PARENT_FIELD, allow_client_tools, same_client_call

PROTOCOL_VERSIONS = {'2025-03-26', '2025-06-18', '2025-11-25', '2026-07-28'}


class MCPHandoff:
    def __init__(self, request, contract):
        self.request = request
        self.tools = contract['tools']
        self.required = contract['required']
        self.token = token_hex(32)
        self.server_name = 'native_client_' + token_hex(8)
        self.lock = Lock()
        self.permission_requested = False
        self.approved_calls = {}
        self.proposals = []
        self.conflict = False
        self.catalog_listed = False
        self.tool_reply_started = False
        self.arm_enabled = False
        self.host = None

    @contextmanager
    def serve(self):
        with make_server(self, exclusive=True) as server:
            self.host = f'127.0.0.1:{server.server_port}'
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
            thread.start()
            try:
                yield self
            finally:
                self.seal()
                server.shutdown()
                thread.join()

    def servers(self, *, agentserver=False):
        server = {'name': self.server_name, 'type': 'http', 'url': f'http://{self.host}/mcp',
                  'headers': [{'name': 'Authorization', 'value': 'Bearer ' + self.token}]}
        # The pinned AgentServer can include a small proposal catalog in its first
        # model request. Keep larger catalogs and already answered turns deferred.
        if (agentserver and PARENT_FIELD not in self.request and len(self.tools) == 1
                and len(canonical(self.tools).encode('utf-8')) <= 8192):
            server['_meta'] = {'defer_loading': False}
        return [server]

    def arm(self):
        with self.lock:
            self.arm_enabled = True

    def require_permission(self):
        with self.lock:
            self.permission_requested = True

    def authorize_once(self, qualified_name, arguments, call_id):
        prefix = f'mcp__{self.server_name}__'
        if not isinstance(qualified_name, str) or not qualified_name.startswith(prefix):
            return False
        call = {'name': qualified_name.removeprefix(prefix), 'arguments': arguments}
        with self.lock:
            if not self.arm_enabled or not self.catalog_listed or not allow_client_tools(self.request, call):
                return False
            previous = self.approved_calls.get(call_id)
            if previous is not None:
                return same_client_call(previous, call)
            if (len(self.approved_calls) >= MAX_TOOL_PROPOSALS or any(
                    not any(same_client_call(approved, proposal) for approved in self.approved_calls.values())
                    for proposal in self.proposals)):
                return False
            self.approved_calls[call_id] = call
            return True

    def seal(self):
        with self.lock:
            self.arm_enabled = False
            proposal = self.proposals[:] if len(self.proposals) > 1 else next(iter(self.proposals), None)
            incomplete = any(not any(same_client_call(call, actual) for actual in self.proposals)
                             for call in self.approved_calls.values())
            return proposal, self.conflict or (bool(self.proposals) and incomplete), self.catalog_listed

    def publish_preview(self, event, publish):
        if event['type'] not in ('text_delta', 'text_snapshot'):
            return publish(event)
        with self.lock:
            if self.tool_reply_started:
                return True
        return publish({**event, 'client_visible': True})

    def handle(self, method, path, headers, body):
        if not hmac.compare_digest(bearer(headers), self.token):
            raise ChannelError('UNAUTHORIZED', 401)
        if headers.get('Host') != self.host or headers.get('Origin') is not None:
            raise ChannelError('INVALID_MCP_ORIGIN', 403)
        if path != '/mcp':
            raise ChannelError('NOT_FOUND', 404)
        if method != 'POST':
            return 405, None, {'Allow': 'POST'}
        if (not isinstance(body, dict) or body.get('jsonrpc') != '2.0'
                or not isinstance(body.get('method'), str) or not isinstance(body.get('params', {}), dict)):
            raise ChannelError('INVALID_MCP_REQUEST', 400)
        rpc, params = body['method'], body.get('params', {})
        if 'id' not in body:
            if rpc.startswith('notifications/'):
                return 202, None, {}
            raise ChannelError('INVALID_MCP_REQUEST', 400)
        call_id = body['id']
        if type(call_id) not in (str, int):
            raise ChannelError('INVALID_MCP_REQUEST', 400)
        response = {'jsonrpc': '2.0', 'id': call_id}
        if rpc == 'initialize':
            version = params.get('protocolVersion')
            result = {'protocolVersion': version if isinstance(version, str) and version in PROTOCOL_VERSIONS else '2025-11-25',
                      'capabilities': {'tools': {}}, 'serverInfo': {'name': 'native-client-handoff', 'version': '1'}}
        elif rpc == 'ping':
            result = {}
        elif rpc == 'tools/list':
            with self.lock:
                self.catalog_listed = True
            result = {'tools': self.tools}
        elif rpc == 'tools/call':
            result = self._receive(params)
        else:
            return 200, {**response, 'error': {'code': -32601, 'message': 'Method not found'}}, {}
        return 200, {**response, 'result': result}, {}

    def _receive(self, params):
        proposal = {'name': params.get('name'), 'arguments': params.get('arguments', {})}
        with self.lock:
            # Both the accepted and rejected MCP replies can be echoed by the model.
            self.tool_reply_started = True
            accepted = self.arm_enabled and self.catalog_listed and allow_client_tools(self.request, proposal)
            if accepted:
                duplicate = any(same_client_call(call, proposal) for call in self.proposals)
                if self.permission_requested:
                    accepted = any(same_client_call(call, proposal) for call in self.approved_calls.values())
                    self.conflict |= not accepted and bool(self.approved_calls)
                elif self.proposals and not duplicate:
                    self.conflict = True
                    accepted = False
                if accepted and not duplicate:
                    self.proposals.append(proposal)
        text = ('The client tool proposal has been recorded. No tool was executed. End this turn and wait for the client result.'
                if accepted else 'No tool was delegated. Use any matching client tool result already in the conversation.')
        return {'content': [{'type': 'text', 'text': text}], 'isError': not accepted}
