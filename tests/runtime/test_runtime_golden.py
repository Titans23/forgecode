"""Small, hand-authored contracts for the offline Core loop and its Journal."""
import asyncio
import json
from pathlib import Path

import pytest

from forge.agents import AgentDefinition, PluginSpec
from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.runtime.state import ModelResponseCompleted, ModelTextDelta, ModelToolCallCompleted, ToolCall
from forge.sessions.store import SessionError, SessionStore
from forge.sessions.trajectory import journal_events


GOLDEN = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/runtime_v1.json').read_text(encoding='utf-8'))
QUESTION = '订单 DEMO-01 发货了吗？'


@pytest.fixture(autouse=True)
def private_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('FORGE_DATA_DIR', str(tmp_path / 'settings'))
    monkeypatch.setattr('forge.config.FORGECODE_ENV_PATH', tmp_path / 'user.env')


@pytest.fixture
def order_plugin(tmp_path):
    plugin = tmp_path / 'plugin'
    plugin.mkdir()
    (plugin / 'forge-plugin.json').write_text(json.dumps({
        'api_version': 1, 'id': 'offline-order', 'entry_point': 'plugin.py:activate', 'files': ['plugin.py'],
    }), encoding='utf-8')
    (plugin / 'plugin.py').write_text("""
def activate(ctx, config):
    orders = {'DEMO-01': 'SHIPPED' if config['shipped'] else 'WAITING'}
    calls = []
    ctx.register_service('probe', {'directory': ctx.data_dir, 'calls': calls})

    def lookup(args):
        calls.append(args['orderNo'])
        return orders[args['orderNo']]

    ctx.register_tool('orders_read', 'Look up a synthetic order', {
        'type': 'object', 'required': ['orderNo'], 'additionalProperties': False,
        'properties': {'orderNo': {'type': 'string', 'enum': ['DEMO-01']}},
    }, lookup, effect='read_only')
""", encoding='utf-8')
    return plugin


def tool_reply(message):
    block, = message['content']
    assert block['type'] == 'tool_result' and block['tool_use_id'] == 'query1'
    result = json.loads(block['content'])
    assert result['success'] and not block['is_error']
    return result['content']


def trace(path):
    """Project stable fields in file order, without IDs, timings or local paths."""
    events = []
    for event in journal_events(path):
        kind, payload = event['type'], event['payload']
        if kind == 'user_message':
            events.append([kind, payload['message']['content']])
        elif kind == 'model_request_started':
            events.append([kind, payload['ordinal']])
        elif kind == 'model_request_finished':
            events.append([kind, payload['outcome'], payload['stop_reason']])
        elif kind in ('tool_requested', 'tool_started'):
            events.append([kind, payload['name'], payload['arguments']])
        elif kind == 'tool_completed':
            assert payload['success']
            events.append([kind, payload['name'], payload['status'], payload['result']['content']])
        elif kind == 'tool_result_message':
            events.append([kind, tool_reply(payload['message'])])
        elif kind == 'turn_completed':
            events.append([kind, payload['status'], payload['text']])
        elif kind == 'turn_cancelled':
            events.append([kind, payload['source']])
    return events


class ScriptedModel:
    model = 'offline'
    closed = False
    requested = False

    async def stream(self, messages, tools, system):
        if not tools:
            yield ModelTextDelta('你好。')
        elif not self.requested:
            assert [tool['name'] for tool in tools] == ['orders_read']
            self.requested = True
            yield ModelToolCallCompleted(ToolCall(0, 'query1', 'orders_read', {'orderNo': 'DEMO-01'}))
            yield ModelResponseCompleted('tool_use')
            return
        else:
            status = tool_reply(messages[-1])
            yield ModelTextDelta({'WAITING': '订单未发货。', 'SHIPPED': '订单已发货。'}[status])
        yield ModelResponseCompleted('end_turn')

    async def aclose(self):
        self.closed = True


def open_core(root, model, *, name='demo', plugins=()):
    options = SessionOptions(data_root=root, agent=AgentDefinition(name=name, base='core', plugins=plugins),
                             config=ForgeConfig(api_key='unused', model_id='offline'))
    return HarnessSession.open(options, model_client_factory=lambda *args, **kwargs: model)


@pytest.mark.parametrize('shipped,case', [(False, 'waiting'), (True, 'shipped')])
def test_order_lookup(tmp_path, order_plugin, shipped, case):
    async def run():
        spec = PluginSpec(str(order_plugin), trusted=True, config={'shipped': shipped})
        async with await open_core(tmp_path / 'data', ScriptedModel(), plugins=(spec,)) as session:
            assert session.backend is None
            result = await session.run(QUESTION)
            assert result.model_calls == 2 and len(result.tool_calls) == 1
            assert session.service('probe')['calls'] == ['DEMO-01']
        assert trace(session.journal.path) == GOLDEN[case]
        assert result.text == GOLDEN[case][-1][-1]

    asyncio.run(run())


@pytest.mark.parametrize('shared', [True, False])
def test_plugin_directory_and_session_journals(tmp_path, order_plugin, shared):
    async def inspect(root, name):
        spec = PluginSpec(str(order_plugin), trusted=True, config={'shipped': False})
        async with await open_core(root, ScriptedModel(), name=name, plugins=(spec,)) as session:
            await session.run(QUESTION)
            directory = session.service('probe')['directory']
            assert directory.samefile(root / 'plugins' / 'offline-order')
            assert session.journal.path.resolve().is_relative_to(root.resolve())
            return directory, session.journal.path

    async def run():
        first, log_a = await inspect(tmp_path / 'a', 'agent-a')
        second, log_b = await inspect(tmp_path / ('a' if shared else 'b'), 'agent-b')
        assert first.samefile(second) == shared
        assert not log_a.samefile(log_b)

    asyncio.run(run())


def test_plain_chat(tmp_path):
    async def run():
        async with await open_core(tmp_path / 'data', ScriptedModel()) as session:
            result = await session.run('你好')
            assert result.model_calls == 1 and not result.tool_calls
        assert trace(session.journal.path) == GOLDEN['chat']

    asyncio.run(run())


def test_cancel_before_first_response(tmp_path):
    async def run():
        started = asyncio.Event()

        class WaitingModel(ScriptedModel):
            async def stream(self, **kwargs):
                started.set()
                await asyncio.Event().wait()
                yield ModelTextDelta('unreachable')

        model = WaitingModel()
        async with await open_core(tmp_path / 'data', model) as session:
            async with asyncio.timeout(10):
                task = asyncio.create_task(session.run('wait'))
                await started.wait()
                assert session.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not session.running
        assert model.closed
        assert trace(session.journal.path) == GOLDEN['early_cancel']

    asyncio.run(run())


def test_restore_legacy_journal_without_rewriting(tmp_path):
    store = SessionStore(tmp_path, data_root=tmp_path / 'data')
    store.directory.mkdir(parents=True)
    identity = 'session-' + '1' * 24
    path = store.directory / f'{identity}.jsonl'
    # Write a fixed v1 input independent of the current Journal writer.
    events = [
        ('session_started', {'cwd': str(tmp_path), 'model': 'offline'}),
        ('user_message', {'message': {'role': 'user', 'content': 'previous question'}}),
        ('assistant_message', {'message': {'role': 'assistant', 'content': 'previous answer'}}),
    ]
    with path.open('w', encoding='utf-8') as file:
        for i, (kind, payload) in enumerate(events, 1):
            file.write(json.dumps({
                'schema_version': 1, 'session_id': identity, 'sequence': i, 'uuid': str(i),
                'parent_uuid': str(i - 1) if i > 1 else None, 'timestamp': '2020-01-01T00:00:00Z',
                'type': kind, 'payload': payload,
            }) + '\n')
    original = path.read_bytes()
    state, journal = store.open(identity)
    assert {'read_only': journal.read_only, 'messages': list(state.messages)} == GOLDEN['legacy']
    with pytest.raises(SessionError, match='read-only'):
        journal.record_resumed()
    fork = store.fork(state, messages=list(state.messages), task=None, model='offline')
    assert store.load(fork.session_id).messages == state.messages
    assert path.read_bytes() == original
