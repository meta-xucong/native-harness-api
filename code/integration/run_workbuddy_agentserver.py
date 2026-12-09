"""Exercise the official AgentServer on a guarded synthetic HTTP endpoint."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Thread


HERE = Path(__file__).resolve().parent
SCENARIOS = ('same', 'missing', 'late', 'conflict', 'tool')
USAGE = (
    {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15,
     'prompt_cache_hit_tokens': 4, 'prompt_cache_miss_tokens': 6, 'prompt_cache_write_tokens': 2,
     'prompt_tokens_details': {'cached_tokens': 4}},
    {'prompt_tokens': 15, 'completion_tokens': 2, 'total_tokens': 17,
     'prompt_cache_hit_tokens': 4, 'prompt_cache_miss_tokens': 10, 'prompt_cache_write_tokens': 1,
     'prompt_tokens_details': {'cached_tokens': 4}},
)


def choice(delta, reason=None):
    return [{'index': 0, 'delta': delta, 'finish_reason': reason}]


class LoopbackModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get('Content-Length', '0'))
        if self.path != '/v1/chat/completions' or not 0 < size < 1024 * 1024:
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(size))
        model = request.get('model')
        if model not in ('custom:nh-model-fixture', 'nh-model-fixture') or request.get('stream') is not True:
            self.send_error(422)
            return
        call = len(self.server.calls)
        expected = 2 if self.server.scenario == 'tool' else 1
        if call >= expected:
            self.server.calls.append({'unexpected': True})
            self.send_error(422)
            return
        model_early = model_late = model
        scenario = self.server.scenario
        if scenario in ('missing', 'late'):
            model_early = None
        if scenario == 'missing':
            model_late = None
        if scenario == 'conflict':
            model_late = 'fixture-conflicting-model'
        if scenario == 'tool':
            model_early = model_late = 'deepseek-v4.1-flash'
        messages = request.get('messages', [])
        tool_result = [m for m in messages if m.get('role') == 'tool']
        tools = [row.get('function', {}).get('name') for row in request.get('tools', [])]
        self.server.calls.append({'request_model': model, 'early': model_early, 'late': model_late,
                                  'request_id': self.headers.get('X-Conversation-Message-ID'),
                                  'tool_offered': 'fixture_tool' in tools, 'tool_result': tool_result})
        frames = [(model_early, {'choices': choice({'role': 'assistant'})})]
        if scenario == 'tool' and call == 0:
            frames.append((model_late, {'choices': choice({'tool_calls': [{'index': 0,
                'id': 'fixture-call-id', 'type': 'function',
                'function': {'name': 'fixture_tool', 'arguments': '{"a":21}'}}]})}))
            frames.append((model_late, {'choices': choice({}, 'tool_calls')}))
        else:
            frames.append((model_late, {'choices': choice({'content': '42'})}))
            frames.append((model_late, {'choices': choice({}, 'stop')}))
        frames.append((model_late, {'choices': [], 'usage': USAGE[call]}))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for actual, packet in frames:
            base = dict(id=f'fixture-wire-{call + 1}', object='chat.completion.chunk', created=1)
            if actual is not None:
                base['model'] = actual
            self.wfile.write(b'data: ' + json.dumps(base | packet).encode() + b'\n\n')
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()


def run_case(args, scenario):
    scratch = args.sdk_root / f'case-{scenario}'
    scratch.mkdir(exist_ok=True)
    profiles = {name: str(scratch / name.lower()) for name in ('HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP')}
    for folder in profiles.values():
        Path(folder).mkdir(exist_ok=True)
    config = scratch / 'config'
    work = scratch / 'work'
    config.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    win = Path(os.environ['SystemRoot'])
    env = dict(profiles, SystemRoot=str(win), WINDIR=str(win), PATH=str(win / 'System32'),
               USERPROFILE=profiles['HOME'], TMP=profiles['TEMP'], DISABLE_TELEMETRY='1',
               CODEBUDDY_CONFIG_DIR=str(config), WORKBUDDY_CONFIG_DIR=str(config))
    with ThreadingHTTPServer(('127.0.0.1', 0), LoopbackModel) as fixture:
        fixture.scenario = scenario
        fixture.calls = []
        env['NH_FIXTURE_PORT'] = str(fixture.server_port)
        worker = Thread(target=fixture.serve_forever, daemon=True)
        worker.start()
        try:
            process = subprocess.run([str(args.node), '--import', (HERE / 'workbuddy_agentserver_guard.mjs').as_uri(),
                str(args.sdk_root / 'workbuddy_agentserver_probe.mjs'), str(args.product), str(work), scenario],
                cwd=work, env=env, capture_output=True, encoding='utf-8', errors='replace', timeout=90)
        finally:
            fixture.shutdown()
            worker.join()
    (scratch / 'diagnostics.txt').write_text(process.stderr, encoding='utf-8')
    (scratch / 'observed.jsonl').write_text(process.stdout, encoding='utf-8')
    print(json.dumps({'scenario': scenario, 'exit_code': process.returncode,
                      'requests': fixture.calls, 'stdout_lines': len(process.stdout.splitlines())}), flush=True)
    process.check_returncode()
    return {'scenario': scenario, 'requests': fixture.calls, 'observation': json.loads(process.stdout)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--sdk-root', required=True, type=Path)
    p.add_argument('--node', required=True, type=Path)
    p.add_argument('--product', required=True, type=Path)
    p.add_argument('--scenario', action='append', choices=SCENARIOS)
    args = p.parse_args()
    args.sdk_root = args.sdk_root.resolve(strict=True)
    args.node = args.node.resolve(strict=True)
    args.product = args.product.resolve(strict=True)
    shutil.copyfile(HERE / 'workbuddy_agentserver_probe.mjs', args.sdk_root / 'workbuddy_agentserver_probe.mjs')
    cases = [run_case(args, scenario) for scenario in args.scenario or SCENARIOS]
    (args.sdk_root / 'observations.json').write_text(json.dumps(cases, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
