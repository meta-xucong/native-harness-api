"""Pinned public assets, data-only acquisition. No automatic entry point or hooks."""
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
import time
import urllib.request
import zipfile

SFE_URL = 'https://registry.npmjs.org/@tencent-ai/agent-harness-win32-x64/-/agent-harness-win32-x64-0.2.0-beta.16.tgz'
SFE_SHA = 'e1e47c6ee6364251fcf7dffece12fed8287af6a6866dfa1192a40f9180585bda'
EXE_SHA = '5a55b64f73eadc515120212f117cdfe4b25d4633ab4a57717aab2ba90b6e97b2'
NODE_URL = 'https://nodejs.org/dist/v22.16.0/node-v22.16.0-win-x64.zip'
SUMS_URL = 'https://nodejs.org/dist/v22.16.0/SHASUMS256.txt'
NODE_SHA = '21c2d9735c80b8f86dab19305aa6a9f6f59bbc808f68de3eef09d5832e3bfbbd'
PRODUCT_SHA = 'a73bea91defd7d5f38d5672c19111681ba52244ee8b9b64cc59dc3e3992eed61'
SFE_TREE = {'sha256': 'ba4ea62cc1a2be04098416a91d97951bd6fe4e6a7aee02713d1a5e9912420488', 'files': 65, 'bytes': 193650089}
NODE_TREE = {'sha256': '560eaae5d491412a3a2b0b84a39e3d9ded151d7e103ff6b2ff54df53fde4fdb0', 'files': 2447, 'bytes': 98429225}
NODE_EXE_SHA = 'c5ff4c736112dd483c750fd4149d30c8a116db1a49b8b3ec88be4b65e6c86c19'
OVERLAY_SHA = '65e7e270a13413de3fcdb1810cd18e3cfd0037d9e2d4d1213cc26d48c6f054ac'
MAX_FILES = 20000
MAX_FILE = 200 * 1024 * 1024
MAX_TOTAL = 600 * 1024 * 1024
DECLARATION_TREES = ('harness', 'node')
DECLARATION_SUFFIXES = ('.d.ts', '.d.cts', '.d.mts', '.d.ts.map', '.d.cts.map', '.d.mts.map')
JS_SUFFIXES = ('.js', '.mjs', '.cjs')
SOURCE_MAP_SUFFIXES = tuple(suffix + '.map' for suffix in JS_SUFFIXES)
_MAP_DIRECTIVE = b'//# sourceMappingURL='
_INLINE_MAP = b'\n// Native Harness inline source map\n' + _MAP_DIRECTIVE + b'data:application/json;base64,'

class AssetError(RuntimeError):
    pass

if os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _invalid_handle = ctypes.c_void_p(-1).value

    def _open_tree_file(path, flags):
        generic_read, share_read, open_existing = 0x80000000, 1, 3
        open_reparse_point = 0x00200000
        handle = _create_file(path, generic_read, share_read, None, open_existing, open_reparse_point, None)
        if handle == _invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, flags)
        except BaseException:
            _close_handle(handle)
            raise
else:
    def _open_tree_file(path, flags):
        try:
            return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise AssetError('UNSAFE_FILE') from error
            raise

def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

def regular(path):
    return _regular_info(Path(path).lstat())

def _regular_info(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise AssetError('UNSAFE_FILE')
    return info

def directory(path):
    info = Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise AssetError('UNSAFE_DIRECTORY')

def member_parts(name):
    if not isinstance(name, str) or not name or len(name) > 240 or '\\' in name or ':' in name or name.startswith('/'):
        raise AssetError('UNSAFE_MEMBER')
    parts = name.rstrip('/').split('/')
    for part in parts:
        if not part or part in ('.', '..') or part[-1] in '. ' or any(ord(c) < 32 for c in part) or any(c in '<>"|?*~' for c in part):
            raise AssetError('UNSAFE_MEMBER')
        if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', part, re.I):
            raise AssetError('UNSAFE_MEMBER')
    return tuple(parts)

class _Inventory:
    def __init__(self):
        self.nodes, self.explicit, self.total = {}, set(), 0

    def add(self, entries):
        if len(self.explicit) + len(entries) > MAX_FILES:
            raise AssetError('ENTRY_LIMIT')
        for name, size, is_dir in entries:
            parts = member_parts(name)
            if not isinstance(size, int) or size < 0 or size > MAX_FILE or (is_dir and size):
                raise AssetError('SIZE_LIMIT')
            self.total += size
            if self.total > MAX_TOTAL:
                raise AssetError('TOTAL_LIMIT')
            spelling = '/'.join(parts)
            entry_key = spelling.casefold()
            kind = is_dir
            key = entry_key
            while spelling:
                old = self.nodes.get(key)
                if old is not None:
                    if old != (spelling, kind):
                        raise AssetError('MEMBER_ALIAS')
                    # A registered node already has validated ancestors.
                    break
                self.nodes[key] = (spelling, kind)
                spelling = spelling.rpartition('/')[0]
                key, kind = spelling.casefold(), True
            if entry_key in self.explicit:
                raise AssetError('DUPLICATE_MEMBER')
            self.explicit.add(entry_key)

def validate_inventory(entries):
    """entries: (name, size, is_directory); reject aliases even in parent names."""
    inventory = _Inventory()
    inventory.add(entries)
    return inventory.total

def _write(target, name, source, size):
    dest = target.joinpath(*member_parts(name))
    dest.parent.mkdir(parents=True, exist_ok=True)
    for parent in (dest.parent, *dest.parent.parents):
        directory(parent)
        if parent == target:
            break
    count = 0
    with dest.open('xb') as output:
        while chunk := source.read(min(1024 * 1024, size - count + 1)):
            count += len(chunk)
            if count > size:
                raise AssetError('MEMBER_SIZE_MISMATCH')
            output.write(chunk)
    if count != size:
        raise AssetError('MEMBER_SIZE_MISMATCH')

def extract_tar(archive, target, expected_sha):
    if regular(archive).st_size > MAX_FILE:
        raise AssetError('ARCHIVE_SIZE')
    if sha(archive) != expected_sha:
        raise AssetError('ARCHIVE_HASH')
    with tarfile.open(archive, 'r:gz') as bundle:
        members = []
        for item in bundle:
            if len(members) >= MAX_FILES or not (item.isfile() or item.isdir()) or item.linkname or item.sparse:
                raise AssetError('TAR_TYPE_OR_LIMIT')
            members.append(item)
        validate_inventory([(m.name, m.size, m.isdir()) for m in members])
        target = Path(target); target.mkdir()
        for item in members:
            if item.isdir():
                target.joinpath(*member_parts(item.name)).mkdir(parents=True, exist_ok=True)
            else:
                with bundle.extractfile(item) as source:
                    _write(target, item.name, source, item.size)
    return tree_digest(target)

def extract_zip(archive, target, expected_sha):
    if regular(archive).st_size > MAX_FILE:
        raise AssetError('ARCHIVE_SIZE')
    if sha(archive) != expected_sha:
        raise AssetError('ARCHIVE_HASH')
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        for m in members:
            mode = m.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if m.flag_bits & 1 or kind not in (0, stat.S_IFREG, stat.S_IFDIR) or bool(m.external_attr & 0x400):
                raise AssetError('ZIP_TYPE')
            if kind == stat.S_IFDIR and not m.is_dir():
                raise AssetError('ZIP_TYPE')
        validate_inventory([(m.filename, m.file_size, m.is_dir()) for m in members])
        target = Path(target); target.mkdir()
        for m in members:
            if m.is_dir():
                target.joinpath(*member_parts(m.filename)).mkdir(parents=True, exist_ok=True)
            else:
                with bundle.open(m) as source:
                    _write(target, m.filename, source, m.file_size)
    return tree_digest(target)

def declaration_asset(name):
    return name.lower().endswith(DECLARATION_SUFFIXES)


def declaration_archive_name(tree):
    return tree + '.declarations.zip'


def _external_map_footer(name):
    return _MAP_DIRECTIVE + PurePosixPath(name).name.encode('utf-8') + b'.map'


def inline_source_map(name, source, mapping):
    """Replace only a trailing, adjacent-map directive the verifier can reconstruct."""
    trimmed = source.rstrip(b'\r\n')
    prefix, newline, last = trimmed.rpartition(b'\n')
    if not mapping or not newline or last != _external_map_footer(name) or _INLINE_MAP in source:
        return None
    return prefix + _INLINE_MAP + b64encode(mapping) + source[len(trimmed):]


def split_source_map(name, bundled):
    """Recover both pinned asset payloads from a generated representation."""
    trimmed = bundled.rstrip(b'\r\n')
    prefix, marker, encoded = trimmed.rpartition(_INLINE_MAP)
    if not marker:
        return bundled, None
    try:
        mapping = b64decode(encoded, validate=True)
    except Base64Error as error:
        raise AssetError('INVALID_INLINE_SOURCE_MAP') from error
    if not mapping or b64encode(mapping) != encoded:
        raise AssetError('INVALID_INLINE_SOURCE_MAP')
    return prefix + b'\n' + _external_map_footer(name) + bundled[len(trimmed):], mapping


def declaration_records(stream, *, _inventory=None):
    """Read and hash stored declaration members without extracting them."""
    try:
        with zipfile.ZipFile(stream) as bundle:
            members = bundle.infolist()
            if not members:
                raise AssetError('EMPTY_DECLARATION_ARCHIVE')
            for member in members:
                if (member.orig_filename != member.filename or not declaration_asset(member.filename)
                        or member.compress_type != zipfile.ZIP_STORED or member.flag_bits & 1
                        or member.file_size != member.compress_size or member.external_attr & 0x400
                        or not stat.S_ISREG(member.external_attr >> 16)):
                    raise AssetError('INVALID_DECLARATION_MEMBER')
            inventory = _inventory if _inventory is not None else _Inventory()
            inventory.add([(m.filename, m.file_size, False) for m in members])
            records = []
            for member in members:
                with bundle.open(member) as source:
                    checksum = hashlib.sha256()
                    size = 0
                    while chunk := source.read(1024 * 1024):
                        checksum.update(chunk)
                        size += len(chunk)
                    if size != member.file_size:
                        raise AssetError('MEMBER_SIZE_MISMATCH')
                    records.append([member.filename, size, checksum.hexdigest()])
            return records
    except (zipfile.BadZipFile, UnicodeDecodeError) as error:
        raise AssetError('INVALID_DECLARATION_ARCHIVE') from error


def tree_manifest(records):
    records.sort()
    digest = hashlib.sha256(json.dumps(records, separators=(',', ':')).encode()).hexdigest()
    return {'sha256': digest, 'files': len(records), 'bytes': sum(record[1] for record in records)}


def tree_digest(root, *, declaration_stream=None, file_pins=None):
    inventory = None
    if declaration_stream is not None:
        # Archive members are checked before the payload is opened. Reuse that
        # namespace for the files and source maps in the same pinned tree.
        inventory = _Inventory()
        declarations = declaration_records(declaration_stream, _inventory=inventory)
    directory(root)
    records, count, total = [], 0, 0
    buffer = memoryview(bytearray(256 * 1024))
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            directory(Path(current) / name)
        for name in files:
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            with open(path, 'rb', buffering=0, opener=_open_tree_file) as stream:
                # Type, link count, size and contents refer to the same object.
                info = _regular_info(os.fstat(stream.fileno()))
                count += 1
                total += info.st_size
                if count > MAX_FILES or total > MAX_TOTAL:
                    raise AssetError('TREE_LIMIT')
                if inventory is not None and path.suffix.lower() in JS_SUFFIXES:
                    if info.st_size > MAX_FILE:
                        raise AssetError('SIZE_LIMIT')
                    data = stream.read(info.st_size + 1)
                    if len(data) != info.st_size:
                        raise AssetError('MEMBER_SIZE_MISMATCH')
                    source, mapping = split_source_map(relative, data)
                    records.append([relative, len(source), hashlib.sha256(source).hexdigest()])
                    if mapping is not None:
                        records.append([relative + '.map', len(mapping), hashlib.sha256(mapping).hexdigest()])
                else:
                    checksum = hashlib.sha256()
                    while length := stream.readinto(buffer):
                        checksum.update(buffer[:length])
                    records.append([relative, info.st_size, checksum.hexdigest()])
    if inventory is not None:
        inventory.add([(name, size, False) for name, size, _ in records])
        records.extend(declarations)
    if file_pins is not None:
        found = {name: checksum for name, _, checksum in records if name in file_pins}
        if found != file_pins:
            raise AssetError('TREE_FILE_PIN_MISMATCH')
    return tree_manifest(records)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise AssetError('REDIRECT')

def download(url, path, limit):
    if url not in (SFE_URL, NODE_URL, SUMS_URL):
        raise AssetError('URL_NOT_PINNED')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    deadline = time.monotonic() + 300; total = 0
    with opener.open(url, timeout=60) as response, Path(path).open('xb') as output:
        if response.url != url:
            raise AssetError('REDIRECT')
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > limit or time.monotonic() > deadline:
                raise AssetError('DOWNLOAD_LIMIT')
            output.write(chunk)

def verify_node_sums(data):
    lines = data.decode('ascii').splitlines()
    matches = [line.split() for line in lines if line.split() and line.split()[-1] == 'node-v22.16.0-win-x64.zip']
    if matches != [[NODE_SHA, 'node-v22.16.0-win-x64.zip']]:
        raise AssetError('NODE_SUMS_MISMATCH')

def product_overlay(path):
    info = regular(path)
    if info.st_size > 1024 * 1024 or sha(path) != PRODUCT_SHA:
        raise AssetError('PRODUCT_HASH')
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    auth = config.get('authentication', {})
    if (config.get('productName'), config.get('applicationName'), auth.get('id'), auth.get('type'), auth.get('attributes', {}).get('platform')) != ('WorkBuddy', 'WorkBuddy', 'workbuddy-desktop', 'account-scoped-external-link', 'workbuddy'):
        raise AssetError('PRODUCT_IDENTITY')
    for key in ('include', 'productConfigEnv', 'productConfigPathEnv', 'replacements', 'mergeStrategy'):
        config.pop(key, None)
    config['productVersion'] = '5.9.3'
    return {'schemaVersion': 1, 'kind': 'overlay', 'configuration': config}

def acquire_assets(root, seven_zip):
    """Root must already be an exclusive, private attempt directory. No vendor execution."""
    root = Path(root).absolute(); directory(root)
    for parent in root.parents:
        directory(parent)
    sfe, node, sums = root / 'sfe.tgz', root / 'node.zip', root / 'node-SHASUMS256.txt'
    download(SFE_URL, sfe, MAX_FILE)
    download(SUMS_URL, sums, 1024 * 1024)
    verify_node_sums(sums.read_bytes())
    download(NODE_URL, node, MAX_FILE)
    sfe_tree = extract_tar(sfe, root / 'sfe', SFE_SHA)
    node_tree = extract_zip(node, root / 'node', NODE_SHA)
    if sfe_tree != SFE_TREE or node_tree != NODE_TREE:
        raise AssetError('TREE_PIN_MISMATCH')
    executable = root / 'sfe/package/bin/agent-harness.exe'
    host_node = root / 'node/node-v22.16.0-win-x64/node.exe'
    regular(executable); regular(host_node)
    if sha(executable) != EXE_SHA or sha(host_node) != NODE_EXE_SHA:
        raise AssetError('EXECUTABLE_HASH')
    # Existing acquisition uses approved archive tooling only; never launches WorkBuddy.
    from official_workbuddy_smoke import acquire
    source = root / 'workbuddy-product-source'; source.mkdir()
    acquire(source, seven_zip)
    original = source / 'official/resources/app.asar.unpacked/cli/product.json'
    overlay = product_overlay(original)
    product = root / 'workbuddy-product.json'
    with product.open('x', encoding='utf-8') as out:
        json.dump(overlay, out, ensure_ascii=False, separators=(',', ':'))
    if sha(product) != OVERLAY_SHA:
        raise AssetError('OVERLAY_PIN_MISMATCH')
    return {'executable': executable, 'host_node': host_node, 'product_config': product,
            'pins': {'sfe_archive': SFE_SHA, 'node_archive': NODE_SHA, 'executable': EXE_SHA,
                     'host_node': sha(host_node), 'product_source': PRODUCT_SHA,
                     'product_config': sha(product), 'node_sums': sha(sums),
                     'sfe_tree': sfe_tree, 'node_tree': node_tree}}
