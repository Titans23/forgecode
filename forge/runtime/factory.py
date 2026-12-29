'''Runtime assembly for every ForgeCode entry point.

Keeping construction here prevents benchmark/Feishu/MCP callers from importing
the CLI module (and accidentally inheriting CLI-only initialization behavior).
'''

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING

from forge_core.runtime.factory import create_runtime as assemble_runtime
from forge.agents import AgentDefinition
from forge.config import ForgeConfig, model_environment
from forge.runtime.agent_loop import Conversation
from forge.runtime.dependencies import RuntimeBindings
from forge.runtime.profile import ExecutionProfile
from forge.sessions.store import SessionJournal, SessionState, SessionStore

if TYPE_CHECKING:
    from forge.runtime.completion import TaskPolicy


def create_model_client(config=None, *, max_tokens=None, max_retries=2, registry=None,
                        limiter=None, plan=None):
    """Build the session gateway. Explicit client factories bypass this host default."""
    from forge_core.models import ProviderError, create_model_client as open_model, gateway_for_plan
    from forge.config import ConfigurationError
    config = config or ForgeConfig.from_env()
    try:
        if plan is None:
            return open_model(config, registry=registry, max_tokens=max_tokens,
                              max_retries=max_retries, limiter=limiter)
        target, = plan.candidates
        return gateway_for_plan(plan, {target.credential_ref: config}, registry=registry,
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
        from forge.runtime.completion import TaskPolicy
        task_policy = TaskPolicy(require_verification=True, require_positive_verification=True,
                                 max_delivery_repairs=2, forbidden_paths=())
    config = bindings.config if bindings and bindings.config else ForgeConfig.from_env(model_environment(root / '.env'))
    client_factory = bindings.model_client_factory if bindings and bindings.model_client_factory else create_model_client
    store = SessionStore(root, data_root=bindings.data_root) if bindings else SessionStore(root)
    from forge.coding.composition import CodingComposition
    from forge.runtime.model_registry import portable_history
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
    from forge.integrations import load_runtime_mcp_servers as compose
    return compose(root)
