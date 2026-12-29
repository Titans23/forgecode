'''Real owned background commands; no model calls and no native isolation claim.'''
import asyncio
import json
import sys

import pytest

from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.runtime.state import ToolCall


class NoModel:
    model = 'unused-offline-model'
    async def stream(self, *args, **kwargs):
        raise AssertionError('This test must not call a model')
        yield
    async def aclose(self):
        pass


async def session(tmp_path, model=None):
    root = tmp_path / 'project'
    root.mkdir()
    return await HarnessSession.open(SessionOptions(root=root, data_root=tmp_path / 'private',
        config=ForgeConfig(api_key='offline', model_id='unused-offline-model')),
        model_client_factory=lambda *args, **kwargs: model or NoModel())


def command(code):
    return f'"{sys.executable}" -u -c "{code}"'


@pytest.mark.parametrize('total', [65_536, 65_540, 1_000_004])
def test_background_tail_at_worker_limit(tmp_path, total):
    async def run():
        async with asyncio.timeout(35), await session(tmp_path) as handle:
            conversation = handle.conversation
            started = await conversation.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': command(f"print('A' * {total - 4} + 'LAST', end='')"),
                'run_in_background': True, 'timeout_seconds': 15}))
            assert started.result.success
            identity = started.result.metadata['job_id']
            done = await conversation.command_jobs.output(identity, wait_for='completion', wait_seconds=18)
            assert done.metadata['state'] == 'completed', done.error
            job = conversation.command_jobs.jobs[identity]
            metadata = job.result.metadata
            assert metadata['execution_boundary'] == 'local-trusted-file-worker'
            assert metadata['stdout_bytes'] == total and metadata['stdout'].endswith('LAST')
            assert 'LAST' in job.result.content and not metadata['stdout_artifact']
            assert not list((tmp_path / 'project/.forge/context/tool-results').glob('*.txt'))
            result = await conversation.tool_executor.execute(ToolCall(1, 'output', 'job_output', {'job_id': identity}))
            assert result.result.success and result.result.metadata['output_truncated'] == (total > 65_536)
            assert result.result.content.endswith('LAST')
            assert result.result.content.count('tail snapshot') == int(total > 65_536)
            assert job.received_bytes == {'stdout': 65_536, 'stderr': 0}
            assert job.characters <= 65_536
            assert (await conversation.command_jobs.output(identity, after=job.cursor)).content == ''

    asyncio.run(run())


@pytest.mark.parametrize('both,exit_code', [(False, 7), (True, 0)])
def test_background_tail_after_live_cursor(tmp_path, both, exit_code):
    from forge.sessions.trajectory import journal_events

    async def run():
        async with asyncio.timeout(40), await session(tmp_path) as handle:
            root = tmp_path / 'project'
            (root / 'emit.py').write_text(
                "import pathlib, sys, time\n"
                "print('READY', end='', flush=True)\n"
                "limit = time.monotonic() + 15\n"
                "while not pathlib.Path('release').exists():\n"
                "    if time.monotonic() > limit: sys.exit(99)\n"
                "    time.sleep(0.02)\n"
                f"if {both}: sys.stdout.buffer.write(b'A' * 70000 + b'OUT-END')\n"
                "sys.stderr.buffer.write(b'B' * 65535 + ('中' * 3000 + '错误结束').encode())\n"
                f"sys.exit({exit_code})\n", encoding='utf-8')
            c = handle.conversation
            started = await c.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': f'"{sys.executable}" -u emit.py', 'run_in_background': True, 'timeout_seconds': 25}))
            assert started.result.success
            identity = started.result.metadata['job_id']
            try:
                early = await c.command_jobs.output(identity, wait_seconds=12)
                assert early.metadata['state'] == 'running' and early.content == '[stdout] READY'
                cursor = early.metadata['next_cursor']
            finally:
                (root / 'release').touch()
            read = await c.tool_executor.execute(ToolCall(1, 'read', 'job_output', {
                'job_id': identity, 'after': cursor, 'wait_for': 'completion', 'wait_seconds': 18}))
            result = read.result
            job = c.command_jobs.jobs[identity]
            assert result.metadata['state'] == ('failed' if exit_code else 'completed')
            assert result.success == (exit_code == 0) and result.metadata['exit_code'] == exit_code
            if exit_code:
                assert result.error.code == 'background_command_failed'
                assert result.metadata['execution_result']['error_code'] == 'command_failed'
            assert result.metadata['timed_out'] is False and result.metadata['output_incomplete'] is False
            if sys.platform.startswith('linux'):
                assert result.metadata['cleanup']['state'] == 'clean'
            assert job.received_bytes == {'stdout': 65_536 if both else 5, 'stderr': 65_536}
            assert not job.result.metadata['stderr_artifact'] and not job.result.metadata['stdout_artifact']
            assert not (root / '.forge/context/tool-results').exists()
            assert 'READY' not in result.content and result.metadata['output_truncated']
            label = '[tail snapshot, possible gap or overlap]\n'
            assert '[stderr] ' + label + '中' * 2044 + '错误结束' in result.content
            assert ('[stdout] ' + label + 'A' * 2041 + 'OUT-END' in result.content) == both
            assert result.content.count('tail snapshot') == 1 + int(both)
            assert sum(len(chunk['text']) for chunk in job.chunks) == job.characters <= 65_536
            final = result.metadata['next_cursor']
            assert final == job.cursor > cursor
            empty = await c.command_jobs.output(identity, after=final)
            assert empty.content == '' and empty.metadata['next_cursor'] == final
            assert (await c.command_jobs.output(identity, after=final + 1)).error.code == 'invalid_cursor'
            events = journal_events(c.session_journal.path)
            [end] = [e['payload'] for e in events if e['type'] == 'job_finished']
            assert end['state'] == job.state and end['next_cursor'] == final and end['output_truncated']
            assert end['output'] == list(job.chunks)
        assert handle.cleanup['state'] == 'clean'

    asyncio.run(run())


@pytest.mark.parametrize('status,changes', [
    ('completed', {'stdout_bytes': 12}),  # All 12 bytes arrived, including two 3-byte characters.
    ('completed', {'stdout_truncated': False}),
    ('completed', {'stdout': None}),
    ('completed', {'stdout_bytes': None}),
    ('indeterminate', {}),
    ('cancelled', {}),
    ('completed', {'cleanup': {'state': 'transferred'}}),
    ('failed', {'cleanup': {'state': 'unknown'}}),
])
def test_background_tail_requires_confirmed_gap(status, changes):
    from types import SimpleNamespace
    from forge.process_output import process_output
    from forge.runtime.jobs import CommandJobs
    from forge.tool_types import ToolResult

    async def run():
        jobs = CommandJobs()
        metadata = {'execution_boundary': 'local-trusted-file-worker', 'stdout': '123456结尾',
                    'stdout_bytes': 24, 'stdout_truncated': True, **changes}

        async def operation():
            process_output.get()('stdout', '123456中文'.encode())
            result = (ToolResult.ok('done', metadata=metadata) if status == 'completed' else
                      ToolResult.fail('failed', 'stopped', metadata=metadata))
            return SimpleNamespace(result=result, record=SimpleNamespace(status=status))

        identity = jobs.start(ToolCall(0, 'job', 'run_command', {'command': 'fixture'}), operation, owner=None)
        done = await jobs.output(identity, wait_for='completion', wait_seconds=2)
        assert done.metadata['state'] not in {'running', 'queued'}
        assert done.content == '[stdout] 123456中文' and done.metadata['next_cursor'] == 1
        await jobs.close()

    asyncio.run(run())


def test_background_tail_small_limit_does_not_join_head_and_tail():
    from types import SimpleNamespace
    from forge.process_output import process_output
    from forge.runtime.jobs import CommandJobs
    from forge.tool_types import ToolResult

    async def run():
        events = []
        jobs = CommandJobs(journal=SimpleNamespace(append=lambda kind, payload: events.append((kind, payload))))

        async def operation():
            process_output.get()('stdout', b'PREFIX123456')
            result = ToolResult.fail('command_timeout', 'timed out', metadata={
                'execution_boundary': 'local-trusted-file-worker', 'stdout': 'PREFIX结尾',
                'stdout_bytes': 30, 'stdout_truncated': True, 'output_incomplete': True,
                'timed_out': True, 'cleanup': {'state': 'clean'}})
            return SimpleNamespace(result=result, record=SimpleNamespace(status='failed'))

        identity = jobs.start(ToolCall(0, 'job', 'run_command', {'command': 'fixture'}), operation, owner=None)
        done = await jobs.output(identity, wait_for='completion', wait_seconds=2)
        assert not done.success and done.metadata['execution_result']['error_code'] == 'command_timeout'
        assert done.metadata['timed_out'] and done.metadata['output_incomplete']
        assert jobs.jobs[identity].discarded_characters == 0 and done.metadata['output_truncated']
        [end] = [payload for kind, payload in events if kind == 'job_finished']
        assert end['output_truncated'] and end['next_cursor'] == 2
        tail = await jobs.output(identity, after=1)
        assert tail.content == '[stdout] [tail snapshot, possible gap or overlap]\n结尾'
        await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize('name', ['job_output', 'job_kill'])
def test_foreign_job_control_cannot_enable_background_dispatch(tmp_path, name):
    from forge.runtime.jobs import CommandJobs

    async def run():
        async with await session(tmp_path) as handle:
            c = handle.conversation
            control = c.registry.implementation(name)
            c.registry.unregister(name)
            c.registry.register(type(control)(tmp_path, CommandJobs()))
            schema = next(t['input_schema'] for t in c._tool_definitions() if t['name'] == 'run_command')
            assert 'run_in_background' not in schema['properties']
            outcome = await c.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': command('print(1)'), 'run_in_background': True}))
            assert outcome.result.error.code == 'background_unavailable'
            assert not c.command_jobs.jobs
    asyncio.run(run())


@pytest.mark.parametrize('cutoff,reason', [(None, 'wait_timeout'), (12, 'caller_deadline')])
def test_output_wait_expiry_does_not_kill_job(monkeypatch, cutoff, reason):
    from forge.runtime import jobs
    now = 10
    monkeypatch.setattr(jobs, 'monotonic', lambda: now)

    async def run():
        manager = jobs.CommandJobs(caller_deadline=cutoff)
        job = jobs.CommandJob('id', 'call', object(), 'fixture', state='running', started_at=now)
        manager.jobs[job.id] = job

        async def wake():
            nonlocal now
            now = cutoff or 15
            job.feed('stdout', b'partial')

        monkeypatch.setattr(job.changed, 'wait', wake)
        result = await manager.output(job.id, wait_for='completion', wait_seconds=5)
        assert result.metadata['wait_reason'] == reason
        assert result.metadata['waited_seconds'] == now - 10
        assert job.state == 'running' and 'partial' in result.content

    asyncio.run(run())


def test_background_command_streams_before_completion_and_preserves_one_tool_lifecycle(tmp_path):
    async def run():
        handle = await session(tmp_path)
        conversation = handle.conversation
        try:
            # A real child cannot finish until the reader has checked cancellation.
            root = tmp_path / 'project'
            (root / 'emit.py').write_text(
                "import pathlib, time\nprint('first', flush=True)\n"
                "while not pathlib.Path('release').exists(): time.sleep(.02)\n"
                "print('last', flush=True)\n", encoding='utf-8')
            outcome = await conversation.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': f'"{sys.executable}" -u emit.py',
                'run_in_background': True, 'timeout_seconds': 15}))
            assert outcome.result.success and outcome.result.metadata['background']
            identity = outcome.result.metadata['job_id']
            async with asyncio.timeout(15):
                while True:
                    early = await conversation.command_jobs.output(identity, wait_seconds=1)
                    if 'first' in early.content:
                        break
            assert early.metadata['state'] == 'running' and 'last' not in early.content
            cursor = early.metadata['next_cursor']
            # Replaying old output must not turn completion waits into a busy loop.
            waiting = asyncio.create_task(conversation.command_jobs.output(identity, wait_for='completion', wait_seconds=15))
            await asyncio.sleep(.05)
            assert not waiting.done()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError): await waiting
            assert conversation.command_jobs.jobs[identity].state == 'running'
            (root / 'release').touch()
            completed = await conversation.command_jobs.output(identity, wait_for='completion', wait_seconds=15)
            assert completed.metadata['state'] == 'completed' and completed.metadata['wait_reason'] == 'completed'
            final = await conversation.tool_executor.execute(ToolCall(1, 'read-output', 'job_output', {
                'job_id': identity, 'after': cursor}))
            assert final.result.metadata['state'] == 'completed'
            assert 'last' in final.result.content and 'first' not in final.result.content
            empty = await conversation.command_jobs.output(identity, after=final.result.metadata['next_cursor'])
            assert empty.content == ''
            rows = [json.loads(line) for line in conversation.session_journal.path.read_text(encoding='utf-8').splitlines()]
            assert sum(row['type'] == 'tool_started' and row['payload']['tool_call_id'] == 'start' for row in rows) == 1
            assert sum(row['type'] == 'tool_completed' and row['payload']['tool_call_id'] == 'start' for row in rows) == 1
            assert sum(row['type'] == 'job_finished' for row in rows) == 1
        finally:
            await handle.close()
        assert handle.cleanup['state'] == 'clean'
    asyncio.run(run())


def test_owned_job_cancel_prevents_late_write_and_blocks_permission_switch(tmp_path):
    async def run():
        handle = await session(tmp_path)
        conversation = handle.conversation
        try:
            outcome = await conversation.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': command("import time; from pathlib import Path; print('ready', flush=True); time.sleep(30); Path('late.txt').write_text('late')"),
                'run_in_background': True, 'timeout_seconds': 45}))
            identity = outcome.result.metadata['job_id']
            async with asyncio.timeout(15):
                while 'ready' not in (await conversation.command_jobs.output(identity, wait_seconds=1)).content:
                    pass
            with pytest.raises(RuntimeError, match='command jobs'):
                await conversation.select_permissions('read-only')
            killed = await conversation.tool_executor.execute(ToolCall(1, 'kill', 'job_kill', {'job_id': identity}))
            assert killed.result.success and killed.result.metadata['state'] == 'cancelled'
            assert not conversation.command_jobs.running
            assert not (tmp_path / 'project' / 'late.txt').exists()
            assert not conversation.tool_executor.backend.observer._owners
            unknown = await conversation.command_jobs.cancel('job-from-another-session')
            assert unknown.error.code == 'unknown_job'
        finally:
            await handle.close()
        assert handle.cleanup['state'] == 'clean'
    asyncio.run(run())


def test_cancelling_one_job_allows_the_model_to_continue(tmp_path):
    from forge.runtime.state import ModelToolCallCompleted, ModelResponseCompleted, ModelTextDelta
    async def run():
        class Model(NoModel):
            calls = 0
            async def stream(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    yield ModelToolCallCompleted(ToolCall(0, 'background', 'run_command', {
                        'command': command("import time; print('ready', flush=True); time.sleep(30)"),
                        'run_in_background': True, 'timeout_seconds': 40}))
                elif self.calls == 2:
                    jobs = handle.conversation.command_jobs
                    identity = next(iter(jobs.jobs))
                    async with asyncio.timeout(10):
                        cursor = 0
                        while True:
                            output = await jobs.output(identity, after=cursor, wait_seconds=1)
                            if 'ready' in output.content:
                                break
                            assert output.metadata['state'] in {'queued', 'running'}
                            cursor = output.metadata['next_cursor']
                    yield ModelToolCallCompleted(ToolCall(0, 'stop', 'job_kill', {'job_id': identity}))
                elif self.calls == 3:
                    yield ModelToolCallCompleted(ToolCall(0, 'next', 'run_command', {
                        'command': command("print('continued')")}))
                else:
                    yield ModelTextDelta('Continued after cancelling only the job.')
                yield ModelResponseCompleted('end_turn' if self.calls == 4 else 'tool_use')
        model = Model()
        handle = await session(tmp_path, model)
        try:
            result = await asyncio.wait_for(handle.run('Start, cancel, then run another command.'), 25)
            assert result.status == 'completed' and model.calls == 4
            jobs = handle.conversation.command_jobs
            assert not jobs.running and next(iter(jobs.jobs.values())).state == 'cancelled'
            rows = handle.conversation.session_store.load(handle.conversation.session_journal.session_id)
            assert not rows.pending_inputs
        finally:
            await handle.close()
        assert handle.cleanup['state'] == 'clean'
    asyncio.run(run())


def test_job_cancellation_with_unconfirmed_cleanup_remains_indeterminate(tmp_path):
    from forge.permissions.policy import PermissionManager
    from forge.runtime.agent_loop import Conversation
    from forge.tools.base import ToolRegistry
    from forge.tools.shell import RunCommandTool
    from forge.tool_types import ToolExecutionCancelled
    async def run():
        entered = asyncio.Event()
        class Backend:
            async def execute(self, call, registry):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    raise ToolExecutionCancelled({'state': 'unknown'}) from None
        c = Conversation(client=NoModel(), registry=ToolRegistry([RunCommandTool(tmp_path)]),
            context_root=tmp_path, include_task_tools=False, tool_backend=Backend(),
            permission_manager=PermissionManager(tmp_path, mode='never', execution_mode='full-access', load_stored_rules=False))
        outcome = await c.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
            'command': 'unexecuted-fixture', 'run_in_background': True}))
        await asyncio.wait_for(entered.wait(), 2)
        stopped = await c.command_jobs.cancel(outcome.result.metadata['job_id'])
        assert not stopped.success and stopped.error.code == 'INDETERMINATE'
        await c.command_jobs.close()
    asyncio.run(run())


def test_job_output_keeps_execution_error_details_and_termination_facts():
    from dataclasses import asdict
    from types import SimpleNamespace
    from forge.runtime.jobs import CommandJobs
    from forge.tool_types import ToolResult

    async def run():
        jobs = CommandJobs()
        original = ToolResult.fail('INDETERMINATE', 'Helper exited.',
            details={'worker_exit_code': 17, 'exception': [{'type': 'OSError', 'message': 'pipe closed'}]},
            metadata={'timed_out': False, 'cleanup': {'state': 'clean'}, 'output_incomplete': True})
        async def operation():
            return SimpleNamespace(result=original, record=SimpleNamespace(status='indeterminate'))
        identity = jobs.start(ToolCall(0, 'job', 'run_command', {'command': 'fixture'}), operation, owner=None)
        observed = await jobs.output(identity, wait_for='completion', wait_seconds=1)
        assert observed.error.code == 'INDETERMINATE'
        assert observed.error.details == original.error.details
        assert observed.metadata['execution_result']['error'] == asdict(original.error)
        assert observed.metadata['timed_out'] is False
        assert observed.metadata['cleanup'] == {'state': 'clean'}
        assert observed.metadata['output_incomplete'] is True
        await jobs.close()
    asyncio.run(run())


def test_job_cannot_report_confirmed_cancellation_without_cleanup_evidence():
    from forge.runtime.jobs import CommandJobs
    from forge.tool_types import ToolExecutionCancelled
    async def run():
        jobs = CommandJobs()
        async def uncertain():
            raise ToolExecutionCancelled({'state': 'unknown'})
        identity = jobs.start(ToolCall(0, 'job', 'run_command', {'command': 'fixture'}), uncertain, owner=None)
        result = await jobs.output(identity, wait_for='completion', wait_seconds=1)
        assert result.metadata['state'] == 'indeterminate'
        assert result.error.code == 'INDETERMINATE'
        assert result.error.details['cleanup']['state'] == 'unknown'
        await jobs.close()
    asyncio.run(run())


def test_immediate_job_cancel_and_close_do_not_leave_queued_state(tmp_path):
    from forge.runtime.jobs import CommandJobs
    async def run():
        jobs = CommandJobs(limit=1)
        async def never_start():
            raise AssertionError('Cancelled job must not run')
        call = ToolCall(0, 'start', 'run_command', {'command': 'unused'})
        identity = jobs.start(call, never_start, owner=object())
        result = await jobs.cancel(identity)
        assert result.metadata['state'] == 'cancelled'
        assert not jobs.running
        await jobs.close()
        with pytest.raises(RuntimeError, match='closing'):
            jobs.start(call, never_start, owner=object())
    asyncio.run(run())


@pytest.mark.parametrize('accept', [True, False])
def test_background_grant_is_once_and_lives_until_owned_job_ends(tmp_path, accept):
    from forge.permissions.policy import ApprovalResponse, PermissionManager
    from forge.runtime.agent_loop import Conversation
    from forge.tools.base import ToolRegistry, ToolResult
    from forge.tools.shell import RunCommandTool
    async def run():
        release = asyncio.Event()
        entered = asyncio.Event()
        prompts, opened, closed = [], [], []
        class Wider:
            async def execute(self, call, registry):
                assert 'sandbox_permissions' not in call.arguments
                assert 'run_in_background' not in call.arguments
                entered.set()
                await release.wait()
                return ToolResult.ok('completed', metadata={'exit_code': 0})
        class Backend:
            def open_approved(self, mode):
                opened.append(mode)
                return Wider()
            async def close_approved(self, backend):
                closed.append(backend)
                return {'state': 'clean'}
            async def execute(self, call, registry):
                raise AssertionError('The default restricted backend must not run the widened command')
            async def close(self):
                return {'state': 'clean'}
        async def approve(request):
            prompts.append(request)
            return ApprovalResponse('allow_once' if accept else 'deny')
        permissions = PermissionManager(tmp_path, mode='ask', execution_mode='read-only',
            approval_handler=approve, load_stored_rules=False)
        conversation = Conversation(client=NoModel(), registry=ToolRegistry([RunCommandTool(tmp_path)]),
            context_root=tmp_path, include_task_tools=False, permission_manager=permissions, tool_backend=Backend())
        try:
            outcome = await conversation.tool_executor.execute(ToolCall(0, 'start', 'run_command', {
                'command': 'echo allowed', 'run_in_background': True,
                'sandbox_permissions': 'danger-full-access', 'justification': 'One owned fixture command.'}))
            assert len(prompts) == 1 and permissions.execution_mode == 'read-only'
            if not accept:
                assert outcome.result.error.code == 'permission_denied'
                assert not opened and not conversation.command_jobs.jobs
                return
            identity = outcome.result.metadata['job_id']
            await asyncio.wait_for(entered.wait(), 5)
            assert opened == ['full-access'] and not closed
            release.set()
            await asyncio.wait_for(conversation.command_jobs.jobs[identity].task, 5)
            assert len(closed) == 1 and len(prompts) == 1
            assert permissions.execution_mode == 'read-only'
        finally:
            await conversation.runtime_close()
    asyncio.run(run())


def test_cancelling_the_model_turn_drains_its_background_command(tmp_path):
    from contextlib import aclosing
    from forge.runtime.state import ModelToolCallCompleted, ModelResponseCompleted
    async def run():
        waiting = asyncio.Event()
        class Model(NoModel):
            calls = 0
            async def stream(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    yield ModelToolCallCompleted(ToolCall(0, 'background', 'run_command', {
                        'command': command("import time; print('ready', flush=True); time.sleep(30)"),
                        'run_in_background': True, 'timeout_seconds': 40}))
                    yield ModelResponseCompleted('tool_use')
                else:
                    waiting.set()
                    await asyncio.Event().wait()
        handle = await session(tmp_path, Model())
        conversation = handle.conversation
        async def consume():
            async with aclosing(conversation.stream('Start the independent command.')) as events:
                async for _ in events:
                    pass
        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(waiting.wait(), 15)
            identity = next(iter(conversation.command_jobs.jobs))
            async with asyncio.timeout(15):
                while 'ready' not in (await conversation.command_jobs.output(identity, wait_seconds=1)).content:
                    pass
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
            assert not conversation.command_jobs.running
            assert not conversation.tool_executor.backend.observer._owners
            assert not conversation._running
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await handle.close()
    asyncio.run(run())


def test_streamed_output_caps_and_cursor_validation():
    from forge.runtime.jobs import CommandJob, CommandJobs
    async def run():
        jobs = CommandJobs()
        job = CommandJob('job-test', 'call', None, 'synthetic', state='completed')
        jobs.jobs[job.id] = job
        job.feed('stdout', b'a' * 70000)
        job.feed('stderr', '\u4e2d'.encode('utf-8')[:1])
        job.feed('stderr', '\u4e2d'.encode('utf-8')[1:])
        result = await jobs.output(job.id)
        assert job.characters <= 65536 and result.metadata['output_truncated']
        assert '\u4e2d' in result.content
        assert (await jobs.output(job.id, after=job.cursor + 1)).error.code == 'invalid_cursor'
    asyncio.run(run())


@pytest.mark.parametrize('ending', ['complete', 'timeout', 'cancel'])
def test_redirected_child_remains_owned_after_launcher_exit(tmp_path, ending):
    async def run():
        handle = await session(tmp_path)
        root = tmp_path / 'project'
        (root / 'child.py').write_text(
            "from pathlib import Path\nimport time\n"
            "Path('started').touch()\n"
            "while not Path('release').exists(): time.sleep(.02)\n"
            "Path('done').write_text('finished')\n")
        (root / 'launch.py').write_text(
            "import subprocess,sys\n"
            "subprocess.Popen([sys.executable,'child.py'],start_new_session=True,"
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n")
        jobs = handle.conversation.command_jobs
        try:
            result = await handle.conversation.tool_executor.execute(ToolCall(0, 'launch', 'run_command', {
                'command': f'"{sys.executable}" launch.py', 'run_in_background': True,
                'timeout_seconds': 5 if ending == 'timeout' else 20}))
            identity = result.result.metadata['job_id']
            async with asyncio.timeout(15):
                while not (root / 'started').exists():
                    assert jobs.jobs[identity].state in {'queued', 'running'}
                    await asyncio.sleep(.01)
            observed = await jobs.output(identity)
            assert observed.metadata['state'] == 'running'
            if ending == 'complete':
                (root / 'release').touch()
                finished = await jobs.output(identity, wait_for='completion', wait_seconds=10)
                assert finished.metadata['state'] == 'completed'
                assert (root / 'done').read_text() == 'finished'
            else:
                if ending == 'cancel':
                    await jobs.cancel(identity)
                finished = await jobs.output(identity, wait_for='completion', wait_seconds=10)
                assert finished.metadata['state'] == ('cancelled' if ending == 'cancel' else 'failed')
                if ending == 'timeout':
                    assert jobs.jobs[identity].result.error.code == 'command_timeout'
                (root / 'release').touch()
                await asyncio.sleep(.15)
                assert not (root / 'done').exists()
        finally:
            await handle.close()
        assert handle.cleanup['state'] == 'clean'
    asyncio.run(run())


def test_completion_wait_respects_caller_deadline_without_stopping_job():
    from forge.runtime.jobs import CommandJob, CommandJobs
    from time import monotonic
    async def run():
        jobs = CommandJobs(caller_deadline=monotonic() + .05)
        job = CommandJob('owned', 'call', None, 'pending', state='running')
        jobs.jobs[job.id] = job
        job.feed('stdout', b'old output')
        result = await asyncio.wait_for(jobs.output(job.id, wait_for='completion', wait_seconds=3600), 1)
        assert result.metadata['wait_reason'] == 'caller_deadline'
        assert result.metadata['state'] == 'running' and 'old output' in result.content
        assert (await jobs.output(job.id, after=result.metadata['next_cursor'])).content == ''
    asyncio.run(run())


@pytest.mark.parametrize('structured_finish', [False, True])
def test_session_service_survives_answer_and_verification_but_not_session_close(tmp_path, structured_finish):
    import socket
    from forge.runtime.state import ModelToolCallCompleted, ModelResponseCompleted, ModelTextDelta
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    server = command(f"import socket,time; s=socket.socket(); s.bind(('127.0.0.1',{port})); s.listen(); print('READY',flush=True); time.sleep(60)")
    async def run():
        class Model(NoModel):
            calls = 0
            async def stream(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    yield ModelToolCallCompleted(ToolCall(0, 'service', 'run_command', {
                        'command': server, 'run_in_background': True, 'lifetime': 'session', 'timeout_seconds': None}))
                elif self.calls == 2:
                    jobs = handle.conversation.command_jobs
                    identity = next(iter(jobs.jobs))
                    async with asyncio.timeout(10):
                        cursor = 0
                        while True:
                            output = await jobs.output(identity, after=cursor, wait_seconds=1)
                            if 'READY' in output.content:
                                break
                            assert output.metadata['state'] in {'queued', 'running'}, output
                            cursor = output.metadata['next_cursor']
                    yield ModelToolCallCompleted(ToolCall(0, 'ready', 'verify', {
                        'command': command(f"import socket; s=socket.create_connection(('127.0.0.1',{port}),timeout=2); s.close()")}))
                elif self.calls == 3 and structured_finish:
                    yield ModelToolCallCompleted(ToolCall(0, 'finish', 'finish_task', {
                        'task_kind': 'answer', 'status': 'completed', 'summary': 'Service is ready.'}))
                else:
                    yield ModelTextDelta('Service is ready.')
                yield ModelResponseCompleted('tool_use' if self.calls < 3 or self.calls == 3 and structured_finish else 'end_turn')
        handle = await session(tmp_path, Model())
        try:
            result = await asyncio.wait_for(handle.run('Run the requested service until this session closes.'), 25)
            assert result.status == 'completed' and result.verification.success
            jobs = handle.conversation.command_jobs
            assert jobs.running and not jobs.pending_commands
            with socket.create_connection(('127.0.0.1', port), timeout=2):
                pass
            assert (await handle.run('Confirm the already running service.')).status == 'completed'
            from forge.sessions.trajectory import journal_to_openai
            live = journal_to_openai(handle.journal.path)
            assert live[0]['metadata']['completeness']['active_jobs']
            assert not live[0]['metadata']['completeness']['record_closed']
            with pytest.raises(RuntimeError, match='command jobs'):
                await handle.set_permissions('read-only')
        finally:
            await handle.close()
        assert handle.cleanup['state'] == 'clean' and not jobs.running
        # Windows may finish TCP socket rundown just after the last owned PID exits.
        async with asyncio.timeout(3):
            while True:
                try:
                    probe = socket.create_connection(('127.0.0.1', port), timeout=.2)
                except OSError:
                    break
                probe.close()
                await asyncio.sleep(.05)
        records = handle.conversation.session_store._read_records(handle.conversation.session_journal.path)
        assert any(r['type'] == 'job_retained' for r in records)
        ended = [handle.conversation.session_store._payload(r, handle.conversation.session_journal.path)
                 for r in records if r['type'] == 'job_finished']
        assert ended[-1]['state'] == 'cancelled' and ended[-1]['lifetime'] == 'session'
        from forge.sessions.trajectory import journal_to_atif, journal_to_openai
        rows = journal_to_openai(handle.journal.path)
        job_events = rows[0]['metadata']['command_jobs']
        assert [r['type'] for r in job_events] == ['job_started','job_retained','job_finished']
        assert job_events[-1]['payload']['state'] == 'cancelled'
        assert job_events[-1]['payload']['origin_turn_id'] == rows[0]['metadata']['turn_id']
        assert job_events[-1]['recorded_turn_id'] != rows[0]['metadata']['turn_id']
        assert rows[0]['metadata']['completeness']['record_closed']
        assert not rows[-1]['metadata']['command_jobs']
        atif = journal_to_atif(handle.journal.path)
        service_end = [s for s in atif['steps'] if s['message'] == 'job_finished']
        assert service_end[-1]['extra']['command_job']['state'] == 'cancelled'
    asyncio.run(run())


@pytest.mark.parametrize('structured_finish', [False, True])
def test_both_completion_paths_wait_for_finite_jobs(tmp_path, structured_finish):
    from forge.runtime.state import ModelToolCallCompleted, ModelResponseCompleted, ModelTextDelta
    async def run():
        class Model(NoModel):
            calls = 0
            async def stream(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    yield ModelToolCallCompleted(ToolCall(0, 'finite', 'run_command', {
                        'command': command("import time; time.sleep(30)"), 'run_in_background': True, 'timeout_seconds': 40}))
                elif self.calls == 2:
                    if structured_finish:
                        yield ModelToolCallCompleted(ToolCall(0, 'early', 'finish_task', {
                            'task_kind': 'answer', 'status': 'completed', 'summary': 'Premature answer.'}))
                    else:
                        yield ModelTextDelta('Premature answer.')
                elif self.calls == 3:
                    assert 'Finite command jobs' in str(kwargs['messages'])
                    yield ModelToolCallCompleted(ToolCall(0, 'stop', 'job_kill', {
                        'job_id': next(iter(handle.conversation.command_jobs.jobs))}))
                else:
                    yield ModelTextDelta('Finite work stopped.')
                yield ModelResponseCompleted('end_turn' if self.calls >= 4 or self.calls == 2 and not structured_finish else 'tool_use')
        model = Model()
        handle = await session(tmp_path, model)
        try:
            result = await asyncio.wait_for(handle.run('Exercise the finite job completion boundary.'), 25)
            assert result.status == 'completed' and result.text == 'Finite work stopped.' and model.calls == 4
        finally:
            await handle.close()
    asyncio.run(run())
