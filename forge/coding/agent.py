'''Host conversation, coding policy selection and resource ownership.'''

from __future__ import annotations

from forge_core.runtime.agent_loop import Conversation as _SharedConversation
from forge.observability.recorder import JournalRecorder
from functools import cache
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
from forge_core.models.client import ModelClient
from forge_core.events.conversation import VerificationEvidence
from forge_core.runtime.turn_state import TurnState
from forge.sessions.controls import SessionControls
from forge.runtime.executor import ToolExecutor
from forge.tools.base import ToolRegistry

if TYPE_CHECKING:
    from forge.coding.workspace import WorkspaceTracker
    from forge.coding.completion import TaskPolicy
    from forge.skills import SkillManager
    from forge.sessions.checkpoint import CheckpointStore
    from forge.mcp.manager import MCPClientManager
    from forge.sessions.store import SessionJournal, SessionStore
    from forge.tasks.state import ActiveTask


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


class Conversation(SessionControls, _SharedConversation):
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

    def create_role_client(self, role):
        from forge.runtime.factory import config_for_role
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
