"""Built-in text execution adapters. Registration is explicit and local to Native."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import MappingProxyType

from .contracts import digest
from .workbuddy_node_assets import NODE_RELEASES

WORKBUDDY_SFE = 'workbuddy.public-sfe.v1'

WORKBUDDY_ASSETS = {
    'sfe_tree': {'sha256': 'ba4ea62cc1a2be04098416a91d97951bd6fe4e6a7aee02713d1a5e9912420488', 'files': 65, 'bytes': 193650089},
    'node_tree': {'sha256': '560eaae5d491412a3a2b0b84a39e3d9ded151d7e103ff6b2ff54df53fde4fdb0', 'files': 2447, 'bytes': 98429225},
    'executable_sha256': '5a55b64f73eadc515120212f117cdfe4b25d4633ab4a57717aab2ba90b6e97b2',
    'node_sha256': 'c5ff4c736112dd483c750fd4149d30c8a116db1a49b8b3ec88be4b65e6c86c19',
    'product_sha256': '65e7e270a13413de3fcdb1810cd18e3cfd0037d9e2d4d1213cc26d48c6f054ac',
}
CODEX_ASSETS = {'archive_sha256': '16f99769bd4accc519cf22079645db445907182c8b96bc626f496b7390f5ad46',
                'archive_bytes': 164336310}
USER_CLI_CONTRACT = {'version': '0.167.0', 'protocol': 'app-server-v2', 'entry': 'codex app-server'}


@dataclass(frozen=True)
class TextAdapter:
    alias_prefix: str
    pins: Mapping[str, str]
    bind: Callable  # (config, target, execution_timeout, resident) -> (invoke, project_result)


def _workbuddy(config, target, execution_timeout, resident):
    from .native_trial_runtime import NativeTrialConfig
    from .public_sfe_adapter import project_result, project_workbuddy_node_result

    if resident is not None:
        from .workbuddy_resident import project_resident_result
        return partial(resident.invoke, execution_timeout=execution_timeout), project_resident_result

    recipe = target.recipe
    profile = Path(recipe['profile_path'])
    node_adapter = recipe['adapter_id'] if recipe['adapter_id'] in NODE_RELEASES else None
    native = NativeTrialConfig(
        source=config.source, ledger_instance=config.ledger_instance,
        bridge_url=config.bridge_url, binding=target.binding, owner=config.owner,
        data_dir=profile / 'control', assets_root=Path(target.assets_root), profile_root=profile,
        execution_timeout=execution_timeout, cleanup_timeout=config.cleanup_timeout,
        workbuddy_node_adapter=node_adapter, expected_profile_id=recipe['profile_id'],
        expected_account_fingerprint=recipe['account_fingerprint'])
    return native.invoke, project_workbuddy_node_result if node_adapter else project_result


def _codex(config, target, execution_timeout, _resident):
    from .codex_session import project_result
    from .codex_trial_runtime import invoke

    return partial(invoke, target, execution_timeout=execution_timeout,
                   cleanup_timeout=config.cleanup_timeout), project_result


def _workbuddy_entry(version, assets):
    return TextAdapter('workbuddy-', MappingProxyType({
        'platform': 'windows-x64', 'product_version': version,
        'protocol_version': assets.get('protocol_version', 'public-harness-0.2.0-beta.16'), 'asset_identity': digest(assets),
        'policy_id': 'workbuddy-local-trial-v1',
    }), _workbuddy)


def _codex_entry(assets):
    return TextAdapter('codex-', MappingProxyType({
        'platform': 'windows-x64', 'product_version': 'rust-v0.167.0',
        'protocol_version': 'app-server-v2', 'asset_identity': digest(assets),
        'policy_id': 'codex-read-only-on-request-v1',
    }), _codex)


TEXT_ADAPTERS = MappingProxyType({
    WORKBUDDY_SFE: _workbuddy_entry('5.9.3', WORKBUDDY_ASSETS),
    **{adapter: _workbuddy_entry(version, assets)
       for adapter, (version, assets) in NODE_RELEASES.items()},
    'codex.user-cli.v1': _codex_entry(USER_CLI_CONTRACT),
    'codex.app-server.v1': _codex_entry(CODEX_ASSETS),
})
TEXT_ALIAS_PREFIXES = tuple(dict.fromkeys(adapter.alias_prefix for adapter in TEXT_ADAPTERS.values()))
