'''Freeze the exact package bytes used by every trial and retry in a job.'''

from __future__ import annotations

from hashlib import sha256
import json
import re
from pathlib import Path
import subprocess
import tempfile


_IGNORED = {'__pycache__', '.pytest_cache', '.git', '.forge', 'node_modules', '.venv', 'build', 'dist'}


def verified_core(root: Path) -> dict | None:
    """Legacy single-package sources have neither a Core reference nor a pin."""
    from forge.core_artifact import LOCK_NAME, read_wheel, verify_project_lock

    pin = root / LOCK_NAME
    if not pin.exists() and not pin.is_symlink():
        for name in ('pyproject.toml', 'uv.lock'):
            path = root / name
            if path.is_file() and re.search(rb'(?i)forge[-_.]+core\b|\.core-dist/', path.read_bytes()):
                raise ValueError('Missing Core lock for split package')
        return None
    cache = root / '.core-dist'
    if any(p.is_symlink() or p.is_junction() for p in (cache, pin, root / 'pyproject.toml', root / 'uv.lock')):
        raise ValueError('Core inputs must not redirect to another directory')
    lock = verify_project_lock(root)
    read_wheel(cache / lock['filename'], lock)
    return lock


_REQUIRED = ('pyproject.toml', 'README.md', 'forge', 'benchmark/__init__.py', 'benchmark/harbor')
_OPTIONAL = ('uv.lock', 'benchmark/adapters', 'benchmark/core', 'benchmark/catalog.py',
             'benchmark/__main__.py', 'benchmark/cli.py', 'LICENSE', 'THIRD_PARTY_NOTICES.md', 'licenses')


def _source_paths(root: Path, core):
    """Select the same build inputs for a checkout, a snapshot and an upload."""
    paths = []
    for name in (*_REQUIRED, *_OPTIONAL):
        target = root / name
        if target.is_symlink() or target.is_junction() or target.resolve() != target:
            raise ValueError(f'Source snapshot does not follow links: {name}')
        if not target.exists():
            if name in _REQUIRED:
                raise ValueError(f'Missing source package path: {name}')
            continue
        for path in target.rglob('*') if target.is_dir() else (target,):
            relative = path.relative_to(root)
            if any(part in _IGNORED or part.endswith('.egg-info') or part == '.env'
                   or part.startswith('.env.') for part in relative.parts):
                continue
            if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
                raise ValueError(f'Source snapshot does not follow links: {relative}')
            if path.is_file() and path.suffix not in {'.pyc', '.pyo'}:
                paths.append(relative)
    if core:
        paths.extend((Path('core-artifact.lock'), Path('.core-dist') / core['filename']))
    return sorted(paths)


def _inventory(root, paths):
    from benchmark.adapters.protocol import file_bytes
    return _manifest({p.as_posix(): sha256(file_bytes(root / p)).hexdigest() for p in paths})


def _manifest(files):
    return {'schema_version': 1, 'files': files,
            'content_sha256': sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}


def legacy_bootstrap(manifest, *inputs):
    """Allow just the legacy supervisor and requirements, never re-pin the staged tree."""
    from benchmark.adapters.protocol import file_bytes
    files = dict(manifest['files'])
    if 'core-artifact.lock' in files or {p.name for p in inputs} != {'process_supervisor.py', 'runtime-requirements.txt'}:
        raise ValueError('Unexpected legacy bootstrap inputs')
    for path in inputs:
        files['benchmark/harbor/' + path.name] = sha256(file_bytes(path)).hexdigest()
    return _manifest(files)


def verify_frozen_source(package: Path, manifest: dict) -> None:
    """Check every captured input and reject unplanned files, even with a rehashed list."""
    from benchmark.adapters.protocol import capture_tree
    files = manifest.get('files')
    if (manifest.get('schema_version') != 1 or not isinstance(files, dict) or not files
            or manifest.get('content_sha256') != sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()):
        raise ValueError('Frozen source manifest is inconsistent')
    actual = {name: sha256(content).hexdigest() for name, content in capture_tree(package).items()
              if not ('__pycache__' in Path(name).parts and name.endswith(('.pyc', '.pyo')))}
    if actual != files:
        raise ValueError('Frozen source bytes or file inventory changed')
    core = verified_core(package)
    if core:
        wheels = {name for name in files if name.lower().endswith('.whl')}
        if wheels != {'.core-dist/' + core['filename']}:
            raise ValueError('Frozen source must contain exactly one locked Core wheel')
        required = {'forge/__init__.py', 'forge/api.py', 'forge/core_artifact.py',
                    'benchmark/catalog.py', 'benchmark/harbor/run_forge.py', 'benchmark/adapters/harbor.py'}
        if not required.issubset(files):
            raise ValueError('Frozen source is missing a required runtime entry')
    if set(files) != {p.as_posix() for p in _source_paths(package.resolve(), core)}:
        raise ValueError('Frozen source contains files outside the package inputs')


def copy_source(source, package, *, manifest=None):
    """Copy only verified bytes. A retry cannot replace a previous trial's staging tree."""
    from benchmark.adapters.protocol import file_bytes
    source = source.resolve()
    if manifest is not None:
        verify_frozen_source(source, manifest)
    paths = _source_paths(source, verified_core(source))
    expected = manifest if manifest is not None else _inventory(source, paths)
    if package.exists() or package.is_symlink():
        verify_frozen_source(package, expected)
        return expected
    package.mkdir(parents=True)
    for relative in paths:
        data = file_bytes(source / relative)
        if sha256(data).hexdigest() != expected['files'].get(relative.as_posix()):
            raise ValueError(f'Frozen source changed during copy: {relative}')
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(data)
        target.chmod((source / relative).stat().st_mode & 0o777)
    if manifest is not None:
        verify_frozen_source(source, manifest)
    elif _inventory(source, _source_paths(source, verified_core(source))) != expected:
        raise RuntimeError('Source changed during snapshot capture')
    verify_frozen_source(package, expected)
    return expected


def freeze_source(source: Path, destination: Path, *, expected_manifest=None) -> Path:
    """Keep original provenance when copying an existing plan, even outside Git."""
    source = source.resolve()
    if expected_manifest is None:
        verified_core(source)
        if not (source / 'benchmark/core').is_dir():
            raise ValueError('Missing source package path: benchmark/core')
    else:
        verify_frozen_source(source, expected_manifest)
    destination.mkdir(parents=True, exist_ok=True)
    capture = Path(tempfile.mkdtemp(prefix='candidate-', dir=destination))
    package = capture / 'source'
    inventory = copy_source(source, package, manifest=expected_manifest)
    if expected_manifest is not None:
        (capture / 'manifest.json').write_text(json.dumps(inventory, indent=2) + '\n', encoding='utf-8')
        return package
    revision = subprocess.run(
        ['git', 'rev-parse', 'HEAD'], cwd=source, capture_output=True,
        text=True, check=False, timeout=15,
    )
    # Captured file hashes are authoritative. Optional Git provenance can be
    # slow on WSL/DrvFS and must not invalidate the verified byte snapshot.
    try:
        diff = subprocess.run(['git','--no-optional-locks','-c','core.fsmonitor=false','diff',
            '--no-ext-diff','--no-textconv','--binary','HEAD','--','forge','benchmark','pyproject.toml','uv.lock','core-artifact.lock','README.md'],
            cwd=source,capture_output=True,check=False,timeout=15)
        diff_status = 'captured' if diff.returncode == 0 else 'unavailable'
    except subprocess.TimeoutExpired:
        diff, diff_status = None, 'timeout'
    manifest = {
        **inventory,
        'git_revision': revision.stdout.strip() if revision.returncode == 0 else None,
        'dirty_diff_sha256':sha256(diff.stdout).hexdigest() if diff is not None and diff.returncode==0 and diff.stdout else None,
        'git_diff_status': diff_status,
    }
    (capture / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return package
