"""Application-side permission planning, file coordination and command ownership."""
from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
import json

from forge_core.runtime.ports import EffectLease, EffectPlan, Observation, RegistryEffects
from forge.permissions.risk import classify_tool_call
from forge_core.events.model import ToolCall
from forge.sessions.errors import CheckpointError
from forge.tools.base import ToolResult


class CodingEffects(RegistryEffects):
    checkpoint_errors = (CheckpointError,)

    def __init__(self, registry, permission_manager, *, workspace_tracker=None, checkpoint_store=None,
                 path_resolver=None, backend=None, jobs=None):
        super().__init__(registry)
        self.permission_manager = permission_manager
        self.tracker = workspace_tracker
        self.checkpoint_store = checkpoint_store
        self.paths = path_resolver or default_tool_paths
        self.backend = backend
        self.jobs = jobs
        self._read_cache = {}

    def plan(self, call, effect):
        effective_call, arguments = call, call.arguments
        request = self.registry.permission_request(call.name, arguments)
        verification = self.registry.result_kind(call.name) == 'verification'
        if self.jobs is not None and verification:
            blocked = self.jobs.verification_blocker()
            if blocked is not None:
                return blocked
        if request is None:
            request = classify_tool_call(effective_call, effect)
            if self.permission_manager.execution_mode is not None:
                # Explicit access rules take precedence over command-name heuristics.
                # Explicit tool requests and configured deny rules remain authoritative.
                request = replace(request, hard_deny=False,
                    reason='Access is governed by the selected file policy.')
        execution_call = effective_call
        wider_mode = None
        from forge.tools.base import SandboxInput
        implementation = self.registry.implementation(call.name)
        supports_background = getattr(implementation, 'supports_background', False)
        background = bool(supports_background and arguments.get('run_in_background'))
        if supports_background and arguments.get('lifetime') == 'session':
            if not background:
                return ToolResult.fail('invalid_arguments',
                    'Session services require run_in_background=true.')
            if (self.permission_manager.execution_mode != 'full-access'
                    or getattr(self.backend, 'mode', None) != 'local-trusted'
                    or not hasattr(getattr(self.backend, 'observer', None), 'transfer_services')):
                return ToolResult.fail('CAPABILITY_UNSATISFIED',
                    'This provider cannot own session services. A supporting full-access session is required; no fallback was used.')
        if background and (self.jobs is None or not self.jobs.has_controls(self.registry)):
            return ToolResult.fail('background_unavailable',
                'This runtime has no owned command job tools. Run in the foreground.')
        input_model = getattr(implementation, 'input_model', None)
        if isinstance(input_model, type) and issubclass(input_model, SandboxInput):
            target = arguments.get('sandbox_permissions')
            target = 'full-access' if target == 'danger-full-access' else target
            current_mode = self.permission_manager.execution_mode
            if target is not None and target != current_mode:
                if (target not in {'read-only': ('workspace-write', 'full-access'),
                                   'workspace-write': ('full-access',)}.get(current_mode, ())
                        or not callable(getattr(self.backend, 'open_approved', None))
                        or not callable(getattr(self.backend, 'close_approved', None))):
                    return ToolResult.fail('permission_denied',
                        'This execution provider cannot widen the current sandbox to the requested mode.')
                wider_mode = target
                consequence = ('本次操作将使用宿主权限执行，不受工作区文件策略限制。' if target == 'full-access'
                               else '本次操作将允许写入已授权的工作区范围。')
                request = replace(request, sandbox_mode=target, risk=request.risk if request.hard_deny else 'high',
                    reason=(request.reason if request.hard_deny else
                            f'{consequence} 仅本次有效，会话默认模式不变。\n理由：{arguments["justification"]}'),
                    preview=json.dumps(arguments, ensure_ascii=False, indent=2),
                    arguments_hash=sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest())
            # Approval fields are control input, not part of a stored check or subprocess input.
            execution_call = replace(effective_call, arguments={key: value for key, value in arguments.items()
                if key not in {'sandbox_permissions', 'justification'}})
        if background:
            execution_call = replace(execution_call, arguments={key: value for key, value in execution_call.arguments.items()
                                                               if key != 'run_in_background'})
        return EffectPlan(call, execution_call, request, background, wider_mode)

    async def lookup(self, approved):
        effective_call, effect = approved.plan.call, approved.effect
        cache_key = self._cache_key(effective_call) if effect == 'read_only' else None
        if cache_key is not None and cache_key in self._read_cache:
            cached = replace(self._read_cache[cache_key], metadata={
                **self._read_cache[cache_key].metadata, 'cache_hit': True,
            })
            return cache_key, cached
        if effect != 'read_only':
            self._read_cache.clear()
            if self.tracker is not None:
                await self.tracker.ensure_baseline()
        return cache_key, None

    async def reserve(self, approved):
        call = approved.plan.call
        paths = self.registry.mutation_paths(call)
        lease = EffectLease(approved, paths=self._checkpoint_paths(call, approved.effect))
        if paths:
            coordinator = getattr(self.backend, 'file_mutations', None)
            if coordinator is None:
                coordinator = self.registry.file_mutations
            lease.release_resource = await coordinator.acquire(paths)
        return lease

    async def execute(self, lease):
        plan = lease.approved.plan
        effect = lease.approved.effect
        call, execution_call, wider_mode = plan.call, plan.execution, plan.mode
        implementation = self.registry.implementation(call.name)
        checkpoint_id, checkpoint_paths = lease.approved.checkpoint_id, lease.paths
        execution_backend, temporary_backend = self.backend, None
        try:
            if wider_mode is not None:
                temporary_backend = self.backend.open_approved(wider_mode)
                execution_backend = temporary_backend
            if self.tracker is not None and effect == 'workspace_write':
                await self.tracker.watch_paths_async(checkpoint_paths)
            if checkpoint_id is not None and checkpoint_paths:
                if self.checkpoint_store is None:
                    raise CheckpointError('Checkpoint store is unavailable.')
                if execution_backend is not None and hasattr(execution_backend, 'snapshot'):
                    observed = await execution_backend.snapshot(checkpoint_paths,
                        recursive=getattr(implementation, 'recursive_snapshot', False))
                    self.checkpoint_store.capture_observations(checkpoint_id, observed['files'],
                        host=True)
                    checkpoint_paths = tuple(observed['files'])
                else:
                    self.checkpoint_store.capture_before(checkpoint_id, checkpoint_paths)
            lease.paths = checkpoint_paths
            await lease.start()
            if execution_backend is not None:
                result = await execution_backend.execute(execution_call, self.registry)
            else:
                result = await self.registry.execute(call.name, execution_call.arguments)
            if checkpoint_id is not None and checkpoint_paths:
                if execution_backend is not None and hasattr(execution_backend, 'snapshot'):
                    observed = await execution_backend.snapshot(checkpoint_paths)
                    self.checkpoint_store.record_observations(checkpoint_id, observed['files'])
                else:
                    self.checkpoint_store.record_after(checkpoint_id, checkpoint_paths)
        finally:
            if temporary_backend is not None:
                lease.cleanup = await self.backend.close_approved(temporary_backend)
        cleanup = lease.cleanup
        if temporary_backend is not None:
            inner = result.metadata.get('cleanup')
            if isinstance(inner, dict) and inner.get('state') != 'clean':
                cleanup = {'state': 'unknown', 'command': inner, 'backend': cleanup}
            result = replace(result, metadata={**result.metadata, 'execution_mode': wider_mode,
                'sandbox_override': 'allow_once', 'cleanup': cleanup,
                **({'sandbox_covered': False} if wider_mode == 'full-access' else {})})
            if cleanup.get('state') != 'clean':
                result = ToolResult.fail('INDETERMINATE', 'Operation cleanup was not proven clean; inspect before retrying.',
                    content=result.content, metadata=result.metadata,
                    details={'cleanup': cleanup, 'original_error': asdict(result.error) if result.error else None})
        return result

    async def observe(self, lease, result):
        effect, checkpoint_paths = lease.approved.effect, lease.paths
        verification = self.registry.result_kind(lease.approved.plan.call.name) == 'verification'
        not_started = (result.error is not None
            and result.error.code in {'SANDBOX_UNAVAILABLE', 'HELPER_NOT_STARTED'}
            and result.error.details.get('command_started') is False)
        if (
            not not_started and effect == 'process'
            and not verification
            and self.tracker is not None
            and hasattr(self.tracker, 'mark_environment_change')
        ):
            self.tracker.mark_environment_change()
        change = (
            (
                await self.tracker.refresh_paths(checkpoint_paths)
                if effect == 'workspace_write' and hasattr(self.tracker, 'refresh_paths')
                else await self.tracker.refresh()
            )
            if self.tracker is not None and effect != 'read_only' and not not_started
            else None
        )
        if effect == 'process':
            metadata = dict(result.metadata)
            metadata['environment_epoch'] = self.state()[1]
            if change is not None:
                metadata['workspace_revision'] = change.revision
            result = replace(result, metadata=metadata)
        return Observation(result, change, not_started)

    def remember(self, cache_key, effective_call, result):
        if cache_key is not None and result.success:
            # Hooks and the read itself may have changed the target; only cache
            # if the same content fingerprint is still valid after execution.
            if self._cache_key(effective_call) == cache_key:
                if len(self._read_cache) >= 128:
                    self._read_cache.clear()
                self._read_cache[cache_key] = result

    def start_job(self, effective_call, run_job):
        from forge_core.runtime.turn_state import parent_turn
        arguments = effective_call.arguments
        if self.tracker is not None:
            self.tracker.mark_environment_change()
        identity = self.jobs.start(effective_call, run_job, owner=parent_turn.get())
        return self.jobs.accepted(identity, service=arguments.get('lifetime') == 'session')

    def state(self) -> tuple[int, int]:
        if self.tracker is None:
            return 0, 0
        return (
            self.tracker.revision,
            getattr(self.tracker, 'environment_epoch', 0),
        )

    def _checkpoint_paths(
        self,
        call: ToolCall,
        effect: str | None,
    ) -> tuple[str, ...]:
        if effect != 'workspace_write' or self.paths is None:
            return ()
        return self.paths(call)

    def _cache_key(self, call: ToolCall) -> str | None:
        # Only a local file read has a cheap, exact validity proof. Searches,
        # directory listings, commands, task state and MCP reads are not cached.
        if self.backend is not None and hasattr(self.backend, 'observer'):
            return None
        if self.tracker is None or not getattr(self.registry.implementation(call.name), 'cache_file_content', False):
            return None
        path = call.arguments.get('path')
        if not isinstance(path, str):
            return None
        from forge.coding.workspace import fingerprint_path
        from forge.tools.base import resolve_repository_path, ToolExecutionError
        try:
            resolved = resolve_repository_path(self.tracker.root, path)
            if not resolved.is_file():
                return None
            fingerprint = fingerprint_path(self.tracker.root, str(resolved))
        except (OSError, ValueError, ToolExecutionError):
            return None
        return json.dumps([call.name, call.arguments], sort_keys=True, ensure_ascii=False) + fingerprint


def default_tool_paths(call: ToolCall) -> tuple[str, ...]:
    '''Extract audit paths without deciding authorization.'''
    values: list[str] = []
    for key in ('path', 'cwd'):
        value = call.arguments.get(key)
        if isinstance(value, str) and value:
            values.append(value.replace('\\', '/'))
    return tuple(dict.fromkeys(values))
