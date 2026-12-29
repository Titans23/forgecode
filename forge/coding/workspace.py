'''Working tree tracking for completion evidence.'''

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath

@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    '''Content state for paths currently changed relative to Git HEAD.'''

    files: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkspaceChange:
    '''One observed transition between working tree revisions.'''

    revision: int
    paths: tuple[str, ...]


class WorkspaceTracker:
    '''Track task-local changes without treating prior user edits as Agent work.'''

    def __init__(self, root: Path, *, observer=None) -> None:
        self.root = root.resolve()
        self.observer = observer
        self.baseline = WorkspaceSnapshot()
        self.current = WorkspaceSnapshot()
        self.revision = 0
        self.environment_epoch = 0
        self.available = False
        self._baseline_complete = False
        self.baseline_pending = False
        self.git_available = False
        self.full_inventory = True
        self._watched_paths: set[str] = set()
        self._carried_paths: set[str] = set()

    async def begin_turn(self, *, deferred: bool = False) -> None:
        '''Reset one turn; ordinary chat can capture just before its first effect.'''
        self._watched_paths.clear()
        self._carried_paths.clear()
        self.baseline = self.current = WorkspaceSnapshot()
        self.available = self._baseline_complete = self.git_available = False
        self.revision = self.environment_epoch = 0
        self.baseline_pending = True
        if not deferred:
            await self.ensure_baseline()

    async def ensure_baseline(self) -> None:
        '''Capture once before an authorized side effect, never after it.'''
        if not self.baseline_pending:
            return
        if not self.full_inventory:
            self.baseline_pending = False
            return
        snapshot = await self._capture()
        self.available = snapshot is not None
        self._baseline_complete = self.available
        resolved = snapshot or WorkspaceSnapshot()
        self.baseline = resolved
        self.current = resolved
        self.baseline_pending = False
        self._carried_paths.intersection_update(resolved.files)

    def mark_environment_change(self) -> int:
        '''Invalidate process-derived evidence without fabricating a file diff.'''
        self.environment_epoch += 1
        return self.environment_epoch

    def carry_existing_changes(self, paths: tuple[str, ...]) -> None:
        '''Restore only persisted task paths still dirty relative to Git HEAD.'''
        if not self.full_inventory:
            return
        self._carried_paths = {
            normalize_path(path)
            for path in paths
            if self.baseline_pending or normalize_path(path) in self.baseline.files
        }

    def watch_paths(self, paths: tuple[str, ...]) -> None:
        '''Capture task baselines for tool targets, including ignored files.'''
        if self.observer is not None:
            raise RuntimeError('Restricted observation requires await watch_paths_async')
        for raw_path in paths:
            candidate = Path(raw_path)
            resolved = (
                candidate.resolve(strict=False)
                if candidate.is_absolute()
                else (self.root / candidate).resolve(strict=False)
            )
            try:
                shown_path = resolved.relative_to(self.root)
            except ValueError:
                shown_path = resolved
            normalized = normalize_path(str(shown_path))
            if normalized in self._watched_paths:
                continue
            fingerprint = fingerprint_path(self.root, normalized)
            self._watched_paths.add(normalized)
            self.baseline = WorkspaceSnapshot(
                files={**self.baseline.files, normalized: fingerprint}
            )
            self.current = WorkspaceSnapshot(
                files={**self.current.files, normalized: fingerprint}
            )

    async def watch_paths_async(self, paths: tuple[str, ...]) -> None:
        if self.observer is None:
            self.watch_paths(paths)
            return
        snapshot = await self.observer.snapshot(paths)
        if not snapshot['complete']:
            self.available = False
            raise RuntimeError('Authorized target observation is incomplete')
        for path, value in snapshot['files'].items():
            if path in self._watched_paths:
                continue
            fingerprint = observation_fingerprint(value)
            self._watched_paths.add(path)
            self.baseline = WorkspaceSnapshot({**self.baseline.files, path: fingerprint})
            self.current = WorkspaceSnapshot({**self.current.files, path: fingerprint})

    async def refresh(self) -> WorkspaceChange | None:
        '''Capture tool-caused changes and advance the revision when needed.'''
        if self.baseline_pending:
            if not self._carried_paths:
                return None  # No side effect has required a before-image this turn.
            # A continuation can validate earlier task paths at completion,
            # without blocking the first model request on a whole-tree scan.
            await self.ensure_baseline()
            return None
        if not self.full_inventory or self.observer is not None and not self._baseline_complete:
            # Another inventory cannot reconstruct a missing before-image.
            # Recheck the only targets for which this turn has actual evidence.
            return await self.refresh_paths(tuple(self._watched_paths)) if self._watched_paths else None
        snapshot = await self._capture()
        if snapshot is None:
            self.available = False
            return None
        self.available = self.observer is None or self._baseline_complete
        self._carried_paths.intersection_update(snapshot.files)
        paths = changed_paths(self.current, snapshot)
        if not paths:
            return None
        self.current = snapshot
        self.revision += 1
        return WorkspaceChange(revision=self.revision, paths=paths)

    async def refresh_paths(self, paths: tuple[str, ...]) -> WorkspaceChange | None:
        '''Observe known edit targets without rescanning unrelated content.'''
        if self.observer is not None:
            if not paths:
                return await self.refresh()
            try:
                observation = await self.observer.snapshot(paths)
                if not observation['complete']:
                    self.available = False
                    return None
                files = dict(self.current.files)
                for path, value in observation['files'].items():
                    if path not in self._watched_paths:
                        self.available = False
                        continue
                    files[path] = observation_fingerprint(value)
            except (OSError, ValueError):
                self.available = False
                return None
        else:
            files = dict(self.current.files)
            for path in paths:
                resolved = (self.root / path).resolve(strict=False)
                try:
                    normalized = resolved.relative_to(self.root).as_posix()
                except ValueError:
                    normalized = resolved.as_posix()
                files[normalized] = fingerprint_path(self.root, normalized)
        snapshot = WorkspaceSnapshot(files)
        changed = changed_paths(self.current, snapshot)
        if not changed:
            return None
        changed = tuple(
            item for item in changed
            if not any(
                item.startswith(parent.rstrip('/') + '/')
                for parent in paths
            )
        ) or tuple(dict.fromkeys(paths))
        self.current = snapshot
        self.revision += 1
        return WorkspaceChange(self.revision, changed)

    @property
    def changed_paths(self) -> tuple[str, ...]:
        '''Return only paths whose content differs from the turn baseline.'''
        paths = set(changed_paths(self.baseline, self.current)) | (
            self._carried_paths if not self.baseline_pending else set())
        changed_watched_directories = {
            path
            for path in self._watched_paths
            if self.baseline.files.get(path) != self.current.files.get(path)
            and (
                self.baseline.files.get(path, '').startswith('directory:')
                or self.current.files.get(path, '').startswith('directory:')
                or any(item.startswith(path.rstrip('/') + '/') for item in paths)
            )
        }
        # A directory mutation is one logical target. Git reports every removed
        # descendant separately on a later full refresh, but exposing those as
        # independent task changes makes evidence unstable depending on whether
        # the next tool happened to trigger a workspace-wide observation.
        return tuple(
            sorted(
                path
                for path in paths
                if not any(
                    path != parent and path.startswith(parent.rstrip('/') + '/')
                    for parent in changed_watched_directories
                )
            )
        )

    async def _capture(self) -> WorkspaceSnapshot | None:
        if self.observer is not None:
            self.git_available = False
            try:
                snapshot = await self.observer.scan()
                if not snapshot['complete']:
                    return None
                files = {path: observation_fingerprint(value) for path, value in snapshot['files'].items()
                    if not is_runtime_state_path(path)}
                if self._watched_paths:
                    watched = await self.observer.snapshot(tuple(self._watched_paths))
                    if not watched['complete']:
                        return None
                    files.update({path: observation_fingerprint(value) for path, value in watched['files'].items()})
                return WorkspaceSnapshot(files)
            except (OSError, ValueError):
                return None
        # Import lazily so WorkspaceTracker can be imported independently;
        # forge.tools exports VerifyTool, which itself references this class.
        from forge.tools.shell import run_process

        try:
            ignored = await run_process(
                ['git', 'check-ignore', '-q', '--', '.'],
                cwd=self.root, timeout_seconds=30,
            )
            if ignored.cleanup_unconfirmed:
                return None
            if ignored.exit_code != 1:
                self.git_available = False
                return self._capture_filesystem()
            result = await run_process(
                [
                    'git',
                    '-c',
                    'status.relativePaths=true',
                    'status',
                    '--short',
                    '-z',
                    '--untracked-files=all',
                    '--ignored=no',
                    '--',
                    '.',
                ],
                cwd=self.root,
                timeout_seconds=30,
            )
        except OSError:
            self.git_available = False
            return self._capture_filesystem()
        if result.cleanup_unconfirmed:
            return None
        if result.exit_code != 0:
            self.git_available = False
            return self._capture_filesystem()

        self.git_available = True

        files = {
            path: fingerprint_path(self.root, path)
            for path in parse_porcelain_paths(result.stdout)
            if not is_runtime_state_path(path)
        }
        for path in self._watched_paths:
            files[path] = fingerprint_path(self.root, path)
        return WorkspaceSnapshot(files=files)

    def _capture_filesystem(self) -> WorkspaceSnapshot:
        '''Track file metadata when Git is absent from a benchmark image.'''
        files: dict[str, str] = {}
        try:
            walker = os.walk(self.root, followlinks=False)
            for current, directories, names in walker:
                current_path = Path(current)
                relative_root = current_path.relative_to(self.root)
                directories[:] = [
                    name
                    for name in directories
                    if not is_runtime_state_path(
                        normalize_path(str(relative_root / name)) + '/'
                    )
                    and name != '.git'
                ]
                for name in names:
                    relative = normalize_path(str(relative_root / name))
                    if is_runtime_state_path(relative):
                        continue
                    path = current_path / name
                    try:
                        stat = path.lstat()
                        if path.is_symlink():
                            fingerprint = f'symlink:{os.readlink(path)}'
                        else:
                            # Metadata-only fingerprints can miss an in-place
                            # edit that preserves size and timestamp
                            # resolution. The fallback is used specifically
                            # when Git cannot provide changed-path evidence,
                            # so content hashing is the correctness boundary.
                            fingerprint = fingerprint_path(
                                self.root,
                                relative,
                            )
                    except OSError:
                        continue
                    files[relative] = fingerprint
        except OSError:
            pass
        for path in self._watched_paths:
            files[path] = fingerprint_path(self.root, path)
        return WorkspaceSnapshot(files=files)


def observation_fingerprint(value):
    if not value['exists']:
        return 'missing'
    if value.get('is_link'):
        return 'link:' + value['sha256']
    return value['sha256'] if value['is_file'] else 'directory:' + str(value['file_identity'])


def changed_paths(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
) -> tuple[str, ...]:
    '''Return deterministic paths whose content state differs.'''
    paths = set(before.files) | set(after.files)
    return tuple(
        sorted(
            path
            for path in paths
            if before.files.get(path) != after.files.get(path)
        )
    )


def parse_porcelain_paths(output: str) -> tuple[str, ...]:
    '''Extract NUL-delimited paths from Git's two-column short status.'''
    records = output.split('\0')
    paths: list[str] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record or len(record) < 4:
            continue
        status = record[:2]
        paths.append(normalize_path(record[3:]))
        if 'R' in status or 'C' in status:
            if index < len(records) and records[index]:
                paths.append(normalize_path(records[index]))
                index += 1
    return tuple(dict.fromkeys(paths))


def is_runtime_state_path(path: str) -> bool:
    '''Exclude ForgeCode-generated control-plane state from task progress.'''
    normalized = normalize_path(path)
    prefixes = (
        '.forge/context/',
        '.forge/memory/',
        '.forge/tasks/',
        '.forge/trajectories/',
    )
    generated_directories = {
        '.forge-data',
        '__pycache__',
        '.pytest_cache',
        '.mypy_cache',
        '.ruff_cache',
    }
    parts = PurePosixPath(normalized).parts
    return (
        any(normalized.startswith(prefix) for prefix in prefixes)
        or any(part in generated_directories for part in parts)
        or normalized.endswith(('.pyc', '.pyo'))
    )


def normalize_path(path: str) -> str:
    return PurePosixPath(path.replace('\\', '/')).as_posix()


def fingerprint_path(root: Path, relative_path: str) -> str:
    '''Hash file content without following a repository symlink.'''
    path = root / Path(relative_path)
    if path.is_symlink():
        return f'symlink:{os.readlink(path)}'
    if not path.exists():
        return 'missing'
    if path.is_dir():
        digest = sha256()
        for current, directories, files in os.walk(path, followlinks=False):
            current_path = Path(current)
            relative = current_path.relative_to(path)
            for name in sorted(directories):
                child = current_path / name
                kind = 'link' if child.is_symlink() else 'directory'
                digest.update(
                    f'{kind}:{(relative / name).as_posix()}\0'.encode()
                )
            for name in sorted(files):
                child = current_path / name
                kind = 'link' if child.is_symlink() else 'file'
                digest.update(
                    f'{kind}:{(relative / name).as_posix()}\0'.encode()
                )
        return f'directory:{digest.hexdigest()}'
    digest = sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return f'file:{digest.hexdigest()}'


def summarize_changed_paths(
    changed_paths: tuple[str, ...],
    *,
    maximum_paths: int = 30,
    maximum_characters: int = 4_000,
) -> str:
    '''Render bounded workspace evidence for model-visible prompts.'''
    if not changed_paths:
        return 'none'
    visible: list[str] = []
    used = 0
    for path in changed_paths[:maximum_paths]:
        separator = 2 if visible else 0
        if used + separator + len(path) > maximum_characters:
            break
        visible.append(path)
        used += separator + len(path)
    omitted = len(changed_paths) - len(visible)
    rendered = ', '.join(visible) if visible else '(paths omitted)'
    if omitted:
        rendered += f' ... (+{omitted} more; {len(changed_paths)} total)'
    return rendered
