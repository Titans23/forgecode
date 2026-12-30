'''Runtime assembly for every ForgeCode entry point.

Keeping construction here prevents benchmark or MCP callers from importing
the CLI module (and accidentally inheriting CLI-only initialization behavior).
'''

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING

from forge_core.models import ProviderError, ProviderRegistry as _CoreRegistry
from forge_core.runtime.factory import create_runtime as assemble_runtime
from forge.agents import AgentDefinition
from forge.config import (
    ConfigurationError, ForgeConfig, ModelSelection, config_for_alias, model_catalog, model_environment, session_credentials,
)
from forge.coding.agent import Conversation
from forge.runtime.dependencies import RuntimeBindings
from forge.runtime.profile import ExecutionProfile
from forge.sessions.store import SessionJournal, SessionState, SessionStore

if TYPE_CHECKING:
    from forge.coding.completion import TaskPolicy


class ProviderRegistry(_CoreRegistry):
    """Keep host error types and plugin factory signatures stable."""
    def create(self, config, *, max_tokens=None, max_retries=2):
        try:
            return super().create(config, max_tokens=max_tokens, max_retries=max_retries)
        except ProviderError as error:
            message = str(error).replace('forge-core[', 'forge-code[')
            if error.reason == 'unknown_provider':
                message += f': {config.provider}'
            raise ConfigurationError(message) from error


def initial_model(options):
    from forge.coding.model_strategy import role_plan
    path = options.root / '.env' if options.root else None
    default = options.config
    if default is None and options.agent.role_models.get('main', 'default') in ('', 'default'):
        if options.profile.name == 'evaluation':
            raise ConfigurationError('Evaluation requires an explicit model configuration or main alias')
        default = ForgeConfig.from_env(model_environment(path))
    strategy = getattr(options, 'model_strategy', None)
    aliases = model_catalog(options) if strategy or options.agent.role_models.get('main') else {}
    plan = role_plan(options.agent, 'main', aliases, default, strategy=strategy)
    target = plan.candidates[0]
    if target.credential_ref == 'default':
        return default, plan
    return ModelSelection(**aliases[target.credential_ref]).resolve(
        session_credentials(options), None if options.profile.name == 'evaluation' else default), plan


def initial_config(options):
    return initial_model(options)[0]


def role_model(conversation, role):
    from forge.coding.model_strategy import role_plan
    active = (conversation.model_alias, conversation.model_config)
    plan = role_plan(conversation.agent_definition, role, conversation.model_aliases,
                     conversation.default_model_config, active=active,
                     strategy=getattr(getattr(conversation, 'session_options', None), 'model_strategy', None))
    target = plan.candidates[0]
    if (target.credential_ref, target.provider, target.model) == (
            conversation.model_alias, conversation.model_config.provider, conversation.model_config.model_id):
        return conversation.model_config, plan
    return config_for_alias(conversation, target.credential_ref)[0], plan


def config_for_role(conversation, role):
    """Compatibility view. New execution paths carry the full plan."""
    return role_model(conversation, role)[0]


def create_role_model(conversation, role):
    profile, plan = role_model(conversation, role)
    return conversation.model_factory(profile, **({'plan': plan} if conversation.planned_models else {}))


def authorized_profiles(plan, primary, options):
    """Resolve only explicit grants. No environment-based fallback discovery."""
    first = plan.candidates[0]
    profiles = {first.credential_ref: primary}
    if len(plan.candidates) > 1:
        aliases = model_catalog(options)
        credentials = session_credentials(options)
        for target in plan.candidates[1:]:
            ref = target.credential_ref
            if ref == 'default':
                profiles[ref] = options.config
            elif ref in aliases:
                profiles[ref] = ModelSelection(**aliases[ref]).resolve(
                    credentials, None if options.profile.name == 'evaluation' else options.config)
    return profiles


def create_model_client(config=None, *, max_tokens=None, max_retries=2, registry=None,
                        limiter=None, plan=None, profiles=None):
    """Build the session gateway. Explicit client factories bypass this host default."""
    from forge_core.models import create_model_client as open_model, gateway_for_plan
    try:
        if plan is None:
            config = config or ForgeConfig.from_env()
            return open_model(config, registry=registry, max_tokens=max_tokens,
                              max_retries=max_retries, limiter=limiter)
        if not plan.candidates:
            raise ConfigurationError('Model strategy returned no candidates')
        grants = dict(profiles or {})
        if config is not None:
            grants.setdefault(plan.candidates[0].credential_ref, config)
        return gateway_for_plan(plan, grants, registry=registry,
                                max_tokens=max_tokens, limiter=limiter).prepare()
    except ProviderError as error:
        message = str(error).replace('forge-core[', 'forge-code[')
        raise ConfigurationError(message) from error


def create_runtime(
    root: Path,
    *,
    continue_session: bool = False,
    resume_identifier: str | None = None,
    fork_session: bool = False,
    model_override: str | None = None,
    task_policy: TaskPolicy | None = None,
    execution_profile: ExecutionProfile | None = None,
    allow_container_writes: bool = False,
    conversation_factory: Callable[..., Conversation] | None = None,
    task_relation: str | None = None,
    bindings: RuntimeBindings | None = None,
    defer_new_session: bool = False,
    agent: AgentDefinition | None = None,
) -> tuple[Conversation, SessionJournal, SessionState | None]:
    '''Assemble new and resumed sessions through the same construction path.'''
    if model_override is not None and not fork_session:
        raise ValueError('model_override requires fork_session=True.')
    agent = agent or AgentDefinition()
    if task_policy is None and agent.completion == 'strict':
        from forge.coding.completion import TaskPolicy
        task_policy = TaskPolicy(require_verification=True, require_positive_verification=True,
                                 max_delivery_repairs=2, forbidden_paths=())
    config = bindings.config if bindings and bindings.config else ForgeConfig.from_env(model_environment(root / '.env'))
    client_factory = bindings.model_client_factory if bindings and bindings.model_client_factory else create_model_client
    store = SessionStore(root, data_root=bindings.data_root) if bindings else SessionStore(root)
    from forge.coding.composition import CodingComposition
    from forge.sessions.controls import portable_history
    composition = CodingComposition(
        root=root, agent=agent, store=store, client_factory=client_factory, config=config,
        bindings=bindings, task_policy=task_policy, execution_profile=execution_profile,
        allow_container_writes=allow_container_writes, conversation_factory=conversation_factory,
        task_relation=task_relation, load_mcp_servers=load_runtime_mcp_servers,
    )
    return assemble_runtime(
        root, store=store, agent=agent, resolve_model=composition.resolve_model, composition=composition,
        plugin_host=bindings.plugin_host if bindings else None, convert_history=portable_history,
        continue_session=continue_session, resume_identifier=resume_identifier, fork_session=fork_session,
        model_override=model_override, defer_new_session=defer_new_session,
    )


def load_runtime_mcp_servers(root: Path) -> dict[str, Any]:
    """Resolve only explicit servers, with project-local environment expansion."""
    import os
    from dotenv import dotenv_values
    from forge.mcp import load_mcp_servers

    environment = {k: v for k, v in dotenv_values(root / '.env').items() if v is not None}
    environment.update(os.environ)
    return dict(load_mcp_servers(root, environ=environment))
