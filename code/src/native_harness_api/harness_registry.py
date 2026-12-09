"""Pinned text adapters and canonical, local-only execution recipes.

No plugin loading or discovery occurs here. Binding remains the v1 wire type.
"""
from dataclasses import dataclass
import ntpath
import re
from types import MappingProxyType

from .contracts import Binding, digest, identifier
from .native_bindings import MAX_BINDINGS, validate_bindings
from .text_adapters import TEXT_ADAPTERS, WORKBUDDY_SFE

ADAPTERS = MappingProxyType({name: entry.pins for name, entry in TEXT_ADAPTERS.items()})
RECIPE_FIELDS = frozenset({'recipe_version', 'adapter_id', 'platform', 'product_version',
    'protocol_version', 'asset_identity', 'profile_path', 'profile_id',
    'account_fingerprint', 'policy_id', 'native_model', 'public_alias'})


def profile_path(value):
    """Canonical Windows local path; the profile tool checks the actual disk."""
    if (not isinstance(value, str) or not re.match(r'^[A-Za-z]:[\\/]', value)
            or any(c in value for c in ('%', '$', '~', '\x00'))
            or '..' in value.replace('\\', '/').split('/')):
        raise ValueError('Absolute fixed-drive profile path required')
    return ntpath.normcase(ntpath.normpath(value))


def make_recipe(*, adapter_id, profile_path: str, profile_id, account_fingerprint,
                native_model, public_alias, **local_cli):
    if adapter_id not in ADAPTERS:
        raise ValueError('Unsupported native adapter')
    return normalize_recipe(dict(recipe_version=1, adapter_id=adapter_id,
        **ADAPTERS[adapter_id], profile_path=profile_path, profile_id=profile_id,
        account_fingerprint=account_fingerprint, native_model=native_model, public_alias=public_alias, **local_cli))


def normalize_recipe(value):
    extra = {'cli_path', 'cli_sha256', 'codex_home'} if isinstance(value, dict) and value.get('adapter_id') == 'codex.user-cli.v1' else set()
    if type(value) is not dict or set(value) != RECIPE_FIELDS | extra:
        raise ValueError('Exact execution recipe required')
    recipe = dict(value)
    adapter = ADAPTERS.get(recipe['adapter_id'])
    if (adapter is None or type(recipe['recipe_version']) is not int or recipe['recipe_version'] != 1
            or any(recipe[k] != v for k, v in adapter.items())):
        raise ValueError('Pinned adapter recipe required')
    recipe['profile_path'] = profile_path(recipe['profile_path'])
    if extra:
        for key in ('cli_path', 'codex_home'):
            recipe[key] = profile_path(recipe[key])
        if (ntpath.basename(recipe['cli_path']) != 'codex.exe' or
                not isinstance(recipe['cli_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', recipe['cli_sha256'])):
            raise ValueError('Frozen user CLI identity required')
    identifier(recipe['profile_id'])
    if not isinstance(recipe['account_fingerprint'], str) or not re.fullmatch('[0-9a-f]{64}', recipe['account_fingerprint']):
        raise ValueError('Confirmed public account fingerprint required')
    binding = binding_for(recipe)
    prefix = TEXT_ADAPTERS[recipe['adapter_id']].alias_prefix
    if not binding.model_alias.startswith(prefix):
        raise ValueError('Alias must name its harness')
    validate_bindings((binding,), mode='harness_local_trial')
    return recipe


def binding_for(recipe):
    return Binding('h2-' + digest(dict(recipe)), 1, recipe['public_alias'], recipe['native_model'])


@dataclass(frozen=True)
class ExecutionTarget:
    recipe: object
    binding: Binding
    assets_root: str

    @classmethod
    def from_value(cls, value):
        if type(value) is not dict or set(value) != {'recipe', 'binding', 'assets_root'}:
            raise ValueError('Explicit recipe, binding and asset root required')
        recipe = normalize_recipe(value['recipe'])
        binding = Binding(**value['binding'])
        if binding != binding_for(recipe):
            raise ValueError('Binding does not freeze this execution recipe')
        assets = profile_path(value['assets_root'])
        return cls(MappingProxyType(recipe), binding, assets)


def parse_targets(value):
    if type(value) is not list or not 1 <= len(value) <= MAX_BINDINGS:
        raise ValueError('One to 32 explicit targets required')
    targets = tuple(ExecutionTarget.from_value(v) for v in value)
    validate_bindings(tuple(t.binding for t in targets), mode='harness_local_trial')
    return targets
