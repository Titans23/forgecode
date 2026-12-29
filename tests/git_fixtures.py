"""Build each synthetic base commit once, then give each test independent files."""
from functools import cache
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock


_build_lock = Lock()


@cache
def _image(create):
    with TemporaryDirectory(prefix='forge-eval-base-') as directory:
        root = Path(directory)
        commit = create(root)
        # Keep only immutable data. No live checkout, alternates or hard links.
        files = []
        for parent, folders, names in root.walk():
            if parent == root / '.git':
                folders[:] = [name for name in folders if name in {'refs', 'objects', 'info'}]
            for name in names:
                path = parent / name
                if path.is_symlink() or path.is_junction():
                    raise ValueError('Unexpected link in synthetic Git fixture')
                files.append((path.relative_to(root), path.read_bytes()))
        return commit, tuple(files)


def restore_project(root, create):
    # functools.cache alone allows duplicate concurrent cache misses.
    with _build_lock:
        commit, files = _image(create)
    for name, content in files:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(content)
    return commit


def _sample(root, *, add_all=True):
    for command in (['init', '--quiet'], ['config', 'user.email', 'forge@example.test'],
                    ['config', 'user.name', 'ForgeCode Tests']):
        subprocess.run(['git', *command], cwd=root, check=True, capture_output=True)
    (root / 'sample.txt').write_text('old\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.' if add_all else 'sample.txt'], cwd=root, check=True)
    subprocess.run(['git', 'commit', '--quiet', '-m', 'baseline'], cwd=root, check=True)


def initialize_git_repository(root, *, add_all=True):
    # Respect case-specific files created before the baseline commit.
    if any(root.iterdir()):
        _sample(root, add_all=add_all)
    else:
        restore_project(root, _sample)
