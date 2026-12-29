"""Behavioral contracts shared by manual construction and the installed Harness."""
import asyncio
import json
import subprocess
import sys

from forge.plugins import PluginTool
from forge.runtime.agent_loop import Conversation
from forge.runtime.state import (ModelResponseCompleted, ModelTextDelta, ModelToolCallCompleted,
                                 ToolCall, ToolExecutionCompleted, TurnCompleted)
from forge.tools.base import ToolRegistry


def test_chat_in_fresh_interpreter(tmp_path):
    script = """
import asyncio, json, sys
before = set(sys.modules)
class BlockDelivery:
    def find_spec(self, fullname, *args):
        if fullname == "forge.runtime.delivery":
            raise AssertionError(fullname)
sys.meta_path.insert(0, BlockDelivery())
from forge.runtime.agent_loop import Conversation
from forge.runtime.state import ModelTextDelta, ModelResponseCompleted
class Offline:
    async def stream(self, messages, tools=None, system=None):
        assert not tools
        yield ModelTextDelta('ok')
        yield ModelResponseCompleted('end_turn')
async def main():
    chat = Conversation(client=Offline(), coding=False)
    try:
        events = [e async for e in chat.stream('hi')]
        print(json.dumps([sorted(set(sys.modules)-before), [type(e).__name__ for e in events],
                          events[-1].result.text, events[-1].result.status]))
    finally:
        await chat.runtime_close()
asyncio.run(main())
"""
    process = subprocess.run([sys.executable, "-I", "-B", "-c", script], cwd=tmp_path,
                             capture_output=True, text=True, check=True, timeout=30)
    loaded, kinds, text, status = json.loads(process.stdout)
    assert {"forge.runtime.agent_loop", "forge.coding.agent"} <= set(loaded)
    assert not {"forge.runtime.delivery", "forge.coding.delivery", "forge.coding.workspace", "forge.coding.policy", "forge.runtime.jobs",
                "forge.sessions.workspace_lock"} & set(loaded)
    assert kinds == ["ModelCallStarted", "ModelTextDelta", "ModelResponseCompleted",
                     "ModelCallCompleted", "TurnCompleted"]
    assert (text, status) == ("ok", "completed")


def test_read_only_round_trip(tmp_path):
    calls = []
    tool = PluginTool("orders", "lookup", "", {"type": "object"},
                      lambda args: calls.append(args) or "WAITING", "read_only")

    class Offline:
        requests = 0

        async def stream(self, messages, tools, system):
            self.requests += 1
            if self.requests == 1:
                yield ModelToolCallCompleted(ToolCall(0, "lookup-1", "lookup", {"id": 42}))
                yield ModelResponseCompleted("tool_use")
                return
            assert messages[-2]["content"][0]["id"] == "lookup-1"
            assert messages[-1]["content"][0]["tool_use_id"] == "lookup-1"
            assert "WAITING" in str(messages[-1])
            yield ModelTextDelta("WAITING")
            yield ModelResponseCompleted("end_turn")

    async def run():
        client = Offline()
        chat = Conversation(client=client, coding=False, registry=ToolRegistry([tool]), context_root=tmp_path)
        try:
            events = [event async for event in chat.stream("order 42")]
            result, = [event.result for event in events if isinstance(event, TurnCompleted)]
            done, = [event for event in events if isinstance(event, ToolExecutionCompleted)]
            assert done.tool_call.id == "lookup-1" and done.result.success
            assert client.requests == result.model_calls == 2 and calls == [{"id": 42}]
            assert result.text == "WAITING" and result.status == "completed"
        finally:
            await chat.runtime_close()

    asyncio.run(run())


def test_hook_target_is_reauthorized_before_any_effect(tmp_path):
    from unittest.mock import Mock
    from forge.hooks.models import HookOutcome
    from forge.permissions.policy import PermissionDecision, PermissionRequest
    from forge.runtime.executor import ToolExecutor

    visited = []

    class Tool(PluginTool):
        def permission_request(self, args):
            return PermissionRequest(self.name, "file.write", "high", (args["path"],))

    class Deny:
        async def authorize(self, request):
            visited.append(request.targets)
            return PermissionDecision("deny", request, "blocked", "test")

    async def change(event):
        return HookOutcome(arguments={"path": "sensitive" if event.name == "BeforeFileEdit" else "middle"})

    callback = Mock()
    registry = ToolRegistry([Tool("orders", "verify", "", {"type": "object"}, callback, "workspace_write")])
    tracker = Mock(revision=0, environment_epoch=0)
    checkpoint, backend = Mock(), Mock()
    executor = ToolExecutor(registry, Deny(), hook_runner=change, workspace_tracker=tracker,
                            checkpoint_store=checkpoint, backend=backend)
    result = asyncio.run(executor.execute(ToolCall(0, "a", "verify", {"path": "safe"}), checkpoint_id="1"))
    assert result.result.error.code == "permission_denied" and visited == [("sensitive",)]
    assert registry.result_kind("verify") == "ordinary"
    for item in (callback, tracker, checkpoint, backend):
        assert not item.mock_calls


def test_explicit_empty_handlers_deny_without_fallback(tmp_path):
    from forge.permissions.policy import PermissionManager
    from forge.runtime.executor import ToolExecutor

    calls = []
    registry = ToolRegistry([PluginTool("orders", "verify", "", {"type": "object"}, calls.append, "read_only")])
    executor = ToolExecutor(registry, PermissionManager(tmp_path), handlers={})
    outcome = asyncio.run(executor.execute(ToolCall(0, "call", "verify", {})))
    assert outcome.record.status == "rejected" and not calls


def test_batch_and_outcome_identity():
    from forge.runtime import executor, tool_batch
    from forge_core.runtime import executor as core, tool_batch as shared

    assert executor.ExecutionOutcome is core.ExecutionOutcome
    assert executor.DispatchedExecution is core.DispatchedExecution
    assert executor.PreparedExecution is core.PreparedExecution
    assert tool_batch.schedule_calls is shared.schedule_calls
    assert tool_batch.stops_batch is shared.stops_batch


def test_same_answer_in_chat_and_strict_coding(tmp_path):
    from forge.runtime.completion import TaskPolicy
    from forge.tools import create_default_registry

    class Model:
        async def stream(self, **kwargs):
            yield ModelTextDelta("Done")
            yield ModelResponseCompleted("end_turn")

    async def run(coding):
        options = dict(registry=create_default_registry(tmp_path),
                       task_policy=TaskPolicy(require_verification=True)) if coding else {}
        chat = Conversation(client=Model(), context_root=tmp_path, coding=coding, **options)
        try:
            outcomes = []
            for prompt in ("first", "second"):
                result, = [e.result async for e in chat.stream(prompt) if isinstance(e, TurnCompleted)]
                assert not result.verification_history
                outcomes.append((result.status, result.stop_reason))
            return outcomes
        finally:
            await chat.runtime_close()

    assert asyncio.run(run(False)) == [("completed", "completed")] * 2
    assert asyncio.run(run(True)) == [("partial", "acceptance_unmet")] * 2


def test_one_loop_for_core_and_coding(tmp_path, monkeypatch):
    import ast
    from pathlib import Path
    from forge.runtime import runner as legacy
    from forge_core.runtime.agent_loop import Conversation as CoreConversation
    from forge_core.runtime.runner import TurnRunner

    original = TurnRunner._loop
    assert legacy.TurnRunner._loop is original
    assert Conversation.stream is CoreConversation.stream
    tree = ast.parse(Path(legacy.__file__).read_text(encoding="utf-8"))
    assert not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_loop"
                   for node in ast.walk(tree))
    entered = []

    async def counted(self):
        from contextlib import aclosing
        entered.append(type(self.conversation))
        async with aclosing(original(self)) as stream:
            async for item in stream:
                yield item

    monkeypatch.setattr(TurnRunner, "_loop", counted)

    class Script:
        async def stream(self, **kwargs):
            yield ModelTextDelta("ok")
            yield ModelResponseCompleted("end_turn")

    async def run():
        for chat in (CoreConversation(Script()), Conversation(client=Script(), coding=True,
                      registry=ToolRegistry([]), context_root=tmp_path)):
            try:
                end, = [e.result async for e in chat.stream("hi") if isinstance(e, TurnCompleted)]
                assert end.text == "ok"
            finally:
                await chat.runtime_close()

    asyncio.run(run())
    assert entered == [CoreConversation, Conversation]
