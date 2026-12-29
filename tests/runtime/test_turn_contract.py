'''End-to-end contracts derived from the first runtime-v2 benchmark audit.

These deliberately exercise Conversation.stream, not just the helper objects:
an execution boundary can be correct while its caller still cancels good work.
'''

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any
import pytest

from forge.permissions.policy import PermissionManager
from forge.runtime.agent_loop import Conversation
from forge.runtime.completion import CompletionGate, TaskPolicy
from forge.runtime.executor import ToolExecutor
from forge.runtime.router import RouteResult, TurnDecision
from forge.runtime.state import (
    ModelTextDelta, ModelToolCallCompleted, ModelUsageUpdate,
    ModelReasoningDelta,
    TokenUsage, ToolCall, ToolExecutionCompleted, TurnCompleted,
    VerificationEvidence,
)
from forge.sessions.store import SessionStore
from forge.tools import create_default_registry


class ScriptedClient:
    provider = 'contract-test'

    def __init__(self, *responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def stream(self, messages, tools=None, system=None):
        self.calls.append({'messages': messages, 'tools': tools, 'system': system})
        assert self.responses, 'Kernel requested an unplanned model response.'
        for event in self.responses.pop(0):
            if isinstance(event, BaseException):
                raise event
            yield event


def request(*calls: ToolCall) -> list[Any]:
    return [
        ModelUsageUpdate(TokenUsage(11, 3)),
        *(ModelToolCallCompleted(call) for call in calls),
    ]


def test_submission_semantics_follow_the_implementation(tmp_path):
    from forge.tools.base import ToolRegistry
    from forge.tools.finish import FinishTaskTool

    class Submit(FinishTaskTool):
        name = 'deliver_result'

    async def run():
        args = {'status': 'completed', 'task_kind': 'answer', 'summary': 'Delivered'}
        client = ScriptedClient(
            request(ToolCall(0, 'one', Submit.name, args), ToolCall(1, 'two', Submit.name, args)),
            request(ToolCall(0, 'three', Submit.name, args)))
        conversation = Conversation(client=client, registry=ToolRegistry([Submit(tmp_path)]),
                                    context_root=tmp_path, features=frozenset())
        assert conversation.finish_protocol
        events = [event async for event in conversation.stream('Submit an answer.')]
        results = tool_results(events)
        assert results['one'].error.code == results['two'].error.code == 'finish_must_be_alone'
        assert results['three'].success and events[-1].result.text == 'Delivered'
        await conversation.runtime_close()

    asyncio.run(run())


def stop() -> list[Any]:
    return request(ToolCall(0, 'stop', 'finish_task', {
        'task_kind': 'change', 'status': 'failed',
        'summary': 'End of the deterministic probe.',
        'blocked_reasons': ['The probe intentionally stops here.'],
    }))


def python_command(code: str) -> str:
    argv = [sys.executable, '-c', code]
    return subprocess.list2cmdline(argv) if sys.platform == 'win32' else shlex.join(argv)


def exercise(tmp_path: Path, client: ScriptedClient, **kwargs):
    conversation = Conversation(
        client=client, registry=create_default_registry(tmp_path),
        context_root=tmp_path,  **kwargs,
    )

    async def collect():
        return [event async for event in conversation.stream('Run the execution contract probe.')]

    return conversation, asyncio.run(collect())


def tool_results(events):
    return {
        event.tool_call.id: event.result
        for event in events if isinstance(event, ToolExecutionCompleted)
    }


@pytest.mark.parametrize('reconcile,quote,status', [
    (False, 'Produce ... output.', 'completed'),
    (False, 'Produce output.', 'partial'),
    (True, 'Produce ... output.', 'completed'),
    (True, 'Produce output.', 'completed'),
])
def test_finish_criteria_only_bind_when_caller_requires_reconciliation(tmp_path, reconcile, quote, status):
    client = ScriptedClient(request(ToolCall(0, 'finish', 'finish_task', {
        'task_kind': 'change', 'status': status, 'summary': 'Output produced.',
        'acceptance_criteria': [{'source_quote': quote, 'condition': 'Output exists.', 'check': 'read output'}],
    })))
    conversation = Conversation(client=client, registry=create_default_registry(tmp_path), context_root=tmp_path,
        task_policy=TaskPolicy(require_acceptance_reconciliation=True) if reconcile else None)
    conversation.task_manager.start('Produce output.')

    async def collect():
        return [event async for event in conversation.stream('Produce output.')]

    events = asyncio.run(collect())
    final = events[-1].result
    expected = 'partial' if reconcile else status
    assert final.status == expected
    assert final.stop_reason == ('acceptance_unmet' if reconcile else status)
    submitted = tool_results(events)['finish']
    assert submitted.metadata['status'] == expected
    assert submitted.summary == f'Submitted change task {expected}.'
    assert len(client.calls) == 1
    assert bool(conversation.active_task.acceptance_criteria) == (reconcile and '...' not in quote)


def test_reasoning_is_visible_as_an_event_without_becoming_the_answer(tmp_path):
    client = ScriptedClient([ModelUsageUpdate(TokenUsage(10, 3)),
        ModelReasoningDelta('Inspect the two numbers.'), ModelTextDelta('2')])
    conversation, events = exercise(tmp_path, client)
    assert any(isinstance(e, ModelReasoningDelta) for e in events)
    assert events[-1].result.text == '2'
    assert 'Inspect the two numbers.' not in json.dumps(conversation.messages)


def test_visible_reasoning_prevents_empty_response_recovery(tmp_path):
    from forge.runtime.state import ModelProtocolError
    client = ScriptedClient([ModelReasoningDelta('Partial reasoning'), ModelProtocolError('stream lost')])
    _, events = exercise(tmp_path, client)
    assert len(client.calls) == 1 and events[-1].result.status == 'failed'


def test_successful_edit_does_not_cancel_following_process(tmp_path: Path) -> None:
    client = ScriptedClient(request(
        ToolCall(0, 'write', 'write_file', {'path': 'value.txt', 'content': 'B'}),
        ToolCall(1, 'observe', 'run_command', {'command': python_command(
            "from pathlib import Path; print(Path('value.txt').read_text())"
        )}),
    ), stop())
    _, events = exercise(tmp_path, client)
    result = tool_results(events)['observe']
    assert result.metadata['execution_status'] == 'executed'
    assert result.success and 'B' in result.content


def test_failed_process_keeps_later_calls_and_allows_replanning(tmp_path: Path) -> None:
    client = ScriptedClient(request(
        ToolCall(0, 'failure', 'run_command', {'command': python_command('raise SystemExit(7)')}),
        ToolCall(1, 'tail', 'write_file', {'path': 'independent.txt', 'content': 'done'}),
    ), request(
        ToolCall(0, 'retry', 'run_command', {'command': python_command("print('replanned')")}),
    ), stop())
    _, events = exercise(tmp_path, client)
    results = tool_results(events)
    assert not results['failure'].success
    assert (tmp_path / 'independent.txt').read_text() == 'done'
    assert results['tail'].metadata['execution_status'] == 'executed'
    assert results['retry'].success


@pytest.mark.parametrize('failure', ['timeout', 'invalid_arguments'])
def test_ordinary_failures_do_not_skip_independent_later_tools(tmp_path, failure):
    failing = (ToolCall(0, 'first', 'run_command', {
        'command': python_command('import time; time.sleep(10)'), 'timeout_seconds': 1,
    }) if failure == 'timeout' else ToolCall(0, 'first', 'read_file', {}))
    client = ScriptedClient(request(failing,
        ToolCall(1, 'second', 'write_file', {'path': 'independent.txt', 'content': 'ok'})), stop())
    _, events = exercise(tmp_path, client)
    result = tool_results(events)
    assert result['first'].error.code == ('command_timeout' if failure == 'timeout' else 'invalid_arguments')
    assert result['second'].success and (tmp_path / 'independent.txt').read_text() == 'ok'


@pytest.mark.parametrize('cleanup_confirmed', [True, False])
def test_lost_command_receipt_requires_clean_reaping_to_continue(tmp_path, monkeypatch, cleanup_confirmed):
    from forge.execution import ExecutionRequest, open_execution
    from forge.sandbox.process_owner import LocalProcessOwner

    # Execute the real helper, then withhold the result of just the first command.
    program = """import subprocess, sys, time
request = sys.stdin.buffer.read()
result = subprocess.run([sys.executable, '-I', '-B', '-m', 'forge.workers', 'file-worker'],
                        input=request, stdout=subprocess.PIPE)
if b'slow-receipt.txt' in request:
    from pathlib import Path
    Path(sys.argv[1]).touch()
    time.sleep(60)
sys.stdout.buffer.write(result.stdout)
raise SystemExit(result.returncode)
"""
    monkeypatch.setattr('forge.sandbox.file_client.worker_argv',
                        lambda: [sys.executable, '-I', '-B', '-c', program, str(tmp_path / 'withheld')])
    if not cleanup_confirmed:
        original_close = LocalProcessOwner.close

        async def withhold_cleanup_receipt(owner):
            was_running = owner.process.returncode is None
            report = await original_close(owner)
            # The test reaps the real process but withholds proof for the timed-out worker.
            if was_running:
                return {**report, 'state': 'unknown'}
            return report

        monkeypatch.setattr(LocalProcessOwner, 'close', withhold_cleanup_receipt)
    root = tmp_path / 'project'
    root.mkdir()
    client = ScriptedClient(request(ToolCall(0, 'lost', 'run_command', {
        'command': 'echo ran>>slow-receipt.txt', 'timeout_seconds': 1,
    })), request(ToolCall(0, 'follow-up', 'run_command', {
        'command': 'echo next > continued.txt',
    })), [ModelUsageUpdate(TokenUsage(11, 3)), ModelTextDelta('Done.')])

    async def run():
        setup = await open_execution(ExecutionRequest(root, tmp_path / 'data', 'full-access', (), None), None)
        try:
            conversation = Conversation(client=client, registry=create_default_registry(root),
                                        context_root=root, tool_backend=setup.backend)
            # Advance the loop only once the real command has finished and its
            # wrapper has withheld the response. Keep the actual timeout/reaper.
            loop = asyncio.get_running_loop()
            original_time = loop.time
            async def expire_response():
                while not (tmp_path / 'withheld').exists():
                    await asyncio.sleep(.01)
                monkeypatch.setattr(loop, 'time', lambda: original_time() + 12)
            async with asyncio.timeout(40), asyncio.TaskGroup() as group:
                group.create_task(expire_response())
                events = [event async for event in conversation.stream('Run the receipt recovery probe.')]
            result = tool_results(events)
            error = result['lost'].error
            assert error.details['stage'] == 'response'
            assert (root / 'slow-receipt.txt').read_text().splitlines() == ['ran']
            if cleanup_confirmed:
                assert error.code == 'helper_response_timeout'
                assert error.details['cleanup']['state'] == 'clean'
                assert result['lost'].metadata['execution_status'] == 'executed'
                assert result['follow-up'].success and events[-1].result.status == 'completed'
                assert (root / 'continued.txt').read_text().strip() == 'next'
            else:
                assert error.code == 'INDETERMINATE'
                assert error.details['cleanup']['state'] == 'unknown'
                assert events[-1].result.stop_reason == 'tool_execution_indeterminate'
                assert not (root / 'continued.txt').exists()
        finally:
            assert (await setup.backend.close())['state'] == ('clean' if cleanup_confirmed else 'unknown')

    asyncio.run(run())


def test_permission_denial_still_stops_the_rest_of_the_batch(tmp_path):
    client = ScriptedClient(request(
        ToolCall(0, 'denied', 'write_file', {'path': 'denied.txt', 'content': 'no'}),
        ToolCall(1, 'tail', 'list_directory', {'path': '.'})), stop())
    _, events = exercise(tmp_path, client, permission_manager=PermissionManager(
        tmp_path, mode='supervised', load_stored_rules=False))
    result = tool_results(events)
    assert result['denied'].error.code == 'permission_denied'
    assert result['tail'].metadata['execution_status'] == 'cancelled'
    assert not (tmp_path / 'denied.txt').exists()


def test_permission_denial_returns_evidence_and_model_can_replan(tmp_path: Path) -> None:
    client = ScriptedClient(
        request(ToolCall(0, 'denied-write', 'write_file', {
            'path': 'value.txt', 'content': 'not authorized',
        })),
        request(ToolCall(0, 'blocked', 'finish_task', {
            'task_kind': 'change', 'status': 'blocked',
            'summary': 'The requested write was not authorized.',
            'blocked_reasons': ['Approval is unavailable.'],
        })),
    )
    registry = create_default_registry(tmp_path)
    conversation = Conversation(
        client=client, registry=registry, context_root=tmp_path,
        permission_manager=PermissionManager(
            tmp_path, mode='supervised',
            user_path=tmp_path / 'user-permissions.json',
        ),
    )

    async def collect():
        return [event async for event in conversation.stream('Write value.txt.')]

    events = asyncio.run(collect())
    assert len(client.calls) == 2
    assert tool_results(events)['denied-write'].error.code == 'permission_denied'
    final = next(event.result for event in events if isinstance(event, TurnCompleted))
    assert final.status == 'blocked'
    assert not (tmp_path / 'value.txt').exists()


def test_kernel_persists_final_statistics_without_event_consumer(tmp_path: Path) -> None:
    store = SessionStore(tmp_path, data_root=tmp_path / '.forge-data')
    journal = store.create(model='contract-test')
    conversation = Conversation(
        client=ScriptedClient([ModelUsageUpdate(TokenUsage(11, 3)), ModelTextDelta('done')]),
        context_root=tmp_path, session_journal=journal,
    )

    async def collect():
        return [event async for event in conversation.stream('Answer briefly.')]

    events = asyncio.run(collect())
    final = next(event.result for event in events if isinstance(event, TurnCompleted))
    records = [json.loads(line) for line in journal.path.read_text(encoding='utf-8').splitlines()]
    completed = [record for record in records if record['type'] == 'turn_completed']
    assert len(completed) == 1
    assert completed[0]['payload']['statistics'] == final.statistics
    assert final.statistics['model_requests'] == 1


@pytest.mark.parametrize('empty_message', [False, True])
def test_executor_error_and_interruption_survive_journal_restore_and_exports(tmp_path, monkeypatch, empty_message):
    from forge.sessions.trajectory import journal_events, journal_to_atif, journal_to_openai
    store = SessionStore(tmp_path, data_root=tmp_path / '.forge-data')
    journal = store.create(model='contract-test')
    client = ScriptedClient(request(
        ToolCall(0, 'uncertain', 'run_command', {'command': 'synthetic operation'}),
        ToolCall(1, 'unstarted', 'list_directory', {'path': '.'})))
    conversation = Conversation(client=client, registry=create_default_registry(tmp_path), context_root=tmp_path,
        session_journal=journal, session_store=store)
    executed = []
    async def fail(name, arguments):
        executed.append(name)
        (tmp_path / 'partial.txt').write_text('partial effect')
        if empty_message:
            raise TimeoutError()
        try:
            raise ConnectionError('token=private-value ' + 'detail ' * 500)
        except ConnectionError as cause:
            raise RuntimeError('worker disconnected') from cause
    monkeypatch.setattr(conversation.tool_executor.registry, 'execute', fail)
    async def collect():
        try:
            events = [event async for event in conversation.stream('Run the operation.')]
            assert events[-1].result.status == 'failed'
            assert events[-1].result.stop_reason == 'tool_execution_indeterminate'
        finally:
            await conversation.runtime_close()
    asyncio.run(collect())
    records = journal_events(journal.path)
    tools = [e['payload'] for e in records if e['type'] == 'tool_completed']
    assert [item['status'] for item in tools] == ['indeterminate', 'cancelled']
    diagnostic = tools[0]['result']['error']['details']
    assert diagnostic['execution_started'] is True
    assert diagnostic['exception'][0]['type'] == ('TimeoutError' if empty_message else 'RuntimeError')
    if not empty_message:
        assert diagnostic['exception'][1]['type'] == 'ConnectionError'
        assert len(diagnostic['exception'][1]['message']) <= 1024
    terminal = next(e['payload'] for e in records if e['type'] == 'turn_completed')
    assert terminal['stop_reason'] == 'tool_execution_indeterminate'
    assert 'uncertain' in terminal['text']
    assert not any(e['type'] == 'turn_cancelled' for e in records)
    assert executed == ['run_command'] and len(client.calls) == 1
    assert (tmp_path / 'partial.txt').read_text() == 'partial effect'
    assert store.load(journal.session_id).indeterminate_tools[0]['tool_call_id'] == 'uncertain'
    for exported in (journal_to_atif(journal.path), journal_to_openai(journal.path)):
        text = json.dumps(exported)
        assert 'tool_execution' in text and diagnostic['exception'][0]['type'] in text
        assert 'private-value' not in text
    assert 'private-value' not in journal.path.read_text()


@pytest.mark.parametrize('with_deadline', [False, True])
def test_caller_cancellation_records_reason_without_claiming_tool_failure(tmp_path, with_deadline):
    from time import monotonic
    from forge.sessions.trajectory import journal_events
    journal = SessionStore(tmp_path, data_root=tmp_path / '.forge-data').create(model='contract-test')
    async def collect():
        waiting = asyncio.Event()
        class Client:
            async def stream(self, *args, **kwargs):
                yield ModelUsageUpdate(TokenUsage(1, 0))
                waiting.set()
                await asyncio.Event().wait()
        conversation = Conversation(client=Client(), context_root=tmp_path, session_journal=journal,
                                    caller_deadline=monotonic() + 60 if with_deadline else None)
        async def turn():
            return [event async for event in conversation.stream('Wait for an answer.')]
        task = asyncio.create_task(turn())
        await waiting.wait()
        task.cancel('caller deadline; token=private-value')
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(collect())
    cancelled = next(e['payload'] for e in journal_events(journal.path) if e['type'] == 'turn_cancelled')
    assert cancelled['source'] == 'caller_cancelled'
    assert 'caller deadline' in cancelled['reason'] and 'private-value' not in cancelled['reason']
    assert 'tool_call_id' not in cancelled


def test_parallel_failure_is_the_reason_instead_of_cancelled_sibling(tmp_path, monkeypatch):
    from forge.sessions.trajectory import journal_events
    journal = SessionStore(tmp_path, data_root=tmp_path / '.forge-data').create(model='contract-test')
    client = ScriptedClient(request(
        ToolCall(0, 'sibling', 'run_command', {'command': 'wait'}),
        ToolCall(1, 'cause', 'run_command', {'command': 'fail'})))
    conversation = Conversation(client=client, registry=create_default_registry(tmp_path),
        context_root=tmp_path, session_journal=journal)
    # These synthetic operations explicitly permit overlap, like a plugin's
    # independent processes. The executor and batch cancellation are real.
    monkeypatch.setattr(conversation.registry, 'is_concurrency_safe', lambda *args: True)
    async def collect():
        entered = asyncio.Event()
        async def execute(name, arguments):
            if arguments['command'] == 'wait':
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as error:
                    error.cleanup = {'state': 'clean'}
                    raise
            await entered.wait()
            raise TimeoutError()
        monkeypatch.setattr(conversation.registry, 'execute', execute)
        try:
            events = [event async for event in conversation.stream('Run the two independent operations.')]
            assert events[-1].result.stop_reason == 'tool_execution_indeterminate'
        finally:
            await conversation.runtime_close()
    asyncio.run(collect())
    records = journal_events(journal.path)
    terminal = next(e['payload'] for e in records if e['type'] == 'turn_completed')
    assert 'cause' in terminal['text']
    tools = [e['payload'] for e in records if e['type'] == 'tool_completed']
    assert len(tools) == 2
    assert {t['tool_call_id']: t['status'] for t in tools} == {'sibling': 'cancelled', 'cause': 'indeterminate'}
    assert next(t for t in tools if t['tool_call_id'] == 'cause')['result']['error']['details']['exception'][0]['type'] == 'TimeoutError'
    assert len(client.calls) == 1


def test_consumer_close_has_its_own_cancellation_source(tmp_path):
    from contextlib import aclosing
    from forge.sessions.trajectory import journal_events
    journal = SessionStore(tmp_path, data_root=tmp_path / '.forge-data').create(model='contract-test')
    conversation = Conversation(client=ScriptedClient([ModelTextDelta('partial output')]),
        context_root=tmp_path, session_journal=journal)
    async def collect():
        async with aclosing(conversation.stream('Start an answer.')) as stream:
            async for event in stream:
                if isinstance(event, ModelTextDelta):
                    break
    asyncio.run(collect())
    cancelled = next(e['payload'] for e in journal_events(journal.path) if e['type'] == 'turn_cancelled')
    assert cancelled['source'] == 'consumer_closed'
    assert cancelled['exception'][0]['type'] == 'GeneratorExit'


def test_optional_router_contributes_to_usage_without_a_request_quota(tmp_path: Path) -> None:
    class Router:
        async def route(self, prompt, active_task, recent_messages):
            return RouteResult(
                decision=TurnDecision(
                    intent='read_only', task_relation='none',
                    requires_workspace_change=False, confidence=1, reason='probe',
                ),
                usage=TokenUsage(7, 2),
            )

    client = ScriptedClient([
        ModelUsageUpdate(TokenUsage(11, 3)),
        ModelTextDelta('Inspection complete.'),
    ])
    conversation = Conversation(
        client=client, context_root=tmp_path, intent_router=Router(),
    )

    async def collect():
        return [event async for event in conversation.stream('Inspect the repository.')]

    events = asyncio.run(collect())
    final = next(event.result for event in events if isinstance(event, TurnCompleted))
    assert len(client.calls) == 1
    assert final.status == 'completed'
    assert final.model_calls == 2
    assert final.usage == TokenUsage(18, 5)


@pytest.mark.parametrize('mode', [None, 'full-access'])
def test_inferred_inspection_does_not_add_an_execution_fence(tmp_path, mode):
    class Router:
        async def route(self, *args, **kwargs):
            return RouteResult(decision=TurnDecision(intent='read_only', task_relation='none',
                requires_workspace_change=False, confidence=1, reason='diagnosis'), usage=TokenUsage(0, 0))
    client = ScriptedClient(request(ToolCall(0, 'inspect', 'run_command', {
        'command': python_command("print('diagnostic command')")})),
        [ModelUsageUpdate(TokenUsage(1, 1)), ModelTextDelta('Inspected.')])
    _, events = exercise(tmp_path, client, intent_router=Router(),
        permission_manager=PermissionManager(tmp_path, mode='ask', execution_mode=mode, load_stored_rules=False))
    result = tool_results(events)['inspect']
    if mode is None:
        assert result.error.code == 'read_only_intent'
        assert 'run_command' not in {tool['name'] for tool in client.calls[0]['tools']}
    else:
        assert result.success and 'diagnostic command' in result.content
        assert 'run_command' in {tool['name'] for tool in client.calls[0]['tools']}


def test_completion_requires_every_explicit_check(tmp_path: Path) -> None:
    async def check():
        tracker = create_default_registry(tmp_path).workspace_tracker
        await tracker.begin_turn()
        first = VerificationEvidence('pytest unit', '.', 0, .01, False, 0)
        gate = CompletionGate(tmp_path, TaskPolicy(
            required_verification_commands=('pytest unit', 'pytest integration'),
        ))
        missing = await gate.evaluate(tracker, first, mutation_attempted=False)
        assert not missing.allowed
        second = VerificationEvidence('pytest integration', '.', 0, .01, False, 0)
        complete = await gate.evaluate(
            tracker, second, verification_history=(first, second), mutation_attempted=False,
        )
        assert complete.allowed

    asyncio.run(check())


def test_coverage_label_alone_cannot_resolve_a_different_failed_check(tmp_path: Path) -> None:
    async def check():
        tracker = create_default_registry(tmp_path).workspace_tracker
        await tracker.begin_turn()
        failed = VerificationEvidence(
            'python weak_check.py', '.', 1, .01, False, 0,
            coverage=('rendered output matches reference',),
        )
        corrected = VerificationEvidence(
            'python corrected_check.py', '.', 0, .01, False, 0,
            coverage=('rendered output matches reference',),
        )
        unrelated = VerificationEvidence(
            'python syntax_check.py', '.', 0, .01, False, 0,
            coverage=('program parses',),
        )
        gate = CompletionGate(tmp_path, TaskPolicy(require_verification=True))
        still_failed = await gate.evaluate(
            tracker, unrelated, verification_history=(failed, unrelated),
            mutation_attempted=False,
        )
        assert not still_failed.allowed
        resolved = await gate.evaluate(
            tracker, corrected, verification_history=(failed, unrelated, corrected),
            mutation_attempted=False,
        )
        # Same natural-language label is not proof of an equivalent check.
        # A real script edit is handled by workspace revision invalidation.
        assert not resolved.allowed
        rerun = VerificationEvidence(
            'python weak_check.py', '.', 0, .01, False, 0,
            coverage=('rendered output matches reference',),
        )
        resolved = await gate.evaluate(
            tracker, rerun, verification_history=(failed, unrelated, corrected, rerun),
            mutation_attempted=False,
        )
        assert resolved.allowed

    asyncio.run(check())


def test_read_only_execution_does_not_rescan_workspace(tmp_path: Path) -> None:
    async def check():
        registry = create_default_registry(tmp_path)
        tracker = registry.workspace_tracker
        await tracker.begin_turn()
        scans = 0
        refresh = tracker.refresh

        async def counted_refresh():
            nonlocal scans
            scans += 1
            return await refresh()

        tracker.refresh = counted_refresh
        executor = ToolExecutor(registry, PermissionManager(
            tmp_path, user_path=tmp_path / 'user-permissions.json',
        ), workspace_tracker=tracker)
        outcome = await executor.execute(ToolCall(0, 'read', 'list_directory', {}))
        assert outcome.result.success
        assert scans == 0

    asyncio.run(check())


@pytest.mark.parametrize('read_file', [False, True])
def test_plain_turn_streams_and_finishes_without_full_workspace_scan(tmp_path, read_file):
    (tmp_path / 'sample.txt').write_text('readable')
    responses = ([request(ToolCall(0, 'read', 'read_file', {'path': 'sample.txt'}))] if read_file else [])
    client = ScriptedClient(*responses, [*request(), ModelTextDelta('ready')], [*request(), ModelTextDelta('next turn')])
    registry = create_default_registry(tmp_path)
    async def unexpected_capture():
        pytest.fail('Plain text and read-only tools must not scan the entire workspace')
    registry.workspace_tracker._capture = unexpected_capture
    conversation = Conversation(client=client, registry=registry, context_root=tmp_path)
    async def check():
        for prompt in ('Read or answer.', 'Another question.'):
            events = [event async for event in conversation.stream(prompt)]
            assert events[-1].result.status == 'completed'
            assert registry.workspace_tracker.baseline_pending
            assert not registry.workspace_tracker.available
            assert registry.workspace_tracker.changed_paths == ()
        assert all('Git is unavailable' not in call['system'] for call in client.calls)
    asyncio.run(check())


@pytest.mark.parametrize('effect', ['workspace_write', 'process'])
def test_ordinary_effect_observes_targets_without_a_full_baseline(tmp_path, effect):
    (tmp_path / 'user.txt').write_text('original')
    registry = create_default_registry(tmp_path)
    tracker = registry.workspace_tracker
    capture, scans = tracker._capture, []
    async def counted_capture():
        scans.append(True)
        if len(scans) == 1:
            assert not (tmp_path / 'agent.txt').exists()
        return await capture()
    tracker._capture = counted_capture
    call = (ToolCall(0, 'edit', 'write_file', {'path': 'agent.txt', 'content': 'agent'})
        if effect == 'workspace_write' else ToolCall(0, 'command', 'run_command',
            {'command': python_command("print('command executed')")}))
    class Client(ScriptedClient):
        async def stream(self, *args, **kwargs):
            if not self.calls:
                assert not scans
                (tmp_path / 'user.txt').write_text('external edit while model is thinking')
            async for event in super().stream(*args, **kwargs):
                yield event
    client = Client([ModelTextDelta('Starting now.'), *request(call)], [*request(), ModelTextDelta('Done.')])
    conversation = Conversation(client=client, registry=registry, context_root=tmp_path,
        permission_manager=PermissionManager(tmp_path, mode='auto', load_stored_rules=False))
    async def check():
        events = [event async for event in conversation.stream('Create agent.txt.')]
        assert tool_results(events)[call.id].success
        assert tracker.changed_paths == (('agent.txt',) if effect == 'workspace_write' else ())
        assert not scans and tracker.environment_epoch == (1 if effect == 'process' else 0)
        assert not tracker.baseline_pending and not tracker.available
        assert (tmp_path / 'user.txt').read_text() == 'external edit while model is thinking'
    asyncio.run(check())


def test_denied_first_mutation_never_starts_workspace_scan(tmp_path):
    registry = create_default_registry(tmp_path)
    async def unexpected_capture():
        pytest.fail('A denied tool must not trigger a deferred workspace baseline')
    registry.workspace_tracker._capture = unexpected_capture
    client = ScriptedClient(request(ToolCall(0, 'denied', 'write_file', {'path': 'no.txt', 'content': 'no'})),
                            [*request(), ModelTextDelta('Permission was denied.')])
    conversation = Conversation(client=client, registry=registry, context_root=tmp_path,
        permission_manager=PermissionManager(tmp_path, mode='plan', load_stored_rules=False))
    async def check():
        events = [event async for event in conversation.stream('Create no.txt.')]
        assert tool_results(events)['denied'].error.code == 'permission_denied'
        assert not (tmp_path / 'no.txt').exists()
    asyncio.run(check())


def test_explicit_acceptance_captures_baseline_before_model(tmp_path):
    registry = create_default_registry(tmp_path)
    class Client(ScriptedClient):
        async def stream(self, *args, **kwargs):
            assert not registry.workspace_tracker.baseline_pending
            assert registry.workspace_tracker.available
            async for event in super().stream(*args, **kwargs):
                yield event
    conversation = Conversation(client=Client([*request(), ModelTextDelta('No changes made.')]), registry=registry,
        context_root=tmp_path, task_policy=TaskPolicy(require_changes=True))
    async def check():
        events = [event async for event in conversation.stream('A required change.')]
        assert events[-1].result.status == 'partial'
        assert 'Diff is empty' in str(events[-1].result)
    asyncio.run(check())


def test_cancel_during_deferred_baseline_never_executes_tool(tmp_path):
    async def check():
        registry = create_default_registry(tmp_path)
        tracker = registry.workspace_tracker
        await tracker.begin_turn(deferred=True)
        scanning = asyncio.Event()
        async def capture():
            scanning.set()
            await asyncio.Event().wait()
        tracker._capture = capture
        executor = ToolExecutor(registry, PermissionManager(tmp_path, mode='auto', load_stored_rules=False),
                                workspace_tracker=tracker)
        task = asyncio.create_task(executor.execute(ToolCall(0, 'edit', 'write_file', {'path': 'no.txt', 'content': 'no'})))
        await asyncio.wait_for(scanning.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (tmp_path / 'no.txt').exists()
        assert tracker.baseline_pending and not tracker.available
    asyncio.run(check())


def test_dynamic_context_preserves_system_and_history_prefix_without_accumulating(tmp_path):
    from forge.context.manager import original_user_instructions
    from copy import deepcopy
    history = [
        {'role': 'user', 'content': 'Keep these earlier instructions.'},
        {'role': 'assistant', 'content': 'Earlier answer. ' * 1000},
    ]
    (tmp_path / 'sample.txt').write_text('evidence')
    client = ScriptedClient(request(ToolCall(0, 'read', 'read_file', {'path': 'sample.txt'})),
        [*request(), ModelTextDelta('done')], [*request(), ModelTextDelta('next')])
    conversation = Conversation(client=client, registry=create_default_registry(tmp_path), context_root=tmp_path)
    conversation.messages = deepcopy(history)
    async def run():
        async for _ in conversation.stream('Read sample.txt.'): pass
        async for _ in conversation.stream('Summarize it.'): pass
    asyncio.run(run())
    assert len({call['system'] for call in client.calls}) == 1
    prefix = client.calls[0]['messages'][0]
    assert '[Runtime request tools]' in prefix['content']
    for call in client.calls:
        assert call['messages'][:3] == [prefix, *history]
        assert str(call['messages']).count('[Runtime request tools]') == 1
        assert str(call['messages']).count('Read sample.txt.') == 1
        assert '[Remaining turn budget]' not in call['system']
    assert 'sample.txt' in client.calls[1]['messages'][-1]['content']
    assert client.calls[0]['messages'][-1] != client.calls[1]['messages'][-1]
    assert all(not str(m.get('content', '')).startswith('[ForgeCode current context]') for m in conversation.messages)
    assert original_user_instructions(client.calls[2]['messages']) == [
        'Keep these earlier instructions.', 'Read sample.txt.', 'Summarize it.']


def test_state_updates_preserve_unchanged_sections_and_drop_obsolete_context():
    from forge.runtime.runner import _place_request_context
    positions = {}
    goal = {'role': 'user', 'content': 'Inspect the file.'}
    history = [goal]
    first = _place_request_context(history, 'read only', ('rule A',), positions)
    history.extend([{'role': 'assistant', 'content': 'Checking.'}, {'role': 'user', 'content': 'Continue.'}])
    second = _place_request_context(history, 'read only', ('rule A', 'check passed'), positions, 'one-shot hook')
    assert second[:len(first)] == first
    third = _place_request_context(history, 'plan mode', ('rule B',), positions)
    assert third[1:-1] == history
    assert 'plan mode' in third[0]['content'] and 'rule B' in third[-1]['content']
    assert all(old not in str(third) for old in ('rule A', 'read only', 'check passed', 'one-shot hook'))


def test_ordinary_continuation_does_not_scan_or_claim_historical_changes(tmp_path):
    from dataclasses import replace
    from forge.hooks.manager import HookManager
    from forge.hooks.models import HookSettings
    from forge.runtime.workspace import WorkspaceSnapshot
    registry = create_default_registry(tmp_path)
    tracker = registry.workspace_tracker
    scans = []
    async def capture():
        scans.append(True)
        return WorkspaceSnapshot({'prior.txt': 'changed', 'unrelated.txt': 'user edit'})
    tracker._capture = capture
    class Client(ScriptedClient):
        async def stream(self, *args, **kwargs):
            assert not scans
            assert tracker.baseline_pending and tracker.changed_paths == ()
            async for event in super().stream(*args, **kwargs): yield event
    class Router:
        async def route(self, *args):
            return RouteResult(TurnDecision(intent='continue_task', task_relation='active',
                requires_workspace_change=False, confidence=1, reason='continue'), TokenUsage(0, 0))
    conversation = Conversation(client=Client([*request(), ModelTextDelta('done')]), registry=registry,
        context_root=tmp_path, intent_router=Router(), hook_manager=HookManager(tmp_path, HookSettings()))
    previous = conversation.task_manager.start('Earlier task')
    conversation.task_manager.active = replace(previous, workspace_paths=('prior.txt', 'reverted.txt'))
    conversation.verification_history.append(VerificationEvidence('old check', '.', 0, .01, False, 0))
    async def run():
        async for _ in conversation.stream('Continue.'): pass
    asyncio.run(run())
    assert not scans and tracker.changed_paths == ()
    assert tracker.baseline_pending
    assert all(item.freshness == 'unknown' for item in conversation.verification_history)
