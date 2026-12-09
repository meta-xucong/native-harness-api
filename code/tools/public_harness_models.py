"""User-run native model catalog read: empty session only, never prompt or select.

Real authenticated catalog and model execution are NOT_RUN in development.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from native_harness_api.beta15_session import decode_frame
from native_harness_api.public_sfe_owned_session import PublicSfeOwnedSession
from native_harness_api.supervised_acp_transport import SupervisedACPTransport
from native_harness_api.public_sfe_session import keys, meta
from native_harness_api.workbuddy_node_assets import ADAPTER_ID, NODE_RELEASES, PIPE_ADAPTER_ID
from native_harness_api.workbuddy_node_session import WorkBuddyNodeSession
from public_harness_runtime_assets import workbuddy_command

RETAINED = []
EXPLAIN = ('Reads the native model choices for an already confirmed retained CN WorkBuddy profile. '
           'Creates and closes ONE empty native session, which can perform native configuration/network work. '
           'No prompt, model selection, tool approval, login, logout or credential import is sent. '
           'No catalog is saved on failure; profile reuse requires verified account/Product and owned cleanup. '
           'Model IDs are displayed only after verified cleanup; no binding is saved.')

_MODEL_PROTOCOL_FAILURES = ('timeout', 'eof', 'transport', 'protocol', 'interaction_refused',
                            'evidence_changed', 'limit', 'rpc_error', 'prompt_ack_missing_fields')
_MODEL_SETUP_STEPS = ('launch', 'initialize', 'account/updated', 'product/updated',
                      'product/read', 'account/read', 'auth/status', 'session/new')
_MODEL_OWNED_FAULTS = ('CANCEL_REQUESTED', 'EXECUTION_UNCONFIRMED', 'TURN_NOT_COMPLETED',
                       'CLOSE_UNCONFIRMED', 'CLEANUP_UNCONFIRMED', 'SESSION_CLOSE_UNCONFIRMED',
                       'SEND_UNCONFIRMED', 'INVALID_FRAME', 'STDERR_LIMIT', 'OUTPUT_LIMIT',
                       'FRAME_LIMIT', 'READ_FAILED', 'WRITE_FAILED', 'CATALOG_CHANGED', 'CATALOG_REJECTED')
_MODEL_COORDINATOR_FAULTS = ('INVALID_CLOCK', 'TIMEOUT', 'INVALID_NEW_INTENT',
                             'INVALID_SELECTION_INTENT', 'INVALID_PROMPT_INTENT', 'INVALID_RESPONSE',
                             'TURN_INDETERMINATE', 'MODEL_EVIDENCE_LOST', 'INVALID_UPDATE', 'DISCONNECTED')
_MODEL_PHASES = ('new', 'creating', 'created', 'selecting', 'selected', 'prompting',
                 'running', 'closing', 'closed', 'finished', 'indeterminate')


def _safe_category(value, allowed):
    return value if type(value) is str and value in allowed else ('other' if value else None)


def model_discovery_diagnostic(result, engine):
    """Project only fixed protocol categories and booleans; never surface account or response data."""
    protocol = getattr(engine, 'protocol', None)
    evidence = protocol.evidence() if protocol is not None else {}
    coordinator = getattr(protocol, 'coordinator', None)
    raw_frame = evidence.get('first_failed_frame') if type(evidence) is dict else None
    diagnostic = {
        'owned_fault': _safe_category(getattr(engine, 'fault', None), _MODEL_OWNED_FAULTS),
        'protocol_failure': _safe_category(evidence.get('failure_code'), _MODEL_PROTOCOL_FAILURES),
        'last_setup_step': (evidence.get('last_setup_step')
                            if evidence.get('last_setup_step') in _MODEL_SETUP_STEPS else 'unknown'),
        'coordinator_fault': _safe_category(getattr(coordinator, 'fault', None), _MODEL_COORDINATOR_FAULTS),
        'session_phase': (getattr(coordinator, 'phase', None)
                          if getattr(coordinator, 'phase', None) in _MODEL_PHASES else 'unknown'),
        'catalog_received': getattr(engine, 'catalog', None) is not None,
        'account_verified': evidence.get('account_verified') is True,
        'protocol_ready': evidence.get('protocol_ready') is True,
        'session_closed': result.get('session_closed') is True,
        'cleanup_confirmed': result.get('cleanup_confirmed') is True,
        'natural_exit_zero': result.get('natural_exit_zero') is True,
    }
    if type(raw_frame) is dict:
        diagnostic['first_failed_frame'] = raw_frame
    return diagnostic


def require(ok):
    if not ok: raise ValueError('CATALOG_REJECTED')


def label(value):
    require(type(value) is str and 0 < len(value) <= 256 and all(ord(c) >= 32 and ord(c) != 127 for c in value))
    return value


def model_id(value):
    require(type(value) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}', value) is not None and '://' not in value)
    return value


def project_models(options):
    """Pinned ACP SessionConfigSelect[Group/Option]; retain only IDs/names/current."""
    require(type(options) is list and 0 < len(options) <= 128)
    configs = [o for o in options if type(o) is dict and o.get('configId') == 'model']
    require(len(configs) == 1)
    model = configs[0]
    require(keys(model, ('configId','name','type','currentValue','options'), ('description','category','_meta')) and meta(model))
    require(model['type'] == 'select'); label(model['name'])
    require(model.get('description') is None or type(model['description']) is str)
    require(model.get('category') is None or type(model['category']) is str)
    values = model['options']; require(type(values) is list and 0 < len(values) <= 128)
    grouped = all(type(v) is dict and 'groupId' in v for v in values)
    flat = all(type(v) is dict and 'value' in v and 'groupId' not in v for v in values)
    require(grouped or flat)
    choices = []; groups = set()
    for value in values:
        if grouped:
            require(keys(value, ('groupId','name','options'), ('_meta',)) and meta(value))
            group = label(value['groupId']); label(value['name']); require(group not in groups); groups.add(group)
            require(type(value['options']) is list and len(value['options']) <= 128)
            choices.extend(value['options'])
        else: choices.append(value)
    require(0 < len(choices) <= 256)
    result = []; seen = set()
    for choice in choices:
        require(keys(choice, ('value','name'), ('description','_meta')) and meta(choice))
        require(choice.get('description') is None or type(choice['description']) is str)
        value = model_id(choice['value']); name = label(choice['name'])
        require(value not in seen); seen.add(value); result.append({'id':value,'name':name})
    current = model_id(model['currentValue']); require(current in seen)
    return {'current_model_id': current, 'models': result}


class ModelsOwnedSession(PublicSfeOwnedSession):
    def __init__(self, transport, *, node_runtime=False, product_version='5.9.3'):
        super().__init__(transport)
        self.catalog = None
        self.node_runtime = node_runtime
        self.product_version = product_version

    def _make_protocol(self, **kwargs):
        if self.node_runtime:
            return WorkBuddyNodeSession(product_version=self.product_version, **kwargs)
        return super()._make_protocol(**kwargs)

    def _stages(self, workspace, _model_id, _prompt):
        return [(self.protocol.start, lambda: self.protocol.ready),
                (lambda: self.protocol.new_session(workspace), lambda: self.protocol.coordinator.phase == 'created')]

    def _dispatch(self, raw):
        candidate = None
        try:
            if raw is not None:
                value = decode_frame(raw)
                entry = self.protocol._pending.get(value.get('id')) if type(value.get('id')) is int else None
                if entry is not None and entry[0] == 'session/new' and 'result' in value:
                    candidate = value['result'].get('configOptions')
                # A changing catalog is not a reusable model-selection result.
                update = value.get('params', {}).get('update', {})
                commands_only = (self.node_runtime and isinstance(update, dict)
                                 and update.get('sessionUpdate') == 'available_commands_update')
                if value.get('method') == 'session/update' and not commands_only:
                    self._fail('CATALOG_CHANGED')
            super()._dispatch(raw)
            if candidate is not None and not self.fault and not self.protocol.failure_code:
                require(self.protocol.coordinator.phase == 'created' and self.catalog is None)
                self.catalog = project_models(candidate)
                model = self.protocol.coordinator.model
                require({x['id'] for x in self.catalog['models']} == set(model.admitted) and self.catalog['current_model_id'] == model.current)
        except Exception:
            self.catalog = None; self._fail('CATALOG_REJECTED')

    def discover(self, command, cwd, env, *, workspace, expected_account_digest, timeout=60, cleanup_timeout=10):
        result = super().run(command,cwd,env,workspace=workspace,model_id=None,prompt=None,
                             expected_account_digest=expected_account_digest,timeout=timeout,cleanup_timeout=cleanup_timeout)
        coordinator = self.protocol.coordinator
        ok = (self.catalog is not None and not self.fault and not self.protocol.failure_code and not coordinator.fault
              and not coordinator.prompt_intent_issued and coordinator.close_acknowledged and result['cleanup_confirmed'])
        protocol_evidence = self.protocol.evidence()
        # Do not expose generic session evidence, server content or account data.
        return {'schema_version':1, 'success':ok, 'catalog':self.catalog if ok else None,
                'cleanup_confirmed':result['cleanup_confirmed'], 'natural_exit_zero':result['natural_exit_zero'],
                'session_closed':coordinator.close_acknowledged, 'prompt_sent':False, 'model_selected':False,
                'real_model_ready':False, 'account_verified':protocol_evidence.get('account_verified') is True,
                'auth_status_verified':protocol_evidence.get('protocol_ready') is True}


def discover_models(assets, profile, *, transport=None, timeout=60, cleanup_timeout=10):
    """Caller holds the profile lock; returns local-only catalog, never persists model choice."""
    node_runtime = assets.get('adapter_id') in NODE_RELEASES
    engine = ModelsOwnedSession(transport or SupervisedACPTransport(), node_runtime=node_runtime,
                                product_version=assets['product_version'] if node_runtime else '5.9.3')
    result = {'schema_version':1,'success':False,'catalog':None,'cleanup_confirmed':False,
              'profile_closed':False,'profile_restored':False,'prompt_sent':False,'model_selected':False,
              'real_model_ready':False,'account_verified':False,'auth_status_verified':False}
    began = False
    execution_finished = False
    try:
        require(profile.state == 'authenticated_confirmed' and profile.verify() is True)
        digest = profile.expected_account_digest
        profile.begin_execution(); began = True
        workspace = profile.root / 'workspace' / ('catalog-' + uuid.uuid4().hex)
        workspace.mkdir(); require(profile.verify() is True)
        env = (profile.environment(assets['host_node'], node_runtime=True) if node_runtime
               else profile.environment(assets['host_node']))
        command = workbuddy_command(assets)
        result.update(engine.discover(command,workspace,env,workspace=str(workspace),expected_account_digest=digest,
                                     timeout=timeout,cleanup_timeout=cleanup_timeout))
        require(result['success'] and result['cleanup_confirmed'] and profile.verify() is True)
        profile.finish_execution(cleanup_confirmed=True)
        execution_finished = True
        require(profile.verify() is True)
        result['profile_restored'] = True
        profile.close(); result['profile_closed'] = True
    except BaseException:
        result['success'] = False; result['catalog'] = None
        try:
            safe_profile_restore = (began and not execution_finished and result['cleanup_confirmed'] is True
                                    and result['account_verified'] is True
                                    and result['auth_status_verified'] is True
                                    and result['prompt_sent'] is False)
            if safe_profile_restore:
                profile.finish_execution(cleanup_confirmed=True)
                execution_finished = True
                require(profile.verify() is True)
                result['profile_restored'] = True
            elif began:
                profile.quarantine()
        except BaseException: pass
        # Only close the lock after independently confirmed process and IO cleanup.
        if not began and not engine._attempted:
            try: profile.close(); result['profile_closed'] = True
            except BaseException: pass
        if result['cleanup_confirmed']:
            try:
                if result['profile_restored']:
                    require(profile.verify() is True and profile.state == 'authenticated_confirmed')
                else:
                    require(profile.verify() is True and profile.state in ('unknown_retained','execution_unknown')
                            and profile.expected_account_digest is None)
                profile.close(); result['profile_closed'] = True
            except BaseException: pass
        if not result['profile_closed']: RETAINED.append((engine,profile))
    if not result['success']:
        result['diagnostics'] = model_discovery_diagnostic(result, engine)
    return result


def export_target(result, *, profile_root, profile_id, account_fingerprint, assets_root, native_model, public_alias,
                  adapter_id='workbuddy.public-sfe.v1'):
    """Export a local recipe only after this discovery restored/closed its profile."""
    require(result.get('success') is True and result.get('cleanup_confirmed') is True
            and result.get('profile_restored') is True and result.get('profile_closed') is True)
    require(native_model in {model['id'] for model in result['catalog']['models']})
    from native_harness_api.harness_registry import make_recipe, binding_for, profile_path
    recipe = make_recipe(adapter_id=adapter_id, profile_path=str(profile_root),
        profile_id=profile_id, account_fingerprint=account_fingerprint,
        native_model=native_model, public_alias=public_alias)
    return {'recipe': recipe, 'binding': binding_for(recipe).wire(), 'assets_root': profile_path(str(assets_root))}


def hold_retained():
    """Keep uncertain owners alive, also when called by the thin launcher."""
    while RETAINED:
        try: time.sleep(1)
        except KeyboardInterrupt: continue


class SafeParser(argparse.ArgumentParser):
    def error(self, message): raise ValueError('ARGUMENTS_REJECTED')


def main(argv=None, *, node_runtime=False, adapter_id=None):
    parser = SafeParser(description=__doc__)
    parser.add_argument('--assets-root',type=Path)
    parser.add_argument('--profile',type=Path)
    parser.add_argument('--explain',action='store_true')
    parser.add_argument('--target-model')
    parser.add_argument('--public-alias')
    if node_runtime:
        parser.add_argument('--named-pipe', action='store_true')
    exporting = False
    try:
        args = parser.parse_args(argv)
        require((args.target_model is None) == (args.public_alias is None))
        exporting = args.target_model is not None
        if args.explain: print(EXPLAIN); return 0
        require(os.name == 'nt' and sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty())
        require(args.assets_root is not None and args.profile is not None)
        from public_harness_runtime_assets import verify_runtime_assets, verify_node_runtime_assets
        from public_harness_login_profile import open_profile
        if node_runtime:
            adapter = adapter_id or (PIPE_ADAPTER_ID if args.named_pipe else ADAPTER_ID)
            assets = verify_node_runtime_assets(args.assets_root, adapter_id=adapter)
        else:
            assets = verify_runtime_assets(args.assets_root)
        profile = open_profile(args.profile)
        frozen_identity = (profile.root, profile.root.name, profile.expected_account_digest) if exporting else None
        print(EXPLAIN, file=sys.stderr if exporting else sys.stdout)
        result = discover_models(assets,profile)
        if exporting and result['success']:
            root, identity, fingerprint = frozen_identity
            value = export_target(result, profile_root=root, profile_id=identity, account_fingerprint=fingerprint,
                assets_root=args.assets_root, native_model=args.target_model, public_alias=args.public_alias,
                **({'adapter_id': assets['adapter_id']} if node_runtime else {}))
            print(json.dumps(value, ensure_ascii=False, indent=2))
        elif result['success']:
            print('Retained profile: ' + ascii(str(profile.root)))
            print('Native catalog, not a model invocation or entitlement guarantee:')
            for model in result['catalog']['models']:
                print(model['id'] + '  ' + ascii(model['name']))
            print('Current model: ' + result['catalog']['current_model_id'])
            print('Choose an exact ID for native_model in your local configuration; no binding was written.')
        else:
            stream = sys.stderr if exporting else sys.stdout
            print('Catalog unavailable. No model binding saved; profile may require reconciliation.', file=stream)
            diagnostic = result.get('diagnostics')
            if type(diagnostic) is dict:
                print('Safe model discovery diagnostics: ' +
                      json.dumps(diagnostic, sort_keys=True, separators=(',',':')), file=sys.stderr)
        hold_retained()
        return 0 if result['success'] else 1
    except (Exception,KeyboardInterrupt):
        if RETAINED:
            # Even output/TTY failure must not release uncertain process owners.
            hold_retained()
        print('Catalog not started or unconfirmed; no automatic retry or model binding.', file=sys.stderr if exporting else sys.stdout)
        return 1

if __name__=='__main__':raise SystemExit(main())
