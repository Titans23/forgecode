"""Small programmatic entry shared by terminal, SDK and evaluation consumers.

The Journal and Conversation remain the facts for a session and active turn.
Profiles select entry behavior; file and process permissions are an independent explicit input.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from forge_core.models import ModelStrategy
from forge_core.api import HarnessSession as _CoreSession
from forge_core.events import event_dict as event_dict, TurnCompleted as TurnCompleted
from forge.config import ForgeConfig, ModelSelection as ModelSelection, model_catalog, model_environment, session_credentials
from forge.agents import AgentDefinition
from forge_core.messages import UserInput as UserInput
from forge.permissions.policy import PermissionManager
from forge.runtime.dependencies import RuntimeBindings
from forge_core.runtime.startup import ModelStartup
from forge.runtime.factory import ProviderRegistry, create_runtime, initial_model
from forge_core.events.conversation import TurnResult as TurnResult
from forge.sessions.trajectory import TrajectoryRecorder, sanitize as sanitize


@dataclass(frozen=True, slots=True)
class RunProfile:
    name: str = 'terminal'
    intent_routing: bool = False

    def __post_init__(self):
        if type(self.intent_routing) is not bool:
            raise ValueError('intent_routing must be a boolean')

    @classmethod
    def evaluation(cls):
        return cls(name='evaluation')


@dataclass(frozen=True, slots=True)
class SessionOptions:
    root: Path | None = None
    sandbox: str | None = None
    approval: str | None = None
    read_roots: tuple[Path, ...] = ()
    write_roots: tuple[Path, ...] | None = None
    data_root: Path | None = None
    config: ForgeConfig | None = None
    profile: RunProfile = RunProfile()
    agent: AgentDefinition = AgentDefinition()
    models: dict[str, dict] = field(default_factory=dict)
    service_handoff_dir: Path | None = None
    caller_deadline: float | None = None
    model_strategy: ModelStrategy | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.caller_deadline is not None:
            import math
            if isinstance(self.caller_deadline, bool) or not math.isfinite(self.caller_deadline):
                raise ValueError('caller_deadline must be a finite monotonic timestamp')
        if self.sandbox is None:
            scoped = self.write_roots is not None or self.agent.sandbox_provider not in (None, 'file-policy')
            object.__setattr__(self, 'sandbox', 'workspace-write' if scoped else 'full-access')
        if self.sandbox == 'danger-full-access':
            object.__setattr__(self, 'sandbox', 'full-access')
        if self.sandbox not in ('read-only', 'workspace-write', 'full-access'):
            raise ValueError('Sandbox must be read-only, workspace-write or full-access')
        if self.approval is None:
            object.__setattr__(self, 'approval', 'never' if self.sandbox == 'full-access' else 'ask')
        if self.approval not in ('ask', 'never', 'plan', 'supervised', 'auto'):
            raise ValueError('Approval must be ask or never (legacy: plan, supervised, auto)')
        if self.agent.base == 'coding' and self.root is None:
            raise ValueError('The coding agent requires a workspace')
        if self.agent.base == 'coding' and self.sandbox != 'full-access' and self.agent.sandbox_provider is None:
            raise ValueError('A restricted mode requires a file permission provider')
        if self.agent.base == 'core' and (self.read_roots or self.write_roots):
            raise ValueError('Core agents do not grant filesystem roots; select coding for file tools')
        if self.service_handoff_dir is not None and (self.profile.name != 'evaluation' or self.sandbox != 'full-access'):
            raise ValueError('Service handoff requires an explicit full-access evaluation environment owner')


async def open_runtime(options, *, approval_handler=None, model_client_factory=None,
                       runtime_factory=create_runtime, model_limiter=None, **resume):
    """Load only explicitly trusted plugins, then assemble the existing runtime."""
    host = None
    if options.agent.plugins:
        from forge.plugins import PluginHost
        import os
        data = Path(options.data_root or os.environ.get('FORGE_DATA_DIR') or Path.home() / '.forge').resolve()
        host = await PluginHost(workspace=options.root, data_root=data).load(options.agent.plugins)
    try:
        managed = model_client_factory is None
        if not managed and options.model_strategy is not None:
            options = replace(options, model_strategy=None)
        config, plan = initial_model(options)
        grants = replace(options, config=options.config or config)
        options = replace(options, config=config)
        if managed:
            from forge.runtime.factory import authorized_profiles, create_model_client
            providers = ProviderRegistry(host.providers if host else None,
                plugin_capabilities=host.provider_capabilities if host else None)

            def model_client_factory(profile, *, plan=None, **kwargs):
                profiles = authorized_profiles(plan, profile, grants) if plan is not None else None
                return create_model_client(profile, registry=providers, plan=plan, profiles=profiles,
                                           limiter=model_limiter, **kwargs)

        result = await _open_runtime(options, approval_handler=approval_handler,
            model_client_factory=model_client_factory, model_plan=plan if managed else None,
            default_config=grants.config, runtime_factory=runtime_factory, plugin_host=host, **resume)
        if not hasattr(result[0], 'session_options'):
            result[0].session_options = options
        from forge.coding.children import CodingChildren
        result[0].child_factory = CodingChildren(result[0], HarnessSession.open)
        return result
    except BaseException as error:
        if host:
            error.plugin_cleanup = await host.close()
        raise


async def _open_runtime(options, *, approval_handler=None, model_client_factory=None,
                        runtime_factory=create_runtime, plugin_host=None, model_plan=None, default_config=None, **resume):
    """Bind the execution policy; native commands prepare confinement on demand."""
    if options.agent.base == 'core':
        return await _open_core_runtime(options, approval_handler, model_client_factory, runtime_factory, resume, plugin_host,
                                        model_plan=model_plan, default_config=default_config)
    from forge.execution import ExecutionRequest, open_execution
    from forge.sessions.store import SessionStore

    root = Path(options.root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Workspace must be a directory')
    config = options.config or ForgeConfig.from_env(model_environment(root / '.env'))
    data = SessionStore(root, data_root=options.data_root).data_root
    if root == data or data.is_relative_to(root) or root.is_relative_to(data):
        raise ValueError('Session storage and workspace must be separate')
    data.mkdir(parents=True, exist_ok=True)
    execution = await open_execution(ExecutionRequest(root, data, options.sandbox,
        options.read_roots, options.write_roots),
        options.agent.sandbox_provider, plugins=plugin_host)
    from forge.coding.children import backend_is_borrowed
    backend, policy = execution.backend, execution.policy
    owns_backend = not backend_is_borrowed(backend)
    from forge.runtime.factory import create_model_client
    client_factory = model_client_factory or create_model_client
    startup = ModelStartup(client_factory)
    try:
        if options.service_handoff_dir is not None:
            import sys
            if not sys.platform.startswith('linux'):
                raise ValueError('Evaluation service handoff currently requires Linux')
            backend.observer.service_handoff_dir = Path(options.service_handoff_dir)
        writes = tuple(map(Path, policy['filesystem']['write_roots']))
        permissions = PermissionManager(root, mode=options.approval, approval_handler=approval_handler,
            execution_mode=options.sandbox, authorized_write_roots=writes,
            load_stored_rules=options.profile.name != 'evaluation')
        bindings = RuntimeBindings(config=config, data_root=data, model_client_factory=startup.create,
            model_plan=model_plan, default_config=default_config,
            permission_manager=permissions, backend=backend, owns_tool_backend=owns_backend,
            trusted_extensions=options.sandbox == 'full-access' and options.profile.name != 'evaluation',
            intent_routing=options.profile.intent_routing,
            plugin_host=plugin_host, caller_deadline=options.caller_deadline,
            model_aliases=model_catalog(options),
            model_environment=session_credentials(options))
        from forge.runtime.profile import ExecutionProfile
        conversation, journal, state = runtime_factory(root, bindings=bindings,
            execution_profile=ExecutionProfile.writable_host() if writes or options.sandbox == 'full-access' else ExecutionProfile.host(),
            **({'agent': options.agent} if options.agent != AgentDefinition() else {}), **resume)
        conversation.session_options = options
        conversation.execution_policy = policy
        conversation.default_sandbox_mode = options.sandbox
        conversation.default_approval_policy = options.approval
        permissions.bind_session(journal)
        if state is not None and state.sandbox_mode is not None:
            await conversation.select_sandbox(state.sandbox_mode, persist=False)
            backend = conversation.tool_executor.backend
            policy = conversation.execution_policy
        if state is not None and state.approval_policy is not None:
            permissions.mode = state.approval_policy
        conversation.session_options = replace(conversation.session_options, approval=permissions.mode)
        if state is None or state.sandbox_mode is None or state.approval_policy is None:
            journal.append('permissions_changed', {'sandbox_mode': permissions.execution_mode, 'approval_policy': permissions.mode})
        journal.append('execution_profile', {'profile': asdict(options.profile), 'sandbox': permissions.execution_mode,
            'sandbox_provider': options.agent.sandbox_provider if permissions.execution_mode != 'full-access' else None,
            'approval': permissions.mode, 'policy': policy})
        return conversation, journal, state, backend
    except BaseException as error:
        failures = await startup.close()
        try:
            cleanup = await backend.close() if owns_backend else None
        except (Exception, asyncio.CancelledError) as failure:
            cleanup = {'state': 'unknown', 'reason': type(failure).__name__}
        error.cleanup_report = ({'state': 'unknown', 'client_close_errors': failures, 'backend': cleanup}
            if failures else cleanup)
        raise
    finally:
        startup.release()


async def _open_core_runtime(options, approval_handler, client_factory, runtime_factory, resume, plugin_host=None,
                             *, model_plan=None, default_config=None):
    """Use the same loop and Journal, with a private logical scope and no OS worker."""
    from forge.runtime.factory import create_model_client
    import os
    data = Path(options.data_root or os.environ.get('FORGE_DATA_DIR') or Path.home() / '.forge').resolve()
    scope = data / 'agents' / options.agent.name
    scope.mkdir(parents=True, exist_ok=True)
    config = options.config or ForgeConfig.from_env(model_environment())
    startup = ModelStartup(client_factory or create_model_client)
    permissions = PermissionManager(scope, mode=options.approval, approval_handler=approval_handler,
                                    load_stored_rules=False, execution_mode=options.sandbox)
    bindings = RuntimeBindings(config=config, data_root=data, model_client_factory=startup.create,
        model_plan=model_plan, default_config=default_config,
        permission_manager=permissions, trusted_extensions=False, intent_routing=False,
        plugin_host=plugin_host, caller_deadline=options.caller_deadline,
        model_aliases=model_catalog(options),
        model_environment=session_credentials(options))
    try:
        conversation, journal, state = runtime_factory(scope, bindings=bindings, agent=options.agent, **resume)
        permissions.bind_session(journal)
        conversation.default_approval_policy = options.approval
        if state is not None and state.approval_policy is not None:
            permissions.mode = state.approval_policy
        else:
            journal.append('permission_mode_changed', {'mode': permissions.mode})
        journal.append('agent_configuration', {'name': options.agent.name, 'base': 'core', 'workspace': None})
        return conversation, journal, state, None
    except BaseException as error:
        failures = await startup.close()
        if failures:
            error.cleanup_report = {'state': 'unknown', 'client_close_errors': failures}
        raise
    finally:
        startup.release()


class HarnessSession(_CoreSession):
    """Host configuration and interactive controls on the shared session lifecycle."""
    @classmethod
    async def open(cls, options: SessionOptions, *, approval_handler=None, model_client_factory=None,
                   trajectory_recorder: TrajectoryRecorder | None = None, **resume):
        conversation, journal, _, backend = await open_runtime(options,
            approval_handler=approval_handler, model_client_factory=model_client_factory, **resume)
        return cls(conversation, journal, backend, trajectory_recorder)

    async def set_model(self, alias):
        if self._closed or self.running:
            raise RuntimeError('Model changes require an idle open session')
        return await self.conversation.select_model(alias)

    async def set_sandbox(self, mode):
        if self._closed or self.running:
            raise RuntimeError('Sandbox changes require an idle open session')
        return await self.conversation.select_sandbox(mode)

    async def set_permissions(self, preset):
        """Select one named sandbox/approval pair for this idle session."""
        if self._closed or self.running:
            raise RuntimeError('Session is closed or running')
        return await self.conversation.select_permissions(preset)
