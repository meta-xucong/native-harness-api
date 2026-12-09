"""Restore an existing managed WorkBuddy profile using the local Node package."""
import argparse
import json
import ntpath
import re
import sys
from pathlib import Path

from native_harness_api.harness_registry import parse_targets, profile_path as canonical_profile_path
from native_harness_api.supervised_acp_transport import SupervisedACPTransport
from native_harness_api.workbuddy_node_session import WorkBuddyRecoverySession
from public_harness_login import safe_label
from public_harness_login_profile import open_profile
from public_harness_models import RETAINED, hold_retained
from public_harness_runtime_assets import verify_node_runtime_assets, workbuddy_command


_RECOVERY_STEPS = ('launch', 'initialize', 'account/updated', 'product/updated',
                   'product/read', 'account/read', 'auth/status')
_RECOVERY_PROTOCOL_FAILURES = ('timeout', 'eof', 'transport', 'protocol', 'interaction_refused',
                               'evidence_changed', 'limit', 'rpc_error', 'prompt_ack_missing_fields')
_RECOVERY_OWNED_FAULTS = ('CANCEL_REQUESTED', 'EXECUTION_UNCONFIRMED', 'TURN_NOT_COMPLETED',
                          'CLOSE_UNCONFIRMED', 'CLEANUP_UNCONFIRMED', 'SESSION_CLOSE_UNCONFIRMED',
                          'SEND_UNCONFIRMED', 'INVALID_FRAME', 'STDERR_LIMIT', 'OUTPUT_LIMIT',
                          'FRAME_LIMIT', 'READ_FAILED', 'WRITE_FAILED')


def recovery_diagnostic(result, protocol):
    """Project only fixed recovery stages, booleans, and the protocol's safe frame summary."""
    evidence = protocol.evidence()
    raw_fault = result.get('fault')
    raw_failure = evidence.get('failure_code')
    raw_step = evidence.get('last_setup_step')
    cleanup = result.get('cleanup') if type(result.get('cleanup')) is dict else {}
    diagnostic = {
        'owned_fault': raw_fault if raw_fault in _RECOVERY_OWNED_FAULTS else ('other' if raw_fault else None),
        'protocol_failure': raw_failure if raw_failure in _RECOVERY_PROTOCOL_FAILURES else ('other' if raw_failure else None),
        'last_setup_step': raw_step if raw_step in _RECOVERY_STEPS else 'unknown',
        'account_read_confirmed': evidence.get('account_read_confirmed') is True,
        'protocol_ready': evidence.get('protocol_ready') is True,
        'cleanup_confirmed': result.get('cleanup_confirmed') is True,
        'natural_exit_zero': result.get('natural_exit_zero') is True,
        'cleanup': {key: cleanup.get(key) is True for key in
                    ('host_exited', 'owned_job_empty', 'handles_closed', 'cleanup_complete', 'io_threads_stopped')},
    }
    frame = evidence.get('first_failed_frame')
    if type(frame) is dict:
        diagnostic['first_failed_frame'] = frame
    return diagnostic


def known_account_fingerprint(config_path, profile_root):
    """Read only a previously frozen target identity for this exact profile."""
    try:
        config = json.loads(Path(config_path).read_text(encoding='utf-8'))
        targets = parse_targets(config.get('targets'))
        expected_path = canonical_profile_path(str(profile_root))
        expected_id = ntpath.basename(expected_path)
        matches = [target for target in targets
                   if target.recipe['profile_id'] == expected_id
                   and target.recipe['profile_path'] == expected_path]
        fingerprints = {target.recipe['account_fingerprint'] for target in matches}
        return next(iter(fingerprints)) if matches and len(fingerprints) == 1 else None
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        return None


def recover(assets, profile, confirm, *, transport=None, expected_account_fingerprint=None,
            diagnostic_sink=None):
    """Hold the profile lock across restore, process cleanup and confirmation."""
    engine = None
    cleaned = False
    execution_unknown = profile.state == 'execution_unknown'
    uncertain = profile.state == 'unknown_retained' or execution_unknown
    try:
        if (profile.state not in ('unknown_retained', 'execution_unknown', 'authenticated_confirmed')
                or execution_unknown and (type(expected_account_fingerprint) is not str
                                          or re.fullmatch(r'[0-9a-f]{64}', expected_account_fingerprint) is None)):
            return 'PROFILE_STATE_REFUSED'
        if uncertain:
            profile.begin_recovery(allow_execution_unknown=execution_unknown)
        else:
            profile.begin_execution()
        workspace = profile.root / 'workspace'
        env = profile.environment(assets['host_node'], node_runtime=True)
        engine = WorkBuddyRecoverySession(transport or SupervisedACPTransport(), capture_account=uncertain,
                                          product_version=assets['product_version'])
        result = engine.run(workbuddy_command(assets), workspace, env, workspace=str(workspace),
                            model_id=None, prompt=None, expected_account_digest=profile.expected_account_digest,
                            timeout=60, cleanup_timeout=10)
        cleaned = all(result['cleanup'].get(key) is True for key in
                      ('host_exited', 'owned_job_empty', 'handles_closed', 'cleanup_complete', 'io_threads_stopped'))
        if not cleaned:
            if diagnostic_sink is not None:
                diagnostic_sink(recovery_diagnostic(result, engine.protocol))
            return 'CLEANUP_UNCONFIRMED'
        protocol = engine.protocol
        if not result['cleanup_confirmed'] or result['fault'] or not protocol.ready:
            if uncertain:
                profile.finish_recovery(None)
            else:
                profile.finish_execution(cleanup_confirmed=True)
            if diagnostic_sink is not None:
                diagnostic_sink(recovery_diagnostic(result, protocol))
            return 'RECOVERY_CANCELLED' if result['fault'] == 'CANCEL_REQUESTED' else 'ACCOUNT_OR_PRODUCT_NOT_READY'
        if uncertain:
            accepted = False
            try:
                if execution_unknown:
                    accepted = protocol.restored_digest == expected_account_fingerprint
                else:
                    accepted = confirm(protocol.identity) is True
            finally:
                profile.finish_recovery(protocol.restored_digest if accepted else None)
            if not accepted:
                return 'ACCOUNT_NOT_CONFIRMED'
            return 'PROFILE_RECONCILED_TASK_UNCHANGED' if execution_unknown else 'RESTORED'
        profile.finish_execution(cleanup_confirmed=True)
        return 'RESTORED'
    finally:
        if engine is not None and engine._attempted and not cleaned:
            RETAINED.append((engine, profile))
        else:
            profile.close()


def confirm_account(identity):
    identifier, display_name, organization = identity
    print('已恢复的账号：' + safe_label(display_name) + '  ID: ' + safe_label(identifier))
    if organization is not None:
        print('企业 ID：' + safe_label(organization))
    return input('确认这是你的账号（yes 后按回车）：').strip().lower() == 'yes'


def main(assets_root, argv=None, *, adapter_id=None):
    parser = argparse.ArgumentParser(description='恢复本工具原 WorkBuddy profile。使用官方保存的登录状态。')
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--known-target-config', type=Path,
                        help='execution_unknown 时，使用已冻结且匹配原 profile 的本地 target 配置核对账号')
    args = parser.parse_args(argv)
    if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        parser.error('请在 Windows 终端运行恢复命令。')
    assets = verify_node_runtime_assets(assets_root, **({'adapter_id': adapter_id} if adapter_id else {}))
    print('正在恢复原 profile。WorkBuddy 可能续期并写回账号状态。', flush=True)
    try:
        profile = open_profile(args.profile)
        expected = (known_account_fingerprint(args.known_target_config, profile.root)
                    if profile.state == 'execution_unknown' and args.known_target_config else None)
        def show_diagnostic(value):
            print('Safe recovery diagnostics (no account ID, token, or log content): ' +
                  json.dumps(value, sort_keys=True, separators=(',', ':')), flush=True)
        status = recover(assets, profile, confirm_account, expected_account_fingerprint=expected,
                         diagnostic_sink=show_diagnostic)
        messages = {
            'RESTORED': '原 profile 的账号和 Product 已就绪，进程已退出。可以运行 models 查看目录。',
            'PROFILE_RECONCILED_TASK_UNCHANGED': '当前账号与原冻结绑定一致。仅恢复 profile 账号/Product 状态；旧任务、账本和 journal 未核验、未释放。',
            'ACCOUNT_OR_PRODUCT_NOT_READY': '官方账号或 Product 未就绪。原 profile 已保留。',
            'ACCOUNT_NOT_CONFIRMED': '账号未确认。原 profile 已保留。',
            'RECOVERY_CANCELLED': '恢复已取消，进程已退出，原 profile 已保留。',
            'PROFILE_STATE_REFUSED': '此 profile 状态不允许恢复，或没有匹配的已冻结账号绑定。请保留原任务及现场。',
            'CLEANUP_UNCONFIRMED': '进程清理未确认。请保留此窗口以便排查。',
        }
        print(messages[status], flush=True)
        return 0 if status in ('RESTORED', 'PROFILE_RECONCILED_TASK_UNCHANGED') else 1
    finally:
        hold_retained()
