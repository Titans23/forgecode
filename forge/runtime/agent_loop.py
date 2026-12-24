'''Conversation compatibility entry point and session operations.'''

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing, nullcontext
from functools import cache
import asyncio
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forge.context.compactor import CompactionConfig
from forge.context.manager import (
    CompactionReport,
    ContextManager,
    ContextStats,
)
from forge.messages import UserInput
from forge.hooks import HookEvent, HookManager, HookOutcome
from forge.permissions.policy import PermissionManager
from forge.runtime.router import IntentRouter
from forge.runtime.state import (
    ModelClient,
    ModelResponseError as ModelResponseError,
    build_assistant_message as build_assistant_message,
    build_tool_result_message as build_tool_result_message,
    serialize_tool_result as serialize_tool_result,
    ConversationEvent,
    ToolExecutionCompleted,
    ToolExecutionStarted,
    TurnCompleted,
    ToolCall,
    VerificationEvidence as VerificationEvidence,
)
from forge.runtime.verification import verification_from_result as verification_from_result
from forge.runtime.turn_state import (
    TurnState,
    execution_status_for_result,
)
from forge.runtime.executor import ToolExecutor
from forge.tools.base import ToolRegistry, ToolResult

if TYPE_CHECKING:
    from forge.runtime.workspace import WorkspaceTracker
    from forge.runtime.completion import TaskPolicy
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
    raise AttributeError(name)


@cache
def load_system_prompt() -> str:
    '''Load the packaged ForgeCode identity and behavior prompt.'''
    prompt_path = Path(__file__).resolve().parents[1] / 'prompts' / 'system.md'
    prompt = prompt_path.read_text(encoding='utf-8').strip()
    if not prompt:
        raise RuntimeError('ForgeCode system prompt is empty.')
    return prompt


class Conversation:
    '''Keep model-visible message history for an interactive session.'''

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
        self._close_task = None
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
        from forge.sessions.inbox import SessionInbox
        self._messages = [dict(message) for message in (initial_messages or ())]
        self._verification_history: list[VerificationEvidence] = []
        self.session_journal = session_journal
        self.session_store = session_store
        self.checkpoint_store = checkpoint_store
        self.inbox = SessionInbox(lambda: self.session_journal)
        self._running = False
        self.hook_manager = hook_manager
        self._hooks_started = False
        self._pending_hook_context: list[str] = []
        self._persisted_event_keys: set[tuple[str, str]] = set()
        self._persisted_turn_events: set[str] = set()
        self._kernel_owns_events = False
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
        if registry is not None and getattr(registry.implementation('run_command'), 'supports_background', False):
            from forge.runtime.jobs import CommandJobs
            self.command_jobs = CommandJobs(limit=max_parallel_tools, journal=session_journal,
                                            caller_deadline=caller_deadline)
            from forge.tools.jobs import JobOutputTool, JobKillTool
            for tool in (JobOutputTool(resolved_context_root, self.command_jobs), JobKillTool(resolved_context_root, self.command_jobs)):
                if tool.name not in registry.names:
                    registry.register(tool)
        if registry is not None and include_task_tools and self.task_manager is not None:
            from forge.tools.task import create_task_tools
            for task_tool in create_task_tools(
                resolved_context_root,
                self.task_manager,
            ):
                registry.register(task_tool)
        self.tools = registry.definitions if registry is not None else tools
        self.finish_protocol = (
            registry is not None and 'finish_task' in registry.names
        )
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
        self.tool_executor = (
            ToolExecutor(
                registry,
                self.permission_manager,
                workspace_tracker=self.workspace_tracker,
                hook_runner=self._emit_hook,
                session_journal=session_journal,
                checkpoint_store=checkpoint_store,
                path_resolver=(
                    lambda call: checkpoint_mutation_paths(
                        resolved_context_root,
                        call,
                    )
                ) if not getattr(tool_backend, 'observer', None) else lambda call: mutation_target_paths(call, maximum=None),
                hook_context_sink=self._queue_hook_context,
                backend=tool_backend,
                jobs=self.command_jobs,
            )
            if registry is not None
            else None
        )
        if task_policy is not None:
            from forge.runtime.completion import CompletionGate
        self.completion_gate = (
            CompletionGate(tracker.root, task_policy)
            if tracker is not None and task_policy is not None
            else None
        )
        if tracker is not None:
            tracker.full_inventory = self.completion_gate is not None
        self.completion_checks = {}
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

    # Context and evidence consumers retain these lists across turn commits
    # and session switches, including assignments through the public API.
    @property
    def messages(self):
        return self._messages

    @messages.setter
    def messages(self, value):
        self._messages[:] = value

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
        from forge.runtime.model_registry import config_for_alias
        alias = self.agent_definition.role_models.get(role)
        config = config_for_alias(self, alias)[0] if alias else self.model_config
        return self.model_factory(config)

    def summary_model_client(self):
        if not getattr(getattr(self, 'agent_definition', None), 'role_models', {}).get('summary'):
            return self.client
        if 'summary' not in self.role_model_clients:
            self.role_model_clients['summary'] = self.create_role_client('summary')
        return self.role_model_clients['summary']

    async def run_child(self, prompt, definition, *, role='worker'):
        """A foreground child shares the active turn usage accounting and cannot add capabilities."""
        from dataclasses import replace
        from forge.api import HarnessSession
        from forge.runtime.turn_state import parent_turn
        from forge.runtime.model_registry import config_for_alias
        if not self._running or self.turn_state is None:
            raise RuntimeError('Managed children require an active parent turn')
        if self.agent_definition.base == 'core' and definition.base != 'core':
            raise ValueError('A core parent cannot grant coding capabilities')
        if definition.base == 'coding' and definition.sandbox_provider != self.agent_definition.sandbox_provider:
            raise ValueError('Child sandbox provider must be inherited from the parent')
        parent_plugins = {p.source: p for p in self.agent_definition.plugins}
        if any(parent_plugins.get(p.source) != p for p in definition.plugins):
            raise ValueError('Child plugins must be inherited from the parent')
        if self.agent_definition.tools is not None and (definition.tools is None or
                not set(definition.tools).issubset(self.agent_definition.tools)):
            raise ValueError('Child tools must be a subset of the parent tools')
        alias = self.agent_definition.role_models.get(role)
        config = config_for_alias(self, alias)[0] if alias else self.model_config
        options = replace(self.session_options, agent=replace(definition, role_models={}), config=config,
                          approval=self.permission_manager.mode, sandbox=self.permission_manager.execution_mode)
        if definition.base == 'core':
            options = replace(options, root=None, read_roots=(), write_roots=None)
        token = parent_turn.set(self.turn_state)
        try:
            child = await HarnessSession.open(options, approval_handler=self.permission_manager.approval_handler,
                                             model_client_factory=self.model_factory)
            try:
                child_permissions = child.conversation.permission_manager
                for scope in ('user_rules', 'project_rules', 'session_rules'):
                    setattr(child_permissions, scope, list(getattr(self.permission_manager, scope)))
                self.session_journal.append('child_session_started', {'session_id': child.session_id, 'role': role})
                result = await child.run(prompt)
            finally:
                cleanup = await child.close()
                if definition.base == 'coding' and self.workspace_tracker is not None:
                    self.workspace_tracker.mark_environment_change()
                    await self.workspace_tracker.refresh()
            if cleanup and cleanup.get('state') != 'clean':
                self.session_journal.append('child_cleanup_unknown', {'session_id': child.session_id, 'cleanup': cleanup})
                raise RuntimeError('Child cleanup is unconfirmed')
            self.session_journal.append('child_session_finished', {'session_id': child.session_id, 'status': result.status})
            return result
        finally:
            parent_turn.reset(token)

    def _repository_context(self, query: str) -> str:
        if not self.coding:
            return ''
        parts = [self.context.repository.system_suffix(query) if self.context.repository is not None else '']
        if self.skill_manager is not None:
            self.skill_manager.refresh()
            parts.append(self.skill_manager.system_suffix(query))
        return '\n\n'.join(part for part in parts if part)

    def _tool_definitions(self) -> list[dict[str, Any]] | None:
        definitions = self.registry.definitions if self.registry is not None else self.tools
        from forge.runtime.capabilities import capabilities_for
        if not capabilities_for(self.client).accepts_images and definitions:
            definitions = [item for item in definitions if item['name'] != 'view_image']
        if (self.registry and definitions and 'run_command' in self.registry.names
                and not {'job_output', 'job_kill'}.issubset(self.registry.names)):
            # The executor requires both controls before admitting background work.
            from forge.tools.shell import DEFAULT_COMMAND_TIMEOUT, RunCommandTool
            for index, item in enumerate(definitions):
                if item['name'] == 'run_command' and isinstance(self.registry.implementation('run_command'), RunCommandTool):
                    schema = item['input_schema']
                    props = {key: value for key, value in schema['properties'].items()
                             if key not in {'run_in_background', 'lifetime'}}
                    props['timeout_seconds'] = {'type': 'number', 'exclusiveMinimum': 0,
                        'default': props['timeout_seconds'].get('default', DEFAULT_COMMAND_TIMEOUT),
                        'description': 'Maximum command lifetime in seconds.'}
                    definitions[index] = {**item, 'input_schema': {**schema, 'properties': props}}
        return definitions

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

    def queue_input(self, prompt: UserInput, *, follow_up=False) -> str:
        from forge.messages import normalize_input
        from forge.runtime.capabilities import capabilities_for
        if self._close_task is not None:
            raise RuntimeError('Conversation is closed')
        prompt = normalize_input(prompt)
        if isinstance(prompt, list) and any(block['type'] == 'image' for block in prompt):
            if not capabilities_for(self.client).accepts_images:
                raise ValueError('Configured model adapter does not support image input')
        return self.inbox.queue(prompt, follow_up=follow_up)

    async def stream(self, prompt: UserInput, *, input_id=None) -> AsyncIterator[ConversationEvent]:
        '''Compatibility entry point delegated to the turn runner.'''
        from forge.messages import normalize_input
        from forge.runtime.capabilities import capabilities_for
        prompt = normalize_input(prompt)
        if self._running or self._close_task is not None:
            raise RuntimeError('Conversation is closed or already running a turn')
        if input_id is not None and not any(item['id'] == input_id and item['content'] == prompt
                                           for item in self.inbox.pending):
            raise ValueError('Queued input is missing or differs from the submitted content')
        if isinstance(prompt, list) and any(block['type'] == 'image' for block in prompt):
            if not capabilities_for(self.client).accepts_images:
                raise ValueError('Configured model adapter does not support image input')
        from forge.runtime.runner import TurnRunner
        runner = TurnRunner(self)
        ownership = nullcontext()
        if self.coding and self.registry is not None:
            from forge.sessions.workspace_lock import workspace_execution
            ownership = workspace_execution(self.context_root)
        from forge.observability.events import current
        from forge.observability.recorder import JournalRecorder
        inherited=current()
        recorder=(JournalRecorder(self.session_journal,scope=getattr(self.session_journal,'observation_scope',None),
                  scope_sink=getattr(self.session_journal,'observation_scope_sink',None)) if self.session_journal else inherited)
        with ownership, recorder.turn(nested=self.session_journal is None) if recorder else nullcontext():
            self._running = True
            try:
                if self.turn_baseline_handler is not None:
                    baseline = self.turn_baseline_handler()
                    if baseline is not None:
                        await baseline
                async with aclosing(runner.run(prompt, input_id=input_id)) as stream:
                    async for event in stream:
                        if self.event_recorder is not None:
                            self.event_recorder.record(event)
                        yield event
            finally:
                self._running = False

    def record_model_request(self, kind: str, attributes: dict[str, Any]) -> None:
        if self.session_journal is not None:
            self.session_journal.append(kind, attributes)
        if self.event_recorder is not None:
            self.event_recorder.record_request(kind, attributes)
        from forge.observability.events import current
        recorder=current()
        if recorder:
            recorder.record_request(kind,attributes)

    def _system_prompt_with_task(
        self,
        *,
        include_tool_availability: bool = True,
        include_state: bool = True,
    ) -> str:
        if not self.coding:
            return self.system_prompt
        parts = [self.system_prompt]
        git_available = (
            self.workspace_tracker is None
            or getattr(self.workspace_tracker, 'git_available', True)
        )
        verification_hint = (
            'a native build, test, lint, type, syntax, or git diff --check '
            'command'
            if git_available
            else 'a build, test, lint, type, syntax, or task-specific check '
            '(Git is unavailable in this environment)'
        )
        if self.workspace_tracker is not None and getattr(self.workspace_tracker, 'baseline_pending', False):
            verification_hint = 'a build, test, lint, type, syntax, or task-specific check (Git availability has not been checked yet)'
        if not include_state:
            verification_hint = 'a build, test, lint, type, syntax, or task-specific check; use Git only when available'
        if os.name == 'nt':
            parts.append(
                '[Runtime Environment]\n'
                '- platform: Windows\n'
                '- process shell for command strings: cmd.exe\n'
                '- use native Windows command syntax; cmd.exe does not support POSIX heredocs\n'
                f'- verification: use {verification_hint}'
            )
        else:
            parts.append(
                '[Runtime Environment]\n'
                '- platform: POSIX\n'
                '- process shell for command strings: /bin/sh (POSIX, not necessarily Bash); '
                'invoke bash explicitly for Bash-only syntax\n'
                '- repository inspection: prefer dedicated repository tools\n'
                f'- verification: use {verification_hint}'
            )
        if include_state:
            parts.extend(filter(None, (
                self.task_manager.system_suffix() if self.task_manager is not None else '',
                self.working_state.system_suffix() if self.working_state is not None else '',
            )))
        if self._tool_definitions() and include_tool_availability:
            parts.append(
                '[Runtime Tool Availability]\n'
                'The tools included with this model request are currently '
                'available. Decide from the user goal whether to answer, '
                'inspect, modify, or verify. If earlier conversation text '
                'claimed tools were unavailable, that claim is stale for '
                'this request. Use tools directly whenever your chosen '
                'approach requires repository actions.'
            )
        return '\n\n'.join(parts)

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
            and str(definition.get('name', '')) != 'finish_task'
        ]

    def _permission_system_context(self) -> str:
        mode = self.permission_manager.mode
        if mode == 'plan':
            switch = 'workspace-write' if self.permission_manager.execution_mode is not None else 'supervised'
            return (
                '[ForgeCode Permission Mode]\n'
                'Current mode: plan. You may inspect and analyze the '
                'repository, but you must not request file-writing, patching, '
                'command-execution, verification, deletion, installation, or '
                'other effectful tools. Those tools are intentionally absent. '
                'When the user asks for a change, provide the plan or analysis '
                'they requested and clearly tell them to switch with '
                f'`/permission {switch}` before asking '
                'you to implement it.'
            )
        return (
            '[ForgeCode Permission Mode]\n'
            f'Approval policy: {mode}. Sandbox mode: {self.permission_manager.execution_mode or "unconfigured"}. '
            'Ordinary file and command access follows the sandbox policy. '
            + ('Approval prompts are disabled; do not request sandbox_permissions. '
               if mode == 'never' else
               'After a real sandbox denial, request the narrowest wider mode with sandbox_permissions and justification; '
               'approval applies to that operation only. Missing or rejected approval is final. ')
            + 'Explicit caller rules and task constraints still apply.'
        )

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

    async def session_start(self, *, source: str = 'new') -> None:
        '''Emit SessionStart at most once for the active session.'''
        if self.session_journal is not None and self.session_journal.deferred:
            return
        if self._hooks_started:
            return
        self._hooks_started = True
        outcome = await self._emit_hook(
            HookEvent(
                name='SessionStart',
                session_id=self._session_id(),
                payload={'source': source},
            )
        )
        self._queue_hook_context(outcome)

    async def session_end(self, *, reason: str = 'exit') -> None:
        '''Emit SessionEnd once before the current session is closed.'''
        if not self._hooks_started:
            return
        await self._emit_hook(
            HookEvent(
                name='SessionEnd',
                session_id=self._session_id(),
                payload={'reason': reason},
            )
        )
        self._hooks_started = False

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

    async def _emit_hook(self, event: HookEvent) -> HookOutcome:
        if self.hook_manager is None:
            return HookOutcome(arguments=event.arguments)
        outcome = await self.hook_manager.emit(event)
        journal = self.session_journal
        if journal is not None:
            for execution in outcome.executions:
                journal.record_hook_execution(
                    execution.as_dict(),
                    tool_name=event.tool_name,
                    tool_call_id=event.tool_call_id,
                    paths=event.paths,
                )
        return outcome

    def _queue_hook_context(self, outcome: HookOutcome) -> None:
        self._pending_hook_context.extend(outcome.additional_context)

    def _session_id(self) -> str | None:
        return (
            self.session_journal.session_id
            if self.session_journal is not None
            else None
        )

    def record_session_event(self, event: ConversationEvent) -> None:
        '''Persist runtime boundaries needed for safe session recovery.'''
        journal = self.session_journal
        if journal is None:
            return
        if self._kernel_owns_events and isinstance(event, (ToolExecutionStarted, ToolExecutionCompleted)):
            return  # ToolExecutor owns the durable lifecycle, even without a consumer.
        if isinstance(event, ToolExecutionStarted):
            call = event.tool_call
            key = ('started', call.id)
            if key in self._persisted_event_keys:
                return
            self._persisted_event_keys.add(key)
            journal.record_tool_started(
                call.id,
                call.name,
                (
                    self.registry.audit_arguments(call.name, call.arguments)
                    if self.registry is not None
                    else call.arguments
                ),
                provenance=(
                    self.registry.provenance(call.name)
                    if self.registry is not None
                    else None
                ),
            )
        elif isinstance(event, ToolExecutionCompleted):
            call = event.tool_call
            key = ('completed', call.id)
            if key in self._persisted_event_keys:
                return
            self._persisted_event_keys.add(key)
            journal.record_tool_completed(
                call.id,
                call.name,
                event.result.success,
                provenance=(
                    {
                        key: event.result.metadata[key]
                        for key in ('source', 'server', 'remote_tool')
                        if key in event.result.metadata
                    }
                    or (
                        self.registry.provenance(call.name)
                        if self.registry is not None
                        else {}
                    )
                ),
                status=execution_status_for_result(event.result),
                error_code=(
                    event.result.error.code
                    if event.result.error is not None
                    else None
                ),
                workspace_revision=optional_int(
                    event.result.metadata.get('workspace_revision')
                ),
                environment_epoch=optional_int(
                    event.result.metadata.get('environment_epoch')
                ),
            )
        elif isinstance(event, TurnCompleted):
            event_key = event.event_id
            if event_key in self._persisted_turn_events:
                return
            self._persisted_turn_events.add(event_key)
            journal.record_turn_completed(
                self.messages,
                self.active_task,
                event.result,
            )

    def record_session_error(self, error: Exception) -> None:
        if self.session_journal is not None:
            self.session_journal.record_error(error)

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

    async def runtime_close(self, *, reason: str = 'exit') -> dict | None:
        """Drain the owned resources once; children only close their own clients."""
        import asyncio
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_runtime(reason=reason))
        return await asyncio.shield(self._close_task)

    async def _close_runtime(self, *, reason: str) -> dict | None:
        cleanup = None
        plugin_cleanup = None
        failures = []
        model_cleanup_error = None
        try:
            if self.command_jobs is not None:
                await self.command_jobs.close()
        except (Exception, asyncio.CancelledError) as error:
            failures.append(type(error).__name__)
        try:
            await self.session_end(reason=reason)
        except (Exception, asyncio.CancelledError) as error:
            failures.append(type(error).__name__)
        try:
            if self.mcp_manager is not None:
                await self.mcp_manager.close()
        except (Exception, asyncio.CancelledError) as error:
            failures.append(type(error).__name__)
        finally:
            try:
                seen = set()
                for client in (self.client, getattr(self.intent_router, 'client', None),
                               *self.retired_model_clients, *self.role_model_clients.values()):
                    if client is not None and id(client) not in seen:
                        seen.add(id(client))
                        close = getattr(client, 'aclose', None)
                        if close is not None:
                            try:
                                await close()
                            except (Exception, asyncio.CancelledError) as error:
                                failures.append(type(error).__name__)
                                model_cleanup_error = model_cleanup_error or type(error).__name__
            finally:
                try:
                    if self.owns_tool_backend and self.tool_executor is not None and self.tool_executor.backend is not None:
                        close_backend = getattr(self.tool_executor.backend, 'close', None)
                        if close_backend is not None:
                            cleanup = await close_backend()
                finally:
                    host = getattr(self, 'plugin_host', None)
                    if host is not None:
                        plugin_cleanup = await host.close()
        if failures or plugin_cleanup and plugin_cleanup['state'] != 'clean':
            return {'state': 'unknown', 'plugins': plugin_cleanup, 'backend': cleanup,
                    'client_errors': failures, 'model_cleanup_error': model_cleanup_error}
        return cleanup or plugin_cleanup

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
                    'task': (
                        restored_task.as_dict()
                        if restored_task is not None
                        else None
                    ),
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
        selected = client = None
        if state.model_selection and hasattr(self, 'model_factory'):
            from forge.runtime.model_registry import ModelSelection
            selected = ModelSelection(**state.model_selection['selection']).resolve(self.model_environment, self.default_model_config)
            client = self.model_factory(selected)
        if self.session_journal is not None:
            try:
                self.session_journal.record_stopped()
            except BaseException:
                if client is not None:
                    self.retired_model_clients.append(client)
                raise
        if client is not None:
            self.retired_model_clients.append(self.client)
            self.client, self.model_config = client, selected
            self.model_alias = state.model_selection['alias']
            if self.intent_router is not None:
                self.retired_model_clients.append(self.intent_router.client)
                self.intent_router.client = client
        self.messages[:] = list(state.messages)
        self._reset_history_context()
        self.inbox.restore(state.pending_inputs)
        self.verification_history[:] = state.verification_history
        if self.task_manager is not None:
            self.task_manager.restore(state.active_task)
        if state.info.model and hasattr(self.client, 'model'):
            self.client.model = state.info.model
            if hasattr(self, 'model_config'):
                from dataclasses import replace
                self.model_config = replace(self.model_config, model_id=state.info.model)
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


def optional_int(value: object) -> int | None:
    '''Parse optional numeric execution metadata without trusting its shape.'''
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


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


from forge.tools.paths import mutation_target_paths, checkpoint_mutation_paths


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
