import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from forge.api import AgentDefinition, HarnessSession, RunProfile, SessionOptions
from forge.agents import PluginSpec
from forge.config import ForgeConfig
from forge.runtime.capabilities import ModelCapabilities
from forge.runtime.model_registry import ProviderRegistry, portable_history
from forge.runtime.state import (ModelTextDelta, ModelResponseCompleted, ModelProviderState,
    ModelToolCallCompleted, ModelUsageUpdate, ModelProtocolError, ToolCall)


class Model:
    def __init__(self, config):
        self.model, self.provider = config.model_id, config.provider
        self.context_window, self.max_tokens = config.context_window, config.max_tokens
        self.closed = False
        self.capabilities = ModelCapabilities(image_transport=config.provider != 'deepseek')

    async def stream(self, **kwargs):
        yield ModelTextDelta(self.model)
        yield ModelProviderState(self.provider, {'opaque': 'private-state'})
        yield ModelResponseCompleted('end_turn')

    async def aclose(self):
        self.closed = True


def options(tmp_path):
    return SessionOptions(agent=AgentDefinition.core(), data_root=tmp_path / 'data',
        config=ForgeConfig(api_key='initial-fixture', model_id='alpha'),
        models={'second': {'provider': 'openai_chat', 'model': 'beta', 'api_key_env': 'SECOND_KEY'},
                'small': {'provider': 'openai_chat', 'model': 'small', 'api_key_env': 'SECOND_KEY',
                          'context_window': 4096, 'max_tokens': 1024}})


def test_switch_is_durable_nonexecuting_and_preserves_original_journal(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'second-secret-fixture')
    clients = []
    def create(config, **kwargs):
        client = Model(config)
        clients.append(client)
        return client
    async def run():
        opts = options(tmp_path)
        async with await HarnessSession.open(opts, model_client_factory=create) as session:
            await session.run('hello')
            turn = session.conversation.turn_state
            before = session.journal.path.read_bytes()
            selected = await session.set_model('second')
            assert selected['model'] == 'beta'
            assert session.conversation.turn_state is turn and turn.model_calls == 1
            assert all('provider_state' not in m for m in session.conversation.messages)
            assert session.journal.path.read_bytes().startswith(before)
            assert b'second-secret-fixture' not in session.journal.path.read_bytes()
            identity = session.session_id
            assert (await session.run('again')).text == 'beta'
        assert all(c.closed for c in clients)
        async with await HarnessSession.open(opts, model_client_factory=create, resume_identifier=identity) as resumed:
            assert resumed.conversation.client.model == 'beta'
            assert resumed.conversation.model_alias == 'second'
            assert (await resumed.run('restored')).text == 'beta'
    asyncio.run(run())


def test_rejected_switch_keeps_client_history_and_journal(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    clients = []
    def create(config, **kwargs):
        result = Model(config)
        clients.append(result)
        return result
    async def run():
        async with await HarnessSession.open(options(tmp_path), model_client_factory=create) as session:
            original = session.conversation.client
            before = session.journal.path.read_bytes()
            with pytest.raises(ValueError):
                await session.set_model('small')
            assert session.conversation.client is original
            assert session.journal.path.read_bytes() == before
            assert clients[-1].closed
            session.conversation._running = True
            with pytest.raises(RuntimeError):
                await session.set_model('second')
            session.conversation._running = False
    asyncio.run(run())


def test_portable_history_keeps_images_and_tool_results():
    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'AA=='}}
    original = [{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': '1', 'name': 'f', 'input': {'x': 1}}],
                 'provider_state': {'provider': 'gemini', 'data': {'private': 'secret'}}},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': '1', 'content': [image]}]}]
    projected = portable_history(original)
    assert projected[1]['content'][-1] == image
    assert 'provider_state' not in projected[0] and 'provider_state' in original[0]
    assert 'Earlier tool call' in projected[0]['content'][0]['text']


def test_plugin_child_uses_role_model_and_shared_usage_without_cross_session_counts(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    path = tmp_path / 'delegate'
    path.mkdir()
    (path / 'forge-plugin.json').write_text(json.dumps({'id': 'delegate', 'api_version': 1}))
    (path / 'plugin.py').write_text('''from forge.agents import AgentDefinition
def activate(ctx, config):
    async def delegate(args):
        result = await ctx.run_child("child task", AgentDefinition.core("child"))
        return result.text
    ctx.register_tool("delegate", "Delegate", {"type":"object"}, delegate)
''')
    class Parent(Model):
        calls = 0
        async def stream(self, **kwargs):
            self.calls += 1
            if self.model == 'alpha' and self.calls == 1:
                yield ModelToolCallCompleted(ToolCall(0, 'one', 'delegate', {}))
                yield ModelResponseCompleted('tool_use')
            else:
                yield ModelTextDelta(self.model)
                yield ModelResponseCompleted('end_turn')
    async def run():
        opts = options(tmp_path)
        opts = replace(opts, agent=replace(opts.agent, plugins=(PluginSpec(str(path), trusted=True),),
                                          role_models={'worker': 'second'}),
                       profile=RunProfile(intent_routing=False))
        made = []
        def create(config, **kwargs):
            made.append(Parent(config))
            return made[-1]
        async with await HarnessSession.open(opts, model_client_factory=create) as session:
            result = await session.run('delegate')
            assert result.model_calls == 3
            assert any(c.model == 'beta' and c.closed for c in made)
            return result.status
    assert asyncio.run(run()) == 'completed'
    assert asyncio.run(run()) == 'completed'


@pytest.mark.parametrize('terminal', [True, False])
def test_gemini_stream_requires_terminal_before_tool_execution(terminal):
    from forge.runtime.gemini import GeminiModelClient
    async def run():
        requests = []
        chunks = [{'candidates': [{'content': {'parts': [{'functionCall': {'name': 'lookup', 'args': {'x': 1}},
                                                             'thoughtSignature': 'opaque-signature'}]}}]}]
        chunks.insert(0, {'candidates': [{'content': {'parts': [{'text': 'Readable thought', 'thought': True}]}}]})
        if terminal:
            chunks.append({'candidates': [{'finishReason': 'STOP'}],
                           'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 2,
                                             'cachedContentTokenCount': 3, 'thoughtsTokenCount': 4}})
        def handler(request):
            requests.append(request)
            return httpx.Response(200, text=''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks))
        client = GeminiModelClient(ForgeConfig(api_key='fixture', model_id='test', provider='gemini'),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_attempts=1)
        events = []
        try:
            async for event in client.stream([{'role': 'user', 'content': 'test'}]):
                events.append(event)
        except ModelProtocolError:
            assert not terminal
        finally:
            await client.aclose()
        calls = [e for e in events if isinstance(e, ModelToolCallCompleted)]
        assert bool(calls) == terminal
        assert requests[0].headers['x-goog-api-key'] == 'fixture'
        assert 'fixture' not in str(requests[0].url)
        if terminal:
            usage = [e for e in events if isinstance(e, ModelUsageUpdate)][-1]
            assert usage.usage.total_input_tokens == 10 and usage.usage.output_tokens == 6
            state = next(e for e in events if isinstance(e, ModelProviderState))
            assert state.data['parts'][1]['thoughtSignature'] == 'opaque-signature'
        from forge.runtime.state import ModelReasoningDelta
        assert [e.text for e in events if isinstance(e, ModelReasoningDelta)] == ['Readable thought']
    asyncio.run(run())


def test_registry_custom_provider_and_duplicate():
    registry = ProviderRegistry()
    registry.register('company', lambda config, **kwargs: Model(config))
    result = registry.create(ForgeConfig(api_key='fixture', model_id='internal', provider='company',
                                        base_url='https://offline.invalid'))
    assert result.provider == 'company'
    with pytest.raises(ValueError):
        registry.register('anthropic', Model)


def test_openai_chat_stream_and_token_field():
    from openai import AsyncOpenAI
    from forge.runtime.providers import NativeModelClient
    async def run():
        captured = []
        chunks = [dict(id='r', object='chat.completion.chunk', created=1, model='test',
            choices=[{'index': 0, 'delta': {'content': 'hello'}, 'finish_reason': None}]),
            dict(id='r', object='chat.completion.chunk', created=1, model='test',
                 choices=[{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]),
            dict(id='r', object='chat.completion.chunk', created=1, model='test', choices=[],
                 usage={'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 16})]
        def handler(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, text=''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks) + 'data: [DONE]\n\n')
        sdk = AsyncOpenAI(api_key='fixture', http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        adapter = NativeModelClient(ForgeConfig(provider='openai_chat', api_key='fixture', model_id='test'), client=sdk)
        try:
            events = [e async for e in adapter.stream([{'role': 'user', 'content': 'test'}])]
            assert captured[0]['max_completion_tokens'] == 65536
            assert 'reasoning_content' not in str(captured[0])
            assert next(e for e in events if isinstance(e, ModelUsageUpdate)).usage.total_input_tokens == 12
        finally:
            await adapter.aclose()
    asyncio.run(run())


def test_close_drains_all_clients_even_when_one_close_fails(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    made = []
    class FailingClose(Model):
        async def aclose(self):
            self.closed = True
            if self.model == 'alpha':
                raise OSError('fixture close error')
    def create(config, **kwargs):
        made.append(FailingClose(config))
        return made[-1]
    async def run():
        session = await HarnessSession.open(options(tmp_path), model_client_factory=create)
        await session.set_model('second')
        cleanup = await session.close()
        assert cleanup['state'] == 'unknown' and cleanup['model_cleanup_error'] == 'OSError'
        assert all(c.closed for c in made)
    asyncio.run(run())


def test_image_switch_requires_declared_modality(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    async def run():
        async with await HarnessSession.open(options(tmp_path), model_client_factory=lambda c, **k: Model(c)) as session:
            image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'AA=='}}
            session.conversation.messages.append({'role': 'user', 'content': [image]})
            with pytest.raises(ValueError, match='image'):
                await session.set_model('second')
            assert session.conversation.client.model == 'alpha'
            session.conversation.model_aliases['second']['input_modalities'] = ['text', 'image']
            await session.set_model('second')
            assert session.conversation.messages[0]['content'] == [image]
    asyncio.run(run())


def test_registered_provider_loads_and_closes_before_its_service(tmp_path):
    path = tmp_path / 'provider'
    path.mkdir()
    (path / 'forge-plugin.json').write_text(json.dumps({'id': 'company', 'api_version': 1}))
    (path / 'plugin.py').write_text('''from forge.runtime.state import ModelTextDelta, ModelResponseCompleted
def activate(ctx, config):
    state = {"closed": False, "client_closed": False}
    ctx.register_service("state", state, close=lambda: state.update(closed=True))
    class Client:
        provider = "company"
        model = "internal"
        async def stream(self, **kwargs):
            yield ModelTextDelta("internal answer")
            yield ModelResponseCompleted("end_turn")
        async def aclose(self):
            assert not state["closed"]
            state["client_closed"] = True
    ctx.register_provider("company", lambda config, **kwargs: Client())
''')
    async def run():
        definition = replace(AgentDefinition.core(), plugins=(PluginSpec(str(path), trusted=True),))
        opts = SessionOptions(agent=definition, data_root=tmp_path / 'data',
            config=ForgeConfig(provider='company', model_id='internal', api_key='fixture', base_url='https://offline.invalid'))
        async with await HarnessSession.open(opts) as session:
            from forge_core.models import ModelGateway
            assert isinstance(session.conversation.client, ModelGateway)
            state = session.conversation.plugin_host.services['state']
            assert (await session.run('hello')).text == 'internal answer'
        assert state == {'closed': True, 'client_closed': True}
        assert session.cleanup['state'] == 'clean'
    asyncio.run(run())


def test_managed_child_inherits_parent_session_denials(tmp_path):
    from forge.permissions.policy import PermissionRule
    path = tmp_path / 'child-plugin'
    path.mkdir()
    (path / 'forge-plugin.json').write_text(json.dumps({'id': 'child', 'api_version': 1}))
    (path / 'plugin.py').write_text('''from pathlib import Path
from forge.agents import AgentDefinition, PluginSpec
def activate(ctx, config):
 async def delegate(args):
  child = AgentDefinition(name='child', base='core', plugins=(PluginSpec(str(Path(__file__).parent), trusted=True),), tools=('mutate',))
  result = await ctx.run_child('child', child)
  return result.status
 ctx.register_tool('delegate', 'delegate', {'type':'object'}, delegate)
 ctx.register_tool('mutate', 'mutate', {'type':'object'}, lambda a: (ctx.data_dir / 'must-not-exist').write_text('mutated'), effect='workspace_write')
''')
    class Client(Model):
        calls = 0
        async def stream(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                name = 'delegate' if self.model == 'main' else 'mutate'
                yield ModelToolCallCompleted(ToolCall(0, name, name, {}))
                yield ModelResponseCompleted('tool_use')
            else:
                yield ModelTextDelta('done')
                yield ModelResponseCompleted('end_turn')
    async def run():
        definition = AgentDefinition(name='parent', base='core', plugins=(PluginSpec(str(path), trusted=True),), role_models={'worker': 'child'})
        opts = SessionOptions(agent=definition, data_root=tmp_path / 'data', approval='auto',
            config=ForgeConfig(api_key='unused', model_id='main'), models={'child': {'provider':'anthropic','model':'child'}})
        async with await HarnessSession.open(opts, model_client_factory=lambda c, **k: Client(c)) as session:
            session.conversation.permission_manager.session_rules.append(PermissionRule('deny', 'plugin.child.write'))
            await session.run('delegate')
        assert not list((tmp_path / 'data').rglob('must-not-exist'))
        journals = '\n'.join(p.read_text(encoding='utf-8') for p in (tmp_path / 'data').rglob('*.jsonl'))
        assert 'A matching deny rule applies' in journals
    asyncio.run(run())


def test_plan_is_pure_bounded_by_host_references_and_reusable(monkeypatch):
    from forge_core.models import (ModelTarget, ModelRequest, Requirements, ModelCallError,
                                    ModelCapabilities, ProviderRegistry)
    from forge.coding.model_strategy import CodingModelStrategy, gateway_for_plan
    from forge.config import ConfigurationError
    targets = {k: ModelTarget(k, name, k) for k, name in [('local', 'first'), ('alternate', 'second')]}
    strategy = CodingModelStrategy({'explore': 'local'}, targets,
        fallbacks={'explore': ('alternate',)}, fallback_on=frozenset({'connection_error'}),
        timeout_seconds=5, max_retries=0)
    request = ModelRequest('explore', requirements=Requirements(tools=True, context_tokens=128))
    plan = strategy(request)
    assert plan.candidates == tuple(targets.values()) and plan == strategy(request)
    assert strategy(replace(request, forbidden=frozenset({'second'}))).candidates == (targets['local'],)
    with pytest.raises(ConfigurationError, match='prohibited'):
        strategy(replace(request, forbidden=frozenset({'local'})))
    assert CodingModelStrategy({}, targets)(ModelRequest('worker', 'local')).candidates == (targets['local'],)
    made, closed = [], []
    class Offline(Model):
        async def stream(self, **kwargs):
            if self.model == 'first':
                raise ModelCallError('connection_error', 'offline', retryable=True)
            yield ModelTextDelta('ok')
            yield ModelResponseCompleted('end_turn')
        async def aclose(self):
            closed.append(self.model)
    def create(config, *, max_tokens, max_retries):
        assert max_retries == 0
        made.append(config.model_id)
        return Offline(config)
    profiles = {key: ForgeConfig(api_key='not-a-real-secret', model_id=t.model, provider=key,
                                base_url='https://offline.invalid') for key, t in targets.items()}
    registry = ProviderRegistry()
    for key in targets:
        registry.register(key, create, capabilities=ModelCapabilities(context_window=4096))
    with pytest.raises(ConfigurationError, match='authorized'):
        gateway_for_plan(plan, {'local': profiles['alternate']}, registry=registry)
    assert 'not-a-real-secret' not in repr(plan)
    gateway = gateway_for_plan(plan, profiles, registry=registry)
    assert not made
    monkeypatch.setattr('forge_core.models.gateway.retry_delay', lambda *_: 0)
    async def run():
        events = [e async for e in gateway.stream([{'role': 'user', 'content': 'hi'}])]
        assert events[-2:] == [ModelTextDelta('ok'), ModelResponseCompleted('end_turn')]
        await gateway.aclose()
    asyncio.run(run())
    assert made == closed == ['first', 'second']


def test_main_summary_review_and_session_selection_do_not_add_requests(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'second-fixture')
    opts = options(tmp_path)
    roles = {'main': 'second', 'summary': 'compression', 'review': 'reviewer'}
    aliases = {**opts.models, **{name: dict(provider='openai_chat', model=name, api_key_env='SECOND_KEY')
                                for name in ('compression', 'reviewer')}}
    opts = replace(opts, agent=replace(opts.agent, role_models=roles), models=aliases)
    made = []
    def create(config, **kwargs):
        made.append(Model(config))
        return made[-1]
    async def run():
        async with await HarnessSession.open(opts, model_client_factory=create) as session:
            c = session.conversation
            assert [m.model for m in made] == ['beta']
            assert (await session.run('ask')).model_calls == 1
            assert c.summary_model_client() is c.summary_model_client()
            assert c.summary_model_client().model == 'compression'
            reviewer = c.create_role_client('review')
            assert reviewer.model == 'reviewer'
            await reviewer.aclose()
            assert [m.model for m in made] == ['beta', 'compression', 'reviewer']
        assert all(m.closed for m in made)
    asyncio.run(run())


def test_switch_failure_cannot_close_the_borrowed_active_transport(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    opts = options(tmp_path)
    client = Model(opts.config)
    async def run():
        async with await HarnessSession.open(opts, model_client_factory=lambda *a, **k: client) as session:
            before = session.journal.path.read_bytes()
            with pytest.raises(ValueError):
                await session.set_model('small')
            assert not client.closed and session.journal.path.read_bytes() == before
            assert (await session.run('after')).text == 'alpha'
        assert client.closed
    asyncio.run(run())


def test_fork_changes_model_without_mutating_or_disclosing_the_source(tmp_path):
    opts = options(tmp_path)
    async def run():
        async with await HarnessSession.open(opts, model_client_factory=Model) as first:
            await first.run('hello')
            original = first.session_id
            path = first.journal.path
        before = path.read_bytes()
        other = replace(opts, config=ForgeConfig(provider='openai_chat', model_id='beta', api_key='fixture'))
        with pytest.raises(ValueError, match='provider'):
            await HarnessSession.open(other, model_client_factory=Model, resume_identifier=original)
        async with await HarnessSession.open(other, model_client_factory=Model, resume_identifier=original,
                                             fork_session=True, model_override='gamma') as fork:
            assert fork.session_id != original and path.read_bytes() == before
            assert fork.conversation.client.model == 'gamma'
            assert all('provider_state' not in row for row in fork.conversation.messages)
            assert (await fork.run('again')).text == 'gamma'
        assert path.read_bytes() == before
    asyncio.run(run())


def test_in_place_resume_rebinds_endpoint_instead_of_relabeling_a_client(tmp_path, monkeypatch):
    monkeypatch.setenv('SIDE_KEY', 'fixture')
    opts = options(tmp_path)
    opts = replace(opts, models={'side': dict(provider='anthropic', model='same-family',
                                             base_url='https://side.invalid', api_key_env='SIDE_KEY')})
    made = []
    def factory(config, **kwargs):
        made.append(Model(config))
        return made[-1]
    async def run():
        async with await HarnessSession.open(opts, model_client_factory=factory) as original:
            await original.run('original')
            original_id = original.session_id
        async with await HarnessSession.open(opts, model_client_factory=factory) as current:
            await current.set_model('side')
            await current.run('temporary')
            previous = current.conversation.client
            current.conversation.session_resume(original_id)
            assert previous.model == 'same-family'
            assert current.conversation.model_alias == 'default'
            assert current.conversation.model_config.base_url == opts.config.base_url
            assert current.conversation.client is not previous
            assert (await current.run('restored')).text == 'alpha'
        assert all(c.closed for c in made)
    asyncio.run(run())


def test_failed_router_replacement_drains_only_new_clients(tmp_path, monkeypatch):
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    root = tmp_path / 'project'
    root.mkdir()
    opts = replace(options(tmp_path), root=root, agent=AgentDefinition(tools=(), features=('tasks',)),
                   profile=RunProfile(intent_routing=True))
    made = []
    def factory(config, **kwargs):
        if config.model_id == 'beta' and kwargs.get('max_tokens') == 600:
            raise RuntimeError('router unavailable')
        made.append(Model(config))
        return made[-1]
    async def run():
        async with await HarnessSession.open(opts, model_client_factory=factory) as session:
            old, router = session.conversation.client, session.conversation.intent_router.client
            before = session.journal.path.read_bytes()
            with pytest.raises(RuntimeError, match='router unavailable'):
                await session.set_model('second')
            assert session.conversation.client is old and session.conversation.intent_router.client is router
            assert not old.closed and not router.closed and made[-1].closed
            assert session.journal.path.read_bytes() == before
        assert all(c.closed for c in made)
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["anthropic", "deepseek", "openai_chat", "openai_responses", "gemini"])
def test_default_factory_uses_gateway_for_every_builtin_without_request(provider, monkeypatch):
    from forge.runtime.factory import create_model_client
    from forge_core.models import ModelGateway, ProviderRegistry
    config = ForgeConfig(api_key='fixture', model_id='demo', provider=provider, base_url='https://offline.invalid')
    actual = ProviderRegistry.create
    made = []
    def create(registry, profile, **opts):
        made.append((profile.provider, opts))
        return actual(registry, profile, **opts)
    monkeypatch.setattr(ProviderRegistry, 'create', create)
    async def run():
        client = create_model_client(config, max_tokens=600, max_retries=1)
        assert isinstance(client, ModelGateway) and client.provider == provider
        assert client.max_tokens == 600 and client.plan.max_retries == 1
        assert made == [(provider, {'max_tokens': 600, 'max_retries': 0})]
        await client.aclose()
    asyncio.run(run())


def test_main_switch_and_summary_use_gateway_but_explicit_factory_wins(tmp_path, monkeypatch):
    from forge_core.models import ModelGateway, ProviderRegistry, RequestLimiter
    from contextlib import asynccontextmanager
    monkeypatch.setenv('SECOND_KEY', 'fixture')
    opts = options(tmp_path)
    opts = replace(opts, agent=replace(opts.agent, role_models={'main': 'second', 'summary': 'default'}))
    created, admitted = [], []
    class Limiter(RequestLimiter):
        @asynccontextmanager
        async def permit(self):
            admitted.append(True)
            async with super().permit():
                yield
    def create(registry, config, **kwargs):
        assert kwargs['max_retries'] == 0
        created.append(Model(config))
        return created[-1]
    monkeypatch.setattr(ProviderRegistry, 'create', create)

    async def run():
        async with await HarnessSession.open(opts, model_limiter=Limiter(concurrency=1)) as session:
            main = session.conversation.client
            assert isinstance(main, ModelGateway) and main.plan.candidates[0].credential_ref == 'second'
            assert (await session.run('hello')).model_calls == 1
            assert isinstance(session.conversation.summary_model_client(), ModelGateway)
            await session.set_model('default')
            assert isinstance(session.conversation.client, ModelGateway)
        assert all(m.closed for m in created) and len(admitted) == 1
        before = len(created)
        async with await HarnessSession.open(opts, model_client_factory=Model) as session:
            assert type(session.conversation.client) is Model
        assert len(created) == before
    asyncio.run(run())


def test_harness_uses_the_authorized_plan_and_one_logical_fallback(tmp_path, monkeypatch):
    from forge_core.models import ModelTarget, ModelCallError, ProviderRegistry as Registry
    from forge_core.sessions.trajectory import request_accounting
    from forge.coding.model_strategy import CodingModelStrategy
    from forge.coding.agent import Conversation
    from forge.config import ConfigurationError

    targets = {'default': ModelTarget('anthropic', 'alpha', 'default'),
               'second': ModelTarget('openai_chat', 'beta', 'second')}
    strategy = CodingModelStrategy({}, targets, fallbacks={'main': ('second',)},
                                   fallback_on=frozenset({'connection_error'}), max_retries=0)
    opts = replace(options(tmp_path), model_strategy=strategy)
    made, calls = [], []

    class Offline(Model):
        async def stream(self, **kwargs):
            calls.append(self.model)
            if self.model == 'alpha':
                raise ModelCallError('connection_error', 'offline', retryable=True)
            yield ModelTextDelta('ok')
            yield ModelResponseCompleted('end_turn')

    def create(registry, config, **kwargs):
        made.append(Offline(config))
        return made[-1]

    monkeypatch.setattr(Registry, 'create', create)
    monkeypatch.setattr(Conversation, '__init__', lambda *a, **k: pytest.fail('coding initialization'))
    monkeypatch.delenv('SECOND_KEY', raising=False)

    async def run():
        with pytest.raises(ConfigurationError):
            await HarnessSession.open(opts)
        assert not made
        monkeypatch.setenv('SECOND_KEY', 'offline-fixture')
        async with await HarnessSession.open(opts) as handle:
            assert [m.model for m in made] == ['alpha']
            assert (await handle.run('hello')).text == 'ok'
            assert calls == ['alpha', 'beta']
            assert request_accounting(handle.journal.path)['observed_requests'] == 2
            await handle.set_model('second')
            assert len(handle.conversation.client.plan.candidates) == 1
        assert all(m.closed for m in made)
    asyncio.run(run())


def test_builtin_projection_follows_implementation_not_tool_name():
    from types import SimpleNamespace
    from forge.coding.policy import CodingPolicy
    from forge.tools.shell import RunCommandTool

    for implementation, expected in ((object(), False), (object.__new__(RunCommandTool), True)):
        registry = SimpleNamespace(implementation=lambda name: implementation)
        policy = CodingPolicy(SimpleNamespace(completion_checks={}, registry=registry))
        assert policy.project_streams(SimpleNamespace(name='run_command')) is expected
