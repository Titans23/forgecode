'''Tests for the bounded read-only Explore Agent.'''

import asyncio
from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
import pytest
from pathlib import Path
from typing import Any

from tests.model_fixtures import scripted_events
from forge.runtime.state import (
    ModelStreamEvent,
    ModelTextDelta,
    ModelToolCallArgumentsDelta,
    ModelToolCallCompleted,
    ModelToolCallStarted,
    ModelUsageUpdate,
    TokenUsage,
    ToolCall,
)
from forge.subagents.explore import (
    ExploreRepositoryTool,
    _extract_report,
    create_explore_registry,
)
from forge.tools import create_default_registry


class FakeExploreClient:
    provider = 'fake'
    max_tokens = 1_000
    context_window = 100_000

    def __init__(self, response: str) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system: str | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        self.calls.append(
            {'messages': messages, 'tools': tools, 'system': system}
        )
        yield ModelUsageUpdate(
            usage=TokenUsage(input_tokens=120, output_tokens=0)
        )
        yield ModelTextDelta(text=self.response)
        yield ModelUsageUpdate(
            usage=TokenUsage(input_tokens=120, output_tokens=40)
        )



class ScriptedExploreClient:
    provider = 'fake'
    max_tokens = 1_000
    context_window = 100_000

    def __init__(self, *responses: list[ModelStreamEvent]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system: str | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        self.calls.append(
            {'messages': messages, 'tools': tools, 'system': system}
        )
        for event in scripted_events(self.responses.pop(0)):
            yield event


def tool_call_response(tool_call: ToolCall) -> list[ModelStreamEvent]:
    return [
        ModelUsageUpdate(
            usage=TokenUsage(input_tokens=80, output_tokens=0)
        ),
        ModelToolCallStarted(
            index=tool_call.index,
            id=tool_call.id,
            name=tool_call.name,
        ),
        ModelToolCallArgumentsDelta(
            index=tool_call.index,
            partial_json=json.dumps(tool_call.arguments),
        ),
        ModelToolCallCompleted(tool_call=tool_call),
        ModelUsageUpdate(
            usage=TokenUsage(input_tokens=80, output_tokens=20)
        ),
    ]


def text_response(text: str) -> list[ModelStreamEvent]:
    return [
        ModelUsageUpdate(
            usage=TokenUsage(input_tokens=160, output_tokens=0)
        ),
        ModelTextDelta(text=text),
        ModelUsageUpdate(
            usage=TokenUsage(input_tokens=160, output_tokens=40)
        ),
    ]


def valid_report() -> str:
    return json.dumps(
        {
            'summary': 'The dispatcher calls the handler.',
            'relevant_files': [
                {'path': 'forge/cli.py', 'relevance': 'Entry point.'}
            ],
            'call_paths': ['cli -> dispatcher -> handler'],
            'root_cause_hypotheses': [
                {
                    'hypothesis': 'The handler rejects the state.',
                    'evidence': ['forge/handler.py:10 checks state'],
                    'confidence': 'high',
                }
            ],
            'suggested_edit_points': [
                {
                    'path': 'forge/handler.py',
                    'location': 'handle()',
                    'suggestion': 'Validate before dispatch.',
                    'start_line': 10,
                    'end_line': 12,
                    'current_excerpt': 'def handle():\n    dispatch()',
                }
            ],
            'unresolved_questions': [],
        }
    )


def test_explore_report_truncates_oversized_edit_excerpt() -> None:
    payload = json.loads(valid_report())
    payload['suggested_edit_points'][0]['current_excerpt'] = 'x' * 3_000

    report = _extract_report(json.dumps(payload))

    assert report.suggested_edit_points[0].current_excerpt == 'x' * 2_500


def test_explore_registry_has_only_required_read_tools(tmp_path: Path) -> None:
    registry = create_explore_registry(tmp_path)

    assert registry.names == (
        'list_directory',
        'find_files',
        'grep',
        'read_file',
        'git_log',
    )
    assert all(registry.effect(name) == 'read_only' for name in registry.names)


def test_default_registry_exposes_explore_as_subagent(tmp_path: Path) -> None:
    registry = create_default_registry(tmp_path)

    assert 'explore_repository' in registry.names
    assert registry.effect('explore_repository') == 'read_only'
    assert registry.provenance('explore_repository') == {
        'source': 'subagent',
        'name': 'explore',
    }


def test_explore_returns_only_structured_isolated_report(
    tmp_path: Path,
) -> None:
    client = FakeExploreClient(valid_report())
    tool = ExploreRepositoryTool(
        tmp_path,
        client_factory=lambda: client,
    )

    result = asyncio.run(
        tool.run(
            {'question': 'Trace the dispatcher.', 'focus_paths': ['forge']}
        )
    )

    assert result.success
    report = json.loads(result.content)
    assert report['summary'] == 'The dispatcher calls the handler.'
    assert report['suggested_edit_points'][0]['start_line'] == 10
    assert report['suggested_edit_points'][0]['current_excerpt'].startswith(
        'def handle()'
    )
    assert result.metadata['isolated_context'] is True
    assert result.metadata['read_only'] is True
    assert result.metadata['input_tokens'] == 120
    assert result.metadata['report_characters'] == len(result.content)
    assert len(client.calls) == 1
    assert [tool['name'] for tool in client.calls[0]['tools']] == [
        'list_directory',
        'find_files',
        'grep',
        'read_file',
        'git_log',
    ]
    assert 'task_plan' not in str(client.calls[0]['tools'])
    assert 'Focus paths supplied by the parent' in str(
        client.calls[0]['messages']
    )


def test_explore_rejects_unstructured_final_answer(
    tmp_path: Path,
) -> None:
    client = FakeExploreClient('A prose answer with raw findings.')
    tool = ExploreRepositoryTool(tmp_path, client_factory=lambda: client)

    result = asyncio.run(tool.run({'question': 'Find the cause.'}))

    assert not result.success
    assert result.error is not None
    assert result.error.code == 'explore_invalid_report'
    assert len(result.content) <= 2_000


def test_raw_exploration_stays_out_of_parent_result(tmp_path: Path) -> None:
    raw_evidence = 'RAW_INTERNAL_EVIDENCE ' * 800
    (tmp_path / 'large.py').write_text(raw_evidence, encoding='utf-8')
    read_call = ToolCall(
        id='read-1',
        name='read_file',
        arguments={'path': 'large.py'},
        index=0,
    )
    client = ScriptedExploreClient(
        tool_call_response(read_call),
        text_response(valid_report()),
    )
    tool = ExploreRepositoryTool(tmp_path, client_factory=lambda: client)

    result = asyncio.run(tool.run({'question': 'Inspect large.py.'}))

    assert result.success
    assert len(client.calls) == 2
    assert 'RAW_INTERNAL_EVIDENCE' in str(client.calls[1]['messages'])
    assert 'RAW_INTERNAL_EVIDENCE' not in result.content
    assert len(result.content) < len(raw_evidence) / 10
    assert result.metadata['model_calls'] == 2
    assert result.metadata['input_tokens'] == 240


@pytest.mark.parametrize('mode', ['workspace-write', 'read-only', 'local-trusted'])
def test_explore_borrows_parent_backend_and_parent_can_continue(tmp_path, mode):
    from forge.tools.file_backend import FileToolBackend, PolicyToolBackend
    from forge.tools.base import ToolRegistry

    class Observer:
        policy = {'execution_mode': mode}
        closed = False

        async def close(self):
            self.closed = True
            return {'state': 'clean'}

    observer = Observer()
    backend = FileToolBackend(observer) if mode == 'local-trusted' else PolicyToolBackend(observer)
    assert backend.mode == mode
    client = FakeExploreClient(valid_report())
    tool = ExploreRepositoryTool(tmp_path, client_factory=lambda: client, tool_backend=backend)
    registry = ToolRegistry([tool])

    async def run():
        for index in range(2):
            result = await backend.execute(ToolCall(index, f'explore-{index}', tool.name,
                {'question': 'Investigate without closing shared resources.'}), registry)
            assert result.success
            assert not observer.closed
        await backend.close()
        assert observer.closed

    asyncio.run(run())


@pytest.mark.parametrize('mode', ['workspace-write', 'read-only', 'local-trusted'])
def test_backend_rejects_explore_with_another_execution_boundary(tmp_path, mode):
    from forge.tools.file_backend import FileToolBackend, PolicyToolBackend
    from forge.tools.base import ToolRegistry
    observer = SimpleNamespace(policy={'execution_mode': mode})
    backend = FileToolBackend(observer) if mode == 'local-trusted' else PolicyToolBackend(observer)
    client = FakeExploreClient(valid_report())
    tool = ExploreRepositoryTool(tmp_path, client_factory=lambda: client)
    result = asyncio.run(backend.execute(ToolCall(0, 'unbound', tool.name,
        {'question': 'Must not escape the prepared boundary.'}), ToolRegistry([tool])))
    assert result.error.code == 'CAPABILITY_UNSATISFIED'
    assert client.calls == []


@pytest.mark.parametrize('borrowed', [False, True])
def test_composed_explore_obeys_role_and_preserves_parent_ownership(tmp_path, monkeypatch, borrowed):
    from forge.api import AgentDefinition, HarnessSession, SessionOptions
    from forge.config import ForgeConfig
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setenv('EXPLORE_TEST_KEY', 'unused')
    opts = SessionOptions(root=root, data_root=tmp_path / 'state',
        config=ForgeConfig(api_key='fixture', model_id='main'),
        agent=AgentDefinition(tools=('explore_repository',), features=(),
                              role_models={} if borrowed else {'explore': 'fast'}),
        models={'fast': dict(provider='openai_chat', model='research', api_key_env='EXPLORE_TEST_KEY')})
    class Offline(FakeExploreClient):
        closed = 0
        async def aclose(self):
            self.closed += 1

    made, requests = [], []
    def factory(config, **kwargs):
        requests.append(config.model_id)
        if made and borrowed:
            return made[0]
        instance = Offline(valid_report())
        instance.model, instance.provider = config.model_id, config.provider
        made.append(instance)
        return instance

    async def run():
        async with await HarnessSession.open(opts, model_client_factory=factory) as session:
            assert requests == ['main']
            tool = session.conversation.registry.implementation('explore_repository')
            result = await tool.run({'question': 'Trace the dispatcher.'})
            assert result.success and result.metadata['read_only']
            assert requests == ['main', 'main' if borrowed else 'research']
            assert made[0].closed == 0
            if not borrowed:
                assert made[1].closed == 1 and not made[0].calls
        assert all(c.closed == 1 for c in made)
    asyncio.run(run())
