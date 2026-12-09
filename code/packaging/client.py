"""Windows client entry. Never logs in, starts inference or installs on import."""
import argparse
import json
from pathlib import Path
import sys


class Parser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid client arguments. Use --help; no input values were printed.\n")

def main(argv=None):
    root = Path(__file__).resolve().parent
    sys.path[:0] = [str(root / 'src'), str(root / 'tools')]
    from native_harness_api.workbuddy_node_assets import AGENT_ADAPTER_ID, AGENT_CLIENT_KIND, CLIENT_KIND
    parser = Parser(description='Native Harness local client. Explicit commands only. Optional prefix: --harness workbuddy|codex.')
    argv = list(sys.argv[1:] if argv is None else argv)
    manifest = root / 'CLIENT-MANIFEST.json'
    kind = json.loads(manifest.read_text(encoding='utf-8'))['kind'] if manifest.exists() else 'native-harness-windows-client'
    if kind not in ('native-harness-windows-client', 'native-harness-windows-codex-client', CLIENT_KIND, AGENT_CLIENT_KIND):
        parser.error('Unknown package kind')
    agent_runtime = kind == AGENT_CLIENT_KIND
    node_runtime = kind in (CLIENT_KIND, AGENT_CLIENT_KIND)
    common = ('start', 'models', 'node', 'facade', 'verify-assets')
    parser.add_argument('command', choices=common + (('recover',) if node_runtime else ('login', 'preflight')))
    harness = 'codex' if kind == 'native-harness-windows-codex-client' else 'workbuddy'
    if argv[:1] == ['--harness']:
        if len(argv) < 2 or argv[1] != harness:
            parser.error('Harness not included in this package')
        argv = argv[2:]
    if not argv:
        argv = ['start']
    args = parser.parse_args(argv[:1])
    remaining = argv[1:]
    if node_runtime and args.command in ('recover', 'start'):
        from public_harness_recover import main as restore
        if args.command == 'start' and remaining[:1] == ['--config']:
            from native_harness_api.runtime import main as runtime
            return runtime(['node', *remaining, '--recover-only'])
        if args.command == 'start' and not remaining:
            if not sys.stdin.isatty():
                parser.error('Use recover --profile with the original profile path')
            supplied = input('原 WorkBuddy profile 的完整路径：').strip().strip('"')
            if not supplied:
                return 1
            remaining = ['--profile', supplied]
        return restore(root / 'assets', remaining, **({'adapter_id': AGENT_ADAPTER_ID} if agent_runtime else {}))
    if args.command == 'start':
        sys.path.insert(0, str(root))
        from quick_start import main as entry
        return entry(root, remaining, harness='codex') if harness == 'codex' else entry(root, remaining)
    if args.command in ('login', 'models'):
        login_parser = Parser(prog='Client '+args.command, allow_abbrev=False)
        profile_flag = '--profile-parent' if args.command == 'login' else ('--profile-root' if harness == 'codex' else '--profile')
        login_parser.add_argument(profile_flag, dest='profile')
        login_parser.add_argument('--explain', action='store_true')
        if args.command == 'models':
            login_parser.add_argument('--target-model')
            login_parser.add_argument('--public-alias')
            if node_runtime:
                login_parser.add_argument('--named-pipe', action='store_true')
        login_args = login_parser.parse_args(remaining)
        remaining = (['--explain'] if login_args.explain else []) + ([profile_flag, login_args.profile] if login_args.profile is not None else [])
        if args.command == 'models':
            if bool(login_args.target_model) != bool(login_args.public_alias):
                login_parser.error('Target model and alias must be paired')
            if login_args.target_model:
                remaining += ['--target-model', login_args.target_model, '--public-alias', login_args.public_alias]
            if node_runtime and login_args.named_pipe:
                remaining.append('--named-pipe')
        if harness == 'codex':
            from codex_login import main as entry
            return entry([args.command, '--assets-root', str(root / 'assets'), *remaining])
        if args.command == 'login':
            from public_harness_login import main as entry
        else:
            from public_harness_models import main as entry
        if node_runtime:
            return entry(['--assets-root', str(root / 'assets'), *remaining], node_runtime=True,
                         **({'adapter_id': AGENT_ADAPTER_ID} if agent_runtime else {}))
        return entry(['--assets-root', str(root / 'assets'), *remaining])
    if args.command == 'preflight':
        if harness == 'codex': parser.error('WorkBuddy preflight is not a Codex acceptance check')
        from public_harness_preflight import main as entry
        return entry(remaining)
    if args.command == 'verify-assets':
        if remaining: parser.error('verify-assets takes no parameters')
        if harness == 'codex':
            from codex_assets import verify_assets
            verify_assets(root / 'assets')
        elif node_runtime:
            from public_harness_runtime_assets import verify_node_runtime_assets
            verify_node_runtime_assets(root / 'assets', verify_tools=True,
                                       **({'adapter_id': AGENT_ADAPTER_ID} if agent_runtime else {}))
        else:
            from public_harness_runtime_assets import verify_runtime_assets
            verify_runtime_assets(root / 'assets')
        print('Pinned runtime assets verified. No native process or account was accessed.')
        return 0
    from native_harness_api.runtime import main as runtime
    return runtime([args.command, *remaining])


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        print('Client stopped. Check configuration and retained state. No automatic retry.', file=sys.stderr)
        raise SystemExit(1)
