"""Freeze host defaults, storage identity and extension points at the SDK boundary."""
import asyncio
from dataclasses import replace

import pytest

from forge.agents import AgentDefinition
from forge.api import HarnessSession, SessionOptions, event_dict, open_runtime
from forge.config import ForgeConfig
from forge.runtime.agent_loop import Conversation
from forge.runtime.factory import create_runtime
from forge.runtime.state import ModelProviderState, ModelResponseCompleted, ModelTextDelta
from forge.sessions.store import project_storage_key
from forge.sessions.trajectory import journal_events


class Offline:
    model = "fixture"
    provider = "anthropic"

    def __init__(self):
        self.closed = 0
        self.inputs = []

    async def stream(self, messages, tools=None, system=None):
        self.inputs.append((messages, tools, system))
        yield ModelTextDelta("ok")
        yield ModelResponseCompleted("end_turn")

    async def aclose(self):
        self.closed += 1


def settings(tmp_path, **kwargs):
    return SessionOptions(data_root=tmp_path / "private",
                          config=ForgeConfig(api_key="offline", model_id="fixture"), **kwargs)


def test_original_validation_order_and_provider_privacy(tmp_path):
    with pytest.raises(ValueError, match="requires a workspace"):
        SessionOptions()
    assert AgentDefinition().base == AgentDefinition(base="core").name == "coding"
    assert AgentDefinition.core().name == "core"
    with pytest.raises(ValueError, match="requires a file permission provider"):
        SessionOptions(tmp_path, sandbox="read-only", agent=AgentDefinition(sandbox_provider=None))
    for key in ("read_roots", "write_roots"):
        with pytest.raises(ValueError, match="filesystem roots"):
            SessionOptions(agent=AgentDefinition.core(), **{key: (tmp_path,)})
    with pytest.raises(ValueError, match="Service handoff"):
        SessionOptions(tmp_path, service_handoff_dir=tmp_path)
    for deadline in (True, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="finite monotonic"):
            SessionOptions(caller_deadline=deadline, sandbox="invalid")
    assert event_dict(ModelProviderState("sample", {"secret": "opaque"})) == {
        "schema_version": "forge.harness.event.v1", "type": "ModelProviderState",
        "payload": {"provider": "sample"}}


def test_workspace_overlap_rejected_before_model(tmp_path):
    calls = []
    with pytest.raises(ValueError, match="must be separate"):
        asyncio.run(open_runtime(settings(tmp_path, root=tmp_path),
                                 model_client_factory=lambda *a: calls.append(a)))
    assert calls == []


@pytest.mark.parametrize("coding", [False, True])
def test_factory_shapes_custom_constructors_and_default_tools(tmp_path, coding):
    root = tmp_path / "workspace"
    root.mkdir()
    opts = settings(tmp_path, root=root) if coding else settings(tmp_path, agent=AgentDefinition.core("chat"))
    assert (opts.sandbox, opts.approval) == ("full-access", "never")
    model, calls = Offline(), []

    def conversation(**kwargs):
        calls.append("conversation")
        return Conversation(**kwargs)

    def runtime(scope, **kwargs):
        calls.append("runtime")
        parts = create_runtime(scope, conversation_factory=conversation, **kwargs)
        assert len(parts) == 3
        return parts

    async def run():
        opened = await open_runtime(opts, runtime_factory=runtime, model_client_factory=lambda *a, **k: model)
        assert len(opened) == 4
        chat, journal, state, backend = opened
        async with HarnessSession(chat, journal, backend, None) as session:
            assert state is None and (backend is not None) == coding
            assert chat.coding == coding
            assert ("read_file" in chat.registry.names) == coding
            assert ("verify" in chat.registry.names) == coding
            assert (await session.run("hi")).text == "ok"
            assert journal.project_root == (root if coding else opts.data_root / "agents" / "chat").resolve()
        assert model.closed == 1

    asyncio.run(run())
    assert calls == ["runtime", "conversation"]


@pytest.mark.parametrize("agent", [AgentDefinition.core(), AgentDefinition(base="core")])
def test_legacy_scope_resume_branch_clear_and_pending_input(tmp_path, agent):
    opts = settings(tmp_path, agent=agent, approval="ask")
    scope = (opts.data_root / "agents" / agent.name).resolve()
    key = project_storage_key(scope)

    async def run():
        async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: Offline()) as first:
            assert (await first.run("hello")).text == "ok"
            queued = first.queue_input("later", follow_up=True)
            identity = first.session_id
            assert first.journal.path.parent == opts.data_root / "projects" / key / "sessions"
        async with await HarnessSession.open(replace(opts, approval="never"), resume_identifier=identity,
                                             model_client_factory=lambda *a, **k: Offline()) as session:
            chat = session.conversation
            assert chat.context_root == scope and chat.session_store.project_key == key
            assert [m["role"] for m in chat.messages] == ["user", "assistant"]
            assert session.pending_inputs[0]["id"] == queued
            assert chat.permission_manager.mode == "ask" and chat.checkpoint_store is None
            assert sum(e["type"] == "session_resumed" for e in journal_events(session.journal.path)) == 1
            chat.session_branch("copy")
            branch = session.session_id
            assert branch != identity and len(chat.messages) == 2 and not session.pending_inputs
            chat.session_clear()
            assert session.session_id not in (identity, branch) and not chat.messages
            chat.session_resume(identity)
            assert session.session_id == identity and len(chat.messages) == 2
            assert session.pending_inputs[0]["id"] == queued and chat.checkpoint_store is None
            assert chat.permission_manager.mode == "ask"

    asyncio.run(run())


def test_coding_child_inherits_deadline_and_cannot_close_the_parent_backend(tmp_path, monkeypatch):
    from forge import execution
    from forge.runtime.state import ModelUsageUpdate, TokenUsage
    from forge_core.runtime.turn_state import parent_turn

    root = tmp_path / "work"
    root.mkdir()
    opens, closed = [], []
    real = execution.open_execution

    async def shared(*args, **kwargs):
        if not opens:
            setup = await real(*args, **kwargs)
            original = setup.backend.close

            async def close():
                closed.append(True)
                return await original()

            monkeypatch.setattr(setup.backend, "close", close)
            opens.append(setup)
        return opens[0]

    monkeypatch.setattr(execution, "open_execution", shared)

    class Parent(Offline):
        async def stream(self, messages, **kwargs):
            if any(m["role"] == "user" and m["content"] == "parent" for m in messages):
                with pytest.raises(ValueError, match="role"):
                    await self.chat.run_child("no", AgentDefinition(), role="other")
                result = await self.chat.run_child("child", AgentDefinition(name="child"))
                assert result.model_calls == 1 and not closed and self.closed == 0
                assert parent_turn.get() is None
            else:
                assert "[Caller deadline]" in str(messages)
            yield ModelTextDelta("ok")
            yield ModelUsageUpdate(TokenUsage(4, 1))

    async def run():
        model = Parent()
        opts = settings(tmp_path, root=root, caller_deadline=asyncio.get_running_loop().time() + 60)
        async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: model) as parent:
            model.chat = parent.conversation
            assert model.chat.child_factory.parent.caller_deadline == opts.caller_deadline
            result = await parent.run("parent")
            assert result.model_calls == 2 and result.usage == TokenUsage(8, 2)
            events = [e["type"] for e in journal_events(parent.journal.path)]
            assert events.count("child_session_started") == events.count("child_session_finished") == 1
            assert model.chat.workspace_tracker.environment_epoch >= 1
        assert model.closed == 1 and closed == [True]

    asyncio.run(run())


def test_facades_share_lifecycle_and_match_effective_order_requests(tmp_path):
    from copy import deepcopy
    from forge.agents import PluginSpec
    from forge.runtime.state import ModelToolCallCompleted, ToolCall
    from forge_core import agents as shared, api as sdk

    assert issubclass(HarnessSession, sdk.HarnessSession)
    assert event_dict is sdk.event_dict
    for name in ("stream", "run", "run_next", "queue_input", "cancel", "close"):
        assert getattr(HarnessSession, name) is getattr(sdk.HarnessSession, name)
    plugin = tmp_path / "orders"
    plugin.mkdir()
    (plugin / "forge-plugin.json").write_text('{"api_version":1,"id":"orders"}')
    (plugin / "plugin.py").write_text("""
def activate(ctx, config):
    calls = []
    ctx.register_service("calls", calls)
    ctx.register_tool("lookup", "read", {"type":"object"}, lambda args: calls.append(args) or "WAITING")
""")

    class Model(Offline):
        async def stream(self, messages, tools, system):
            self.inputs.append(deepcopy((messages, tools, system)))
            if len(self.inputs) == 1:
                yield ModelToolCallCompleted(ToolCall(0, "order-1", "lookup", {"id": 42}))
                yield ModelResponseCompleted("tool_use")
            else:
                pairs = [m["content"][0] for m in messages if isinstance(m["content"], list)]
                assert pairs[-2]["id"] == pairs[-1]["tool_use_id"] == "order-1"
                assert "WAITING" in pairs[-1]["content"]
                yield ModelTextDelta("WAITING")
                yield ModelResponseCompleted("end_turn")

    async def run(entry):
        root = tmp_path / entry
        hosted = entry != "core"
        coding = entry == "coding"
        checks = []
        client = Model()
        if coding:
            workspace = root / "project"
            workspace.mkdir(parents=True)
            (workspace / "note.txt").write_text("unchanged")
            agent = AgentDefinition(plugins=(PluginSpec(str(plugin), trusted=True),))
            opts = settings(root, root=workspace, agent=agent)
            session_type = HarnessSession
        elif hosted:
            agent = AgentDefinition(name="orders", base="core", plugins=(PluginSpec(str(plugin), trusted=True),))
            opts = settings(root, agent=agent)
            session_type = HarnessSession
        else:
            agent = shared.AgentDefinition(name="orders", plugins=(shared.PluginSpec(str(plugin), trusted=True),))
            opts = sdk.SessionOptions(root / "private", agent=agent)
            session_type = sdk.HarnessSession
        async with await session_type.open(opts, model_client_factory=lambda *a, **kw: client) as h:
            assert (h.backend is not None) == coding
            if coding:
                chat = h.conversation
                assert chat.workspace_tracker.root == workspace.resolve()
                assert chat.permission_manager.mode == "never"
                assert chat.permission_manager.execution_mode == "full-access"
                assert chat.registry.result_kind("verify") == "verification"
                h.add_completion_check("observed", lambda: checks.append(True) or [])
            events = [event_dict(event) async for event in h.stream("order")]
            assert h.service("calls") == [{"id": 42}]
            assert events[-1]["type"] == "TurnCompleted"
            final = events[-1]["payload"]
            final.pop("event_id")
            result = final["result"]
            assert (result["text"], result["model_calls"]) == ("WAITING", 2)
            assert result["status"] == "completed"
            if coding:
                assert checks == [True]
                assert (workspace / "note.txt").read_text() == "unchanged"
            result["statistics"] = {k: v for k, v in result["statistics"].items() if not k.endswith("_seconds")}
            for messages, tools, system in client.inputs:
                if coding:
                    assert {"read_file", "verify", "lookup"} <= {t["name"] for t in tools}
                    assert "Approval policy: never" in str(messages)
                    continue
                assert system == "You are a helpful assistant."
                assert [t["name"] for t in tools] == ["lookup"]
                header, separator, names = messages[0]["content"].partition("[Runtime request tools]")
                assert separator and ("Approval policy: never" if hosted else "explicitly authorized") in header
                messages[0]["content"] = names
        assert client.closed == 1 and h.cleanup["state"] == "clean"
        rows = journal_events(h.journal.path)
        kinds = [r["type"] for r in rows if r["type"] != "permission_mode_changed"]
        decision, = [r["payload"] for r in rows if r["type"] == "permission_decided"]
        assert decision["action"] == "allow" and decision["request"]["tool_name"] == "lookup"
        assert kinds.count("tool_started") == kinds.count("tool_completed") == 1
        assert kinds.count("turn_completed") == kinds.count("session_stopped") == 1
        results = [r["payload"]["message"] for r in rows if r["type"] == "tool_result_message"]
        return client.inputs, events, kinds, results, h.cleanup

    core = asyncio.run(run("core"))
    assert core == asyncio.run(run("app"))
    coding = asyncio.run(run("coding"))
    assert [e["type"] for e in coding[1]] == [e["type"] for e in core[1]]
    assert coding[3] == core[3]


def test_failed_host_configuration_releases_already_open_backend(tmp_path, monkeypatch):
    from forge import execution
    from forge.config import ConfigurationError

    root = tmp_path / "project"
    root.mkdir()
    closed = []
    original = execution.open_execution

    async def observe(*args, **kwargs):
        setup = await original(*args, **kwargs)
        close = setup.backend.close

        async def counted():
            closed.append(True)
            return await close()

        monkeypatch.setattr(setup.backend, "close", counted)
        return setup

    monkeypatch.setattr(execution, "open_execution", observe)
    opts = settings(tmp_path, root=root, models={"default": {}})
    with pytest.raises(ConfigurationError, match="reserved") as error:
        asyncio.run(HarnessSession.open(opts, model_client_factory=lambda *_: pytest.fail("created")))
    assert closed == [True]
    assert error.value.cleanup_report["state"] == "clean"


@pytest.mark.parametrize("coding", [False, True], ids=["neutral", "coding"])
def test_resume_queue_before_first_turn(tmp_path, coding):
    root = tmp_path / "project"
    root.mkdir()
    opts = settings(tmp_path, root=root) if coding else settings(tmp_path, agent=AgentDefinition.core("orders"))

    def start(**kw):
        return HarnessSession.open(opts, model_client_factory=lambda *a, **k: Offline(), **kw)

    async def run():
        async with await start(defer_new_session=True) as fresh:
            sid = fresh.session_id
            queued = fresh.queue_input("check order", follow_up=True)
        async with await start(continue_session=True) as resumed:
            assert resumed.session_id == sid
            assert [x["id"] for x in resumed.pending_inputs] == [queued]
            assert (await resumed.run_next()).text == "ok"
        async with await start(resume_identifier=sid) as reopened:
            assert not reopened.pending_inputs
            with pytest.raises(ValueError, match="No queued input"):
                await reopened.run_next()

    asyncio.run(run())
