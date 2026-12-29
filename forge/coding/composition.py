"""ForgeCode owns provider resolution and all workspace-dependent construction."""
from __future__ import annotations

from dataclasses import replace
import os

from forge_core.runtime.factory import ModelRoute
from forge_core.runtime.ports import RuntimeParts
from forge.agents import CODING_TOOLS
from forge.config import ConfigurationError, model_environment
from forge.hooks import HookManager
from forge.runtime.agent_loop import Conversation, policy_for_session
from forge.coding.intent_router import ModelIntentRouter
from forge.tools import create_default_registry
from forge.tools.base import ToolRegistry


class CodingComposition:
    def __init__(self, *, root, agent, store, client_factory, config, bindings, task_policy,
                 execution_profile, allow_container_writes, conversation_factory, task_relation,
                 load_mcp_servers):
        self.root = root
        self.agent = agent
        self.store = store
        self.client_factory = client_factory
        self.config = self.default_config = config
        self.bindings = bindings
        self.task_policy = task_policy
        self.execution_profile = execution_profile
        self.allow_container_writes = allow_container_writes
        self.conversation_factory = conversation_factory
        self.task_relation = task_relation
        self.load_mcp_servers = load_mcp_servers
        self.extensions = agent.base == 'coding' and (bindings is None or bindings.trusted_extensions)
        if self.extensions and bindings and bindings.backend and bindings.backend.mode == 'strict':
            from forge.protocol import ContractError
            raise ContractError('Strict execution disables host Hooks and MCP extensions',
                                kind='POLICY_DENIED', code=-32010)

    def resolve_model(self, state, fork_session):
        if state and state.model_selection and not fork_session:
            from forge.runtime.model_registry import ModelSelection
            environment = (self.bindings.model_environment if self.bindings
                           else model_environment(self.root / '.env'))
            self.config = ModelSelection(**state.model_selection['selection']).resolve(
                environment, self.config)

        def create(model_id):
            if model_id and model_id != self.config.model_id:
                self.config = replace(self.config, model_id=model_id)
            return self.client_factory(self.config)

        return ModelRoute(create, self.config.provider, self.config.model_id,
                          os.environ.get('FORGE_MODEL', '') if fork_session else '', ConfigurationError)

    def assemble(self, root, state, journal, model):
        agent, bindings = self.agent, self.bindings
        coding, features = agent.base == 'coding', agent.enabled_features
        config, client_factory = self.config, self.client_factory
        task_policy, task_relation = self.task_policy, self.task_relation
        extensions, store = self.extensions, self.store
        options = bindings.conversation_options() if bindings else {}
        if task_relation is not None:
            options['task_relation'] = task_relation
        checkpoint = None
        if 'checkpoints' in features:
            from forge.sessions.checkpoint import CheckpointStore
            checkpoint = CheckpointStore.for_session(root, journal.path, journal.session_id)
        ordinary_defaults = coding and agent.tools is None and task_policy is None and not (bindings and bindings.legacy_tool_catalog)
        # Retain the existing SDK chunk writer; ToolRegistry always hides its schema.
        selected = (*CODING_TOOLS, 'write_file_chunk') if ordinary_defaults else agent.tools
        registry = create_default_registry(root, execution_profile=self.execution_profile,
            allow_container_writes=self.allow_container_writes,
            model_client_factory=lambda: client_factory(replace(config, model_id=model.model)),
            selected_tools=selected, skills_enabled='skills' in features,
            strict_verification=task_policy is not None,
            **({'tool_backend': bindings.backend, 'event_recorder': bindings.recorder} if bindings else {})) if coding else ToolRegistry()
        hooks = HookManager.from_root(root) if extensions and 'hooks' in features else None

        def construct(**kwargs):
            mcp = None
            if extensions and 'mcp' in features:
                from forge.mcp import MCPClientManager
                mcp = MCPClientManager(root, registry, self.load_mcp_servers(root))
            conversation_type = self.conversation_factory or Conversation
            if self.conversation_factory is None:
                options.setdefault('turn_policy_factory', policy_for_session)
            conversation = conversation_type(
                **kwargs, **options,
                intent_router=(ModelIntentRouter(client_factory(config, max_tokens=600))
                    if coding and task_relation is None and bindings is not None
                    and bindings.intent_routing and bindings.task_relation is None else None),
                active_task=state.active_task if state else None,
                checkpoint_store=checkpoint, session_store=store, mcp_manager=mcp,
                task_policy=task_policy, context_root=root, include_task_tools=coding and (
                    not ordinary_defaults or agent.features is not None or bool(state and state.active_task and state.active_task.steps)),
                coding=coding, features=features,
            )
            conversation.agent_definition = agent
            conversation.model_config = config
            conversation.default_model_config = self.default_config
            conversation.model_aliases = dict(bindings.model_aliases) if bindings else {}
            conversation.model_environment = dict(bindings.model_environment) if bindings else model_environment(root / '.env', normalize_aliases=False)
            conversation.model_factory = client_factory
            conversation.model_alias = state.model_selection['alias'] if state and state.model_selection else agent.role_models.get('main', 'default')
            explore = registry.implementation('explore_repository')
            if explore is not None:
                from forge_core.runtime.children import child_models
                explore.client_factory = child_models(conversation, lambda: conversation.create_role_client('explore'))
            return conversation

        return RuntimeParts(registry, authorizer=options.pop('permission_manager', None),
                            hooks=hooks, conversation_factory=construct)
