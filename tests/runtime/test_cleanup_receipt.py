"""Linux process ownership tests use only short-lived children of this test."""
import asyncio
import os
import select
import shlex
import sys

import pytest

from forge.release import processes
from forge.tool_types import ToolExecutionCancelled
from forge.tools.shell import run_process


pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux command supervisor')

CHILD = """
import os, time
from pathlib import Path
Path('pid').write_text(str(os.getpid()))
Path('started').touch()
for _ in range(800):
    if Path('release').exists():
        Path('done').touch()
        break
    time.sleep(.01)
"""


async def wait_started(root):
    await wait_file(root / 'started')


async def wait_file(path):
    async with asyncio.timeout(6):
        while not path.exists():
            await asyncio.sleep(.01)


def wrap_worker(monkeypatch, program):
    original = processes.worker_argv

    def argv(*args, **kwargs):
        command = original(*args, **kwargs)
        module = command.index('forge.workers')
        return [*command[:module - 1], '-c', program, *command[module + 1:]]

    monkeypatch.setattr(processes, 'worker_argv', argv)


def inject_missing_children(monkeypatch, root):
    wrap_worker(monkeypatch, f"""
from pathlib import Path
from forge.tools import linux_process_worker as worker
from forge.workers import main
def missing():
    Path({str(root / 'injected')!r}).touch()
    raise FileNotFoundError('injected children read failure')
worker.children = missing
raise SystemExit(main())
""")


def test_failed_children_read_cannot_confirm_cancellation(tmp_path, monkeypatch):
    inject_missing_children(monkeypatch, tmp_path)

    async def run():
        command = [sys.executable, '-I', '-B', '-c', CHILD]
        task = asyncio.create_task(run_process(command, cwd=tmp_path, timeout_seconds=10))
        try:
            await wait_started(tmp_path)
            task.cancel()
            with pytest.raises(ToolExecutionCancelled) as exc:
                await task
            assert (tmp_path / 'injected').exists()
            assert not (tmp_path / 'done').exists()
            (tmp_path / 'release').touch()
            await asyncio.sleep(.25)
            late_write = (tmp_path / 'done').exists()
            assert exc.value.cleanup['state'] == 'unknown', (exc.value.cleanup, late_write)
            assert not late_write, 'the direct child was still available through its Popen handle'
        finally:
            (tmp_path / 'release').touch()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_outer_helper_cleanup_failure_marks_job_indeterminate(tmp_path, monkeypatch):
    from forge.api import HarnessSession, SessionOptions
    from forge.config import ForgeConfig
    from forge.runtime.state import ToolCall

    class Offline:
        model = 'offline'

        async def aclose(self):
            pass

    async def run():
        root = tmp_path / 'project'
        root.mkdir()
        (root / 'child.py').write_text(CHILD)
        options = SessionOptions(root=root, data_root=tmp_path / 'data',
                                 config=ForgeConfig(api_key='unused', model_id='offline'))
        async with await HarnessSession.open(options, model_client_factory=lambda *a, **kw: Offline()) as session:
            inject_missing_children(monkeypatch, root)
            jobs = session.conversation.command_jobs
            outcome = await session.conversation.tool_executor.execute(ToolCall(0, 'canary', 'run_command', {
                'command': shlex.join([sys.executable, '-I', '-B', 'child.py']),
                'run_in_background': True, 'timeout_seconds': 10}))
            assert outcome.result.success
            identity = outcome.result.metadata['job_id']
            try:
                await wait_started(root)
                result = await jobs.cancel(identity)
                assert (root / 'injected').exists()
                assert not result.success and result.error.code == 'INDETERMINATE'
                assert jobs.jobs[identity].state == 'indeterminate'
                assert result.metadata['cleanup']['state'] == 'unknown'
                assert not (root / 'done').exists()
                (root / 'release').touch()
                await asyncio.sleep(.25)
                print('injected helper: indeterminate, wrote_after_return=', (root / 'done').exists())
            finally:
                (root / 'release').touch()

    asyncio.run(run())


@pytest.mark.parametrize('code', [0, 1, 125])
def test_command_status_is_independent_of_cleanup(tmp_path, code):
    result = asyncio.run(run_process([sys.executable, '-c', f'raise SystemExit({code})'],
                                     cwd=tmp_path, timeout_seconds=5))
    assert result.exit_code == code and not result.timed_out
    assert result.cleanup['state'] == 'clean'


@pytest.mark.parametrize('frame', [b'', b'clean', b'clean\nclean\n', b'yes\n', b'x' * 512])
def test_missing_partial_duplicate_and_invalid_receipts(frame):
    from forge.release.cleanup_receipt import ReceiptPipe
    receipt = ReceiptPipe()
    try:
        os.write(receipt.writer, frame)
        receipt.close_writer()
        assert receipt.collect()['state'] == 'unknown'
    finally:
        receipt.close()


def test_receipt_requires_eof_and_never_waits_for_a_writer():
    from forge.release.cleanup_receipt import ReceiptPipe, send_receipt
    receipt = ReceiptPipe()
    extra = os.dup(receipt.writer)
    os.write(extra, b'clean\n')
    receipt.close_writer()
    assert receipt.collect()['state'] == 'unknown'
    send_receipt(extra)  # Reader gone, as with a transferred service.


def test_invalid_or_aliased_control_fds_rejected():
    from forge.release.cleanup_receipt import ReceiptPipe
    pipe = ReceiptPipe()
    duplicate = os.dup(pipe.writer)
    try:
        flag = f'--receipt-fd={pipe.writer}'
        for options in ([flag, flag], [flag, f'--ready-fd={pipe.writer}'],
                        [flag, f'--ready-fd={duplicate}'], ['--receipt-fd=2'], ['--receipt-fd=-1'],
                        [f'--receipt-fd={pipe.reader}'], ['--receipt-fd=abc'], ['--ready-fd=9999999999999']):
            assert processes.main(['["unused"]', '0', *options]) == 125
    finally:
        os.close(duplicate)
        pipe.close()


def test_no_receipt_on_worker_crash_even_with_ordinary_exit_code(tmp_path, monkeypatch):
    wrap_worker(monkeypatch, 'import os; os._exit(1)')
    result = asyncio.run(run_process(['unused'], cwd=tmp_path, timeout_seconds=5))
    assert result.exit_code == 1
    assert result.cleanup['state'] == 'unknown'


def test_timeout_and_missing_receipt_are_separate_facts(tmp_path, monkeypatch):
    from forge.tools.shell import process_metadata

    wrap_worker(monkeypatch, """
import os
from forge.release import cleanup_receipt
from forge.workers import main
cleanup_receipt.send_receipt = lambda fd, reason: os.close(fd)
raise SystemExit(main())
""")
    result = asyncio.run(run_process([sys.executable, '-c', 'import time; time.sleep(6)'],
                                     cwd=tmp_path, timeout_seconds=1, input_text='x' * 1_000_000))
    metadata = process_metadata(result)
    assert metadata['timed_out'] and metadata['cleanup']['state'] == 'unknown'
    assert metadata['cleanup']['reason'] == 'missing_cleanup_receipt'


def test_helper_cleanup_deadline_is_reported_even_when_command_succeeds(tmp_path, monkeypatch):
    from forge.sandbox.process_owner import LocalProcessOwner

    wrap_worker(monkeypatch, """
from forge.tools import linux_process_worker
from forge.workers import main
linux_process_worker.cleanup = lambda: False
raise SystemExit(main())
""")

    async def run():
        owner = await LocalProcessOwner.start(['/bin/true'], cwd=tmp_path, environment=dict(os.environ))
        try:
            assert await asyncio.wait_for(owner.process.wait(), 4) == 0
        finally:
            report = await owner.close()
        assert report['state'] == 'unknown' and report['reason'] == 'cleanup_deadline'

    asyncio.run(run())


def test_command_cannot_inherit_the_supervisor_receipt(tmp_path, monkeypatch):
    wrap_worker(monkeypatch, """
import os, sys
from forge.workers import main
fd = int(next(arg.split('=')[1] for arg in sys.argv if arg.startswith('--receipt-fd=')))
os.environ['OWNED_PIPE'] = os.readlink('/proc/self/fd/' + str(fd))
raise SystemExit(main())
""")
    code = """import os
from pathlib import Path
target = os.environ['OWNED_PIPE']
for fd in Path('/proc/self/fd').iterdir():
    try:
        assert os.readlink(fd) != target
    except FileNotFoundError:
        pass
"""
    result = asyncio.run(run_process([sys.executable, '-c', code], cwd=tmp_path, timeout_seconds=5))
    assert result.exit_code == 0, result.stderr
    assert result.cleanup['state'] == 'clean'


@pytest.mark.parametrize('detached', [False, True])
@pytest.mark.parametrize('ending', ['complete', 'timeout', 'cancel'])
def test_owned_child_really_exits(tmp_path, detached, ending):
    """A pidfd refers to this particular child even if its PID is later reused."""
    async def run():
        (tmp_path / 'child.py').write_text(CHILD)
        launcher = """import subprocess, sys
subprocess.Popen([sys.executable, '-I', '-B', 'child.py'], start_new_session=True,
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""
        command = [sys.executable, '-I', '-B', '-c', launcher if detached else CHILD]
        task = asyncio.create_task(run_process(command, cwd=tmp_path, timeout_seconds=2 if ending == 'timeout' else 10))
        fd = None
        try:
            await wait_started(tmp_path)
            fd = os.pidfd_open(int((tmp_path / 'pid').read_text()))
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            assert not poll.poll(0)
            if detached:
                await asyncio.sleep(.1)
            assert not task.done()
            if ending == 'cancel':
                task.cancel()
                with pytest.raises(ToolExecutionCancelled) as exc:
                    await task
                report = exc.value.cleanup
            else:
                if ending == 'complete':
                    (tmp_path / 'release').touch()
                result = await task
                assert result.timed_out == (ending == 'timeout')
                report = result.cleanup
            assert report['state'] == 'clean'
            assert poll.poll(0), 'the owned child is still alive after cleanup'
            assert (tmp_path / 'done').exists() == (ending == 'complete')
            (tmp_path / 'release').touch()
            await asyncio.sleep(.1)
            assert (tmp_path / 'done').exists() == (ending == 'complete')
        finally:
            if fd is not None:
                os.close(fd)
            (tmp_path / 'release').touch()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_cancel_during_direct_spawn_and_again_during_reaping(tmp_path, monkeypatch):
    wrap_worker(monkeypatch, """
import time
from pathlib import Path
from forge.tools import linux_process_worker as worker
from forge.workers import main
reap = worker.cleanup
def pause():
    Path('reaping').touch()
    time.sleep(.2)
    return reap()
worker.cleanup = pause
raise SystemExit(main())
""")
    original = asyncio.create_subprocess_exec
    deliver = asyncio.Event()

    async def launch(*args, **kwargs):
        child = await original(*args, **kwargs)
        await deliver.wait()
        return child

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)

    async def run():
        task = asyncio.create_task(run_process([sys.executable, '-c', CHILD], cwd=tmp_path, timeout_seconds=10))
        try:
            await wait_started(tmp_path)
            task.cancel()
            await asyncio.sleep(0)
            deliver.set()
            await wait_file(tmp_path / 'reaping')
            task.cancel()
            with pytest.raises(ToolExecutionCancelled) as exc:
                await asyncio.wait_for(task, 4)
            assert exc.value.cleanup['state'] == 'clean'
        finally:
            deliver.set()
            (tmp_path / 'release').touch()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_owner_cancelled_twice_before_ready(tmp_path, monkeypatch):
    from forge.sandbox.process_owner import LocalProcessOwner

    wrap_worker(monkeypatch, """
import time
from pathlib import Path
from forge.workers import main
Path('booting').touch()
time.sleep(.25)
raise SystemExit(main())
""")

    async def run():
        task = asyncio.create_task(LocalProcessOwner.start([sys.executable, '-c', CHILD],
                                   cwd=tmp_path, environment=dict(os.environ)))
        try:
            await wait_file(tmp_path / 'booting')
            task.cancel()
            await asyncio.sleep(.02)
            task.cancel()
            with pytest.raises(ToolExecutionCancelled) as exc:
                await asyncio.wait_for(task, 5)
            assert exc.value.cleanup['state'] == 'clean'
            (tmp_path / 'release').touch()
            await asyncio.sleep(.1)
            assert not (tmp_path / 'done').exists()
        finally:
            (tmp_path / 'release').touch()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if not task.cancelled() and not task.exception():
                await task.result().close()

    asyncio.run(run())


@pytest.mark.parametrize('stream', [1, 2])
def test_full_output_and_blocked_stdin_do_not_block_cleanup(tmp_path, stream):
    from forge.sandbox.process_owner import LocalProcessOwner

    async def run():
        code = f"""import os, signal
from pathlib import Path
signal.alarm(8)
Path('started').touch()
while True:
    os.write({stream}, b'x' * 65536)
"""
        owner = await LocalProcessOwner.start([sys.executable, '-c', code], cwd=tmp_path,
                                              environment=dict(os.environ), output=True, capture_stderr=True)
        try:
            await wait_started(tmp_path)
            owner.process.stdin.write(b'y' * 2_000_000)
            await asyncio.sleep(.1)
            assert owner.process.stdin.transport.get_write_buffer_size() > 0
            async with asyncio.timeout(3):
                first, second = await asyncio.gather(owner.close(), owner.close())
            assert first == second and first['state'] == 'clean'
            assert owner.process.returncode is not None
        finally:
            await owner.close()

    asyncio.run(run())


def test_repeated_calls_release_pipe_fds_and_tasks(tmp_path):
    from forge.sandbox.process_owner import LocalProcessOwner

    async def run():
        async def cycle():
            result = await run_process(['/bin/true'], cwd=tmp_path, timeout_seconds=5)
            assert result.cleanup['state'] == 'clean'
            owner = await LocalProcessOwner.start(['/bin/true'], cwd=tmp_path, environment=dict(os.environ))
            assert (await owner.close())['state'] == 'clean'
            await asyncio.sleep(.02)

        await cycle()
        baseline = len(os.listdir('/proc/self/fd'))
        tasks = asyncio.all_tasks()
        for _ in range(6):
            await cycle()
        assert len(os.listdir('/proc/self/fd')) <= baseline
        assert not (asyncio.all_tasks() - tasks)

    asyncio.run(run())


@pytest.mark.parametrize('inner,timeout', [(True, False), (False, False), (False, True)])
def test_missing_receipt_at_either_level_blocks_verification(tmp_path, monkeypatch, inner, timeout):
    from forge.execution import ExecutionRequest, open_execution
    from forge.runtime.state import ToolCall
    from forge.runtime.verification import verification_from_result
    from forge.tools import create_default_registry

    lost = """
import os
from forge.release import cleanup_receipt
from forge.workers import main
cleanup_receipt.send_receipt = lambda fd, reason: os.close(fd)
raise SystemExit(main())
"""
    if inner:
        # Only the nested command loses its receipt. The outer supervisor is real.
        helper = f"""
from forge.release import processes
from forge.sandbox.file_worker import main
original = processes.worker_argv
def wrapped(*args, **kwargs):
    argv = original(*args, **kwargs)
    index = argv.index('forge.workers')
    return [*argv[:index-1], '-c', {lost!r}, *argv[index+1:]]
processes.worker_argv = wrapped
raise SystemExit(main())
"""
        monkeypatch.setattr('forge.sandbox.file_client.worker_argv',
                            lambda: [sys.executable, '-I', '-B', '-c', helper])
    else:
        wrap_worker(monkeypatch, lost)

    async def run():
        root = tmp_path / 'project'
        root.mkdir()
        setup = await open_execution(ExecutionRequest(root, tmp_path / 'data', 'full-access', (), None), None)
        try:
            args = {'command': 'echo once >> marker'}
            if timeout:
                args.update(command='echo once >> marker && sleep 4', timeout_seconds=1)
            call = ToolCall(0, 'verify-once', 'verify', args)
            result = await setup.backend.execute(call, create_default_registry(root, strict_verification=False))
            assert (root / 'marker').read_text().splitlines() == ['once']
            assert not result.success and result.error.code == 'INDETERMINATE'
            assert result.metadata['cleanup']['state'] == 'unknown'
            if timeout:
                assert result.metadata['timed_out']
                assert result.error.details['command_error']['code'] == 'verification_timeout'
            else:
                assert result.metadata['exit_code'] == 0
            assert verification_from_result(result) is None
        finally:
            report = await setup.backend.close()
        assert report['state'] == 'unknown'

    asyncio.run(run())
