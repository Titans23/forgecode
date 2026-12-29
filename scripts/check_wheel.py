"""Verify delivered wheel bytes, sandbox inventory and excluded client assets."""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forge.sandbox.assets import validate_inventory


def check(path):
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if len(names) != len(archive.namelist()):
            raise ValueError('Duplicate wheel members')
        if any(name.startswith(('forge_core/', 'forge_core-')) for name in names):
            raise ValueError('ForgeCore must be installed from its own pinned wheel')
        if any(name.startswith(('extensions/', 'benchmark/analysis/')) or name in {
                'forge/training.py', 'forge/runtime/model_budget.py',
                'forge/sandbox/windows_python_compat.py'} for name in names):
            raise ValueError('Retired development or training code must not be shipped')
        prefix = 'forge/_sandbox/'
        manifest = json.loads(archive.read(prefix + 'sandbox_bridge/runtime-manifest.json'))
        if not manifest['files']:
            raise ValueError('Sandbox inventory is missing')
        for entry in manifest['files']:
            relative = PurePosixPath(entry['path'])
            if '\\' in entry['path'] or relative.as_posix() != entry['path'] or relative.is_absolute() or '..' in relative.parts:
                raise ValueError('Sandbox asset escapes its root')
            if sha256(archive.read(prefix + entry['path'])).hexdigest() != entry['sha256']:
                raise ValueError('Sandbox asset hash differs: ' + entry['path'])
        if sha256(archive.read(prefix + 'package-lock.json')).hexdigest() != manifest['package_lock_sha256']:
            raise ValueError('Sandbox dependency lock hash differs')
        expected = {prefix + entry['path'] for entry in manifest['files']} | {
            prefix + 'sandbox_bridge/runtime-manifest.json', prefix + 'package-lock.json'}
        if any(name.startswith(prefix) and not name.endswith('/') and name not in expected for name in names):
            raise ValueError('Wheel contains sandbox assets outside its verified inventory')
        validate_inventory(manifest, lambda name: archive.read(prefix + name))
        if 'forge/engine/http_adapter.py' in names or any(
                '/node_modules/' + package + '/' in name for name in names
                for package in ('electron', 'react', 'react-dom', 'vite')):
            raise ValueError('Client assets must not be included in a terminal wheel')
    return {'status': 'pass', 'scope': 'wheel-contents', 'wheel': path.name,
        'sha256': sha256(path.read_bytes()).hexdigest(), 'bytes': path.stat().st_size,
        'sandbox_files': len(manifest['files'])}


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
