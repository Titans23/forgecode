"""Build each synthetic base commit once, then give each test independent files."""
from functools import cache
from pathlib import Path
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
