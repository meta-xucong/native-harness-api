"""Offline complete client packager. Copies pinned assets; never executes them."""
import argparse
from io import BytesIO
import json
from pathlib import Path
import subprocess
import stat
import re
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from public_harness_runtime_assets import verify_runtime_assets, verify_node_runtime_assets
from native_harness_api.workbuddy_node_assets import (
    AGENT_ADAPTER_ID, AGENT_CLIENT_KIND, CLIENT_KIND as NODE_KIND, NODE_ASSETS, NODE_ENTRY, NODE_EXE, NODE_RELEASES,
)
from public_harness_catalog_assets import (
    DECLARATION_TREES, JS_SUFFIXES, MAX_FILE, NODE_TREE, OVERLAY_SHA, SFE_TREE, SOURCE_MAP_SUFFIXES,
    declaration_archive_name, declaration_asset, declaration_records, inline_source_map, regular,
    split_source_map, tree_manifest, validate_inventory,
)
from build import runtime_files, read_regular, digest
from codex_assets import verify_assets as verify_codex_assets, TREE as CODEX_TREE
from workbuddy_node_tools import HOST_ORIGINAL_NAMES, NODE_STARTUP_TREE, TOOLS_ARCHIVE, tool_archive, tool_stubs, tool_tree

CODEX_TOOLS = ('codex_assets.py', 'codex_profile.py', 'codex_control_protocol.py', 'codex_login.py', 'codex_user_cli.py')
CODEX_KIND = 'native-harness-windows-codex-client'
CODEX_EXE_SIZE = 280844080
MANIFEST = 'CLIENT-MANIFEST.json'
NODE_HARNESSES = ('workbuddy-node', 'workbuddy-agentserver')

TOOLS = ('prepare_native_deployment.py', 'public_harness_preflight.py', 'public_harness_models.py', 'public_harness_login.py', 'public_harness_login_profile.py', 'public_harness_login_protocol.py',
         'public_harness_runtime_assets.py', 'public_harness_catalog_assets.py', 'public_harness_catalog_protocol.py',
         'workbuddy_named_pipe.mjs', 'workbuddy_agent_usage.mjs', 'workbuddy_node_tool_entry.cjs', 'workbuddy_node_tools.py')
PACKAGING = ('client.py', 'quick_start.py', 'Client.cmd', 'CLIENT-README.zh-CN.md', 'client-config.example.json')


def sources(code, revision, harness='workbuddy'):
    root = code.parent
    def git(*args):
        return subprocess.run(['git','-C',str(root),*args],check=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE).stdout
    if len(revision) != 40 or any(c not in '0123456789abcdef' for c in revision) or git('rev-parse','HEAD').decode().strip()!=revision:
        raise ValueError('Exact full source revision required')
    if Path(git('rev-parse','--show-toplevel').decode().strip()).resolve()!=root:
        raise ValueError('Repository root mismatch')
    tracked = git('ls-tree','-r','--name-only',revision,'code/src/native_harness_api').decode().splitlines()
    for name in ('native_trial_runtime.py','public_sfe_adapter.py','public_sfe_owned_session.py','public_sfe_session.py'):
        if 'code/src/native_harness_api/'+name not in tracked: raise ValueError('Client implementation incomplete')
    selected = [(p, p[len('code/'):]) for p in tracked if p.endswith('.py') and '/__pycache__/' not in p]
    selected += [('code/tools/'+n,'tools/'+n) for n in TOOLS + CODEX_TOOLS]
    selected += [('code/packaging/'+n,n) for n in PACKAGING if harness != 'codex' or n not in ('CLIENT-README.zh-CN.md', 'client-config.example.json')]
    if harness == 'codex':
        selected += [('code/packaging/CODEX-CLIENT-README.zh-CN.md', 'CLIENT-README.zh-CN.md'),
                     ('code/packaging/CODEX-client-config.example.json', 'client-config.example.json'),
                     ('code/packaging/CODEX-LICENSE.txt', 'licenses/codex/LICENSE'),
                     ('code/packaging/CODEX-NOTICE.txt', 'licenses/codex/NOTICE')]
    if harness in NODE_HARNESSES:
        selected = [(path, dest) for path, dest in selected if dest != 'CLIENT-README.zh-CN.md']
        selected += [('code/tools/public_harness_recover.py', 'tools/public_harness_recover.py'),
                     ('code/packaging/WORKBUDDY-NODE-CLIENT-README.zh-CN.md', 'CLIENT-README.zh-CN.md')]
    if harness == 'workbuddy-node':
        selected += [('code/packaging/patches/workbuddy-beta16-blank-enterprise-id.patch',
                      'licenses/workbuddy/blank-enterprise-id.patch')]
    selected += [('code/docs/DEPLOYMENT_CHAIN.zh-CN.md','DEPLOYMENT_CHAIN.zh-CN.md'),
                 ('code/docs/NATIVE_EVENT_STREAM.md','NATIVE_EVENT_STREAM.md'),
                 ('code/docs/MULTI-HARNESS-CONFIG.md','MULTI-HARNESS-CONFIG.md'),
                 ('code/docs/OPENAI_PROVIDER.md','OPENAI_PROVIDER.md')]
    required = ['code/packaging/build_client.py','code/packaging/build.py']
    if harness == 'workbuddy-node':
        required.extend('code/packaging/' + name for name in
                        ('workbuddy-node-entry.mjs', 'workbuddy-node-package.json', 'workbuddy-node-package-lock.json'))
    if harness == 'workbuddy-agentserver':
        required.append('code/packaging/workbuddy-agentserver-entry.mjs')
    for path in [p for p,_ in selected]+required:
        if read_regular(root/path) != git('show',revision+':'+path):
            raise ValueError('Working tree differs from source revision')
    return {dest:root/path for path,dest in selected}


def package_declarations(assets, files, payloads, *, trees=DECLARATION_TREES):
    for tree in trees:
        name = declaration_archive_name(tree)
        archive = assets / name
        destination = 'assets/' + name
        if archive.exists():
            files[destination] = archive
            continue
        prefix = 'assets/' + tree + '/'
        declarations = sorted(name for name in files if name.startswith(prefix) and declaration_asset(name))
        if not declarations:
            continue
        data = BytesIO()
        with zipfile.ZipFile(data, 'w') as packed:
            for name in declarations:
                member = zipfile.ZipInfo(name[len(prefix):])
                member.create_system = 3
                member.external_attr = 0o100644 << 16
                packed.writestr(member, read_regular(files.pop(name)))
        payloads[destination] = data.getvalue()


def package_source_maps(files, payloads):
    for tree in DECLARATION_TREES:
        declarations = 'assets/' + declaration_archive_name(tree)
        if declarations not in files and declarations not in payloads:
            continue
        prefix = 'assets/' + tree + '/'
        maps = sorted(name for name in files if name.startswith(prefix) and name.endswith(SOURCE_MAP_SUFFIXES))
        for map_name in maps:
            source_name = map_name[:-4]
            if source_name not in files:
                continue
            bundled = inline_source_map(source_name, read_regular(files[source_name]), read_regular(files[map_name]))
            if bundled is not None:
                payloads[source_name] = bundled
                del files[source_name], files[map_name]


def split_node_payload(assets, files):
    """Recover original Node records even when the input already packs maps."""
    prefix = 'assets/node/'
    optional = {}
    for name in sorted(files):
        if not name.startswith(prefix):
            continue
        relative = name[len(prefix):]
        if relative in HOST_ORIGINAL_NAMES:
            continue
        content = read_regular(files.pop(name))
        if relative.lower().endswith(JS_SUFFIXES):
            content, mapping = split_source_map(relative, content)
            if mapping is not None:
                optional[relative + '.map'] = mapping
        optional[relative] = content
    declaration_archive = assets / declaration_archive_name('node')
    if declaration_archive.is_file():
        with zipfile.ZipFile(declaration_archive) as bundle:
            optional.update((member.filename, bundle.read(member)) for member in bundle.infolist())
    return optional


def package_node_tools(assets, files, payloads, *, enabled):
    archive = assets / TOOLS_ARCHIVE
    destination = 'assets/' + TOOLS_ARCHIVE
    if archive.is_file():
        files[destination] = archive
        return True
    if not enabled:
        return False
    tools = tool_archive(split_node_payload(assets, files))
    tool_tree(BytesIO(tools))
    payloads[destination] = tools
    payloads.update({'assets/node/' + name: script for name, script in tool_stubs().items()})
    return True


def build_client(code, assets, runtime_zip, output, revision, *, harness='workbuddy', defer_node_tools=False,
                 node_assets_root=None):
    code,assets,output = Path(code).resolve(),Path(assets),Path(output)
    if harness not in ('workbuddy', 'codex', *NODE_HARNESSES): raise ValueError('Unknown harness')
    if node_assets_root is not None and harness != 'workbuddy-agentserver':
        raise ValueError('Separate Node source requires the AgentServer package')
    node_source = assets if node_assets_root is None else Path(node_assets_root)
    if defer_node_tools and harness not in NODE_HARNESSES:
        raise ValueError('Optional Node tools require WorkBuddy Node')
    if harness == 'workbuddy-node':
        verify_node_runtime_assets(assets, verify_tools=True)
    elif harness == 'workbuddy-agentserver':
        verify_node_runtime_assets(assets, adapter_id=AGENT_ADAPTER_ID, verify_tools=True, node_assets_root=node_source)
    else:
        {'codex': verify_codex_assets, 'workbuddy': verify_runtime_assets}[harness](assets)
    files = sources(code,revision) if harness == 'workbuddy' else sources(code,revision,harness)
    if harness == 'workbuddy-node':
        for installed, source in ((NODE_ENTRY, 'workbuddy-node-entry.mjs'),
                                  ('harness/package.json', 'workbuddy-node-package.json'),
                                  ('harness/package-lock.json', 'workbuddy-node-package-lock.json')):
            if read_regular(assets / installed) != read_regular(code / 'packaging' / source):
                raise ValueError('Node launch assets differ from source revision')
    elif harness == 'workbuddy-agentserver':
        if read_regular(assets / NODE_ENTRY) != read_regular(code / 'packaging/workbuddy-agentserver-entry.mjs'):
            raise ValueError('AgentServer launch assets differ from source revision')
    payloads = runtime_files(read_regular(Path(runtime_zip)))
    folders = DECLARATION_TREES if harness in NODE_HARNESSES else {'codex': ('',), 'workbuddy': ('sfe', 'node')}[harness]
    for folder in folders:
        folder_source = node_source if folder == 'node' else assets
        for path in sorted((folder_source/folder).rglob('*')):
            if path.is_file():
                regular(path)
                files['assets/'+path.relative_to(folder_source).as_posix()] = path
    if harness != 'codex': files['assets/product.json'] = assets/'product.json'
    if harness in NODE_HARNESSES:
        tools_deferred = package_node_tools(node_source, files, payloads, enabled=defer_node_tools)
        package_declarations(assets, files, payloads, trees=('harness',) if tools_deferred else DECLARATION_TREES)
        package_source_maps(files, payloads)
    sizes = [(name,path.stat().st_size,False) for name,path in files.items()]
    sizes += [(name,len(data),False) for name,data in payloads.items()]
    client_inventory(sizes, harness)
    hashes={}
    with output.open('xb') as stream, zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as bundle:
        for name in sorted(set(files)|set(payloads)):
            data=read_regular(files[name]) if name in files else payloads[name]
            hashes[name]=digest(data)
            info=zipfile.ZipInfo(name,date_time=(1980,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            info.create_system=3;info.external_attr=0o100644<<16
            bundle.writestr(info,data)
        kind = {'codex': CODEX_KIND, 'workbuddy': 'native-harness-windows-client', 'workbuddy-node': NODE_KIND,
                'workbuddy-agentserver': AGENT_CLIENT_KIND}[harness]
        manifest={'format':1,'kind':kind,'source_revision':revision,
                  'real_account_model_acceptance':'NOT_RUN','files':hashes}
        info=zipfile.ZipInfo(MANIFEST,date_time=(1980,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
        info.create_system=3;info.external_attr=0o100644<<16
        bundle.writestr(info,json.dumps(manifest,sort_keys=True,indent=2)+'\n')
    verify_client(output)
    return digest(output.read_bytes())


def client_inventory(entries, harness):
    if harness != 'codex':
        return validate_inventory(entries)
    # Do not raise the legacy 200 MiB ceiling for other files or WorkBuddy.
    if sum(size for _, size, _ in entries) > 600 * 1024 * 1024:
        raise ValueError('Client total size exceeded')
    bounded = [(name, 200 * 1024 * 1024 if name == 'assets/bin/codex-app-server.exe'
                and size == CODEX_EXE_SIZE and not directory else size, directory)
               for name, size, directory in entries]
    return validate_inventory(bounded)


def verify_client(path):
    with zipfile.ZipFile(path) as bundle:
        members=bundle.infolist()
        for member in members:
            mode=stat.S_IFMT(member.external_attr >> 16)
            if member.is_dir() or member.flag_bits & 1 or mode not in (0,stat.S_IFREG) or member.external_attr & 0x400:
                raise ValueError('Unsafe archive member type')
        # Validate names and sizes before reading; only the pinned Codex exe gets a size exception.
        client_inventory([(m.filename,m.file_size,m.is_dir()) for m in members], 'codex')
        manifest_size = bundle.getinfo(MANIFEST).file_size
        # The separately pinned Node tree has over 14,000 files.
        if manifest_size > 4 * 1024 * 1024: raise ValueError('Manifest too large')
        def unique(pairs):
            result={}
            for key,value in pairs:
                if key in result:raise ValueError('Duplicate manifest key')
                result[key]=value
            return result
        manifest=json.loads(bundle.read(MANIFEST),object_pairs_hook=unique)
        if (type(manifest) is not dict or set(manifest)!={'format','kind','source_revision','real_account_model_acceptance','files'}
                or type(manifest['source_revision']) is not str or re.fullmatch('[0-9a-f]{40}',manifest['source_revision']) is None
                or manifest['real_account_model_acceptance']!='NOT_RUN' or type(manifest['files']) is not dict):
            raise ValueError('Invalid release metadata')
        kinds = {'native-harness-windows-client': 'workbuddy', CODEX_KIND: 'codex', NODE_KIND: 'workbuddy-node',
                 AGENT_CLIENT_KIND: 'workbuddy-agentserver'}
        if type(manifest.get('format')) is not int or manifest.get('format')!=1 or manifest.get('kind') not in kinds:raise ValueError('Invalid manifest')
        harness = kinds[manifest['kind']]
        if harness not in NODE_HARNESSES and manifest_size > 1024 * 1024:
            raise ValueError('Manifest too large')
        if harness != 'codex': validate_inventory([(m.filename,m.file_size,m.is_dir()) for m in members])
        hashes=manifest['files']
        if set(bundle.namelist()) != set(hashes)|{MANIFEST}:raise ValueError('Incomplete client')
        actual={}
        archives = {'assets/' + declaration_archive_name(tree): tree for tree in DECLARATION_TREES}
        packed = {}
        tools = None
        tool_name = 'assets/' + TOOLS_ARCHIVE
        inline_maps = {}
        inline_prefixes = tuple('assets/' + tree + '/' for name, tree in archives.items() if name in hashes)
        for name,expected in hashes.items():
            data=bundle.read(name)
            actual[name]=(len(data),digest(data))
            if actual[name][1] != expected:raise ValueError('Client member hash mismatch')
            if harness in NODE_HARNESSES and name == tool_name:
                tools = tool_tree(BytesIO(data))
            if harness in NODE_HARNESSES and name in archives:
                if len(data) > MAX_FILE:
                    raise ValueError('Declaration archive too large')
                packed[archives[name]] = declaration_records(BytesIO(data))
            if harness in NODE_HARNESSES and name.startswith(inline_prefixes) and name.lower().endswith(JS_SUFFIXES):
                source, mapping = split_source_map(name, data)
                if mapping is not None:
                    inline_maps[name] = ((len(source), digest(source)), (len(mapping), digest(mapping)))
        trees = {'codex': (('', CODEX_TREE),), 'workbuddy': (('sfe', SFE_TREE), ('node', NODE_TREE))}
        node_pins = NODE_RELEASES[AGENT_ADAPTER_ID][1] if harness == 'workbuddy-agentserver' else NODE_ASSETS
        pins = (tuple((name, node_pins[name]) for name in DECLARATION_TREES)
                if harness in NODE_HARNESSES else trees[harness])
        for folder,pin in pins:
            prefix='assets/'+(folder+'/' if folder else '')
            records=[]
            for name, (size, sha) in actual.items():
                if not name.startswith(prefix):
                    continue
                relative = name[len(prefix):]
                if name in inline_maps:
                    source, mapping = inline_maps[name]
                    records.extend([[relative, *source], [relative + '.map', *mapping]])
                else:
                    records.append([relative, size, sha])
            if folder in packed:
                records.extend(packed[folder])
                validate_inventory([(name, size, False) for name, size, _ in records])
            if folder == 'node' and tools is not None:
                if folder in packed or tree_manifest(records) != NODE_STARTUP_TREE:
                    raise ValueError('Archive startup Node asset mismatch')
                records = [entry for entry in records if entry[0] in HOST_ORIGINAL_NAMES] + tools
            if tree_manifest(records)!=pin:raise ValueError('Archive runtime tree mismatch')
        if harness != 'codex':
            product_sha = node_pins['product_sha256'] if harness in NODE_HARNESSES else OVERLAY_SHA
            if actual.get('assets/product.json', (0, None))[1] != product_sha:
                raise ValueError('Archive product mismatch')
        if harness in NODE_HARNESSES and (
                actual.get('assets/' + NODE_EXE, (0, None))[1] != node_pins['node_exe_sha256']
                or any(name.startswith('assets/') and not name.startswith(('assets/node/', 'assets/harness/'))
                       and name not in ('assets/product.json', tool_name) and name not in archives for name in actual)):
            raise ValueError('Invalid Node asset layout')
    return manifest


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--assets-root',required=True);p.add_argument('--runtime-zip',required=True)
    p.add_argument('--output',required=True);p.add_argument('--source-revision',required=True)
    p.add_argument('--harness', choices=('workbuddy', 'codex', *NODE_HARNESSES), default='workbuddy')
    p.add_argument('--defer-node-tools', action='store_true')
    p.add_argument('--node-assets-root', type=Path)
    a=p.parse_args()
    print(build_client(Path(__file__).resolve().parents[1],a.assets_root,a.runtime_zip,a.output,a.source_revision,
                       harness=a.harness, defer_node_tools=a.defer_node_tools, node_assets_root=a.node_assets_root))
