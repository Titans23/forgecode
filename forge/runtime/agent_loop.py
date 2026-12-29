"""Compatibility imports for the coding conversation and its former helpers."""
from forge.coding.agent import (
    Conversation as Conversation,
    load_system_prompt as load_system_prompt,
    policy_for_session as policy_for_session,
)
from forge.coding.verification import (
    is_tool_protocol_failure as is_tool_protocol_failure,
    verification_from_result as verification_from_result,
    verification_missing_dependency as verification_missing_dependency,
)
from forge_core.runtime.agent_loop import optional_int as optional_int
from forge_core.models.errors import ModelResponseError as ModelResponseError
from forge_core.events.conversation import VerificationEvidence as VerificationEvidence
from forge_core.models.client import ModelClient as ModelClient
from forge_core.messages import (
    build_assistant_message as build_assistant_message,
    build_tool_result_message as build_tool_result_message,
    serialize_tool_result as serialize_tool_result,
)
from forge_core.tool_types import ToolResult as ToolResult


def __getattr__(name):
    # Preserve the historical import without loading a provider on SDK import.
    if name == 'AnthropicModelClient':
        from forge.runtime.model_client import AnthropicModelClient
        return AnthropicModelClient
    if name in {'mutation_target_paths', 'checkpoint_mutation_paths'}:
        from forge.tools import paths
        return getattr(paths, name)
    if name == 'summarize_changed_paths':
        from forge.coding.workspace import summarize_changed_paths
        return summarize_changed_paths
    raise AttributeError(name)
