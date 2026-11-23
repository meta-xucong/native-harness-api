"""Explicit v2 local-trial configuration sharing one journal and evidence store."""
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .runtime import RuntimeConfig
from .harness_registry import ExecutionTarget, parse_targets, WORKBUDDY_SFE
from .workbuddy_node_assets import NODE_RELEASES, PIPE_ADAPTER_ID
from .bridge_client import BridgeClient, NodeClient
from .facade import Facade, Service
from .node import Journal, NodePolicy, Runner
from .public_sfe_adapter import DurableNativeAdapter


@dataclass(frozen=True)
class MultiHarnessConfig(RuntimeConfig):
    targets: tuple[ExecutionTarget, ...] = ()
    execution_timeout: float = 120
    target_execution_timeouts: tuple[tuple[str, float], ...] = ()
    cleanup_timeout: float = 10
    workbuddy_resident: bool = False
    workbuddy_resident_center: bool = False

    @classmethod
    def from_value(cls, value):
        data = dict(value)
        if (data.pop('mode', None) != 'harness_local_trial'
                or type(data.get('schema_version')) is not int or data.pop('schema_version') != 2):
            raise ValueError('Explicit harness_local_trial schema version 2 required')
        if any(k in data for k in ('binding', 'bindings', 'fake_mode', 'adapter')):
            raise ValueError('Native v2 uses targets, not legacy adapter settings')
        targets = parse_targets(data.pop('targets'))
        timeouts = data.pop('target_execution_timeouts', {})
        if type(timeouts) is not dict:
            raise ValueError('Per-target execution timeouts must be an object')
        owner = data.pop('owner')
        if type(owner) is not list or len(owner) != 2:
            raise ValueError('One trusted owner required')
        data.update(targets=targets, target_execution_timeouts=tuple(timeouts.items()),
                    binding=targets[0].binding, owner=tuple(owner),
                    data_dir=Path(data['data_dir']))
        obj = cls(**data)
        obj.validate()
        return obj

    @property
    def configured_bindings(self):
        return tuple(t.binding for t in self.targets)

    def _validate_binding(self):
        # Targets and their complete recipe/Binding correspondence were checked
        # once at the config boundary. Internal routing uses those frozen values.
        if not self.targets or self.binding != self.targets[0].binding:
            raise ValueError('Explicit targets required')

    def validate(self):
        super().validate()
        if type(self.workbuddy_resident) is not bool:
            raise ValueError('workbuddy_resident must be boolean')
        if (type(self.workbuddy_resident_center) is not bool
                or self.workbuddy_resident_center and not self.workbuddy_resident):
            raise ValueError('workbuddy_resident_center requires workbuddy_resident')
        if self.workbuddy_resident:
            def identity(target):
                recipe = target.recipe
                return (target.assets_root, recipe['profile_path'], recipe['profile_id'], recipe['account_fingerprint'])

            if any(target.recipe['adapter_id'] != PIPE_ADAPTER_ID
                   or identity(target) != identity(self.targets[0]) for target in self.targets):
                raise ValueError('Resident WorkBuddy requires Named Pipe targets with one profile and asset binding')
        for value, maximum in ((self.execution_timeout, 3600), (self.cleanup_timeout, 300)):
            if type(value) not in (int, float) or not 0 < value <= maximum:
                raise ValueError('Invalid bounded native timeout')
        targets = {target.binding.model_alias: target for target in self.targets}
        seen = set()
        for alias, value in self.target_execution_timeouts:
            target = targets.get(alias)
            if (target is None or (target.recipe['adapter_id'] != WORKBUDDY_SFE and target.recipe['adapter_id'] not in NODE_RELEASES)
                    or alias in seen or type(value) not in (int, float) or not 0 < value <= 3600):
                raise ValueError('Invalid per-target execution timeout')
            seen.add(alias)

    def resolve(self, binding, *, resident=None):
        target = next((t for t in self.targets if t.binding == binding), None)
        if target is None:
            raise ValueError('Frozen execution target is not configured')
        recipe = target.recipe
        adapter_id = recipe['adapter_id']
        execution_timeout = dict(self.target_execution_timeouts).get(binding.model_alias, self.execution_timeout)
        if adapter_id == WORKBUDDY_SFE or adapter_id in NODE_RELEASES:
            from .native_trial_runtime import NativeTrialConfig
            from .public_sfe_adapter import project_result, project_workbuddy_node_result
            if resident is not None:
                from .workbuddy_resident import project_resident_result
                return partial(resident.invoke, execution_timeout=execution_timeout), project_resident_result
            profile = Path(recipe['profile_path'])
            native = NativeTrialConfig(
                source=self.source, ledger_instance=self.ledger_instance,
                bridge_url=self.bridge_url, binding=binding, owner=self.owner,
                data_dir=profile / 'control', assets_root=Path(target.assets_root),
                profile_root=profile, execution_timeout=execution_timeout,
                cleanup_timeout=self.cleanup_timeout,
                workbuddy_node_adapter=adapter_id if adapter_id in NODE_RELEASES else None,
                expected_profile_id=recipe['profile_id'],
                expected_account_fingerprint=recipe['account_fingerprint'])
            return native.invoke, project_workbuddy_node_result if adapter_id in NODE_RELEASES else project_result
        if recipe['adapter_id'] in ('codex.app-server.v1', 'codex.user-cli.v1'):
            from .codex_trial_runtime import invoke
            from .codex_session import project_result
            return partial(invoke, target, execution_timeout=execution_timeout,
                           cleanup_timeout=self.cleanup_timeout), project_result
        raise ValueError('Unsupported native adapter')

    def facade(self, environ=None):
        source = self.credential(self.source_token_env, environ)
        facade = self.credential(self.facade_token_env, environ)
        if source == facade:
            raise ValueError('Distinct credentials required')
        client = BridgeClient(self.bridge_url, source, self.ledger_instance)
        service = Service(self.source, client, {b.model_alias: b for b in self.configured_bindings},
                          self.accepting_new, self.owner)
        return Facade({facade: service}, wait_seconds=self.wait_seconds, mode='harness_local_trial')

    def runner(self, environ=None):
        # No current target/profile/account is opened for recovery. The existing
        # data_dir and journal lock are the resource identity, not the targets.
        from .native_trial_runtime import _tools
        _, checked_path, _ = _tools()
        checked_path(self.data_dir)
        client = NodeClient(self.bridge_url, self.credential(self.node_token_env, environ))
        policy = NodePolicy(self.source, self.ledger_instance, frozenset({self.owner}),
                            self.configured_bindings, mode='harness_local_trial')
        evidence_root = self.data_dir / 'native-evidence'
        evidence_root.mkdir(exist_ok=True)
        resident = None
        if self.workbuddy_resident:
            from .workbuddy_resident import ResidentWorkBuddy
            target = next(target for target in self.targets if target.recipe['adapter_id'] == PIPE_ADAPTER_ID)
            resident = ResidentWorkBuddy(target, self.cleanup_timeout,
                                         borrow_center=self.workbuddy_resident_center)
        adapter = DurableNativeAdapter(evidence_root,
            bindings=self.configured_bindings, resolve=partial(self.resolve, resident=resident),
            event_horizon=self.execution_timeout)
        return Runner(client, Journal(self.data_dir / 'journal'), adapter, policy=policy, resident=resident)
