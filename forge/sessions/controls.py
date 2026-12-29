"""Interactive session changes, history restoration and checkpoint operations."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
from typing import TYPE_CHECKING, Any

from forge.config import ConfigurationError, config_for_alias

if TYPE_CHECKING:
    from forge.sessions.store import SessionJournal
    from forge.tasks.state import ActiveTask


class SessionControls:
    """Operations on the host conversation outside the shared turn loop."""

    async def select_model(self, alias):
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
            from forge.config import restored_profile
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


def portable_history(messages):
    """Project completed tool history as visible text, retaining all image blocks.

    Foreign provider signatures are not portable. The original structured history
    remains in the Journal; this projection is explicitly recorded on selection.
    """
    result = []
    for message in messages:
        content = message.get('content', '')
        if isinstance(content, str):
            result.append({'role': message['role'], 'content': content})
            continue
        blocks = []
        for block in content:
            if block['type'] in {'text', 'image'}:
                blocks.append(deepcopy(block))
            elif block['type'] == 'tool_use':
                blocks.append({'type': 'text', 'text': '[Earlier tool call] ' + json.dumps(block, ensure_ascii=False)})
            elif block['type'] == 'tool_result':
                value = block.get('content', '')
                blocks.append({'type': 'text', 'text': '[Earlier tool result ' + block['tool_use_id'] + '] '})
                blocks.extend(deepcopy(value) if isinstance(value, list) else [{'type': 'text', 'text': value}])
            else:
                raise ValueError(f'Cannot port historical message block: {block["type"]}')
        result.append({'role': message['role'], 'content': blocks})
    return result


async def select_model(conversation, alias):
    conversation._require_idle()
    conversation._require_jobs_idle()
    if conversation._close_task is not None:
        raise RuntimeError('Session is closing')
    config, selection = config_for_alias(conversation, alias)
    if config == conversation.model_config and alias == conversation.model_alias:
        return {'alias': alias, 'provider': config.provider, 'model': config.model_id, 'changed': False}
    from forge_core.runtime.startup import ModelStartup
    previous_clients = {id(c) for c in conversation._model_clients() if c is not None}
    pending = ModelStartup(conversation.model_factory)
    client = pending.create(config)
    router_client = None
    try:
        if id(client) in previous_clients and config != conversation.model_config:
            raise ConfigurationError('A different model needs a separate transport')
        if conversation.intent_router is not None:
            router_client = pending.create(config, max_tokens=600)
            if id(router_client) in previous_clients and config != conversation.model_config:
                raise ConfigurationError('A different router model needs a separate transport')
        from forge.runtime.capabilities import capabilities_for
        from forge.context.manager import context_stats, request_output_tokens
        history = portable_history(conversation.messages)
        has_images = any(isinstance(m['content'], list) and any(p['type'] == 'image' for p in m['content']) for m in history)
        if has_images and (not capabilities_for(client).accepts_images or not config.input_modalities or
                           'image' not in config.input_modalities):
            raise ValueError('Target must explicitly declare image input support for this history')
        stats = context_stats(history, system_prompt=conversation.system_prompt,
            tools=conversation._tool_definitions(), context_window_tokens=config.context_window,
            reserved_output_tokens=config.max_tokens)
        if config.context_window is not None:
            conversation.context.config.pressure_threshold(config.context_window)
        if request_output_tokens(stats) <= 0:
            raise ValueError('Target context window is too small; compact explicitly or open a new session')
        public = {**(asdict(selection) if selection else {}), 'provider': config.provider, 'model': config.model_id,
            'base_url': config.base_url, 'context_window': config.context_window, 'max_tokens': config.max_tokens,
            'reasoning_effort': config.reasoning_effort, 'chat_token_field': config.chat_token_field,
            'input_modalities': config.input_modalities}
        if conversation.session_journal:
            conversation.session_journal.append('model_selected', {'alias': alias, 'selection': public, 'messages': history})
    except BaseException as error:
        pending.clients[:] = [c for c in pending.clients if id(c) not in previous_clients]
        failures = await pending.close()
        if failures:
            error.cleanup_report = {'state': 'unknown', 'client_close_errors': failures}
        raise
    pending.release()
    previous = conversation.client
    conversation.client, conversation.model_config = client, config
    conversation.messages[:] = history
    conversation.model_alias = alias
    conversation.retired_model_clients.append(previous)
    # Retired transports stay owned until session close; no requests use them.
    if conversation.intent_router is not None:
        prior_router = conversation.intent_router.client
        if prior_router is not previous:
            conversation.retired_model_clients.append(prior_router)
        conversation.intent_router.client = router_client
    return {'alias': alias, 'provider': config.provider, 'model': config.model_id, 'changed': True}
