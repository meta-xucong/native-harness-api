import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging'))
import build_client as b
from public_harness_catalog_assets import AssetError, inline_source_map, split_source_map, tree_digest,sha
import public_harness_catalog_assets as catalog_assets
import public_harness_runtime_assets as runtime_assets
import workbuddy_node_tools as node_tools
class ClientPackagingTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.assets=self.root/'assets';self.assets.mkdir();self.code=self.root/'code';self.code.mkdir()
  for name in ('sfe/package/bin/a.exe','node/node-v22.16.0-win-x64/node.exe','product.json'):
   p=self.assets/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'fixture')
  self.source=self.code/'client.py';self.source.write_bytes(b'# fixture\n');self.runtime=self.root/'runtime.zip';self.runtime.write_bytes(b'fake')
  self.patches=[patch.object(b,'verify_runtime_assets',lambda _:{}),patch.object(b,'sources',lambda *_:{'client.py':self.source}),patch.object(b,'runtime_files',lambda _:{'runtime/python.exe':b'fixture-python','runtime/LICENSE.txt':b'fixture-license'}),patch.multiple(b,SFE_TREE=tree_digest(self.assets/'sfe'),NODE_TREE=tree_digest(self.assets/'node'),OVERLAY_SHA=sha(self.assets/'product.json'))]
  for p in self.patches:p.start()
 def tearDown(self):
  for p in reversed(self.patches):p.stop()
  self.tmp.cleanup()
 def build(self,name='a.zip'):p=self.root/name;b.build_client(self.code,self.assets,self.runtime,p,'a'*40);return p
 def test_complete_and_deterministic(self):
  a=self.build();c=self.build('b.zip');self.assertEqual(a.read_bytes(),c.read_bytes());m=b.verify_client(a);self.assertIn('runtime/LICENSE.txt',m['files']);self.assertEqual(m['real_account_model_acceptance'],'NOT_RUN')
 def test_no_overwrite(self):
  self.build()
  with self.assertRaises(FileExistsError):self.build()
 def test_asset_changes_during_copy_rejected(self):
  (self.assets/'sfe/package/bin/a.exe').write_bytes(b'changed')
  with self.assertRaises(ValueError):self.build()
 def test_zip_tampering(self):
  original=self.build();target=self.root/'tampered.zip'
  with zipfile.ZipFile(original) as src,zipfile.ZipFile(target,'w') as out:
   for name in src.namelist():out.writestr(name,b'changed' if name=='client.py' else src.read(name))
  with self.assertRaises(ValueError):b.verify_client(target)
 def test_manually_rehashed_asset_not_accepted(self):
  original=self.build();target=self.root/'tampered.zip'
  with zipfile.ZipFile(original) as src,zipfile.ZipFile(target,'w') as out:
   m=json.loads(src.read('CLIENT-MANIFEST.json'));key='assets/sfe/package/bin/a.exe';m['files'][key]=hashlib.sha256(b'changed').hexdigest()
   for name in src.namelist():out.writestr(name,json.dumps(m) if name=='CLIENT-MANIFEST.json' else b'changed' if name==key else src.read(name))
  with self.assertRaises(ValueError):b.verify_client(target)
 def test_no_untracked_profile(self):
  (self.assets/'account-secret').write_bytes(b'notincluded');m=b.verify_client(self.build());self.assertNotIn('assets/account-secret',m['files'])
 def test_symlink_member_type_rejected(self):
  import stat
  original=self.build();target=self.root/'tampered.zip'
  with zipfile.ZipFile(original) as src,zipfile.ZipFile(target,'w') as out:
   for info in src.infolist():
    if info.filename=='client.py':info.external_attr=(stat.S_IFLNK|0o777)<<16
    out.writestr(info,src.read(info.filename))
  with self.assertRaises(ValueError):b.verify_client(target)


class WorkBuddyNodeDeclarationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.assets = self.root / 'assets'
        self.packaging = self.root / 'code' / 'packaging'
        self.packaging.mkdir(parents=True)
        self.runtime = self.root / 'python.zip'
        self.runtime.write_bytes(b'runtime archive fixture')
        self.put(b.NODE_ENTRY, b'launcher')
        self.put('harness/package.json', b'{}')
        self.put('harness/package-lock.json', b'{}')
        self.put(b.NODE_EXE, b'node')
        self.put('product.json', b'product')
        self.put('harness/lib/api.d.ts', b'declare const a: string')
        self.put('node/types/index.d.mts.map', b'map')
        self.put('harness/lib/api.js.map', b'runtime map stays')
        self.source = b'exports.value = 1;\r\n//# sourceMappingURL=mapped.js.map\r\n'
        self.mapping = b'{"version":3,"sources":["mapped.ts"],"names":[],"mappings":"AAAA"}'
        self.put('harness/lib/mapped.js', self.source)
        self.put('harness/lib/mapped.js.map', self.mapping)
        self.put('harness/lib/LICENSE', b'license stays')
        for rel, name in ((b.NODE_ENTRY, 'workbuddy-node-entry.mjs'),
                          ('harness/package.json', 'workbuddy-node-package.json'),
                          ('harness/package-lock.json', 'workbuddy-node-package-lock.json')):
            (self.packaging / name).write_bytes((self.assets / rel).read_bytes())
        pins = {name: tree_digest(self.assets / name) for name in ('harness', 'node')}
        pins.update(node_exe_sha256=sha(self.assets / b.NODE_EXE),
                    product_sha256=sha(self.assets / 'product.json'))
        for change in (patch.object(b, 'NODE_ASSETS', pins),
                       patch.dict(runtime_assets.NODE_RELEASES, {runtime_assets.ADAPTER_ID: ('fixture', pins)}),
                       patch.object(b, 'sources', return_value={}),
                       patch.object(b, 'runtime_files', return_value={'runtime/python.exe': b'runtime'})):
            change.start()
            self.addCleanup(change.stop)

    def put(self, relative, value):
        path = self.assets / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def build(self, name, **options):
        result = self.root / name
        b.build_client(self.packaging.parent, self.assets, self.runtime, result, 'a' * 40,
                       harness='workbuddy-node', **options)
        return result

    def test_compact_output_uses_original_tree_fingerprints(self):
        runtime_assets.verify_node_runtime_assets(self.assets)
        result = self.build('new.zip')
        self.assertEqual(result.read_bytes(), self.build('again.zip').read_bytes())
        installed = self.root / 'installed'
        with zipfile.ZipFile(result) as bundle:
            self.assertIn('assets/harness.declarations.zip', bundle.namelist())
            self.assertIn('assets/node.declarations.zip', bundle.namelist())
            self.assertNotIn('assets/harness/lib/api.d.ts', bundle.namelist())
            self.assertIn('assets/harness/lib/api.js.map', bundle.namelist())
            self.assertIn('assets/harness/lib/LICENSE', bundle.namelist())
            key = 'assets/harness/lib/mapped.js'
            self.assertNotIn(key + '.map', bundle.namelist())
            self.assertEqual(split_source_map(key, bundle.read(key)), (self.source, self.mapping))
            bundle.extractall(installed)
        runtime_assets.verify_node_runtime_assets(installed / 'assets')
        extra_map = installed / 'assets/harness/lib/mapped.js.map'
        extra_map.write_bytes(self.mapping)
        with self.assertRaisesRegex(AssetError, 'DUPLICATE_MEMBER'):
            runtime_assets.verify_node_runtime_assets(installed / 'assets')
        extra_map.unlink()
        disk_copy = installed / 'assets/harness/lib/api.d.ts'
        disk_copy.write_bytes(b'declare const a: string')
        with self.assertRaisesRegex(AssetError, 'DUPLICATE_MEMBER'):
            runtime_assets.verify_node_runtime_assets(installed / 'assets')
        disk_copy.unlink()
        (installed / 'assets/harness.declarations.zip').unlink()
        with self.assertRaisesRegex(AssetError, 'NODE_RUNTIME_TREE_MISMATCH'):
            runtime_assets.verify_node_runtime_assets(installed / 'assets')

    def test_executable_is_read_once_but_still_has_an_independent_pin(self):
        with patch.object(catalog_assets, '_open_tree_file', wraps=catalog_assets._open_tree_file) as tree_open, \
             patch.object(runtime_assets, 'sha', wraps=sha) as entry_sha:
            verified = runtime_assets.verify_node_runtime_assets(self.assets)
        self.assertEqual(sum(call.args[0] == str(verified['host_node']) for call in tree_open.call_args_list), 1)
        entry_sha.assert_called_once_with(verified['product_config'])
        version, pins = runtime_assets.NODE_RELEASES[runtime_assets.ADAPTER_ID]
        mismatched = dict(pins, node_exe_sha256='0' * 64)
        with patch.dict(runtime_assets.NODE_RELEASES, {runtime_assets.ADAPTER_ID: (version, mismatched)}):
            with self.assertRaisesRegex(AssetError, 'TREE_FILE_PIN_MISMATCH'):
                runtime_assets.verify_node_runtime_assets(self.assets)

    def test_packed_inventory_rejects_cross_boundary_aliases(self):
        with zipfile.ZipFile(self.build('aliases.zip')) as bundle:
            bundle.extractall(self.root / 'aliases')
        assets = self.root / 'aliases' / 'assets'
        for relative in ('Lib/extra.js', 'lib/api.d.ts/extra.js'):
            with self.subTest(relative=relative):
                added = assets / 'harness' / relative
                # Use a packed spelling collision that is reproducible on NTFS.
                if relative.startswith('Lib/'):
                    archive = assets / 'harness.declarations.zip'
                    original = archive.read_bytes()
                    with zipfile.ZipFile(BytesIO(original)) as source, zipfile.ZipFile(archive, 'w') as changed:
                        info, = source.infolist()
                        contents = source.read(info)
                        info.filename = 'Lib/api.d.ts'
                        changed.writestr(info, contents)
                    try:
                        with self.assertRaisesRegex(AssetError, 'MEMBER_ALIAS'):
                            runtime_assets.verify_node_runtime_assets(assets)
                    finally:
                        archive.write_bytes(original)
                else:
                    added.parent.mkdir()
                    added.write_bytes(b'fixture')
                    try:
                        with self.assertRaisesRegex(AssetError, 'MEMBER_ALIAS'):
                            runtime_assets.verify_node_runtime_assets(assets)
                    finally:
                        added.unlink()
                        added.parent.rmdir()

    def test_unsafe_declaration_name_is_rejected_before_reading_payload(self):
        payload = BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            info = zipfile.ZipInfo('../fixture.d.ts')
            info.external_attr = 0o100644 << 16
            archive.writestr(info, b'must not read')
        payload.seek(0)
        with patch.object(zipfile.ZipFile, 'open', side_effect=AssertionError('unsafe member opened')), \
             self.assertRaisesRegex(AssetError, 'UNSAFE_MEMBER'):
            tree_digest(self.assets / 'harness', declaration_stream=payload)

    def test_packed_inventory_combines_entry_and_size_limits(self):
        root = self.root / 'combined'
        root.mkdir()
        (root / 'file.txt').write_bytes(b'12345')
        payload = BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            info = zipfile.ZipInfo('fixture.d.ts')
            info.external_attr = 0o100644 << 16
            archive.writestr(info, b'67890')
        for limit, code in (({'MAX_TOTAL': 9}, 'TOTAL_LIMIT'), ({'MAX_FILES': 1}, 'ENTRY_LIMIT')):
            with self.subTest(code=code), patch.multiple(catalog_assets, **limit):
                payload.seek(0)
                with self.assertRaisesRegex(AssetError, code):
                    tree_digest(root, declaration_stream=payload)

    def test_deferred_tools_are_verified_on_demand_and_in_the_client_archive(self):
        host = b.NODE_EXE.removeprefix('node/')
        startup = node_tools.tool_stubs() | {host: b'node'}

        def manifest(files):
            return catalog_assets.tree_manifest([
                [name, len(data), hashlib.sha256(data).hexdigest()] for name, data in files.items()])

        optional = f'{node_tools.HOST_FOLDER}/types/index.d.mts.map'
        (self.assets / 'node/types/index.d.mts.map').unlink()
        self.put(f'node/{optional}', b'map')
        pins = b.NODE_ASSETS
        with patch.dict(pins, {'node': tree_digest(self.assets / 'node')}), \
             patch.object(node_tools, 'NODE_TOOLS_TREE', manifest({optional: b'map'})), \
             patch.object(b, 'NODE_STARTUP_TREE', manifest(startup)), \
             patch.object(runtime_assets, 'NODE_STARTUP_TREE', manifest(startup)):
            output = self.build('deferred.zip', defer_node_tools=True)
            installed = self.root / 'deferred'
            with zipfile.ZipFile(output) as bundle:
                self.assertNotIn('assets/node.declarations.zip', bundle.namelist())
                bundle.extractall(installed)
            assets = installed / 'assets'
            runtime_assets.verify_node_runtime_assets(assets, verify_tools=True)
            replacement = node_tools.tool_archive({optional: b'changed map'})
            (assets / node_tools.TOOLS_ARCHIVE).write_bytes(replacement)
            runtime_assets.verify_node_runtime_assets(assets)
            with self.assertRaisesRegex(AssetError, 'NODE_TOOLS_TREE_MISMATCH'):
                runtime_assets.verify_node_runtime_assets(assets, verify_tools=True)
            modified = self.root / 'modified.zip'
            self.replace_member(output, modified, 'assets/' + node_tools.TOOLS_ARCHIVE, replacement)
            with self.assertRaisesRegex(AssetError, 'NODE_TOOLS_TREE_MISMATCH'):
                b.verify_client(modified)

    def replace_member(self, original, target, key, data):
        with zipfile.ZipFile(original) as source, zipfile.ZipFile(target, 'x') as output:
            manifest = json.loads(source.read(b.MANIFEST))
            manifest['files'][key] = hashlib.sha256(data).hexdigest()
            for member in source.infolist():
                if member.filename == key:
                    output.writestr(member, data)
                elif member.filename == b.MANIFEST:
                    output.writestr(member, json.dumps(manifest))
                else:
                    output.writestr(member, source.read(member))

    def test_manually_rehashed_declaration_fails_original_tree_pin(self):
        original = self.build('new.zip')
        tampered = self.root / 'tampered.zip'
        key = 'assets/harness.declarations.zip'
        changed = BytesIO()
        with zipfile.ZipFile(original) as source:
            with zipfile.ZipFile(BytesIO(source.read(key))) as archive, zipfile.ZipFile(changed, 'w') as replacement:
                replacement.writestr(archive.infolist()[0], b'modified declaration')
        self.replace_member(original, tampered, key, changed.getvalue())
        with self.assertRaisesRegex(ValueError, 'Archive runtime tree mismatch'):
            b.verify_client(tampered)

    def test_manually_rehashed_inline_members_fail_original_tree_pin(self):
        original = self.build('new.zip')
        key = 'assets/harness/lib/mapped.js'
        for label, source, mapping in (
            ('js', self.source.replace(b'1;', b'2;'), self.mapping),
            ('map', self.source, self.mapping.replace(b'AAAA', b'AAAB')),
        ):
            with self.subTest(label=label):
                tampered = self.root / ('tampered-' + label + '.zip')
                self.replace_member(original, tampered, key, inline_source_map(key, source, mapping))
                with self.assertRaisesRegex(ValueError, 'Archive runtime tree mismatch'):
                    b.verify_client(tampered)
