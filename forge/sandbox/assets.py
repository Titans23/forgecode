"""Shared, dependency-free validation for the native bridge and packaged assets."""
from hashlib import sha256
import json
import platform
import sys

SCHEMA = 'forge.bridge.runtime.v2'
# The reviewed packaged inventory binds every byte, including both workspace
# aliases. Update it with the component version after a two-platform rebuild.
VERSION = '0.1.0.dev1'
PROTOCOL = 'forge.dsh.jsonl.v1'
TAGS = {'win32-x64': 'win_amd64', 'linux-x64': 'linux_x86_64'}
MANIFEST_SHA256 = {
    'win32-x64': '53d6c40bdd056b80def499fbe002f353bcac35a050356d230317e8f9e0090ecf',
    'linux-x64': '0ab3a8160d930f5f7e92e531f6daa79b9b1e5ef1791bf444aa7fab8ca8b1cda9',
}
MANIFEST = 'sandbox_bridge/runtime-manifest.json'
PTY = 'node_modules/node-pty/prebuilds/'
BINARIES = {
    'win32-x64': (
        PTY + 'win32-x64/conpty.node', PTY + 'win32-x64/conpty_console_list.node',
        PTY + 'win32-x64/conpty/conpty.dll', PTY + 'win32-x64/conpty/OpenConsole.exe',
        'node_modules/@koromix/koffi-win32-x64/win32_x64/koffi.node',
    ),
    'linux-x64': (
        PTY + 'linux-x64/pty.node',
        'node_modules/@koromix/koffi-linux-x64/linux_x64/koffi.node',
        'node_modules/@koromix/koffi-linux-x64/musl_x64/koffi.node',
        'node_modules/@deepseek-ai/node-addon-system-linux-x64/bin/glibc/system.node',
        'node_modules/@deepseek-ai/node-addon-system-linux-x64/bin/musl/system.node',
        'node_modules/@deepseek-ai/node-addon-system-linux-x64/bin/landlock-run',
    ),
}


def host_target():
    target = sys.platform + '-x64'
    if target not in BINARIES or platform.machine().lower() not in {'amd64', 'x86_64'} or sys.maxsize < 2**32:
        raise ValueError('Unsupported native sandbox platform or architecture')
    return target


def native_filename():
    return f'forge_code_native-{VERSION}-py3-none-{TAGS[host_target()]}.whl'


def packaged_inventory(raw):
    target = host_target()
    inventory = json.loads(raw)
    if not isinstance(inventory, dict) or inventory.get('component_version') != VERSION:
        raise ValueError('Native sandbox component version mismatch: expected ' + VERSION)
    if inventory.get('target') != target:
        raise ValueError('Native sandbox platform mismatch: expected ' + target)
    if inventory.get('protocol') != PROTOCOL:
        raise ValueError('Native sandbox protocol mismatch')
    digest = sha256(raw).hexdigest()
    if digest != MANIFEST_SHA256[target]:
        raise ValueError('Native sandbox inventory integrity mismatch: ' + digest)
    return inventory


def check_binary(name, data, target):
    if target == 'win32-x64':
        offset = int.from_bytes(data[60:64], 'little')
        valid = data.startswith(b'MZ') and data[offset:offset + 6] == b'PE\0\0\x64\x86'
    else:
        valid = data.startswith(b'\x7fELF\x02\x01') and data[18:20] == b'\x3e\x00'
    if not valid:
        raise ValueError('Wrong native binary architecture: ' + name)


def validate_inventory(inventory, read):
    target = host_target()
    if inventory.get('schema_version') != SCHEMA:
        raise ValueError('Unsupported sandbox inventory version')
    if inventory.get('target') != target:
        raise ValueError('Native sandbox platform mismatch: expected ' + target)
    names = {entry['path'] for entry in inventory['files']}
    if len(names) != len(inventory['files']):
        raise ValueError('Duplicate sandbox inventory entry')
    required = {'sandbox_bridge/dist/native-session.js', 'sandbox_bridge/dist/dispatcher.js',
                'sandbox_bridge/dist/launch-payload.js', 'sandbox_bridge/dist/scoped-windows-runner.js',
                'packages/contracts/dist/index.js', 'node_modules/node-pty/lib/index.js', *BINARIES[target]}
    if missing := required - names:
        raise ValueError('Required sandbox assets missing: ' + ', '.join(sorted(missing)))
    for name in names:
        if name.endswith(('.node', '.dll', '.exe', '.pdb', '/spawn-helper', '/landlock-run')):
            if name not in BINARIES[target]:
                raise ValueError('Unexpected native asset: ' + name)
            check_binary(name, read(name), target)
    packages = json.loads(read('package-lock.json'))['packages']
    for directory, info in packages.items():
        metadata = directory + '/package.json'
        if directory and metadata in names and 'version' in info:
            if json.loads(read(metadata)).get('version') != info['version']:
                raise ValueError('Sandbox dependency version mismatch: ' + directory)
