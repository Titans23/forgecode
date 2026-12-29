"""The public Harness must see one set of value and stream types."""

import asyncio
from dataclasses import make_dataclass
import json
from types import SimpleNamespace

import pytest

from forge.api import HarnessSession, event_dict
from forge.messages import image_block, normalize_input
from forge.runtime import state
from forge.runtime.agent_loop import Conversation
from forge.tool_types import ToolExecutionCancelled, ToolExecutionError, ToolResult


def test_messages_and_error_contract():
    blocks = [{'type': 'text', 'text': 'hello'}, image_block(b'GIF89a')]
    detached = normalize_input(blocks)
    assert detached == blocks and detached[1]['source'] is not blocks[1]['source']
    assert issubclass(ToolExecutionError, RuntimeError)
    assert issubclass(ToolExecutionCancelled, asyncio.CancelledError)
    assert issubclass(state.ModelOutputTruncatedError, state.ModelProtocolError)
    bad = ToolResult.fail('invalid_arguments', 'bad input', details={'field': 'id'})
    call = state.ToolCall(0, 'call-1', 'lookup', {})
    block, = state.build_tool_result_message([(call, bad)])['content']
    assert block['tool_use_id'] == 'call-1' and block['is_error'] is True
    assert json.loads(block['content'])['error'] == {
        'code': 'invalid_arguments', 'message': 'bad input', 'details': {'field': 'id'}}


def test_public_stream_order_and_privacy():
    class Offline:
        model = 'offline'
        provider = 'anthropic'

        async def stream(self, messages, tools=None, system=None):
            yield state.ModelTextDelta('ok')
            yield state.ModelResponseCompleted('end_turn')

    async def run():
        chat = Conversation(client=Offline(), coding=False)
        try:
            return [event async for event in chat.stream('hello')]
        finally:
            await chat.runtime_close()

    events = asyncio.run(run())
    assert [type(e) for e in events] == [
        state.ModelCallStarted, state.ModelTextDelta, state.ModelResponseCompleted,
        state.ModelCallCompleted, state.TurnCompleted]
    assert events[-1].result.text == 'ok'
    assert 'fixture-token' not in json.dumps(event_dict(state.ModelTextDelta('Bearer fixture-token')))
    assert event_dict(state.ModelProviderState('demo', {'private': 'opaque'})) == {
        'schema_version': 'forge.harness.event.v1', 'type': 'ModelProviderState',
        'payload': {'provider': 'demo'}}


@pytest.mark.parametrize('queued', [False, True])
def test_terminal_requires_class_identity(queued):
    result = state.TurnResult('ok', state.TokenUsage(1, 2))
    duplicate = make_dataclass('TurnCompleted', ['result'])

    async def consume(terminal):
        async def stream(prompt, **kwargs):
            yield terminal(result)

        inbox = SimpleNamespace(peek=lambda: {'content': 'hello', 'id': 'i'})
        session = SimpleNamespace(stream=stream, conversation=SimpleNamespace(inbox=inbox))
        if queued:
            return await HarnessSession.run_next(session)
        return await HarnessSession.run(session, 'hello')

    assert asyncio.run(consume(state.TurnCompleted)) is result
    with pytest.raises(RuntimeError, match='without a terminal result'):
        asyncio.run(consume(duplicate))


@pytest.mark.parametrize('legacy,shared', [
    ('messages', 'messages'), ('tool_types', 'tool_types'), ('runtime.state', 'runtime.state'),
    ('observability.events', 'observability.events'), ('protocol', 'protocol'),
    ('observability.usage_ledger', 'observability.usage'),
    ('observability.export_queue', 'observability.options'),
    ('hooks.models', 'hooks'), ('permissions.context', 'permissions.context'),
    ('runtime.startup', 'runtime.startup'), ('runtime.request_snapshot', 'runtime.request_snapshot'),
    ('runtime.chat_stream', 'models.providers.chat_stream'), ('runtime.capabilities', 'models.capabilities'),
    ('runtime.state', 'events.model'), ('runtime.state', 'events.conversation'),
    ('runtime.model_observation', 'runtime.model_observation'), ('runtime.turn_state', 'runtime.turn_state'),
    ('observability.context_snapshots', 'observability.context_snapshots'),
    ('sessions.trajectory', 'observability.sanitize'),
])
def test_public_values_are_reexports(legacy, shared):
    from importlib import import_module
    from inspect import isclass, isfunction

    old = import_module('forge.' + legacy)
    core = import_module('forge_core.' + shared)
    names = {key for key, obj in vars(core).items() if not key.startswith('_')
             and (isfunction(obj) or isclass(obj)) and obj.__module__ == core.__name__}
    names.discard('event_bundle')  # New generator API only.
    names.update({'messages': {'UserInput'}, 'runtime.state': {'TaskStatus', 'ModelStreamEvent', 'ConversationEvent'},
                  'protocol': {'EVENTS'}, 'observability.events': {'active'}}.get(shared, ()))
    names.update({'permissions.context': {'tool_approval_context'}, 'runtime.turn_state': {'parent_turn'},
                  'runtime.model_observation': {'request_observer', 'wire_observer'}}.get(shared, ()))
    if shared == 'runtime.state':
        names.update({'ModelClient', 'ModelProtocolError', 'ModelCallError', 'ModelResponseError',
                      'ModelOutputTruncatedError', 'build_assistant_message', 'build_tool_result_message',
                      'serialize_tool_result'})
    assert names
    for key in names:
        assert getattr(old, key) is getattr(core, key), key


def test_scope_is_shared_in_both_directions():
    from forge.observability import events as old
    from forge_core.observability import events as core

    prior = old.active.get()
    outer = core.Scope()
    with old.bind('outer', outer):
        assert core.current() == 'outer'
        with core.bind('inner', outer.child()):
            assert old.current() == 'inner'
            assert old.active.get().scope.parent_span_id == outer.span_id
        assert core.current() == 'outer'
    assert core.active.get() is prior


def test_core_terminal_is_accepted_by_existing_session():
    from forge_core.runtime.state import TokenUsage, TurnCompleted, TurnResult

    result = TurnResult('from Core', TokenUsage(1, 2))

    async def stream(prompt):
        yield TurnCompleted(result)

    assert asyncio.run(HarnessSession.run(SimpleNamespace(stream=stream), 'hi')) is result


def test_shared_interfaces_preserve_host_defaults_and_capabilities():
    from forge import agents, plugins
    from forge.permissions import policy
    from forge.sessions import trajectory
    from forge_core import agents as core_agents, plugins as core_plugins
    from forge_core.models import ModelClient
    from forge_core.permissions import policy as core_policy
    from forge_core.sessions import trajectory as core_trajectory

    assert ModelClient is state.ModelClient
    assert policy.PermissionRequest is core_policy.PermissionRequest
    assert policy.PermissionDecision is core_policy.PermissionDecision
    assert agents.PluginSpec is core_agents.PluginSpec
    assert plugins.PluginContext is core_plugins.PluginContext
    assert agents.AgentDefinition().name == agents.AgentDefinition(base='core').name == 'coding'
    assert core_agents.AgentDefinition().name == 'core'
    args = ('orders', 'verify', '', {'type': 'object'}, lambda args: {}, 'read_only')
    assert core_plugins.PluginTool(*args).permission_request({}).hard_deny
    assert plugins.PluginTool(*args).permission_request({}).capability == 'repository.read'
    assert trajectory.journal_events is core_trajectory.journal_events
    assert trajectory.journal_to_openai is core_trajectory.journal_to_openai


def test_public_event_entry_point_shares_the_existing_types_and_safe_projection():
    from forge_core import events
    from forge_core.runtime import state as core
    for name in ('ModelStreamEvent', 'ConversationEvent', 'ModelTextDelta', 'ModelProviderState',
                 'ModelResponseCompleted', 'ModelCallFailed', 'ToolExecutionCompleted',
                 'WorkspaceChanged', 'VerificationCompleted', 'TurnCompleted'):
        assert getattr(state, name) is getattr(events, name) is getattr(core, name)
    assert event_dict is events.event_dict
    assert 'not-visible' not in json.dumps(event_dict(events.ModelProviderState('test', {'secret': 'not-visible'})))
    with pytest.raises(TypeError):
        event_dict(make_dataclass('ModelTextDelta', ['text'])('lookalike'))


@pytest.mark.parametrize('previous,owner', [
    ('chat_stream', 'models.providers.chat_stream'),
    ('deadline', 'runtime.deadline'),
    ('model_observation', 'runtime.model_observation'),
    ('provider_errors', 'models.errors'),
    ('request_snapshot', 'runtime.request_snapshot'),
    ('retry', 'models.retry'),
    ('service_health', 'models.health'),
    ('startup', 'runtime.startup'),
    ('tool_batch', 'runtime.tool_batch'),
    ('turn_state', 'runtime.turn_state'),
])
def test_legacy_runtime_names_share_the_core_module(previous, owner):
    from importlib import import_module
    import forge.runtime
    module = import_module('forge.runtime.' + previous)
    assert module is getattr(forge.runtime, previous) is import_module('forge_core.' + owner)


def test_legacy_conversation_and_selection_have_one_owner():
    from forge.coding.agent import Conversation as CodingConversation
    from forge.config import ModelSelection
    from forge.runtime import model_registry
    from forge.sessions import controls
    from forge_core.runtime.agent_loop import Conversation as CoreConversation

    assert Conversation is CodingConversation
    assert Conversation.stream is CoreConversation.stream
    assert Conversation.session_resume is controls.SessionControls.session_resume
    assert model_registry.ModelSelection is ModelSelection
    assert model_registry.select_model is controls.select_model
    assert model_registry.portable_history is controls.portable_history


def test_compatibility_metadata_reads_do_not_load_conversations_or_sqlite_services(tmp_path):
    import subprocess
    import sys
    script = """
import sys
from forge.runtime.model_registry import ModelSelection
from forge.config import ModelSelection as Current
from forge.engine.lifecycle import PhaseLifecycle
assert ModelSelection is Current
assert not {'forge.runtime.factory', 'forge.coding.agent', 'forge.engine.persistence'} & sys.modules.keys()
from forge.runtime.model_registry import *
from forge.runtime import factory
from forge.sessions import controls
assert initial_config is factory.initial_config and ProviderRegistry is factory.ProviderRegistry
assert select_model is controls.select_model and portable_history is controls.portable_history
"""
    subprocess.run([sys.executable, '-IB', '-c', script], cwd=tmp_path, check=True, timeout=30)
