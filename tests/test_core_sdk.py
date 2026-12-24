"""Core compositions use the production loop without a workspace or native worker."""
import asyncio
import subprocess
import sys
import textwrap

import pytest

from forge.api import AgentDefinition, HarnessSession, SessionOptions, RunProfile
from forge.config import ForgeConfig
from forge.runtime.state import ModelTextDelta, ModelResponseCompleted


class Model:
    model = 'offline'
    provider = 'anthropic'
    closed = False

    async def stream(self, messages, tools=None, system=None):
        assert tools == []
        yield ModelTextDelta('answer')
        yield ModelResponseCompleted('end_turn')

    async def aclose(self):
        self.closed = True


def test_core_prompt_across_sdk_json_and_cli(tmp_path):
    from forge.compositions import resolve_agent
    from forge.runtime.agent_loop import Conversation, load_system_prompt

    class Capture(Model):
        async def stream(self, messages, tools=None, system=None):
            self.prompt = system
            async for event in super().stream(messages, tools, system):
                yield event

    default = 'You are a helpful assistant.'
    cases = [
        (AgentDefinition.core(), default),
        (AgentDefinition(base='core'), default),
        (AgentDefinition.from_dict({'base': 'core'}), default),
        (resolve_agent('core', settings={}), default),
        (resolve_agent('notes', settings={'agents': {'notes': {'base': 'core'}}}), default),
        (AgentDefinition.core(system_prompt=''), ''),
        (AgentDefinition.from_dict({'base': 'core', 'system_prompt': 'Domain rules'}), 'Domain rules'),
    ]

    async def run():
        for agent, expected in cases:
            model = Capture()
            options = SessionOptions(agent=agent, data_root=tmp_path,
                config=ForgeConfig(api_key='fixture', model_id='offline'))
            async with await HarnessSession.open(options, model_client_factory=lambda *a, **kw: model) as session:
                await session.run('hello')
                assert model.prompt == expected, agent
                assert agent.system_prompt == expected
                assert session.conversation.context_root == tmp_path / 'agents' / agent.name

    asyncio.run(run())
    assert AgentDefinition(base='core').name == 'coding'  # Retain the existing storage scope.
    assert Conversation(client=Model(), coding=False).system_prompt == default
    assert Conversation(client=Model()).system_prompt == load_system_prompt()
    assert Conversation(client=Model(), system_prompt='custom').system_prompt == 'custom'


@pytest.mark.parametrize('approval', ['never', 'plan'])
def test_core_request_has_permissions_and_deadline_without_coding_guidance(tmp_path, approval):
    from time import monotonic
    from forge.agents import PluginSpec

    plugin = tmp_path / 'words'
    plugin.mkdir()
    (plugin / 'forge-plugin.json').write_text('{"api_version": 1, "id": "words"}')
    (plugin / 'plugin.py').write_text(
        'def activate(ctx, config):\n'
        '    ctx.register_tool("verify", "Verify a spelling", {"type":"object"}, lambda args: "ok")\n')

    class Reader(Model):
        async def stream(self, messages, tools=None, system=None):
            assert system == 'Check spelling.'
            assert [tool['name'] for tool in tools] == ['verify']
            text = '\n'.join(message['content'] for message in messages)
            assert '[Caller deadline]' in text and '[ForgeCode Permission Mode]' in text
            assert approval in text and 'this model request: verify' in text
            for phrase in ('repository', 'sandbox_permissions', 'Command lifetime', '[Execution resources]',
                           'Use verify for a check', '[Executed check state]', '[Acceptance reconciliation]'):
                assert phrase not in text
            yield ModelTextDelta('ok')
            yield ModelResponseCompleted('end_turn')

    async def run():
        agent = AgentDefinition(name='words', base='core', system_prompt='Check spelling.',
                                plugins=(PluginSpec(str(plugin), trusted=True),))
        options = SessionOptions(agent=agent, data_root=tmp_path / 'data', approval=approval,
                                 caller_deadline=monotonic() + 60,
                                 config=ForgeConfig(api_key='fixture', model_id='offline'))
        async with await HarnessSession.open(options, model_client_factory=lambda *a, **kw: Reader()) as session:
            assert (await session.run('Read this word.')).text == 'ok'

    asyncio.run(run())


def test_core_roundtrip_and_storage_scope(tmp_path):
    async def run():
        opts = SessionOptions(agent=AgentDefinition.core('notes'), data_root=tmp_path,
            config=ForgeConfig(api_key='fixture', model_id='offline'), profile=RunProfile(intent_routing=False))
        model = Model()
        async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: model) as session:
            assert session.backend is None
            assert session.conversation.registry.names == ()
            assert session.conversation.workspace_tracker is None
            assert session.conversation.task_manager is None
            assert session.conversation.working_state is None
            assert session.conversation.command_jobs is None
            assert session.conversation.context.repository is None
            assert (await session.run('hello')).text == 'answer'
            identity = session.session_id
            assert session.conversation.active_task is None
        assert model.closed
        async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: Model(),
                                             resume_identifier=identity) as session:
            assert len(session.conversation.messages) == 2
            assert (await session.run('again')).model_calls == 1
        from dataclasses import replace
        from forge.sessions.store import SessionNotFoundError
        with pytest.raises(SessionNotFoundError):
            await HarnessSession.open(replace(opts, agent=AgentDefinition.core('other')),
                model_client_factory=lambda *a, **k: Model(), resume_identifier=identity)
    asyncio.run(run())


def test_core_import_and_turn_without_optional_modules(tmp_path):
    code = textwrap.dedent('''
        import sys, importlib.abc, asyncio
        from pathlib import Path
        class Reject(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, *args):
                if fullname.split('.')[0] in {'anthropic', 'openai', 'mcp', 'typer', 'rich', 'prompt_toolkit', 'win32api', 'httpx', 'yaml'}:
                    raise ImportError('Optional dependency loaded: ' + fullname)
                if fullname.startswith(('forge.sandbox', 'forge.tasks', 'forge.skills',
                                        'forge.context.repository', 'forge.context.working', 'forge.runtime.jobs')):
                    raise ImportError('Optional domain loaded: ' + fullname)
        sys.meta_path.insert(0, Reject())
        from forge.api import AgentDefinition, HarnessSession, SessionOptions
        from forge.config import ForgeConfig
        from forge.runtime.state import ModelTextDelta, ModelResponseCompleted
        class Model:
            model = 'fixture'
            provider = 'anthropic'
            async def stream(self, **kwargs):
                yield ModelTextDelta('ok')
                yield ModelResponseCompleted('end_turn')
        async def main():
            opts = SessionOptions(agent=AgentDefinition.core(), data_root=Path(sys.argv[1]),
                config=ForgeConfig(api_key='fixture', model_id='fixture'))
            async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: Model()) as session:
                assert (await session.run('hello')).text == 'ok'
                source = session.session_id
                session.conversation.session_branch('branch')
                assert (await session.run('branch')).text == 'ok'
                session.conversation.session_clear()
                session.conversation.session_resume(source)
                assert len(session.conversation.messages) == 2
                assert session.conversation.checkpoint_store is None
        asyncio.run(main())
    ''')
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_core_business_plugins_do_not_load_coding_tools(tmp_path):
    # Probe in a clean interpreter: other tests intentionally import coding tools.
    code = textwrap.dedent('''
        import asyncio, sys
        from pathlib import Path
        from scripts.check_architecture import optional_domain
        from forge.api import HarnessSession, SessionOptions
        from forge.config import ForgeConfig
        from forge.delivery import load_definition
        from forge.runtime.state import ModelToolCallCompleted, ModelTextDelta, ModelResponseCompleted, ToolCall

        class Model:
            model = 'offline'
            provider = 'anthropic'
            called = False

            async def stream(self, messages, tools, system):
                if not self.called:
                    self.called = True
                    assert any(t['name'] == self.name for t in tools)
                    yield ModelToolCallCompleted(ToolCall(0, 'one', self.name, self.arguments))
                    yield ModelResponseCompleted('tool_use')
                else:
                    assert self.expected in str(messages[-1]), messages[-1]
                    yield ModelTextDelta('ok')
                    yield ModelResponseCompleted('end_turn')

        async def main():
            for name, tool, args, expected in (
                ('expenses', 'summarize_expenses', {'csv': 'category,amount\\ntravel,12.00\\n'}, '12.00'),
                ('notes', 'save_note', {'text': 'example'}, 'saved'),
            ):
                model = Model()
                model.name, model.arguments, model.expected = tool, args, expected
                agent = load_definition(Path('examples/agents') / name / 'agent.json', trust=True)
                options = SessionOptions(agent=agent, data_root=Path(sys.argv[1]),
                    config=ForgeConfig(api_key='fixture', model_id='offline'))
                async with await HarnessSession.open(options, model_client_factory=lambda *a, **kw: model) as session:
                    assert session.backend is None
                    assert (await session.run('check')).model_calls == 2
                    assert session.conversation.capabilities['delivery_repair']['supported'] is False
            unwanted = [name for name in sys.modules if optional_domain(name)]
            assert not unwanted, sorted(unwanted)
        asyncio.run(main())
    ''')
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_core_cancellation_closes_client(tmp_path):
    class Waiting(Model):
        async def stream(self, **kwargs):
            await asyncio.Event().wait()
            yield ModelTextDelta('unreachable')
    async def run():
        client = Waiting()
        session = await HarnessSession.open(SessionOptions(agent=AgentDefinition.core(), data_root=tmp_path,
            config=ForgeConfig(api_key='fixture', model_id='fixture')), model_client_factory=lambda *a, **k: client)
        task = asyncio.create_task(session.run('wait'))
        await asyncio.sleep(0.05)
        await session.close()
        assert task.cancelled() and client.closed
        assert not session.running
    asyncio.run(run())


def test_tool_selection_applies_to_task_tools_too(tmp_path):
    from forge.runtime.factory import create_runtime
    from forge.runtime.dependencies import RuntimeBindings
    conversation, _, _ = create_runtime(tmp_path, agent=AgentDefinition(tools=('read_file',)),
        bindings=RuntimeBindings(config=ForgeConfig(api_key='fixture', model_id='fixture'),
            data_root=tmp_path / 'data', model_client_factory=lambda *a, **k: Model(),
            trusted_extensions=False, intent_routing=False))
    assert conversation.registry.names == ('read_file',)
    assert not conversation.finish_protocol
    asyncio.run(conversation.runtime_close())


def test_read_only_catalog_does_not_import_unselected_tool_families(tmp_path):
    code = textwrap.dedent('''
        import sys
        from pathlib import Path
        from forge.tools import create_default_registry
        registry = create_default_registry(Path(sys.argv[1]), selected_tools=('read_file',))
        assert registry.names == ('read_file',)
        assert registry.definitions[0]['name'] == 'read_file'
        unexpected = set(sys.modules).intersection({
            'forge.tools.shell', 'forge.tools.git', 'forge.tools.verify', 'forge.tools.finish',
            'forge.tools.patch', 'forge.tools.search', 'forge.tools.image', 'forge.subagents.explore',
            'forge.skills', 'forge.tasks.manager',
        })
        assert not unexpected, sorted(unexpected)
    ''')
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_coding_features_and_tool_constructors_are_optional(tmp_path, monkeypatch):
    from forge.runtime.factory import create_runtime
    from forge.runtime.dependencies import RuntimeBindings
    from forge.tools.shell import RunCommandTool
    from forge.skills import SkillManager
    def unwanted(*args, **kwargs):
        raise AssertionError('Unselected capability was constructed')
    monkeypatch.setattr(RunCommandTool, '__init__', unwanted)
    monkeypatch.setattr(SkillManager, '__init__', unwanted)
    agent = AgentDefinition(features=(), tools=('read_file',))
    assert AgentDefinition.from_dict(agent.as_dict()) == agent
    conversation, _, _ = create_runtime(tmp_path, agent=agent,
        bindings=RuntimeBindings(config=ForgeConfig(api_key='fixture', model_id='fixture'),
            data_root=tmp_path / 'data', model_client_factory=lambda *a, **k: Model()))
    assert conversation.registry.names == ('read_file',)
    assert conversation.task_manager is None and conversation.command_jobs is None
    assert conversation.context.repository is None and conversation.checkpoint_store is None
    assert conversation.hook_manager is None and conversation.mcp_manager is None
    asyncio.run(conversation.runtime_close())


def test_failed_assembly_closes_each_client_and_preserves_original_error(tmp_path):
    class FailingClose(Model):
        closes = 0
        async def aclose(self):
            self.closes += 1
            raise OSError('close failed')
    client = FailingClose()
    def broken(scope, *, bindings, **kwargs):
        bindings.model_client_factory(bindings.config)
        bindings.model_client_factory(bindings.config)
        raise ValueError('assembly failed')
    async def run():
        opts = SessionOptions(agent=AgentDefinition.core(), data_root=tmp_path,
            config=ForgeConfig(api_key='fixture', model_id='fixture'))
        with pytest.raises(ValueError, match='assembly failed') as caught:
            await HarnessSession.open(opts, model_client_factory=lambda *a, **k: client,
                                      runtime_factory=broken)
        assert client.closes == 1
        assert caught.value.cleanup_report == {'state': 'unknown', 'client_close_errors': ['OSError']}
    asyncio.run(run())
