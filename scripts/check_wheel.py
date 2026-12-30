"""Verify delivered wheel bytes, excluded client assets."""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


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
    if any(name.startswith(('extensions/', 'benchmark/analysis/', 'forge/sandbox/', 'forge/office/', 'forge/channels/feishu.'))
           or retired.intersection(PurePosixPath(name).parts) or name in {
            'forge/runtime/model_budget.py', 'forge/engine/http_adapter.py',
            'forge/sandbox/windows_python_compat.py'} for name in names):
        raise ValueError('Retired development or training code must not be shipped')
    if any({'_sandbox', 'node_modules', 'sandbox_bridge', 'forge_code_native'} & set(PurePosixPath(name).parts)
           or name.endswith(('.node', '.pdb', '.js', '.mjs', '.cjs', 'package-lock.json'))
           for name in names):
        raise ValueError('Python wheel contains native or Node assets')
    check_control_plane(archive, names)
    root = Path(__file__).resolve().parents[1]
    for filename in ('LICENSE', 'THIRD_PARTY_NOTICES.md'):
        matches = [n for n in names if n.endswith('.dist-info/licenses/' + filename)]
        if len(matches) != 1 or archive.read(matches[0]).replace(b'\r\n', b'\n') != (
                root / filename).read_bytes().replace(b'\r\n', b'\n'):
            raise ValueError(f'Application wheel license mismatch: {filename}')


def check(path):
    with zipfile.ZipFile(path) as archive:
        check_base(archive)
        if path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('Python wheel exceeds 2 MiB')
    return {'status': 'pass', 'scope': 'wheel-contents', 'wheel': path.name,
            'sha256': sha256(path.read_bytes()).hexdigest(), 'bytes': path.stat().st_size}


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
