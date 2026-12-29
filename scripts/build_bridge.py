"""Build and inventory the fixed Bridge dependency closure. --check never rewrites manifests."""
import argparse
from base64 import urlsafe_b64encode
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]


sys.path.insert(0, str(ROOT))
from forge.sandbox.assets import (MANIFEST, PROTOCOL, PTY, SCHEMA, TAGS, VERSION,
                                  host_target, native_filename, packaged_inventory, validate_inventory)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def dependency_paths(lock):
    packages = lock['packages']
    if any(path.endswith(('/node-forge', '/@anthropic-ai/sandbox-runtime')) for path in packages):
        raise ValueError('Removed sandbox dependencies must not re-enter the delivery lockfile')
    pending = ['node_modules/ajv', 'node_modules/ajv-formats', 'node_modules/@deepseek-ai/dsh-sandbox-windows-acl',
               'node_modules/@deepseek-ai/dsh-sandbox-local', 'node_modules/@deepseek-ai/dsh-subprocess-local']
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        package = packages[path]
        optional = package.get('optionalDependencies', {})
        for name in package.get('dependencies', {}) | package.get('peerDependencies', {}) | optional:
            parent = path
            candidates = [parent + '/node_modules/' + name]
            while '/node_modules/' in parent:
                parent = parent.rsplit('/node_modules/', 1)[0]
                candidates.append(parent + '/node_modules/' + name)
            candidates.append('node_modules/' + name)
            candidate = next((value for value in candidates if value in packages), None)
            if candidate is None and (name in optional or package.get('peerDependenciesMeta', {}).get(name, {}).get('optional')):
                continue
            if candidate is None:
                raise ValueError(f'Locked runtime dependency is unresolved: {name}')
            if name in optional and not (ROOT / candidate).is_dir():
                continue
            pending.append(candidate)
    return seen


# Audited package-relative development trees only. Preserve declarations,
# source maps, schemas, license notices and dynamically selected JS entry points.
DEVELOPMENT = (
    'node_modules/zod/src/v3/tests/', 'node_modules/zod/src/v4/classic/tests/',
    'node_modules/zod/src/v4/core/tests/', 'node_modules/zod/src/v4/mini/tests/',
    'node_modules/undici/docs/', 'node_modules/fast-uri/test/', 'node_modules/fast-uri/benchmark/',
    'node_modules/ajv/.runkit_example.js',
)
SYMBOLS = {PTY + platform + '/' + module + '.pdb'
           for platform in ('win32-x64', 'win32-arm64') for module in ('conpty', 'conpty_console_list')}


def select_asset(name, target):
    if Path(name).name.lower().startswith(('license', 'notice', 'copying')):
        return True
    if name.startswith(PTY):
        return name.startswith(PTY + target + '/') and name not in SYMBOLS
    # binding.gyp inputs duplicate the adjacent DLL/exe used by conpty.node.
    return not name.startswith((*DEVELOPMENT, 'node_modules/node-pty/third_party/conpty/'))


def archive_symbols(destination, lock):
    """Keep the matching CodeView identifiers and both digests outside the npm payload."""
    destination.mkdir(parents=True, exist_ok=True)
    index = {'version': lock['packages']['node_modules/node-pty']['version'], 'symbols': []}
    with ZipFile(destination / 'node-pty-symbols.zip', 'x', ZIP_DEFLATED) as archive:
        for name in sorted(SYMBOLS):
            symbol = ROOT / name
            binary = symbol.with_suffix('.node')
            data = binary.read_bytes()
            offset = data.index(b'RSDS') + 4
            guid = data[offset:offset + 16]
            if len(guid) != 16 or guid not in symbol.read_bytes():
                raise ValueError('Debug symbols differ from node-pty binary: ' + name)
            archive.write(symbol, name)
            index['symbols'].append({'path': name, 'guid': guid.hex(), 'sha256': digest(symbol),
                                     'binary_sha256': digest(binary)})
        archive.writestr('index.json', json.dumps(index, indent=2) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--no-build', action='store_true')
    parser.add_argument('--native-wheel', type=Path, help='Build the optional platform wheel in this directory')
    parser.add_argument('--symbols', type=Path, help='Separate private symbol archive directory')
    args = parser.parse_args()
    target = host_target()
    if not args.no_build:
        node = shutil.which('node')
        if node is None:
            raise RuntimeError('Development compiler runtime is unavailable')
        for project in ('packages/contracts', 'sandbox_bridge'):
            # Retired sources must not survive as executable build outputs.
            directory = ROOT / project / 'dist'
            for compiled in directory.rglob('*.js'):
                if not (ROOT / project / 'src' / compiled.relative_to(directory).with_suffix('.ts')).is_file():
                    compiled.unlink()
                    compiled.with_suffix('.d.ts').unlink(missing_ok=True)
            subprocess.run([node, str(ROOT / 'node_modules/typescript/bin/tsc'), '-p', str(ROOT / project / 'tsconfig.json')], cwd=ROOT, check=True)
            if project == 'packages/contracts':
                subprocess.run([node, str(ROOT / project / 'emit.mjs')], cwd=ROOT, check=True)
    if digest(ROOT / 'packages/contracts/dist/generated/schemas.json') != digest(ROOT / 'forge/application/_generated_contracts.json'):
        raise ValueError('Compiled Bridge schemas differ from the application contract bundle')
    package_lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))
    files = {'package.json', 'sandbox_bridge/package.json', 'packages/contracts/package.json'}
    for directory in (*dependency_paths(package_lock), 'sandbox_bridge/dist', 'packages/contracts/dist'):
        for path in (ROOT / directory).rglob('*'):
            if path.is_file():
                if not path.resolve().is_relative_to(ROOT):
                    raise ValueError('Runtime dependency points outside the installation')
                name = path.relative_to(ROOT).as_posix()
                if select_asset(name, target):
                    files.add(name)
    inventory = {'schema_version': SCHEMA, 'target': target, 'package_lock_sha256': digest(ROOT / 'package-lock.json'), 'files': [
        {'path': path, 'sha256': digest(ROOT / path)} for path in sorted(files)]}
    validate_inventory(inventory, lambda name: (ROOT / name).read_bytes())
    if args.symbols:
        archive_symbols(args.symbols, package_lock)
    manifest = ROOT / 'sandbox_bridge/runtime-manifest.json'
    encoded = (json.dumps(inventory, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if args.check:
        if manifest.read_bytes() != encoded:
            raise ValueError('Bridge runtime inventory differs from the actual compiled/dependency bytes')
    else:
        manifest.write_bytes(encoded)
    if args.native_wheel:
        native_wheel(inventory, args.native_wheel)
    print(json.dumps({'status': 'pass', 'scope': 'bridge-runtime-inventory', 'files': len(files), 'check': args.check}))


def native_wheel(inventory, output):
    """Build a resource-only wheel without staging anything in the Python tree."""
    target = host_target()
    output.mkdir(parents=True, exist_ok=True)
    destination = output / native_filename()
    dist = f'forge_code_native-{VERSION}.dist-info/'
    tag = f'py3-none-{TAGS[target]}'
    records = []
    files = {item['path']: item['sha256'] for item in inventory['files']}
    aliases = {
        'node_modules/@forgecode/contracts/package.json': b'{"type":"module","exports":"./index.js"}\n',
        'node_modules/@forgecode/contracts/index.js': b'export * from "../../../packages/contracts/dist/index.js";\n',
    }
    files.update({name: sha256(data).hexdigest() for name, data in aliases.items()})
    manifest = {**inventory, 'component_version': VERSION, 'protocol': PROTOCOL,
                'files': [{'path': path, 'sha256': value} for path, value in sorted(files.items())]}
    raw = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()
    packaged_inventory(raw)
    with ZipFile(destination, 'x') as archive:
        def write(name, data):
            # Fixed timestamps, platform and permissions make the wheel reproducible.
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = (0o100755 if name.endswith('/landlock-run') else 0o100644) << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED)
            digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip('=')
            records.append(f'{name},sha256={digest},{len(data)}\n')

        for name, expected in sorted({**files, 'package-lock.json': inventory['package_lock_sha256']}.items()):
            data = aliases[name] if name in aliases else (ROOT / name).read_bytes()
            if sha256(data).hexdigest() != expected:
                raise ValueError('Sandbox asset changed while packaging: ' + name)
            write('forge_code_native/' + name, data)
        write('forge_code_native/' + MANIFEST, raw)
        write(dist + 'METADATA', (f'Metadata-Version: 2.1\nName: forge-code-native\nVersion: {VERSION}\n'
                                  'Requires-Python: >=3.12\n\n').encode())
        write(dist + 'WHEEL', ('Wheel-Version: 1.0\nGenerator: forge-code\nRoot-Is-Purelib: false\n'
                               f'Tag: {tag}\n').encode())
        for name in ('LICENSE', 'THIRD_PARTY_NOTICES.md', 'licenses/pi.txt', 'licenses/deepseek-harness.txt'):
            write(dist + 'licenses/' + name, (ROOT / name).read_bytes())
        write(dist + 'RECORD', (''.join(records) + dist + 'RECORD,,\n').encode())
    return destination


if __name__ == '__main__':
    main()
