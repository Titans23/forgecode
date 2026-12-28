'''Freeze the exact package bytes used by every trial and retry in a job.'''

from __future__ import annotations

from hashlib import sha256
import json
import re
from pathlib import Path
import shutil
import subprocess
import tempfile


_IGNORED = {'__pycache__', '.pytest_cache', '.git', '.forge', 'node_modules'}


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


def verify_frozen_source(package: Path, manifest: dict) -> None:
    """Recheck the entire captured package before staging or creating a job."""
    from benchmark.adapters.protocol import capture_tree
    files = manifest.get('files')
    if (manifest.get('schema_version') != 1 or not isinstance(files, dict) or not files
            or manifest.get('content_sha256') != sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()):
        raise ValueError('Frozen source manifest is inconsistent')
    actual = {name: sha256(content).hexdigest() for name, content in capture_tree(package).items()
        if '__pycache__' not in Path(name).parts}
    if actual != files:
        raise ValueError('Frozen source bytes or file inventory changed')
    verified_core(package)


def freeze_source(source: Path, destination: Path) -> Path:
    '''Create an auditable, isolated package snapshot without copying secrets.

    Only package roots are copied. A second hash pass detects concurrent edits
    during capture; a later workspace edit never changes a running job's source.
    Incomplete snapshots are preserved for diagnosis, not launched.
    '''
    source = source.resolve()
    paths: list[Path] = []
    for relative in ('pyproject.toml', 'README.md', 'forge', 'benchmark/__init__.py', 'benchmark/harbor', 'benchmark/core'):
        target = source / relative
        if not target.exists():
            raise ValueError(f'Missing source package path: {relative}')
        if target.is_symlink() or getattr(target.lstat(),'st_file_attributes',0)&0x400:
            raise ValueError('Source snapshot root does not follow links')
        candidates = target.rglob('*') if target.is_dir() else (target,)
        for path in candidates:
            parts = path.relative_to(source).parts
            if any(part in _IGNORED or part.endswith('.egg-info') for part in parts):
                continue
            if path.is_symlink() or getattr(path.lstat(),'st_file_attributes',0)&0x400:
                raise ValueError(f'Source snapshot does not follow symlinks: {path}')
            if path.is_file() and path.suffix not in {'.pyc', '.pyo'}:
                paths.append(path)
    # Optional for legacy minimal source fixtures; required by the V4 official adapter.
    for relative in ('uv.lock','benchmark/adapters','benchmark/catalog.py','LICENSE','THIRD_PARTY_NOTICES.md','licenses'):
        target=source/relative
        if target.exists():
            if target.is_symlink() or getattr(target.lstat(),'st_file_attributes',0)&0x400:
                raise ValueError('Optional source root does not follow links')
            for path in target.rglob('*') if target.is_dir() else (target,):
                if any(part in _IGNORED for part in path.relative_to(source).parts):
                    continue
                if path.is_symlink() or getattr(path.lstat(),'st_file_attributes',0)&0x400:
                    raise ValueError('Source snapshot does not follow optional package links')
                if path.is_file() and path.suffix not in {'.pyc','.pyo'}:
                    paths.append(path)
    core = verified_core(source)
    if core:
        paths.extend((source / 'core-artifact.lock', source / '.core-dist' / core['filename']))
    paths.sort()
    before = {path.relative_to(source).as_posix(): sha256(path.read_bytes()).hexdigest() for path in paths}
    destination.mkdir(parents=True, exist_ok=True)
    capture = Path(tempfile.mkdtemp(prefix='candidate-', dir=destination))
    package = capture / 'source'
    package.mkdir()
    for path in paths:
        copied = package / path.relative_to(source)
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, copied)
    for relative, digest in before.items():
        if (
            sha256((source / relative).read_bytes()).hexdigest() != digest
            or sha256((package / relative).read_bytes()).hexdigest() != digest
        ):
            raise RuntimeError(f'Source changed during snapshot capture: {relative}')
    if verified_core(package) != core:
        raise ValueError('Core pin changed during capture')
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
        'schema_version': 1,
        'git_revision': revision.stdout.strip() if revision.returncode == 0 else None,
        'dirty_diff_sha256':sha256(diff.stdout).hexdigest() if diff is not None and diff.returncode==0 and diff.stdout else None,
        'git_diff_status': diff_status,
        # The content digest, not HEAD alone, identifies a dirty candidate.
        'content_sha256': sha256(json.dumps(before, sort_keys=True).encode()).hexdigest(),
        'files': before,
    }
    (capture / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return package
