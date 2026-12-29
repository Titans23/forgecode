'''Conversation compatibility entry point and session operations.'''

from __future__ import annotations

from forge_core.runtime.agent_loop import Conversation as _SharedConversation, optional_int as optional_int
from forge.observability.recorder import JournalRecorder
from functools import cache
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forge.context.compactor import CompactionConfig
from forge.context.manager import (
    CompactionReport,
    ContextManager,
    ContextStats,
)
from forge.hooks import HookEvent, HookManager
from forge.permissions.policy import PermissionManager
from forge.coding.intent_router import IntentRouter
from forge.runtime.state import (
    ModelClient,
    ModelResponseError as ModelResponseError,
    build_assistant_message as build_assistant_message,
    build_tool_result_message as build_tool_result_message,
    serialize_tool_result as serialize_tool_result,
    VerificationEvidence as VerificationEvidence,
)
from forge.coding.verification import verification_from_result as verification_from_result
from forge.runtime.turn_state import (
    TurnState,
)
from forge.runtime.executor import ToolExecutor
from forge.tools.base import ToolRegistry, ToolResult

if TYPE_CHECKING:
    from forge.coding.workspace import WorkspaceTracker
    from forge.coding.completion import TaskPolicy
    from forge.skills import SkillManager
    from forge.sessions.checkpoint import CheckpointStore
    from forge.mcp.manager import MCPClientManager
    from forge.sessions.store import SessionJournal, SessionStore
    from forge.tasks.state import ActiveTask


def __getattr__(name):
    # Preserve the historical import without loading a provider on SDK import.
    if name == 'AnthropicModelClient':
        from forge.runtime.model_client import AnthropicModelClient
        return AnthropicModelClient
    if name in {'mutation_target_paths', 'checkpoint_mutation_paths'}:
        from forge.tools import paths
        return getattr(paths, name)
    raise AttributeError(name)


@cache
def load_system_prompt() -> str:
    '''Load the packaged ForgeCode identity and behavior prompt.'''
    prompt_path = Path(__file__).resolve().parents[1] / 'prompts' / 'system.md'
    prompt = prompt_path.read_text(encoding='utf-8').strip()
    if not prompt:
        raise RuntimeError('ForgeCode system prompt is empty.')
    return prompt


def policy_for_session(session):
    if session.coding:
        from forge.coding.policy import CodingPolicy
        return CodingPolicy(session)
    from forge_core.runtime.policy import NeutralPolicy
    return NeutralPolicy(session.completion_checks)


class Conversation(_SharedConversation):
    '''Application features and interactive operations for the shared conversation.'''

    recorder_type = JournalRecorder

    def _accepts_images(self):
        from forge.runtime.capabilities import capabilities_for
        return capabilities_for(self.client).accepts_images

    def __init__(
        self,
        client: ModelClient | None = None,
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        registry: ToolRegistry | None = None,
        task_policy: TaskPolicy | None = None,
        context_config: CompactionConfig | None = None,
        context_root: Path | None = None,
        max_protocol_recoveries: int = 2,
        max_tool_protocol_recoveries: int = 6,
        max_output_continuations: int = 2,
        initial_messages: list[dict[str, Any]] | None = None,
        active_task: ActiveTask | None = None,
        session_journal: SessionJournal | None = None,
        checkpoint_store: CheckpointStore | None = None,
        session_store: SessionStore | None = None,
        hook_manager: HookManager | None = None,
        permission_manager: PermissionManager | None = None,
        mcp_manager: MCPClientManager | None = None,
        skill_manager: SkillManager | None = None,
        intent_router: IntentRouter | None = None,
        include_task_tools: bool = True,
        task_relation: str | None = None,
        tool_backend: Any | None = None,
        owns_tool_backend: bool = True,
        event_recorder: Any | None = None,
        turn_baseline_handler: Any | None = None,
        max_parallel_tools: int = 10,
        caller_deadline: float | None = None,
        coding: bool = True,
        features: frozenset[str] | None = None,
        turn_policy_factory=None,
        **legacy_options,
    ) -> None:
        if type(max_parallel_tools) is not int or max_parallel_tools < 1:
            raise ValueError('max_parallel_tools must be a positive integer')
        self.max_parallel_tools = max_parallel_tools
        self.caller_deadline = caller_deadline
        self.coding = coding
        from forge.agents import CODING_FEATURES, CORE_SYSTEM_PROMPT
        self.features = frozenset(CODING_FEATURES if features is None and coding else features or ())
        if tools is not None and registry is not None:
            raise ValueError('Pass tools or registry, not both.')
        if task_relation not in {None, 'new', 'active'}:
            raise ValueError('Explicit task_relation must be new or active.')
        self.task_relation = task_relation
        import warnings
        retired = {'repeated_tool_limit', 'stagnation_warning', 'stagnation_limit',
                   'change_exploration_limit', 'completion_decision_limit', 'mutation_recovery_limit'}
        unknown = legacy_options.keys() - retired
        if unknown:
            raise TypeError('Unexpected Conversation options: ' + ', '.join(sorted(unknown)))
        for name in legacy_options:
            warnings.warn(f'{name} is deprecated and ignored; remove it from the caller.',
                          DeprecationWarning, stacklevel=2)
        self.event_recorder = event_recorder
        self.owns_tool_backend = owns_tool_backend
        self.turn_baseline_handler = turn_baseline_handler
        if max_protocol_recoveries < 0:
            raise ValueError('max_protocol_recoveries must not be negative')
        if max_tool_protocol_recoveries < 1:
            raise ValueError(
                'max_tool_protocol_recoveries must be positive'
            )
        if max_output_continuations < 0:
            raise ValueError('max_output_continuations must not be negative')
        if client is None:
            from forge.runtime.factory import create_model_client
            client = create_model_client()
        self.client = client
        self.retired_model_clients = []
        self.role_model_clients = {}
        self.system_prompt = (
            system_prompt
            if system_prompt is not None
            else (load_system_prompt() if coding else CORE_SYSTEM_PROMPT)
        )
        self._init_history(initial_messages, session_journal, hook_manager)
        self._verification_history: list[VerificationEvidence] = []
        self.session_store = session_store
        self.checkpoint_store = checkpoint_store
        self.registry = registry
        tracker = (
            getattr(registry, 'workspace_tracker', None)
            if registry is not None
            else None
        )
        if task_policy is not None and tracker is None:
            raise ValueError(
                'task_policy requires a ToolRegistry with a '
                'WorkspaceTracker'
            )
        self.workspace_tracker: WorkspaceTracker | None = tracker
        resolved_context_root = (
            context_root
            if context_root is not None
            else tracker.root
            if tracker is not None
            else Path.cwd()
        )
        self.context_root = resolved_context_root
        self.task_manager = None
        if 'tasks' in self.features:
            from forge.tasks.manager import TaskManager
            self.task_manager = TaskManager(resolved_context_root)
            self.task_manager.restore(active_task)
        elif active_task is not None or task_policy is not None or intent_router is not None:
            raise ValueError('Stored tasks, routing and task policies require the tasks feature')
        self.permission_manager = permission_manager or PermissionManager(
            resolved_context_root,
            journal=session_journal,
        )
        self.mcp_manager = mcp_manager
        skill_tool = (
            registry.implementation('load_skill')
            if registry is not None
            else None
        )
        self.skill_manager = skill_manager or getattr(
            skill_tool,
            'manager',
            None,
        )
        self.intent_router = intent_router
        if self.mcp_manager is not None:
            self.mcp_manager.bind(
                self.permission_manager,
                session_journal,
            )
        self.working_state = None
        if self.coding:
            from forge.context.working import WorkingState
            self.working_state = WorkingState()
        self.command_jobs = None
        if registry is not None and registry.has_background_tools:
            from forge.runtime.jobs import CommandJobs
            self.command_jobs = CommandJobs(limit=max_parallel_tools, journal=session_journal,
                                            caller_deadline=caller_deadline)
            self.command_jobs.attach_controls(registry, resolved_context_root)
        if registry is not None and include_task_tools and self.task_manager is not None:
            from forge.tools.task import create_task_tools
            for task_tool in create_task_tools(
                resolved_context_root,
                self.task_manager,
            ):
                registry.register(task_tool)
        self.tools = registry.definitions if registry is not None else tools
        self.finish_protocol = registry is not None and registry.has_submission
        self.context = ContextManager(
            self.messages,
            resolved_context_root,
            context_config,
            repository_enabled='repository' in self.features,
        )
        if (
            registry is not None
            and registry.include_artifact_reader
            and 'read_context_artifact' not in registry.names
        ):
            from forge.tools.context import ReadContextArtifactTool
            registry.register(ReadContextArtifactTool(resolved_context_root, self.context))
        self.turn_state: TurnState | None = None
        # Task evidence outlives an individual TurnRunner. Recovery populates
        # this collection from durable observations, never from model summaries.
        if self.task_manager is not None:
            self.task_manager.evidence_provider = lambda: tuple(
                item for item in self.verification_history
                if item.task_id == (self.active_task.id if self.active_task else ''))
        path_resolver = None
        if registry is not None and coding:
            from forge.tools.paths import checkpoint_mutation_paths, mutation_target_paths
            if getattr(tool_backend, 'observer', None):
                def path_resolver(call):
                    return mutation_target_paths(call, maximum=None)
            else:
                def path_resolver(call):
                    return checkpoint_mutation_paths(resolved_context_root, call)
        self.tool_executor = (
            ToolExecutor(
                registry,
                self.permission_manager,
                workspace_tracker=self.workspace_tracker,
                hook_runner=self._emit_hook,
                session_journal=session_journal,
                checkpoint_store=checkpoint_store,
                path_resolver=path_resolver,
                hook_context_sink=self._queue_hook_context,
                backend=tool_backend,
                jobs=self.command_jobs,
            )
            if registry is not None
            else None
        )
        if task_policy is not None:
            from forge.coding.completion import CompletionGate
        self.completion_gate = (
            CompletionGate(tracker.root, task_policy)
            if tracker is not None and task_policy is not None
            else None
        )
        if tracker is not None:
            tracker.full_inventory = self.completion_gate is not None
        self.completion_checks = {}
        if turn_policy_factory is None:
            turn_policy_factory = policy_for_session
        self.turn_policy = turn_policy_factory(self)
        self.max_protocol_recoveries = max_protocol_recoveries
        self.max_tool_protocol_recoveries = max_tool_protocol_recoveries
        self.max_output_continuations = max_output_continuations
        self._last_repository_context = self._repository_context('')

    @property
    def active_task(self):
        return self.task_manager.active if self.task_manager is not None else None

    def _require_jobs_idle(self):
        if self.command_jobs is not None:
            self.command_jobs.require_idle()

    @property
    def verification_history(self):
        return self._verification_history

    @verification_history.setter
    def verification_history(self, value):
        self._verification_history[:] = value

    def _require_idle(self):
        if self._running:
            raise RuntimeError('Cancel the active turn before changing session history')

    async def select_model(self, alias):
        from forge.runtime.model_registry import select_model
        return await select_model(self, alias)

    async def select_sandbox(self, mode, *, persist=True):
        from forge.execution import select_session_mode
        return await select_session_mode(self, mode, persist=persist)

    async def select_permissions(self, name):
        from forge.permissions.presets import permission_preset
        from forge.execution import select_session_mode
        preset = permission_preset(name)
        await select_session_mode(self, preset.sandbox, approval=preset.approval)
        return self.permission_status()

    def create_role_client(self, role):
        from forge.runtime.model_registry import config_for_role
        return self.model_factory(config_for_role(self, role))

    def summary_model_client(self):
        if not getattr(getattr(self, 'agent_definition', None), 'role_models', {}).get('summary'):
            return self.client
        if 'summary' not in self.role_model_clients:
            self.role_model_clients['summary'] = self.create_role_client('summary')
        return self.role_model_clients['summary']

    def _repository_context(self, query: str) -> str:
        if not self.coding:
            return ''
        from forge.context.coding import repository_context
        return repository_context(self, query)

    def _tool_definitions(self) -> list[dict[str, Any]] | None:
        from forge.runtime.capabilities import capabilities_for
        accepts_images = capabilities_for(self.client).accepts_images
        if self.registry is not None:
            return self.registry.request_definitions(
                accepts_images=accepts_images, jobs=getattr(self, 'command_jobs', None))
        # Older direct clients supply schemas only, with no implementation metadata.
        if not accepts_images and self.tools:
            return [item for item in self.tools if item['name'] != 'view_image']
        return self.tools

    @property
    def capabilities(self) -> dict:
        from dataclasses import asdict
        from forge.runtime.capabilities import capabilities_for, delivery_repair_capability
        repair = (self.completion_gate.policy.delivery_repair_capability
                  if self.completion_gate else delivery_repair_capability())
        return {'model': asdict(capabilities_for(self.client)),
                'input': {'text': True, 'image': capabilities_for(self.client).accepts_images,
                          'model_modalities_verified': capabilities_for(self.client).model_input_modalities is not None},
                'delivery_repair': {**repair, 'supported': self.completion_gate is not None}}

    @property
    def context_stats(self) -> ContextStats:
        '''Return current committed conversation context statistics.'''
        return self.context.stats_for_request(
            system_prompt=self._system_prompt_with_task(),
            repository_context=self._last_repository_context,
            tools=self._tool_definitions(),
            context_window_tokens=getattr(
                self.client,
                'context_window',
                None,
            ),
            reserved_output_tokens=getattr(self.client, 'max_tokens', 0),
        )

    def _bind_turn(self):
        self.permission_manager.bind_session(self.session_journal, reset_rules=False)

    def _system_prompt_with_task(
        self,
        *,
        include_tool_availability: bool = True,
        include_state: bool = True,
    ) -> str:
        if not self.coding:
            return self.system_prompt
        from forge.context.coding import system_prompt
        return system_prompt(self, include_tool_availability=include_tool_availability, include_state=include_state)

    def _permission_filtered_tools(
        self,
        tools: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        '''Hide effectful tools from model requests while in Plan mode.'''
        if (
            tools is None
            or self.permission_manager.mode != 'plan'
            or self.registry is None
        ):
            return tools
        return [
            definition
            for definition in tools
            if self.registry.effect(str(definition.get('name', '')))
            == 'read_only'
            and self.registry.result_kind(definition['name']) != 'submission'
        ]

    def _permission_system_context(self) -> str:
        if self.coding:
            from forge.context.coding import permission_context
            return permission_context(self.permission_manager)
        mode = self.permission_manager.mode
        guidance = {
            'plan': 'Only inspect and analyze. Do not request tools with side effects.',
            'never': 'Approval prompts are disabled.',
        }.get(mode, 'Follow the approval decision for each tool request.')
        return (f'[ForgeCode Permission Mode]\nApproval policy: {mode}. {guidance} '
                'Explicit caller rules and task constraints still apply.')

    async def compact(self) -> CompactionReport:
        '''Manually summarize committed history for the /compact command.'''
        self._require_idle()
        if not self.messages:
            return CompactionReport(
                success=True,
                automatic=False,
                before_characters=0,
                after_characters=0,
                transcript_path=None,
                reason='conversation history is empty',
            )
        before_compact = await self._emit_hook(
            HookEvent(
                name='BeforeCompact',
                session_id=self._session_id(),
                payload={
                    'automatic': False,
                    'message_count': len(self.messages),
                },
            )
        )
        self._queue_hook_context(before_compact)
        if not before_compact.allowed:
            stats = self.context.stats
            return CompactionReport(
                success=False,
                automatic=False,
                before_characters=stats.estimated_characters,
                after_characters=stats.estimated_characters,
                transcript_path=None,
                reason=before_compact.reason,
            )
        report = await self.context.compact_history(
            self.messages,
            self.client,
            force=True,
            scope_hints=(
                self.active_task.scope_hints
                if self.active_task is not None
                else ()
            ),
            task_goal=(
                self.active_task.goal
                if self.active_task is not None
                else ''
            ),
        )
        if report is None:
            raise AssertionError('Forced compaction did not return a report.')
        if report.success and self.session_journal is not None:
            self.session_journal.record_context_compacted(self.messages)
        return report

    async def session_resume_with_hooks(self, identifier: str) -> str:
        self._require_idle()
        self._require_jobs_idle()
        state, _ = self._resume_target(identifier)
        previous_mode = self.permission_manager.execution_mode
        previous_journal = self.session_journal
        target_mode = state.sandbox_mode or getattr(self, 'default_sandbox_mode', previous_mode)
        await self.session_end(reason='resume')
        try:
            if target_mode != previous_mode and hasattr(self, 'session_options'):
                await self.select_sandbox(target_mode, persist=False)
            notice = self.session_resume(identifier)
        except BaseException:
            if self.session_journal is previous_journal and self.permission_manager.execution_mode != previous_mode:
                await self.select_sandbox(previous_mode, persist=False)
            raise
        if self.mcp_manager is not None:
            await self.mcp_manager.reset_session()
        await self.session_start(source='resume')
        return notice

    async def session_branch_with_hooks(
        self,
        name: str | None = None,
    ) -> str:
        self._require_idle()
        self._require_jobs_idle()
        await self.session_end(reason='branch')
        notice = self.session_branch(name)
        if self.mcp_manager is not None:
            await self.mcp_manager.reset_session()
        await self.session_start(source='branch')
        return notice

    async def session_clear_with_hooks(self) -> str:
        self._require_idle()
        self._require_jobs_idle()
        previous_mode, previous_journal = self.permission_manager.execution_mode, self.session_journal
        default_mode = getattr(self, 'default_sandbox_mode', self.permission_manager.execution_mode)
        await self.session_end(reason='clear')
        try:
            if default_mode != self.permission_manager.execution_mode and hasattr(self, 'session_options'):
                await self.select_sandbox(default_mode, persist=False)
            notice = self.session_clear()
        except BaseException:
            if self.session_journal is previous_journal and self.permission_manager.execution_mode != previous_mode:
                await self.select_sandbox(previous_mode, persist=False)
            raise
        if self.mcp_manager is not None:
            await self.mcp_manager.reset_session()
        await self.session_start(source='clear')
        return notice

    def remember(self, name: str, content: str) -> str:
        record = self.context.remember(name, content)
        return f'Remembered {record.name} in {record.path.as_posix()}'

    def memory_list(self) -> str:
        records = self.context.memory.list()
        if not records:
            return 'No repository memories.'
        return '\n'.join(
            f'- {record.name} [{record.memory_type}]: {record.description}'
            for record in records
        )

    def memory_show(self, name: str) -> str:
        record = self.context.memory.get(name)
        if record is None:
            return f'Memory not found: {name}'
        return (
            f'{record.name} [{record.memory_type}]\n'
            f'{record.description}\n\n{record.content}'
        )

    def memory_forget(self, name: str) -> str:
        removed = self.context.memory.forget(name)
        return f'Forgot {name}.' if removed else f'Memory not found: {name}'

    def memory_rebuild(self) -> str:
        path = self.context.memory.rebuild_index()
        return f'Rebuilt memory index: {path.as_posix()}'

    def memory_consolidate(self) -> str:
        removed = self.context.memory.consolidate()
        return f'Consolidated memory; removed {removed} duplicate(s).'

    def task_show(self) -> str:
        if self.task_manager is None:
            raise ValueError('The tasks feature is not enabled')
        return self.task_manager.describe()

    def task_history(self) -> str:
        if self.task_manager is None:
            raise ValueError('The tasks feature is not enabled')
        return self.task_manager.history()

    def task_resume(self, task_id: str) -> str:
        if self.task_manager is None:
            raise ValueError('The tasks feature is not enabled')
        task = self.task_manager.resume(task_id)
        return f'Resumed {task.id}: {task.goal}'

    def permission_status(self) -> str:
        from forge.permissions.presets import describe_permissions
        return describe_permissions(self.permission_manager)

    def permission_set_mode(self, mode: str) -> str:
        self._require_idle()
        resolved = self.permission_manager.set_mode(mode)
        if hasattr(self, 'session_options'):
            from dataclasses import replace
            self.session_options = replace(self.session_options, approval=resolved)
        return f'Permission mode set to {resolved}.'

    def mcp_status(self) -> str:
        if self.mcp_manager is None:
            return 'MCP Client Manager is unavailable.'
        return self.mcp_manager.status()

    def skill_list(self) -> str:
        if self.skill_manager is None:
            return 'ForgeCode skill discovery is unavailable.'
        self.skill_manager.refresh()
        return self.skill_manager.describe()

    def skill_show(self, name: str) -> str:
        if self.skill_manager is None:
            raise ValueError('ForgeCode skill discovery is unavailable.')
        self.skill_manager.refresh()
        return self.skill_manager.show(name)

    async def _close_jobs(self):
        if self.command_jobs is not None:
            await self.command_jobs.close()

    async def _close_extensions(self):
        if self.mcp_manager is not None:
            await self.mcp_manager.close()

    def _model_clients(self):
        return (self.client, getattr(self.intent_router, 'client', None),
                *self.retired_model_clients, *self.role_model_clients.values())

    async def _close_backend(self):
        if self.owns_tool_backend and self.tool_executor is not None and self.tool_executor.backend is not None:
            close = getattr(self.tool_executor.backend, 'close', None)
            if close is not None:
                return await close()
        return None

    def checkpoint_undo(self) -> str:
        if self.checkpoint_store is None:
            raise ValueError('File checkpoints are unavailable.')
        checkpoint_id = self.checkpoint_store.latest_restorable()
        if checkpoint_id is None:
            raise ValueError('No restorable file checkpoints.')
        return self.checkpoint_rewind(checkpoint_id, mode='code')

    def checkpoint_history(self) -> str:
        if self.checkpoint_store is None:
            return 'File checkpoints are unavailable.'
        checkpoints = self.checkpoint_store.list()
        if not checkpoints:
            return 'No file checkpoints.'
        return '\n'.join(f'- {item}' for item in checkpoints)

    def checkpoint_rewind(
        self,
        checkpoint_id: str | None = None,
        *,
        mode: str = 'both',
    ) -> str:
        self._require_idle()
        self._require_jobs_idle()
        if self.checkpoint_store is None:
            raise ValueError('File checkpoints are unavailable.')
        if mode not in {'code', 'conversation', 'both'}:
            raise ValueError(
                'Rewind mode must be code, conversation, or both.'
            )
        resolved_id = checkpoint_id
        if not resolved_id:
            checkpoints = self.checkpoint_store.list()
            if not checkpoints:
                raise ValueError('No file checkpoints.')
            resolved_id = checkpoints[0]
        restored: tuple[str, ...] = ()
        restored_messages: list[dict[str, Any]] | None = None
        restored_task: ActiveTask | None = None
        if mode in {'conversation', 'both'}:
            if self.session_store is None or self.session_journal is None:
                raise ValueError('Conversation checkpoints are unavailable.')
            restored_messages, restored_task = (
                self.session_store.checkpoint_state(
                    self.session_journal.session_id,
                    resolved_id,
                )
            )
        if mode in {'code', 'both'}:
            restored = self.checkpoint_store.restore(resolved_id)
            if self.workspace_tracker is not None:
                self.workspace_tracker.watch_paths(restored)
        if restored_messages is not None:
            self.verification_history.clear()
            self.messages[:] = restored_messages
            self._reset_history_context()
            if self.task_manager is not None:
                self.task_manager.restore(restored_task)
            self.session_journal.append(
                'conversation_rewound',
                {
                    'checkpoint_id': resolved_id,
                    'messages': restored_messages,
                    'task': self.session_journal.codec.encode(restored_task),
                },
            )
        return (
            f'Rewound {mode} to {resolved_id}; '
            f'restored {len(restored)} file(s).'
        )

    def session_status(self) -> str:
        if self.session_journal is None:
            return 'Session persistence is unavailable.'
        task = self.active_task
        checkpoint_count = (
            len(self.checkpoint_store.list())
            if self.checkpoint_store is not None
            else 0
        )
        task_id = task.id if task is not None else 'none'
        task_status = task.status if task is not None else 'none'
        return (
            f'id: {self.session_journal.session_id}\n'
            f'messages: {len(self.messages)}\n'
            f'checkpoints: {checkpoint_count}\n'
            f'task: {task_id}\n'
            f'task status: {task_status}'
        )

    def session_history(self) -> str:
        if self.session_store is None or self.session_journal is None:
            return 'Session persistence is unavailable.'
        if self.session_journal.deferred:
            return 'No conversation history yet.'
        return '\n'.join('- {}: {}{}'.format(item['sequence'], item['type'],
            ' — ' + item['summary'] if item['summary'] else '')
            for item in self.session_store.history(self.session_journal.session_id))

    def session_candidates(self) -> str:
        if self.session_store is None:
            return 'Session persistence is unavailable.'
        sessions = self.session_store.list()
        if not sessions:
            return 'No saved ForgeCode sessions for this project.'
        return '\n'.join('- {}{} [{}]'.format(item.session_id,
            ' (' + item.name + ')' if item.name else '', item.status) for item in sessions)

    def session_rename(self, name: str) -> str:
        if self.session_journal is None:
            raise ValueError('Session persistence is unavailable.')
        return f'Renamed session to {self.session_journal.rename(name)}.'

    def _resume_target(self, identifier: str):
        if self.session_store is None:
            raise ValueError('Session persistence is unavailable.')
        state, journal = self.session_store.open(identifier)
        if journal.read_only:
            raise ValueError('Legacy sessions are read-only; fork one before continuing.')
        if state.info.provider and state.info.provider != getattr(self.client, 'provider', '') and not (
                state.model_selection and hasattr(self, 'model_factory')):
            raise ValueError('This session uses a different provider; open it with its profile or fork it.')
        if not state.messages and state.active_task is None and not state.pending_inputs:
            raise ValueError(f'Session {state.info.session_id} has no resumable conversation history.')
        return state, journal

    def _reset_history_context(self) -> None:
        self.context.reset_history()
        self._last_repository_context = ''
        self.working_state = None
        if self.coding:
            from forge.context.working import WorkingState
            self.working_state = WorkingState()
        self._pending_hook_context.clear()

    def _bind_session(self, journal: SessionJournal) -> None:
        if self.command_jobs is not None:
            self.command_jobs.bind(journal)
        self.session_journal = journal
        self.permission_manager.bind_session(journal)
        if self.mcp_manager is not None:
            self.mcp_manager.bind(self.permission_manager, journal)
        if 'checkpoints' in self.features:
            from forge.sessions.checkpoint import CheckpointStore
            self.checkpoint_store = CheckpointStore.for_session(self.context_root, journal.path, journal.session_id)

    def session_resume(self, identifier: str) -> str:
        self._require_idle()
        self._require_jobs_idle()
        state, journal = self._resume_target(identifier)
        target_mode = state.sandbox_mode or getattr(self, 'default_sandbox_mode', self.permission_manager.execution_mode)
        if target_mode != self.permission_manager.execution_mode and hasattr(self, 'session_options'):
            raise ValueError('Use await session_resume_with_hooks() to restore a different sandbox mode')
        if self.session_journal is not None and state.info.session_id == self.session_journal.session_id:
            return f'Session {state.info.session_id} is already active.'
        client = router = None
        if hasattr(self, 'model_factory'):
            from forge.runtime.model_registry import restored_profile
            alias, selected = restored_profile(self, state)
            if selected != self.model_config:
                client = self.model_factory(selected)
                if any(client is previous for previous in self._model_clients() if previous is not None):
                    raise ValueError('Cannot reuse the active transport for a different session profile')
        try:
            if client is not None and self.intent_router is not None:
                router = self.model_factory(selected, max_tokens=600)
            if self.session_journal is not None:
                self.session_journal.record_stopped()
        except BaseException:
            # Synchronous history changes defer teardown to the owning session.
            self.retired_model_clients.extend(c for c in (client, router) if c is not None)
            raise
        if client is not None:
            self.retired_model_clients.append(self.client)
            self.client, self.model_config = client, selected
            if self.intent_router is not None:
                self.retired_model_clients.append(self.intent_router.client)
                self.intent_router.client = router
        self.messages[:] = list(state.messages)
        self._reset_history_context()
        self.inbox.restore(state.pending_inputs)
        self.verification_history[:] = state.verification_history
        if self.task_manager is not None:
            self.task_manager.restore(state.active_task)
        if hasattr(self, 'model_factory'):
            self.model_alias = alias
        elif state.info.model and hasattr(self.client, 'model'):
            # Legacy injected conversations without a factory keep their original interface.
            self.client.model = state.info.model
            router_client = getattr(self.intent_router, 'client', None)
            if router_client is not None and hasattr(router_client, 'model'):
                router_client.model = state.info.model
        self._bind_session(journal)
        self.permission_manager.mode = state.approval_policy or getattr(self, 'default_approval_policy', self.permission_manager.mode)
        if hasattr(self, 'session_options'):
            from dataclasses import replace
            self.session_options = replace(self.session_options, approval=self.permission_manager.mode)
        journal.record_resumed()
        warning = (
            f' Warning: {len(state.indeterminate_tools)} indeterminate '
            'tool execution(s) were not replayed.'
            if state.indeterminate_tools
            else ''
        )
        return f'Resumed {state.info.session_id}.{warning}'

    def session_branch(self, name: str | None = None) -> str:
        self._require_idle()
        self._require_jobs_idle()
        if self.session_store is None or self.session_journal is None:
            raise ValueError('Session persistence is unavailable.')
        if self.session_journal.deferred:
            raise ValueError('Start a conversation before creating a branch.')
        source = self.session_store.load(self.session_journal.session_id)
        model = str(getattr(self.client, 'model', source.info.model))
        journal = self.session_store.fork(
            source,
            messages=self.messages,
            task=self.active_task,
            model=model,
            name=name,
        )
        original_id = self.session_journal.session_id
        self.inbox.restore(())
        self._bind_session(journal)
        return (
            f'Branched session {original_id} -> {journal.session_id}.'
        )

    def session_clear(self) -> str:
        self._require_idle()
        self._require_jobs_idle()
        default_mode = getattr(self, 'default_sandbox_mode', self.permission_manager.execution_mode)
        if default_mode != self.permission_manager.execution_mode and hasattr(self, 'session_options'):
            raise ValueError('Use await session_clear_with_hooks() to restore the default sandbox mode')
        self.inbox.restore(())
        self.verification_history.clear()
        if self.session_store is None or self.session_journal is None:
            self.messages.clear()
            self._reset_history_context()
            if self.task_manager is not None:
                self.task_manager.restore(None)
            return 'Cleared conversation history.'
        previous_id = self.session_journal.session_id
        self.session_journal.record_stopped()
        model = str(getattr(self.client, 'model', ''))
        journal = self.session_store.create(
            model=model, provider=str(getattr(self.client, 'provider', '')),
            deferred=getattr(self, 'defer_new_sessions', False),
        )
        self._bind_session(journal)
        self.permission_manager.mode = getattr(self, 'default_approval_policy', self.permission_manager.mode)
        if hasattr(self, 'session_options'):
            from dataclasses import replace
            self.session_options = replace(self.session_options, approval=self.permission_manager.mode)
        if default_mode is not None:
            journal.append('permissions_changed', {'sandbox_mode': default_mode, 'approval_policy': self.permission_manager.mode})
        self.messages.clear()
        self._reset_history_context()
        if self.task_manager is not None:
            self.task_manager.restore(None)
        return (
            f'Cleared conversation. Previous session: {previous_id}; '
            f'new session: {journal.session_id}.'
        )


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


def verification_missing_dependency(result: ToolResult) -> bool:
    '''Detect verification failures caused by an unavailable dependency.'''
    rendered = ' '.join(
        part
        for part in (
            result.summary,
            str(result.content or ''),
            result.error.message if result.error is not None else '',
        )
        if part
    ).casefold()
    if 'is not recognized as an internal or external command' in rendered:
        return True
    if re.search(
        r'(?:command\s+not\s+found|not\s+found|no\s+such\s+file\s+or\s+directory|'
        r'executable\s+file\s+not\s+found)\b',
        rendered,
    ):
        return True
    if re.search(
        r'\b(?:modulenotfounderror|importerror):?\s*(?:no\s+module\s+named|'
        r'cannot\s+import)\b',
        rendered,
    ):
        return True
    if re.search(
        r'\b(?:cannot\s+open\s+shared\s+object\s+file|'
        r'could\s+not\s+find\s+\S+\s*\(missing:|'
        r'no\s+such\s+package)',
        rendered,
    ):
        return True
    return False


def is_tool_protocol_failure(result: ToolResult) -> bool:
    '''Return whether every failure came from the tool-call protocol.'''
    return (
        not result.success
        and result.error is not None
        and result.error.code in {
            'invalid_arguments',
            'unknown_tool',
            'tool_not_available_in_phase',
            'plan_already_created_this_turn',
            'protected_task_input_delete',
            'not_executed_after_workspace_write_failure',
            'finish_must_be_alone',
            'unsupported_shell_syntax',
            'file_already_exists',
            'placeholder_write_denied',
            'whole_file_correction_too_small',
            'directory_intent_mismatch',
            'invalid_json_content',
            'parent_is_file',
            'invalid_pattern',
            'patch_contains_read_line_numbers',
            'patch_empty_hunk',
            'patch_missing_hunk',
            'patch_no_changes',
            'verification_read_budget_exhausted',
            'text_no_change',
            'git_diff_path_is_directory',
        }
    )
