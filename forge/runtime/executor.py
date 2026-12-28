"""Compatibility constructor for the shared dispatch and settlement pipeline."""
from __future__ import annotations

from typing import Any

from forge_core.runtime.executor import ToolExecutor as _ToolExecutor
from forge_core.runtime.executor import (
    DispatchedExecution as DispatchedExecution,
    PreparedExecution as PreparedExecution,
    ExecutionOutcome as ExecutionOutcome,
    HookRunner as HookRunner,
    ScopeChecker as ScopeChecker,
    PathResolver as PathResolver,
    HookContextSink as HookContextSink,
    ResultTransformer as ResultTransformer,
)

from forge.tools.base import ToolRegistry
from forge.coding.effects import CodingEffects, default_tool_paths as default_tool_paths
from forge.permissions.policy import PermissionManager
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from forge.runtime.workspace import WorkspaceTracker
    from forge.sessions.checkpoint import CheckpointStore


class ToolExecutor(_ToolExecutor):

    def __init__(
        self,
        registry: ToolRegistry,
        permission_manager: PermissionManager,
        *,
        workspace_tracker: WorkspaceTracker | None = None,
        hook_runner: HookRunner | None = None,
        session_journal: Any | None = None,
        checkpoint_store: CheckpointStore | None = None,
        path_resolver: PathResolver | None = None,
        hook_context_sink: HookContextSink | None = None,
        backend: Any | None = None,
        jobs: Any | None = None,
        handlers=None,
    ) -> None:
        self.coding_effects = CodingEffects(
            registry, permission_manager, workspace_tracker=workspace_tracker,
            checkpoint_store=checkpoint_store, backend=backend, jobs=jobs, path_resolver=path_resolver,
        )
        if handlers is None:
            handlers = {kind: self.coding_effects for kind in ('read_only', 'workspace_write', 'process')}
        super().__init__(registry, permission_manager, handlers=handlers, hook_runner=hook_runner,
                         session_journal=session_journal, hook_context_sink=hook_context_sink,
                         state=self.coding_effects.state)

    @property
    def backend(self):
        return self.coding_effects.backend

    @backend.setter
    def backend(self, value):
        self.coding_effects.backend = value

    @property
    def checkpoint_store(self):
        return self.coding_effects.checkpoint_store

    @checkpoint_store.setter
    def checkpoint_store(self, value):
        self.coding_effects.checkpoint_store = value

    @property
    def _read_cache(self):
        return self.coding_effects._read_cache

    @property
    def workspace_tracker(self):
        return self.coding_effects.tracker

    @workspace_tracker.setter
    def workspace_tracker(self, value):
        self.coding_effects.tracker = value
