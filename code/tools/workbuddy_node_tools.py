"""Fixed WorkBuddy Node tool payload. Opened and verified only for explicit use."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_STORED

if __name__ == '__main__':
    package = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(package / 'tools'), str(package / 'src')]
from public_harness_catalog_assets import AssetError, MAX_FILE, regular, sha, tree_manifest, validate_inventory
from native_harness_api.workbuddy_node_assets import NODE_ASSETS, NODE_EXE


TOOLS_ARCHIVE = 'node.tools.zip'
HOST_FOLDER = PurePosixPath(NODE_EXE).parts[1]
HOST_ORIGINAL_NAMES = frozenset(HOST_FOLDER + '/' + name for name in (
    'node.exe', 'LICENSE', 'README.md', 'CHANGELOG.md', 'nodevars.bat',
    'npm', 'npm.cmd', 'npm.ps1', 'npx', 'npx.cmd', 'npx.ps1', 'corepack', 'corepack.cmd',
))
TOOL_ENTRY = {'npm': 'node_modules/npm/bin/npm-cli.js',
              'npx': 'node_modules/npm/bin/npx-cli.js',
              'corepack': 'node_modules/corepack/dist/corepack.js',
              'install-tools': 'install_tools.bat'}
NODE_STARTUP_TREE = {'sha256': 'f52fb4f943a5f9a02871b98ca0335b2144fb05da2c21b2650c6772f0e90e8864',
                     'files': 18, 'bytes': 87334609}
NODE_TOOLS_TREE = {'sha256': 'ee41bd84ca70e7644b46ffcc7792aff745d5dae4e67b3075dd7f99c5f1f29131',
                   'files': 2019, 'bytes': 11828820}


def tool_stubs():
    bootstrap = '../../../../../../tools/workbuddy_node_tool_entry.cjs'
    result = {HOST_FOLDER + '/' + entry: f'require("{bootstrap}").launch("{tool}");\n'.encode()
              for tool, entry in TOOL_ENTRY.items() if tool != 'install-tools'}
    prefix = HOST_FOLDER + '/node_modules/npm/bin/npm-prefix.js'
    result[prefix] = b'process.stdout.write(require("node:path").dirname(process.execPath) + "\\n");\n'
    result[HOST_FOLDER + '/install_tools.bat'] = (
        b'@echo off\r\n"%~dp0node.exe" "%~dp0..\\..\\..\\tools\\workbuddy_node_tool_entry.cjs" install-tools\r\n'
        b'exit /b %errorlevel%\r\n')
    return result


def tool_tree(stream, destination=None):
    """Verify the complete optional inventory before extracting or executing it."""
    try:
        with ZipFile(stream) as bundle:
            members = bundle.infolist()
            for member in members:
                if (member.orig_filename != member.filename or not member.filename.startswith(HOST_FOLDER + '/')
                        or member.filename in HOST_ORIGINAL_NAMES or member.compress_type != ZIP_STORED
                        or member.flag_bits & 1 or member.file_size != member.compress_size
                        or member.external_attr & 0x400 or not stat.S_ISREG(member.external_attr >> 16)):
                    raise AssetError('INVALID_NODE_TOOL_MEMBER')
            validate_inventory([(m.filename, m.file_size, False) for m in members])
            records = [[m.filename, m.file_size, sha256(bundle.read(m)).hexdigest()] for m in members]
            if tree_manifest(records) != NODE_TOOLS_TREE:
                raise AssetError('NODE_TOOLS_TREE_MISMATCH')
            if destination is not None:
                bundle.extractall(destination, members=members)
            return records
    except (BadZipFile, UnicodeDecodeError) as error:
        raise AssetError('INVALID_NODE_TOOL_ARCHIVE') from error


def tool_archive(entries):
    payload = BytesIO()
    with ZipFile(payload, 'w') as bundle:
        for name, content in sorted(entries.items()):
            member = ZipInfo(name)
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            bundle.writestr(member, content)
    return payload.getvalue()


def lazy_tools_path(root):
    archive = root / TOOLS_ARCHIVE
    try:
        info = regular(archive)
    except FileNotFoundError:
        return None
    if not 0 < info.st_size <= MAX_FILE:
        raise AssetError('ARCHIVE_SIZE')
    return archive


def main(argv):
    tool, *args = argv
    root = Path(__file__).resolve().parents[1] / 'assets'
    archive = lazy_tools_path(root)
    if archive is None or tool not in TOOL_ENTRY or (tool == 'install-tools' and args):
        raise AssetError('NODE_TOOL_UNAVAILABLE')
    host = root / NODE_EXE
    regular(host)
    if sha(host) != NODE_ASSETS['node_exe_sha256']:
        raise AssetError('NODE_RUNTIME_FILE_MISMATCH')
    with archive.open('rb') as source:
        contents = source.read(MAX_FILE + 1)
    if len(contents) > MAX_FILE:
        raise AssetError('ARCHIVE_SIZE')
    with TemporaryDirectory(prefix='native-harness-node-tools-') as temp:
        tool_tree(BytesIO(contents), temp)
        folder = Path(temp) / HOST_FOLDER
        if tool == 'install-tools':
            command = [str(Path(os.environ['SystemRoot']) / 'System32/cmd.exe'), '/d', '/c', 'install_tools.bat']
            return subprocess.run(command, cwd=folder).returncode
        return subprocess.run([str(host), str(folder / TOOL_ENTRY[tool]), *args]).returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (AssetError, OSError, ValueError):
        print('Pinned WorkBuddy Node tool execution stopped.', file=sys.stderr)
        raise SystemExit(1)
