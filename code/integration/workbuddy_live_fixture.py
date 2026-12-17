"""Loopback model for the normal Native WorkBuddy session and SDK collector."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

from run_workbuddy_agentserver import choice


class ToolModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path != '/v1/chat/completions' or request.get('stream') is not True:
            self.send_error(422)
            return
        functions = [item.get('function', {}).get('name') for item in request.get('tools', ())]
        turns = request['messages']
        native_call = 'mcp__' + self.server.mcp_name + '__fixture_tool'
        generation = self.headers.get('X-Conversation-Message-ID')
        stage, usage = 'title', (3, 1, 0, 0)
        delta, stop = {'content': 'Arithmetic fixture'}, 'stop'
        if self.server.seen:
            if self.server.continuation:
                stage, usage = 'continuation', (15, 2, 4, 1)
                delta = {'content': '42'}
            elif self.server.serial_batch and self.server.seen[-1]['stage'] == 'proposal':
                assert any(message.get('role') == 'tool' for message in turns)
                stage, usage = 'second-proposal', (4, 1, 2, 1)
                mode = 'DeferExecuteTool' if native_call not in functions else native_call
                params = {'toolName': native_call, 'params': {'a': 3}} if mode == 'DeferExecuteTool' else {'a': 3}
                delta, stop = self.tool(mode, params, 'sdk-second-proposal'), 'tool_calls'
            elif self.server.seen[-1]['stage'] in ('proposal', 'second-proposal'):
                assert any(message.get('role') == 'tool' for message in turns)
                stage, usage = 'proposal-end', (7, 1, 1, 1)
                delta = {'content': 'Waiting for the client result.'}
            elif self.server.seen[-1]['stage'] == 'search' and 'DeferExecuteTool' in functions:
                stage, usage = 'proposal', (3, 1, 2, 0)
                delta = self.tool('DeferExecuteTool', {'toolName': native_call, 'params': {'a': 2}}, 'sdk-proposal')
                stop = 'tool_calls'
            elif native_call in functions:
                stage, usage = 'proposal', (3, 1, 2, 0)
                delta = self.tool(native_call, {'a': 2}, 'sdk-proposal')
                stop = 'tool_calls'
            elif 'ToolSearch' in functions:
                stage, usage = 'search', (2, 1, 1, 1)
                delta = self.tool('ToolSearch', {'tool_names': [native_call]}, 'sdk-search')
                stop = 'tool_calls'
            else:
                self.server.seen.append({'stage': 'tool-not-advertised', 'model_request_id': generation,
                                         'functions': functions})
                self.send_error(422)
                return
        self.server.seen.append({'stage': stage, 'model_request_id': generation, 'functions': functions})
        if stage in ('proposal', 'proposal-end'):
            self.server.seen[-1]['prior_tool'] = [line.get('content') for line in turns if line.get('role') == 'tool'][-1:]
        full, output, read, write = usage
        counters = dict(prompt_tokens=full, completion_tokens=output, total_tokens=full + output,
                        prompt_cache_hit_tokens=read, prompt_cache_miss_tokens=full - read - write,
                        prompt_cache_write_tokens=write, prompt_tokens_details={'cached_tokens': read})
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for part in ({'choices': choice({'role': 'assistant'})}, {'choices': choice(delta)},
                     {'choices': choice({}, stop)}, {'choices': [], 'usage': counters}):
            event = dict(id=f'loopback-{generation}', object='chat.completion.chunk', created=1,
                         model='deepseek-v4.1-flash', **part)
            self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()

    @staticmethod
    def tool(name, arguments, call_id):
        return {'tool_calls': [{'index': 0, 'id': call_id, 'type': 'function',
                                'function': {'name': name, 'arguments': json.dumps(arguments)}}]}


@contextmanager
def agentserver_fixture(args, workspace, mcp_handoff, messages, env):
    directory = Path(__file__).resolve().parent
    sdk = args.agentserver_sdk.resolve(strict=True)
    with ThreadingHTTPServer(('127.0.0.1', 0), ToolModel) as server:
        server.seen = []
        server.serial_batch = args.serial_tool_fixture
        server.continuation = messages[-1]['role'] == 'tool'
        server.mcp_name = mcp_handoff.server_name
        for key in ('HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'CODEBUDDY_CONFIG_DIR'):
            folder = workspace / key.lower()
            folder.mkdir()
            env[key] = str(folder)
        env.update(USERPROFILE=env['HOME'], TMP=env['TEMP'], DISABLE_TELEMETRY='1',
                   NODE_OPTIONS='--import=' + (directory / 'workbuddy_agentserver_guard.mjs').as_uri(),
                   NH_FIXTURE_PORT=str(server.server_port), NH_FIXTURE_MCP_PORT=mcp_handoff.host.split(':')[-1],
                   NH_FIXTURE_CAPSULE=str(sdk / 'package/executor/lib/capsule/entry.mjs'))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield [str(args.node.resolve()), str(directory / 'workbuddy_agentserver_relay.mjs'),
                   str(sdk), str(args.agentserver_product.resolve(strict=True))], server.seen
        finally:
            server.shutdown()
            thread.join()
            with (workspace / 'fixture-mcp-diagnostics.txt').open('a', encoding='utf-8') as output:
                for log in (workspace / 'codebuddy_config_dir' / 'logs').rglob('*.log'):
                    for line in log.read_text(encoding='utf-8', errors='replace').splitlines():
                        if any(name in line for name in ('ToolSearch-Diag', 'native_client_', 'Executor')):
                            if 'Bearer ' not in line:
                                output.write(line[:2000] + '\n')
