"""Public entry and benchmark use the same real host tools, without model APIs."""
import asyncio
import pytest

from benchmark.harbor.run_forge import run_turn
from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.runtime.dependencies import RuntimeBindings
from forge.runtime.state import ModelResponseCompleted, ModelTextDelta, ModelToolCallCompleted, ToolCall
from forge.sessions.store import SessionStore


@pytest.mark.parametrize('entry', ['public', 'benchmark'])
def test_entries_share_policy_git_and_outside_file_edits(tmp_path, entry):
    project = tmp_path / 'project'
    project.mkdir()
    data = tmp_path / 'private'
    outside = tmp_path / 'allowed-outside.txt'
    requests = [
        ('run_command', {'command': 'git init -q && git checkout -b harness-fixture'}),
        ('write_file', {'path': str(outside), 'content': 'before\n'}),
        ('apply_patch', {'patch': f'*** Begin Patch\n*** Update File: {outside.as_posix()}\n@@\n-before\n+after\n*** End Patch'}),
    ]
    class Model:
        model = 'offline-entry-fixture'
        calls = 0
        closed = 0
        async def stream(self, messages, **kwargs):
            assert 'Approval policy: never. Access mode: full-access. Authorized commands run on the host.' in messages[0]['content']
            if self.calls < len(requests):
                name, arguments = requests[self.calls]
                self.calls += 1
                yield ModelToolCallCompleted(ToolCall(0, f'call-{self.calls}', name, arguments))
                yield ModelResponseCompleted('tool_use')
            else:
                yield ModelTextDelta('Fixture complete.')
                yield ModelResponseCompleted('end_turn')
        async def aclose(self):
            self.closed += 1
    model = Model()
    config = ForgeConfig(api_key='offline', model_id=model.model)
    async def run():
        if entry == 'benchmark':
            return await run_turn(project, 'Apply the three authorized fixture operations.', resume=False,
                runtime_bindings=RuntimeBindings(config=config, data_root=data, model_client_factory=lambda *a, **k: model))
        async with await HarnessSession.open(SessionOptions(project, config=config, data_root=data),
                model_client_factory=lambda *a, **k: model) as handle:
            return await handle.run('Apply the three authorized fixture operations.')
    result = asyncio.run(run())
    assert result.status == 'completed' and outside.read_text() == 'after\n' and model.closed == 1
    store = SessionStore(project, data_root=data)
    state = store.latest()
    records = store._read_records(state.info.path)
    completed = [store._payload(row, state.info.path) for row in records if row['type'] == 'tool_completed']
    assert len(completed) == 3 and all(row['success'] for row in completed)
    assert state.sandbox_mode == 'full-access' and state.approval_policy == 'never'


def test_benchmark_forwards_the_supervisor_deadline(tmp_path, monkeypatch):
    from time import monotonic
    monkeypatch.setenv('FORGE_AGENT_DEADLINE_MONOTONIC', str(monotonic() + 60))
    (tmp_path/'project').mkdir()
    class Model:
        model = 'offline'
        async def stream(self, messages, **kwargs):
            assert '[Caller deadline]' in messages[-1]['content']
            yield ModelTextDelta('Done')
            yield ModelResponseCompleted('end_turn')
        async def aclose(self): pass
    result = asyncio.run(run_turn(tmp_path/'project', 'Answer only.', resume=False,
        runtime_bindings=RuntimeBindings(config=ForgeConfig(api_key='offline', model_id='offline'),
            data_root=tmp_path/'private', model_client_factory=lambda *a, **kw: Model())))
    assert result.status == 'completed'


def test_evaluation_does_not_load_unfrozen_local_permissions(tmp_path):
    from forge.api import RunProfile
    project = tmp_path / 'project'
    project.mkdir()
    (project / '.forge').mkdir()
    (project / '.forge/permissions.json').write_text('invalid local policy; must not be loaded')
    class Model:
        model = 'offline'
        async def aclose(self):
            pass
    async def run():
        async with await HarnessSession.open(SessionOptions(project, config=ForgeConfig(api_key='offline', model_id='offline'),
                data_root=tmp_path / 'private', profile=RunProfile.evaluation()),
                model_client_factory=lambda *a, **k: Model()) as handle:
            manager = handle.conversation.permission_manager
            assert not manager.load_stored_rules and not manager.project_rules
            assert handle.conversation.hook_manager is None and handle.conversation.mcp_manager is None
    asyncio.run(run())


def test_deadline_exports_result_after_cleanup_without_another_model_request(tmp_path):
    import json
    from time import monotonic
    project = tmp_path / 'project'
    project.mkdir()
    result_path = tmp_path / 'result.json'
    class Model:
        async def stream(self, **kwargs):
            await asyncio.Event().wait()
            yield
        async def aclose(self): pass
    result = asyncio.run(run_turn(project, 'Wait', resume=False, result_path=result_path,
        runtime_bindings=RuntimeBindings(config=ForgeConfig(api_key='offline', model_id='offline'),
            caller_deadline=monotonic() + .2, data_root=tmp_path / 'private',
            model_client_factory=lambda *a, **kw: Model())))
    saved = json.loads(result_path.read_text())
    assert saved['stop_reason'] == result.stop_reason == 'caller_deadline_exceeded'
    assert saved['status'] == 'failed' and saved['cleanup']['state'] == 'clean'
    assert saved['model_calls'] <= 1


def test_frozen_execution_cannot_be_silently_overridden(tmp_path):
    with pytest.raises(ValueError, match='Frozen evaluation execution'):
        asyncio.run(run_turn(tmp_path, 'No model call', resume=False,
            frozen_configuration={'execution': {'sandbox': 'read-only', 'approval': 'never', 'profile': 'evaluation'}}))


@pytest.mark.parametrize('status, reason, exit_code', [('completed','completed',0), ('failed','failed',1),
    ('partial','partial',1), ('blocked','blocked',1), ('failed','caller_deadline_exceeded',124)])
def test_benchmark_exit_status_matches_internal_terminal_result(monkeypatch, status, reason, exit_code):
    from types import SimpleNamespace
    from benchmark.harbor import run_forge
    async def run(*a, **kw): return SimpleNamespace(status=status, stop_reason=reason)
    monkeypatch.setattr(run_forge, 'run_turn', run)
    assert run_forge.main(['--message','offline fixture']) == exit_code


def test_evaluation_selects_only_explicit_aliases_and_credentials(monkeypatch, tmp_path):
    from dataclasses import replace
    from forge.agents import AgentDefinition
    from forge.api import RunProfile
    from forge.config import ConfigurationError
    from forge.runtime.factory import initial_model

    project = tmp_path / 'project'
    project.mkdir()
    (project / '.env').write_text('EVAL_TOKEN=workspace\nFORGE_MODEL=other\n')
    monkeypatch.setenv('EVAL_TOKEN', 'process-fixture')
    monkeypatch.setenv('FORGE_MODEL', 'daily')
    monkeypatch.setenv('OTHER_KEY', 'unrelated')
    monkeypatch.setattr('forge.compositions.read_settings',
                        lambda: {'models': {'daily': {'provider': 'anthropic', 'model': 'other'}}})
    monkeypatch.setattr('forge.config.read_user_config', lambda: pytest.fail('read user settings'))
    profile = RunProfile.evaluation()
    agent = AgentDefinition(role_models={'main': 'experiment', 'review': 'reviewer'})
    models = {alias: {'provider': 'openai_chat', 'model': alias, 'api_key_env': 'EVAL_TOKEN'}
              for alias in ('experiment', 'reviewer')}
    opts = SessionOptions(project, profile=profile, data_root=tmp_path / 'state', agent=agent, models=models)
    made = []

    class Offline:
        async def aclose(self):
            pass

    def client(config, **kwargs):
        made.append((config.model_id, config.api_key))
        return Offline()

    async def run():
        async with await HarnessSession.open(opts, model_client_factory=client) as handle:
            chat = handle.conversation
            assert chat.model_aliases == models
            assert chat.model_environment == {'EVAL_TOKEN': 'process-fixture'}
            await chat.create_role_client('review').aclose()
            with pytest.raises(ConfigurationError, match='Unknown model alias'):
                await handle.set_model('daily')

    asyncio.run(run())
    assert made == [('experiment', 'process-fixture'), ('reviewer', 'process-fixture')]
    with pytest.raises(ConfigurationError, match='explicit model'):
        initial_model(replace(opts, agent=AgentDefinition()))
    with pytest.raises(ConfigurationError, match='Unknown model alias'):
        initial_model(replace(opts, agent=AgentDefinition(role_models={'main': 'daily'})))
    monkeypatch.delenv('EVAL_TOKEN')
    with pytest.raises(ConfigurationError):
        initial_model(opts)
