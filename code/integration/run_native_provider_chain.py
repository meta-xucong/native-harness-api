"""Pinned Sub2API forwarder -> Native Provider and Ledger -> FakeHarness.

Run with Native src and integration/ on PYTHONPATH. No accounts,
repositories of users/keys, billing database or real model are involved.
"""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

UPSTREAM_SHA = '6b4b37db43443b5e88e424fe3c69602cc3810dfb'
DSH_SHA = 'da0d9842537f4ce472691d53ad9467eaa5a0b0a8'


def require_clean(path, sha):
    git = ['git', '-C', str(path)]
    if (subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip() != sha
            or subprocess.check_output(git + ['status', '--porcelain'], text=True).strip()):
        raise RuntimeError('Fixture requires a clean, pinned upstream checkout')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', required=True, type=Path)
    parser.add_argument('--go', default='go')
    parser.add_argument('--dsh', type=Path, help='Run the original DSH through the stock Sub2API forwarder and WorkBuddy fixture')
    parser.add_argument('--node', type=Path, help='Node executable required with --dsh')
    parser.add_argument('--client-tools', action='store_true', help='Run the stock DSH Agent Loop and the WorkBuddy MCP fixture')
    parser.add_argument('--sdk-tool-receipts', type=Path, help='Replay the two verified tool receipts from the SDK loopback fixture')
    parser.add_argument('--agentserver-sdk', type=Path, help='Run the two tool legs through the official SDK and a loopback model')
    parser.add_argument('--agentserver-product', type=Path)
    parser.add_argument('--serial-tool-fixture', action='store_true')
    parser.add_argument('--large-dsh-round', choices=('baseline', 'fixed'),
                        help='Replay the large silent tool proposal against the selected source revision')
    args = parser.parse_args()
    require_clean(args.upstream, UPSTREAM_SHA)
    if (args.dsh is None) != (args.node is None):
        parser.error('--dsh and --node are required together')
    workbuddy = args.dsh is not None
    if workbuddy:
        require_clean(args.dsh, DSH_SHA)
    if args.client_tools and not workbuddy:
        parser.error('--client-tools requires --dsh and --node')
    if args.sdk_tool_receipts and not args.client_tools:
        parser.error('--sdk-tool-receipts requires --client-tools')
    if args.agentserver_sdk and (not args.client_tools or not args.agentserver_product or args.sdk_tool_receipts):
        parser.error('--agentserver-sdk requires --client-tools and --agentserver-product without replay')
    if args.serial_tool_fixture and not args.agentserver_sdk:
        parser.error('--serial-tool-fixture requires --agentserver-sdk')
    if args.large_dsh_round and (not args.client_tools or args.agentserver_sdk or args.sdk_tool_receipts):
        parser.error('--large-dsh-round requires the local synthetic --client-tools fixture')

    if args.client_tools:
        sdk = [path for path in (args.dsh / 'node_modules/.pnpm').glob(
            '@modelcontextprotocol+sdk@*/node_modules/@modelcontextprotocol/sdk')
            if json.loads((path / 'package.json').read_text(encoding='utf-8')).get('version') == '1.31.0']
        if len(sdk) != 1:
            raise RuntimeError('Install the locked DSH dependencies first')
    # Fail rather than auto-install a compiler or quietly skip integration.
    subprocess.run([args.go, 'version'], check=True, timeout=15)
    from native_harness_api.adapters import FakeHarness
    from native_harness_api.bridge_client import BridgeClient, NodeClient
    from native_harness_api.contracts import Binding
    from native_harness_api.facade import Service
    from native_harness_api.ledger_contract import HarnessConfig, HarnessBinding
    from native_harness_api.ledger_http import LedgerHTTP
    from native_harness_api.ledger_store import NativeLedger
    from native_harness_api.node import Journal, NodePolicy, Runner
    from native_harness_api import openai_provider
    from native_harness_api.runtime import node_tick
    from test_native_ledger_http import http_server

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='native-provider-chain-',
                                                                    delete=not args.agentserver_sdk)))
        fixture_deepseek = 'deepseek-v4.1-flash' if args.client_tools else 'fixture-deepseek'
        if workbuddy:
            bindings = (Binding('fixture-ds-binding', 1, 'workbuddy-deepseek-v4.1-flash', fixture_deepseek),
                        Binding('fixture-glm-binding', 1, 'workbuddy-glm-5.3-flash', 'fixture-glm'))
        else:
            bindings = (Binding('fixture-binding', 1, 'synthetic-basic', 'fake-model'),)
        mode = 'harness_local_trial' if workbuddy else 'p1b_integration'
        owner = ('fixture-tenant', 'fixture-principal')
        cfg = HarnessConfig(source_id='fixture-source', workspace_id='fixture-workspace',
            ledger_instance='fixture-ledger', node_id='fixture-node', executor_instance='fixture-executor',
            allowed_owners=(owner,), bindings=tuple(HarnessBinding(**b.wire()) for b in bindings), accepting_new=True,
            execution_mode='harness_local_trial' if workbuddy else 'synthetic')
        store = NativeLedger.initialize(root / 'ledger.sqlite', cfg)
        app = LedgerHTTP(store, 'fixture-bridge-source-token', 'fixture-bridge-node-token')
        bridge_url = stack.enter_context(http_server(app))
        bridge = BridgeClient(bridge_url, 'fixture-bridge-source-token', 'fixture-ledger')
        service = Service('fixture-source', bridge, {b.model_alias: b for b in bindings}, True, owner)
        provider = openai_provider.OpenAIProvider({'fixture-native-provider-token': service}, mode=mode,
            wait_seconds=20, poll_seconds=.02, workbuddy_chat=workbuddy, workbuddy_client_tools=args.client_tools)
        if args.large_dsh_round:
            for timing in ('DSH_FIRST_PROGRESS_SECONDS', 'DSH_PROGRESS_SECONDS', 'STREAM_HEARTBEAT_SECONDS'):
                if hasattr(openai_provider, timing):
                    stack.enter_context(patch.object(openai_provider, timing, getattr(openai_provider, timing) / 20))
        elif args.client_tools and not args.agentserver_sdk:
            stack.enter_context(patch.object(openai_provider, 'DSH_FIRST_PROGRESS_SECONDS', .4))
            stack.enter_context(patch('native_harness_api.openai_provider.DSH_PROGRESS_SECONDS', .4))
        provider_url = stack.enter_context(http_server(provider))
        calls = []
        sdk_observations = []
        if workbuddy:
            from native_harness_api.public_sfe_adapter import DurableNativeAdapter, project_workbuddy_node_result
            from native_harness_api.supervised_acp_transport import SupervisedACPTransport
            from native_harness_api.workbuddy_chat import CLI_OUTPUT_ENV, workbuddy_output_environment
            from native_harness_api.workbuddy_node_session import WorkBuddyNodeOwnedSession
            from test_ledger_multiple_models import synthetic_success
            from test_public_sfe_owned_session import CHILD, SyntheticTransport, digest

            def invoke(*, model_id, messages, max_output_tokens, on_event, cancellation, mcp_handoff=None):
                effective = workbuddy_output_environment({}, max_output_tokens)[CLI_OUTPUT_ENV]
                calls.append((model_id, effective, messages[0]['content']))
                if mcp_handoff is not None:
                    transport = SupervisedACPTransport() if os.name == 'nt' else SyntheticTransport()
                    engine = WorkBuddyNodeOwnedSession(transport)
                    env = {k: v for k, v in os.environ.items() if k.upper() in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP')}
                    env.update(SFE_FIXTURE_MODE='node_client_tool', NATIVE_FIXTURE_NODE=str(args.node.resolve()),
                               NATIVE_FIXTURE_MCP_SDK=str((sdk[0] / 'dist/esm/client').resolve()))
                    if args.sdk_tool_receipts:
                        env['NATIVE_FIXTURE_SDK_RECEIPTS'] = str(args.sdk_tool_receipts.resolve(strict=True))
                    prompt = messages[0]['content']
                    last = json.loads(prompt.split('\n', 1)[1])[-1]
                    if (not args.agentserver_sdk and last['role'] == 'user'
                            and last['content'].split('\n', 1)[0] == 'Call fixture_tool with a=2, then use its result'):
                        # The gateway fixture sends a new HTTP request after the
                        # original stream opens. Keep the synthetic slot occupied.
                        time.sleep(4)
                    with ExitStack() as case:
                        command, workspace = [sys.executable, '-u', str(CHILD.resolve())], root
                        live = args.agentserver_sdk and 'Request fixture_tool in the denial fixture' not in prompt
                        if live:
                            from uuid import uuid4
                            from workbuddy_live_fixture import agentserver_fixture

                            workspace = root / uuid4().hex
                            workspace.mkdir()
                            product = json.loads(args.agentserver_product.read_text(encoding='utf-8'))
                            engine.product_version = product['configuration']['productVersion']
                            history = json.loads(prompt.split('\n', 1)[1])
                            command, seen = case.enter_context(agentserver_fixture(args, workspace, mcp_handoff, history, env))
                        result = engine.run(command, workspace, env, workspace=str(workspace), model_id=model_id,
                            prompt=prompt, expected_account_digest=digest(), timeout=30, cleanup_timeout=6,
                            on_event=on_event, cancellation=cancellation, mcp_handoff=mcp_handoff)
                        if live:
                            sdk_observations.append(seen)
                            batch = engine.protocol._agent_usage
                            turn_calls = [call for call in seen if call['stage'] != 'title']
                            assert turn_calls and all('Bash' not in call['functions'] for call in turn_calls)
                            assert result['cleanup_confirmed']
                            if result['session'].get('usage', {}).get('state') == 'measured':
                                assert batch is not None
                                assert [row['requestId'] for row in batch['requests']] == [
                                    row['model_request_id'] for row in seen if row['stage'] != 'title']
                            print(json.dumps({'sdk_calls': seen, 'sdk_usage': result['session'].get('usage'),
                                              'handoff_catalog': mcp_handoff.catalog_listed,
                                              'handoff_outcome': bool(mcp_handoff.proposals),
                                              'approved_call': bool(mcp_handoff.approved_calls)}), flush=True)
                    if result['fault']:
                        summary = result['session']
                        print(json.dumps({'fixture_fault': result['fault'], 'session': summary['failure_code'],
                                          'setup': summary['last_setup_step'], 'fault': summary['fault'],
                                          'stderr_bytes': result.get('stderr_bytes'),
                                          'frame': summary.get('first_failed_frame')}), flush=True)
                    return result
                output, stop_reason = ('PONG', 'max_tokens') if effective == '4' else ('Fixture first response', 'end_turn')
                on_event({'type': 'text_delta', 'text': output})
                on_event({'type': 'native_status', 'state': 'idle', 'stop_reason': stop_reason})
                result = synthetic_success()
                result['session']['turn'].update(text=output, terminal_reason=stop_reason)
                return result
            fake = DurableNativeAdapter(root, bindings=bindings,
                                        resolve=lambda _: (invoke, project_workbuddy_node_result))
        else:
            fake = FakeHarness(root/'fake-native')
        runner = Runner(NodeClient(bridge_url, 'fixture-bridge-node-token'), Journal(root/'journal'), fake,
            policy=NodePolicy('fixture-source','fixture-ledger',frozenset({owner}),bindings, mode=mode))
        node_tick(runner)  # Register availability before the first HTTP request.
        stop, faults = threading.Event(), []
        def work():
            try:
                while not stop.wait(.02):
                    node_tick(runner)
            except Exception as exc:
                faults.append(type(exc).__name__)
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        try:
            overlay = root/'overlay.json'
            virtual = args.upstream.resolve()/'backend/internal/service/native_provider_chain_test.go'
            fixture = Path(__file__).resolve().parent/'go/native_provider_chain_test.go'
            # Compile only this integration fixture. The complete stock
            # production service remains in the build and is used at runtime.
            files = {str(test): '' for test in virtual.parent.glob('*_test.go')}
            files[str(virtual)] = str(fixture)
            overlay.write_text(json.dumps({'Replace': files}))
            env = dict(os.environ, NATIVE_PROVIDER_FIXTURE_ORIGIN=provider_url, GOTOOLCHAIN='local')
            test_name = 'TestNativeProviderChain'
            if workbuddy:
                scenario = args.dsh / 'packages/llm/llm-pi-ai/tests/native_workbuddy.fixture.spec.ts'
                with scenario.open('xb') as output:
                    output.write((fixture.parent.parent / 'dsh' / scenario.name).read_bytes())
                stack.callback(scenario.unlink)
                env.update(NATIVE_DSH_NODE=str(args.node.resolve(strict=True)), NATIVE_DSH_CHECKOUT=str(args.dsh.resolve()))
                env['NATIVE_DSH_CLIENT_TOOLS'] = str(int(args.client_tools))
                if args.large_dsh_round:
                    env['NATIVE_DSH_LARGE_ROUND'] = args.large_dsh_round
                elif args.client_tools and not args.agentserver_sdk:
                    env['NATIVE_DSH_OVERLAP_FIXTURE'] = '1'
                if args.sdk_tool_receipts or args.agentserver_sdk:
                    env['NATIVE_SDK_RECEIPT_BILLING'] = '1'
                if args.agentserver_sdk:
                    env['NATIVE_SDK_EAGER_TOOL_FIXTURE'] = '1'
                if args.serial_tool_fixture:
                    env['NATIVE_DSH_SERIAL_TOOL_FIXTURE'] = '1'
                test_name = 'TestNativeWorkBuddyDSH'
            subprocess.run([args.go, 'test', '-tags', 'unit', '-overlay', str(overlay),
                            './internal/service', '-run', f'^{test_name}$', '-count=1', '-v'],
                           cwd=args.upstream.resolve()/'backend', env=env, check=True, timeout=900)
        finally:
            stop.set()
            worker.join(10)
        if worker.is_alive() or faults:
            raise RuntimeError('Synthetic Node failed or did not stop')
        if workbuddy:
            expected = [(fixture_deepseek, '100000'), ('fixture-glm', '4')]
            if args.client_tools:
                expected += [(fixture_deepseek, '100000')] * (1 if args.large_dsh_round == 'baseline' else 3)
            assert [(call[0], call[1]) for call in calls] == expected, calls
            assert calls[0][2] == 'First isolated user prompt'
            history = json.loads(calls[1][2].split('\n', 1)[1])
            assert [m['role'] for m in history] == ['system', 'user', 'assistant', 'user']
            assert [m['content'] for m in history] == ['Fixture system instruction', 'First isolated user prompt',
                                                       'Fixture first response', 'Isolated follow-up']
            if args.large_dsh_round == 'baseline':
                with closing(sqlite3.connect((root/'ledger.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
                    assert db.execute("SELECT count(*) FROM harness_tasks WHERE outcome='succeeded' "
                                      "AND json_extract(result, '$.client_tool_call') IS NOT NULL").fetchone() == (1,)
                print('REPRODUCED: stock DSH stopped seeing an open stream before WorkBuddy committed its tool proposal')
                return
            if args.client_tools:
                result = json.loads(calls[3][2].split('\n', 1)[1])[-1]
                assert result['role'] == 'tool' and result['content'] == ('43' if args.serial_tool_fixture else '42')
                assert store.capabilities(store.scope)['queue']['active_tasks'] == 0
                with closing(sqlite3.connect((root/'ledger.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
                    receipts = [json.loads(row[0])['usage'] for row in db.execute(
                        'SELECT result FROM harness_tasks WHERE result IS NOT NULL AND json_extract(result, \'$.usage.state\') = \'measured\'')]
                assert len(receipts) == 2
                keys = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
                expected_receipts = ([(12, 3, 4, 2)] if args.sdk_tool_receipts
                                     else [(2, 1, 1, 1), (3, 1, 2, 1), (7, 1, 1, 0)])
                if args.agentserver_sdk:
                    expected_receipts = [(3, 1, 2, 0), (7, 1, 1, 1)]
                    if args.serial_tool_fixture:
                        expected_receipts.insert(1, (4, 1, 2, 1))
                for wanted in (expected_receipts, [(15, 2, 4, 1)]):
                    total = tuple(map(sum, zip(*wanted)))
                    usage, = (item for item in receipts if tuple(item[k] for k in keys) == total)
                    rows = usage['requests']
                    assert len({row['request_evidence_id'] for row in rows}) == len(wanted)
                    assert all(row['response_model'] == fixture_deepseek for row in rows)
                    assert sorted(tuple(row[key] for key in keys) for row in rows) == wanted
                    assert tuple(usage[key] for key in keys) == tuple(map(sum, zip(*wanted)))
                if args.sdk_tool_receipts:
                    from native_harness_api.usage_evidence import _request_evidence_id

                    by_output = {usage['output_tokens']: usage for usage in receipts}
                    original = json.loads(args.sdk_tool_receipts.read_text(encoding='utf-8'))
                    for sdk_receipt in original:
                        identity = ('synthetic-root', 'synthetic-run', 'synthetic-root', 'synthetic-run',
                                    sdk_receipt['model_request_id'])
                        row, = by_output[sdk_receipt['counts'][1]]['requests']
                        assert row['request_evidence_id'] == _request_evidence_id(identity)
                        print(json.dumps({'sdk_model_request_id': sdk_receipt['model_request_id'],
                                          'native_receipt': row}), flush=True)
                if args.agentserver_sdk:
                    proposal_steps = ['title', 'proposal'] + (['second-proposal'] if args.serial_tool_fixture else []) + ['proposal-end']
                    assert [[row['stage'] for row in records] for records in sdk_observations] == [
                        proposal_steps, ['title', 'continuation']]
                    assert any(name.startswith('mcp__native_client_') and name.endswith('__fixture_tool')
                               for name in sdk_observations[0][1]['functions'])
                    print(f'Isolated SDK run and journal retained at {root}')
                print('PASS: stock DSH tool round, same-ID continuation, terminal refusal, and metering receipts in Native Ledger')
            else:
                print('PASS: stock DSH, stock Sub2API, Native HTTP Ledger/Provider, 2 simulated WorkBuddy starts')
        else:
            if fake.start_count != 2:
                raise AssertionError(f'Expected two independent native starts, got {fake.start_count}')
            print('PASS: original Sub2API forwarder, Native HTTP Ledger/Provider, 2 synthetic starts; no real account or billing')


if __name__ == '__main__':
    main()
