"""Task decoding, scope repair and evidence rules belong to the coding host."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from forge.tasks.state import ActiveTask


class CodingCodec:
    def encode(self, task: ActiveTask | None) -> dict | None:
        return task.as_dict() if task is not None else None

    def decode(self, payload: dict | None) -> ActiveTask | None:
        if payload is None:
            return None
        from forge.tasks.state import ActiveTask
        return ActiveTask.from_dict(payload)

    def replay(self, current: ActiveTask | None, previous: ActiveTask | None) -> ActiveTask | None:
        return sanitize_task_workspace_paths(migrate_replayed_task_scope(current, previous))

    def changed_paths(self, task: ActiveTask, paths: list) -> ActiveTask:
        merged = tuple(dict.fromkeys((*task.workspace_paths, *(str(path) for path in paths))))
        return sanitize_task_workspace_paths(replace(task, workspace_paths=merged))

    def task_id(self, task: ActiveTask) -> str:
        return task.id

    def summary(self, payload: dict) -> str:
        return '{} [{}]: {}'.format(
            payload.get('id', 'task'), payload.get('status', 'unknown'), payload.get('goal', '')
        )


def sanitize_task_workspace_paths(
    task: ActiveTask | None,
) -> ActiveTask | None:
    '''Keep persisted completion evidence inside the explicit task scope.'''
    if task is None or not task.scope_hints:
        return task
    from forge.tasks.manager import task_path_matches
    filtered = tuple(
        path
        for path in task.workspace_paths
        if not path.startswith('@tool:')
        and any(
            task_path_matches(path, pattern)
            for pattern in task.scope_hints
        )
    )
    if filtered == task.workspace_paths:
        return task
    return replace(task, workspace_paths=filtered)


def migrate_replayed_task_scope(
    current: ActiveTask | None,
    previous: ActiveTask | None,
) -> ActiveTask | None:
    '''Repair task evidence omitted by records written before task anchoring.'''
    if current is None or previous is None:
        return current
    same_task = current.id == previous.id
    scope_hints = current.scope_hints
    scope_source = current.scope_source
    if (
        not scope_hints
        and previous.scope_hints
        and same_task
    ):
        scope_hints = previous.scope_hints
        scope_source = previous.scope_source
    workspace_paths = current.workspace_paths
    if same_task and not workspace_paths and previous.workspace_paths:
        workspace_paths = previous.workspace_paths
    if (
        scope_hints == current.scope_hints
        and scope_source == current.scope_source
        and workspace_paths == current.workspace_paths
    ):
        return current
    return replace(
        current,
        scope_hints=scope_hints,
        scope_source=scope_source,
        workspace_paths=workspace_paths,
    )
