"""Read the pinned WorkBuddy managed account over the official Named Pipe SDK."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import time

from native_harness_api.beta15_reducer import check
from native_harness_api.harness_registry import parse_targets
from native_harness_api.public_sfe_session import account, account_identity_digest, keys, meta
from native_harness_api.supervised_acp_transport import SupervisedACPTransport
from native_harness_api import workbuddy_node_assets
from native_harness_api.workbuddy_node_session import WorkBuddyRecoverySession, WorkBuddyNodeSession
from public_harness_login_profile import ProfileError, open_profile
from public_harness_models import RETAINED, hold_retained
from public_harness_runtime_assets import verify_node_runtime_assets, workbuddy_command


PIPE_ADAPTER_ID = workbuddy_node_assets.PIPE_ADAPTER_ID
AGENT_ADAPTER_ID = getattr(workbuddy_node_assets, 'AGENT_ADAPTER_ID', None)
SUPPORTED_ADAPTERS = frozenset(adapter for adapter in (PIPE_ADAPTER_ID, AGENT_ADAPTER_ID) if adapter)


class AuthStatusProtocol(WorkBuddyNodeSession):
    account_snapshot = None
    status = None
    observed_at = None
    account_change = None

    def _after_initialize(self, result):
        return (self._request('account/read', {}),)

    def _snapshot(self, value):
        if account(value):
            digest = account_identity_digest(value['account'])
            return 'signed_in' if digest == self.expected_account_digest else 'different_account'
        check(keys(value, ('state', 'mode', 'account'), ('_meta',)) and meta(value)
              and value['state'] == 'unauthenticated' and value['mode'] in (None, 'managed')
              and value['account'] is None)
        return 'signed_out'

    def _check_account(self, value):
        self.account_snapshot = self._snapshot(value)

    def _check_auth_status(self, authenticated):
        check(self.account_snapshot is not None)
        if authenticated == (self.account_snapshot != 'signed_out'):
            self.status = self.account_snapshot
        else:
            self.status = 'inconsistent'
        self.observed_at = time.time()

    def _incoming(self, value):
        if 'id' not in value and value['method'] in ('account/updated', 'product/updated'):
            check(keys(value, ('jsonrpc', 'method', 'params')) and type(value['params']) is dict)
            # Product changes are irrelevant to an account observation. A change
            # after the account RPC invalidates the pair while the probe is open.
            if value['method'] == 'account/updated' and self.account_snapshot is not None:
                current = self._snapshot(value['params'])
                if current != self.account_snapshot:
                    self.account_change = [self.account_snapshot, current]
                    return self.fail('evidence_changed')
            return ()
        return super()._incoming(value)


class AuthStatusProbe(WorkBuddyRecoverySession):
    def __init__(self, transport, *, logout=False, product_version='5.9.3'):
        super().__init__(transport, capture_account=False, product_version=product_version)
        self.logout = logout

    def _make_protocol(self, **kwargs):
        return (LogoutProtocol if self.logout else AuthStatusProtocol)(**kwargs)

    def _stages(self, workspace, model_id, prompt):
        if model_id is not None or prompt is not None:
            raise ValueError('Account probe only')
        return super()._stages(workspace, model_id, prompt)


class LogoutProtocol(AuthStatusProtocol):
    logout_sent = False

    def _after_auth_status(self):
        if self.status == 'signed_out':
            return super()._after_auth_status()
        if self.status != 'signed_in' or self.logout_sent:
            return self.fail('logout_unconfirmed')
        self.logout_sent = True
        self.account_snapshot = None
        return (self._request('auth/logout', {}),)

    def _other_bootstrap_response(self, method, result):
        check(method == 'auth/logout' and self.logout_sent and keys(result, (), ('_meta',)) and meta(result))
        return (self._request('account/read', {}),)


def probe_connection(engine, command, workspace, env, fingerprint, *, cancellation=None, timeout=120):
    result = engine.run(command, workspace, env, workspace=str(workspace), model_id=None, prompt=None,
                        expected_account_digest=fingerprint, cancellation=cancellation, timeout=timeout)
    cleanup = result['cleanup']
    clean = result.get('cleanup_not_required') is True or all(cleanup.get(key) is True for key in
                    ('host_exited', 'owned_job_empty', 'handles_closed', 'cleanup_complete', 'io_threads_stopped'))
    if not clean:
        return {'status': 'unavailable', 'reason': 'CLEANUP_UNCONFIRMED'}, False
    if result['fault'] or not result['cleanup_confirmed'] or not engine.protocol.ready:
        observation = {'status': 'unavailable', 'reason': engine.protocol.failure_code or 'PROBE_FAILED'}
        if engine.protocol.account_change is not None:
            observation['account_change'] = engine.protocol.account_change
        return observation, True
    return {'status': engine.protocol.status, 'observed_at': engine.protocol.observed_at}, True


def read_resident_account(connection, fingerprint, cancellation):
    engine = AuthStatusProbe(SupervisedACPTransport())
    clean = False
    try:
        observation, clean = probe_connection(engine, *connection, fingerprint, cancellation=cancellation, timeout=15)
        return observation
    finally:
        if not clean:
            RETAINED.append((engine, None))


def read_account(target, cancellation=None, *, profile_access=None):
    recipe = target.recipe
    assets = verify_node_runtime_assets(target.assets_root, adapter_id=recipe['adapter_id'])
    command = workbuddy_command(assets)
    # Asset reads can be slow. The task may proceed while they run.
    access = nullcontext(True) if profile_access is None else profile_access()
    with access as allowed:
        if not allowed or (cancellation is not None and cancellation.is_set()):
            return {'status': 'unavailable', 'reason': 'PROBE_DEFERRED'}
        return _read_profile_account(recipe, assets, command, cancellation)


def _read_profile_account(recipe, assets, command, cancellation, *, logout=False):
    engine = None
    retain = False
    try:
        profile = open_profile(Path(recipe['profile_path']))
    except ProfileError as error:
        return {'status': 'unavailable', 'reason': error.code}
    try:
        if profile.state != 'authenticated_confirmed' or profile.expected_account_digest != recipe['account_fingerprint']:
            return {'status': 'unavailable', 'reason': 'PROFILE_NOT_READY'}
        engine = AuthStatusProbe(SupervisedACPTransport(), logout=logout,
                                 product_version=assets['product_version'])
        env = profile.begin_node_execution(assets['host_node'])
        workspace = profile.root / 'workspace'
        retain = True
        observation, clean = probe_connection(engine, command, workspace, env, profile.expected_account_digest,
                                              cancellation=cancellation)
        retain = not clean
        if clean:
            profile.finish_execution(cleanup_confirmed=True)
        return observation
    finally:
        if retain:
            RETAINED.append((engine, profile))
        else:
            profile.close()


def bound_target(config_path, *, prefer_agent=True):
    config = json.loads(config_path.read_bytes())
    if config['schema_version'] != 2:
        return None
    targets = [target for target in parse_targets(config['targets']) if target.recipe['adapter_id'] in SUPPORTED_ADAPTERS]
    profiles = {(t.recipe['profile_path'], t.recipe['account_fingerprint']) for t in targets}
    if len(profiles) != 1:
        return None
    preferred = AGENT_ADAPTER_ID if prefer_agent else PIPE_ADAPTER_ID
    return next((target for target in targets if target.recipe['adapter_id'] == preferred), targets[0])


def logout_account(target):
    assets = verify_node_runtime_assets(target.assets_root, adapter_id=target.recipe['adapter_id'])
    return _read_profile_account(target.recipe, assets, workbuddy_command(assets, named_pipe=False),
                                 None, logout=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read current authentication using the bound WorkBuddy profile.')
    parser.add_argument('--node-config', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        target = bound_target(args.node_config)
        result = read_account(target) if target else {'status': 'unavailable', 'reason': 'NO_SINGLE_PROFILE'}
    except Exception:
        result = {'status': 'unavailable', 'reason': 'LOCAL_PROBE_FAILED'}
    print(json.dumps(result), flush=True)
    if RETAINED:
        hold_retained()
    return 1 if result['status'] in ('unavailable', 'inconsistent') else 0


if __name__ == '__main__':
    raise SystemExit(main())
