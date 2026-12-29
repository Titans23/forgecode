"""Shared, dependency-free validation for the native bridge and packaged assets."""
import json
import platform
import sys

SCHEMA = 'forge.bridge.runtime.v2'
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
