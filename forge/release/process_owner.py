"""Owned process trees. Process ownership alone grants no sandbox capability."""
import asyncio
import json
import os
from pathlib import Path
import sys
import subprocess

from forge.release.cleanup_receipt import ReceiptPipe, settle


def linux_process_identity(pid):
    """Start ticks disambiguate a current owned process from a reused PID."""
    try:
        return Path(f'/proc/{int(pid)}/stat').read_text().rsplit(') ', 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


class _DetachedProcess:
    """File-backed Linux child; no asyncio pipe transport can kill a handed-off service."""
    stdin = None

    def __init__(self, process):
        self.process, self.pid = process, process.pid

    @property
    def returncode(self):
        return self.process.poll()

    async def wait(self):
        while self.returncode is None:
            await asyncio.sleep(0.02)
        return self.returncode

    def terminate(self):
        self.process.terminate()

    def kill(self):
        self.process.kill()


class LocalProcessOwner:
    def __init__(self, process, job, receipt=None):
        self.process, self.job = process, job
        self._receipt = receipt
        self._closing = None
        self.transferred = False

    @classmethod
    async def start(cls, argv, *, cwd, environment, output=False, capture_stderr=False,
                    output_path=None, input_path=None, ready_deadline=None):
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise ValueError('Owned launch requires an explicit argument list')
        job = None
        receipt = None
        ready_read = ready_write = None
        options = {'cwd': cwd, 'env': environment, 'stdin': asyncio.subprocess.PIPE,
            'stdout': asyncio.subprocess.PIPE if output else asyncio.subprocess.DEVNULL,
            'stderr': asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL}
        if os.name == 'nt':
            from forge.tools.windows_job import WindowsJob
            from forge.release.processes import worker_argv
            job = WindowsJob()
            argv = worker_argv(argv)
            options['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 0x4  # CREATE_SUSPENDED
        elif sys.platform.startswith('linux'):
            from forge.release.processes import worker_argv
            receipt = ReceiptPipe()
            try:
                ready_read, ready_write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
                argv = worker_argv(argv, cleanup=True, ready_fd=ready_write, receipt_fd=receipt.writer)
            except BaseException:
                receipt.close()
                if ready_read is not None:
                    os.close(ready_read)
                    os.close(ready_write)
                raise
            options['start_new_session'] = True
            options['pass_fds'] = (ready_write, receipt.writer)
        else:
            raise ValueError('Process ownership requires Windows Job or Linux subreaper')
        process = None
        async def launch_child():
            nonlocal ready_write
            if input_path is not None:
                if not sys.platform.startswith('linux') or output_path is None:
                    raise ValueError('File-backed service handoff requires Linux')
                def spawn():
                    with Path(input_path).open('rb') as source, Path(output_path).open('wb') as destination:
                        return _DetachedProcess(subprocess.Popen(argv, **{**options,
                            'stdin': source, 'stdout': destination}))
                child = await asyncio.to_thread(spawn)
            elif output_path is not None:
                with Path(output_path).open('wb') as destination:
                    child = await asyncio.create_subprocess_exec(*argv, **{**options, 'stdout': destination})
            else:
                child = await asyncio.create_subprocess_exec(*argv, **options)
            if ready_write is not None:
                os.close(ready_write)
                ready_write = None
                receipt.close_writer()
            return child
        launch = asyncio.create_task(launch_child())
        ready = None
        exited_before_ready = False
        loop = asyncio.get_running_loop()
        if ready_deadline is None:
            ready_deadline = loop.time() + 5
        async def wait_ready():
            nonlocal exited_before_ready
            readable = asyncio.Event()
            loop.add_reader(ready_read, readable.set)
            try:
                async with asyncio.timeout_at(ready_deadline):
                    await readable.wait()
                marker = os.read(ready_read, 1)
                if marker != b'!':
                    exited_before_ready = not marker
                    raise OSError('Owned worker exited before establishing cleanup')
            finally:
                loop.remove_reader(ready_read)
        try:
            process = await asyncio.shield(launch)
            if ready_read is not None:
                ready = asyncio.create_task(wait_ready())
                await asyncio.shield(ready)
            if job:
                job.assign(process.pid)
                job.resume(process.pid)
                process.stdin.write(b'!')
                await process.stdin.drain()
            return cls(process, job, receipt)
        except BaseException as error:
            # Cancellation during launch must still obtain and reap the gated
            # child; otherwise its pipes and process can outlive the request.
            if process is None:
                try:
                    process = await settle(launch)
                except Exception:
                    pass
            if process is not None:
                if ready_read is not None:
                    # A cancel during Python startup must not kill the worker
                    # before its subreaper and signal handlers own cleanup.
                    try:
                        if ready is None:
                            ready = asyncio.create_task(wait_ready())
                        await settle(ready)
                    except (OSError, TimeoutError):
                        pass
                if process.stdin is not None:
                    process.stdin.close()
                cleanup = await settle(asyncio.create_task(cls(process, job, receipt).close()))
                # EOF before the mandatory ready byte precedes Popen. No
                # request was submitted, and the supervisor itself has exited.
                if (exited_before_ready and input_path is None and process.returncode is not None
                        and cleanup.get('reason') == 'missing_cleanup_receipt'):
                    cleanup = {'state': 'clean', 'reason': 'exited_before_dispatch'}
            else:
                if receipt is not None:
                    receipt.close()
                if job:
                    job.close()
                cleanup = {'state': 'clean', 'reason': 'launch_did_not_create_process'}
            if isinstance(error, asyncio.CancelledError):
                from forge_core.tool_types import ToolExecutionCancelled
                raise ToolExecutionCancelled(cleanup) from error
            if isinstance(error, Exception):
                error.cleanup = cleanup
            raise
        finally:
            for descriptor in (ready_read, ready_write):
                if descriptor is not None:
                    os.close(descriptor)

    async def _close(self):
        report = {'state': 'unknown', 'scope': 'owned-process-tree'}
        deadline = asyncio.get_running_loop().time() + 2
        try:
            # Reserve part of the same budget for reaping a non-responsive
            # supervisor. Forced termination never creates a clean receipt.
            async with asyncio.timeout_at(deadline if self.job else deadline - 0.1):
                if self.job:
                    self.job.terminate()
                    while self.job.active_processes():
                        await asyncio.sleep(0.01)
                    report = {**report, 'state': 'clean', 'active_processes': 0}
                    await self.process.wait()
                else:
                    if self.process.returncode is None:
                        try:
                            self.process.terminate()
                        except ProcessLookupError:
                            pass
                    # Process.wait() can also wait for undrained output pipes.
                    # The child watcher publishes returncode independently.
                    while self.process.returncode is None:
                        await asyncio.sleep(0.01)
                    if self._receipt is not None:
                        report = self._receipt.collect()
        except (OSError, TimeoutError) as error:
            report['reason'] = type(error).__name__
        finally:
            if self._receipt is not None:
                self._receipt.close()
            if self.process.stdin is not None:
                self.process.stdin.close()
            if self.job:
                self.job.close()
            if self.process.returncode is None:
                try:
                    self.process.kill()
                    if self.job:
                        await asyncio.wait_for(self.process.wait(), 1)
                    else:
                        async with asyncio.timeout_at(deadline):
                            await self.process.wait()
                except (TimeoutError, ProcessLookupError):
                    pass
            # A cancelled reader does not drain the Proactor pipe transports.
            # The owned process has settled (or cleanup is explicitly unknown);
            # close its local descriptors before the event loop can disappear.
            transport = getattr(self.process, '_transport', None)
            if transport is not None:
                transport.close()
                await asyncio.sleep(0)
        return report

    async def close(self):
        if self.transferred:
            return {'state': 'transferred', 'scope': 'owned-process-tree', 'pid': self.process.pid}
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        return await asyncio.shield(self._closing)

    def transfer(self):
        if not isinstance(self.process, _DetachedProcess) or self._closing is not None:
            raise ValueError('Only a live file-backed Linux service can be transferred')
        self.transferred = True
        if self._receipt is not None:
            self._receipt.close()
