"""Verify delivered wheel bytes, sandbox inventory and excluded client assets."""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge.sandbox.assets import (MANIFEST, TAGS, VERSION, host_target, native_filename,
                                  packaged_inventory, validate_inventory)


def check_control_plane(archive, names):
    """The combined distribution must match the reviewed history/RPC build inputs."""
    root = Path(__file__).resolve().parents[1]
    sources = {p.relative_to(root).as_posix(): p
               for package in ('application', 'engine')
               for p in (root / 'forge' / package).glob('*.py')}
    sources['forge/application/_generated_contracts.json'] = root / 'forge/application/_generated_contracts.json'
    migrations = sorted((root / 'forge/engine/migrations').glob('*.sql'))
    if (not any(p.name == '015_legacy_imports.sql' for p in migrations)
            or any(not p.name.startswith(f'{i:03d}_') for i, p in enumerate(migrations, 1))):
        raise ValueError('History migration sequence is incomplete')
    sources.update((p.relative_to(root).as_posix(), p) for p in migrations)
    actual = {name for name in names if name.startswith(('forge/application/', 'forge/engine/'))
              and not name.endswith('/')}
    if actual != set(sources):
        raise ValueError('History and RPC wheel inventory differs from build inputs')
    for name, path in sources.items():
        if archive.read(name) != path.read_bytes():
            raise ValueError(f'History or RPC wheel content changed: {name}')


def check_base(archive):
    names = set(archive.namelist())
    if len(names) != len(archive.namelist()):
        raise ValueError('Duplicate wheel members')
    if any(name.startswith(('forge_core/', 'forge_core-')) for name in names):
        raise ValueError('ForgeCore must be installed from its own pinned wheel')
    retired = {'training', 'training.py', 'distillation', 'distillation.py', 'qwen_tool_distillation.py'}
    if any(name.startswith(('extensions/', 'benchmark/analysis/'))
           or retired.intersection(PurePosixPath(name).parts) or name in {
            'forge/runtime/model_budget.py', 'forge/engine/http_adapter.py',
            'forge/sandbox/windows_python_compat.py'} for name in names):
        raise ValueError('Retired development or training code must not be shipped')
    if any({'_sandbox', 'node_modules', 'sandbox_bridge', 'forge_code_native'} & set(PurePosixPath(name).parts)
           or name.endswith(('.node', '.pdb', '.js', '.mjs', '.cjs', 'package-lock.json'))
           for name in names):
        raise ValueError('Python wheel contains native or Node assets')
    check_control_plane(archive, names)


def check_native(archive, filename):
    if filename != native_filename():
        raise ValueError('Unexpected native wheel version or platform')
    prefix = 'forge_code_native/'
    dist = f'forge_code_native-{VERSION}.dist-info/'
    names = set(archive.namelist())
    manifest = packaged_inventory(archive.read(prefix + MANIFEST))
    files = {entry['path']: entry['sha256'] for entry in manifest['files']}
    files['package-lock.json'] = manifest['package_lock_sha256']
    expected = {prefix + path for path in files} | {prefix + MANIFEST} | {
        dist + path for path in ('WHEEL', 'METADATA', 'RECORD', 'licenses/LICENSE',
                               'licenses/THIRD_PARTY_NOTICES.md', 'licenses/licenses/pi.txt',
                               'licenses/licenses/deepseek-harness.txt')}
    if len(names) != len(archive.namelist()) or names != expected:
        raise ValueError('Native wheel differs from its verified inventory')
    if (f'Version: {VERSION}' not in archive.read(dist + 'METADATA').decode().splitlines()
            or f'Tag: py3-none-{TAGS[host_target()]}' not in archive.read(dist + 'WHEEL').decode().splitlines()):
        raise ValueError('Native wheel metadata mismatch')
    def read(name):
        return archive.read(prefix + name)
    for path, expected_hash in files.items():
        if sha256(read(path)).hexdigest() != expected_hash:
            raise ValueError('Sandbox asset hash differs: ' + path)
        if path.endswith('/landlock-run') and not archive.getinfo(prefix + path).external_attr >> 16 & 0o111:
            raise ValueError('Linux sandbox launcher must be executable')
    validate_inventory(manifest, read)
    return len(manifest['files'])


def check(path):
    count = 0
    with zipfile.ZipFile(path) as archive:
        if path.name.startswith('forge_code_native-'):
            count = check_native(archive, path.name)
        else:
            check_base(archive)
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError('Python wheel exceeds 2 MiB')
    return {'status': 'pass', 'scope': 'wheel-contents', 'wheel': path.name,
            'sha256': sha256(path.read_bytes()).hexdigest(), 'bytes': path.stat().st_size,
            'sandbox_files': count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wheel', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    try:
        result = check(args.wheel)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as error:
        result = {'status': 'fail', 'scope': 'wheel-contents', 'reason': str(error)}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))
    return 0 if result['status'] == 'pass' else 1


if __name__ == '__main__':
    raise SystemExit(main())
