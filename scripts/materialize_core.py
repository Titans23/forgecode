"""Stage a supplied, pinned Core wheel before uv resolves the local path."""

import argparse
import os
from pathlib import Path
import sys
import tempfile
import tomllib
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from forge.core_artifact import LOCK_NAME, MAX_BYTES, parse_lock, read_wheel, validate_bytes, verify_manifest, verify_project_lock


def materialize(root, wheel=None):
    root = Path(root).resolve()
    lock = parse_lock((root / LOCK_NAME).read_bytes())
    project = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    expected = '.core-dist/' + lock['filename']
    source = project.get('tool', {}).get('uv', {}).get('sources', {}).get('forge-core')
    if (source != {'path': expected}
            or 'forge-core==' + lock['version'] not in project['project']['dependencies']):
        raise ValueError('Core pin differs from pyproject.toml')
    target = root / expected
    directory = target.parent
    if directory.is_symlink() or directory.is_junction() or directory.resolve() != directory:
        raise ValueError('Core cache must not redirect outside the checkout')
    if target.is_symlink() or target.is_junction():
        raise ValueError('Core target must not be a link')
    if wheel is None:
        read_wheel(target, lock)
        return target
    data = read_wheel(wheel, lock)
    directory.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        validate_bytes(tmp.read_bytes(), lock)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def from_release(root):
    """Download the release only after checking its independently reviewed identity."""
    lock = parse_lock((root / LOCK_NAME).read_bytes())
    base = f"{lock['repository']}/releases/download/v{lock['version']}"
    with urlopen(base + '/manifest.json', timeout=60) as response:
        verify_manifest(response.read(65536), lock)
    url = base + '/' + lock['filename']
    with tempfile.TemporaryDirectory() as scratch:
        wheel = Path(scratch) / lock['filename']
        with urlopen(url, timeout=60) as response:
            raw = response.read(MAX_BYTES + 1)
        validate_bytes(raw, lock)
        wheel.write_bytes(raw)
        return materialize(root, wheel)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--wheel', type=Path, help='local wheel from the trusted Core build')
    action.add_argument('--verify', action='store_true', help='verify the cache without changing it')
    action.add_argument('--from-release', action='store_true', help='download the pinned GitHub release asset')
    action.add_argument('--ensure', action='store_true', help='verify the cache or download a missing release')
    args = parser.parse_args()
    try:
        download = args.from_release
        if not args.wheel:
            lock = verify_project_lock(ROOT)
            if args.ensure:
                target = ROOT / '.core-dist' / lock['filename']
                download = not os.path.lexists(target)
        print(from_release(ROOT) if download else materialize(ROOT, args.wheel))
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
