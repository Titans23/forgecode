'''Session-owned command jobs; no daemon, restart, or automatic replay.'''
from __future__ import annotations

import asyncio
import codecs
from collections import deque
from dataclasses import asdict, dataclass, field
from time import monotonic
from uuid import uuid4

from forge_core.tool_types import ToolResult
from forge.process_output import bounded_local_sink, process_output


@dataclass
class CommandJob:
    id: str
    call_id: str
    owner: object
    command: str
    lifetime: str = 'command'
    origin_turn_id: str | None = None
    state: str = 'queued'
    task: asyncio.Task | None = None
    result: ToolResult | None = None
    started_at: float = field(default_factory=monotonic)
    finished_at: float | None = None
    chunks: deque = field(default_factory=deque)
    cursor: int = 0
    characters: int = 0
    discarded_characters: int = 0
    record_error: str | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    decoders: dict = field(default_factory=lambda: {name: codecs.getincrementaldecoder('utf-8')('replace')
                                                   for name in ('stdout', 'stderr')})
    received_bytes: dict[str, int] = field(default_factory=lambda: {'stdout': 0, 'stderr': 0})

    @bounded_local_sink
    def feed(self, stream, data, *, final=False):
        self.received_bytes[stream] += len(data)
        self._append_text(stream, self.decoders[stream].decode(data, final=final))

    def _append_text(self, stream, text):
        if not text:
            return
        self.cursor += 1
        self.chunks.append({'cursor': self.cursor, 'stream': stream, 'text': text})
        self.characters += len(text)
        while self.characters > 65536 and len(self.chunks) > 1:
            removed = len(self.chunks.popleft()['text'])
            self.characters -= removed
            self.discarded_characters += removed
        if self.characters > 65536:
            self.discarded_characters += self.characters - 65536
            self.chunks[0]['text'] = self.chunks[0]['text'][-65536:]
            self.characters = 65536
        self.changed.set()

    @property
    def output_truncated(self):
        metadata = self.result.metadata if self.result else {}
        return bool(self.discarded_characters or metadata.get('stdout_truncated') or metadata.get('stderr_truncated'))

    def append_worker_tails(self):
        if self.state not in {'completed', 'failed'} or self.result is None:
            return
        metadata = self.result.metadata
        if not str(metadata.get('execution_boundary', '')).endswith('-file-worker'):
            return
        if metadata.get('cleanup', {}).get('state', 'clean') != 'clean':
            return
        for stream, received in self.received_bytes.items():
            total = metadata.get(f'{stream}_bytes')
            preview = metadata.get(stream)
            if (metadata.get(f'{stream}_truncated') is not True or type(total) is not int or total <= received
                    or not isinstance(preview, str) or not preview):
                continue
            # The worker sends a capped prefix. Only the last half of that byte
            # budget is contiguous in its head/tail preview. Respect smaller caps
            # without cutting a decoded character or crossing the join.
            tail_bytes = max(received, len(preview)) // 2
            if tail_bytes:
                tail = preview[-2048:].encode('utf-8')[-tail_bytes:].decode('utf-8', 'ignore')
                if tail:
                    self._append_text(stream, '[tail snapshot, possible gap or overlap]\n' + tail)


class CommandJobs:
    def __init__(self, *, limit=10, journal=None, caller_deadline=None):
        self.jobs = {}
        self.journal = journal
        self.caller_deadline = caller_deadline
        self._slots = asyncio.Semaphore(limit)
        self._closing = None

    def attach_controls(self, registry, root):
        from forge.tools.jobs import JobOutputTool, JobKillTool
        for control in (JobOutputTool(root, self), JobKillTool(root, self)):
            if control.name not in registry.names:
                registry.register(control)

    def has_controls(self, registry) -> bool:
        """Both controls must still be bound to this session after tool selection."""
        from forge.tools.jobs import JobOutputTool, JobKillTool
        for kind in (JobOutputTool, JobKillTool):
            control = registry.implementation(kind.name)
            if not isinstance(control, kind) or control.jobs is not self:
                return False
        return True

    @staticmethod
    def accepted(identity, *, service):
        hints = [f'job_id: {identity} (queued)',
                 'Use job_output with after=0 for initial output. Check service readiness separately.'
                 if service else 'Use job_output with wait_for="completion" and wait_seconds=30 to await exit.',
                 'For new output, pass after=next_cursor from the last response.',
                 'Use job_kill to cancel this job.']
        return ToolResult.ok('Background command accepted; it has not completed.',
            content='\n'.join(hints),
            metadata={'job_id': identity, 'state': 'queued', 'background': True})

    def completion_blocker(self):
        if self.pending_commands:
            return ('Finite command jobs are still running. Wait with job_output or stop them with job_kill '
                    'before declaring completion. Explicit session services may remain running.')
        return None

    def verification_blocker(self):
        if self.pending_commands:
            return ToolResult.fail('background_jobs_running',
                'Wait for finite command jobs with job_output, or stop them with job_kill, before verifying. Session services may remain running.')
        return None

    @property
    def running(self):
        return any(job.state in {'queued', 'running'} for job in self.jobs.values())

    @property
    def pending_commands(self):
        return any(job.lifetime == 'command' and job.state in {'queued', 'running'} for job in self.jobs.values())

    def retain_services(self, owner):
        for job in self.jobs.values():
            if job.owner is owner and job.lifetime == 'session' and job.state in {'queued', 'running'}:
                job.owner = self
                self._record('job_retained', {'job_id': job.id, 'tool_call_id': job.call_id,
                    'lifetime': job.lifetime, 'origin_turn_id': job.origin_turn_id})

    def _record(self, kind, payload):
        if self.journal is not None:
            self.journal.append(kind, payload)

    def require_idle(self):
        if self.running:
            raise RuntimeError('Stop running command jobs before changing session history or permissions.')

    def bind(self, journal):
        if journal is not self.journal:
            self.require_idle()
            self.jobs.clear()
            self.journal = journal

    def start(self, call, operation, *, owner):
        if self._closing is not None:
            raise RuntimeError('Command jobs are closing')
        job = CommandJob('job-' + uuid4().hex, call.id, owner, call.arguments['command'],
                         lifetime=call.arguments.get('lifetime', 'command'),
                         origin_turn_id=getattr(self.journal, 'turn_id', None))
        self._record('job_started', {'job_id': job.id, 'tool_call_id': call.id,
                                    'command': job.command, 'state': 'queued', 'origin_turn_id': job.origin_turn_id,
                                    'lifetime': job.lifetime})
        self.jobs[job.id] = job
        job.task = asyncio.create_task(self._run(job, operation))
        return job.id

    def _finished(self, job):
        try:
            self._record('job_finished', {'job_id': job.id, 'tool_call_id': job.call_id,
                'origin_turn_id': job.origin_turn_id,
                'state': job.state, 'lifetime': job.lifetime, 'elapsed_seconds': job.finished_at - job.started_at,
                'result': asdict(job.result), 'output': list(job.chunks), 'next_cursor': job.cursor,
                'output_truncated': job.output_truncated})
        except Exception as error:
            job.record_error = type(error).__name__
            job.state = 'indeterminate'
            job.result = ToolResult.fail('INDETERMINATE', 'Job completed without a durable terminal record; inspect before retrying.')

    async def _run(self, job, operation):
        token = process_output.set(job.feed)
        try:
            async with self._slots:
                job.state = 'running'
                job.changed.set()
                outcome = await operation()
                job.result = outcome.result
                job.state = ('handed_off' if job.result.metadata.get('cleanup', {}).get('state') == 'transferred' else
                             'indeterminate' if outcome.record.status == 'indeterminate' else
                             'cancelled' if outcome.record.status == 'cancelled' else
                             'completed' if job.result.success else 'failed')
        except asyncio.CancelledError as error:
            cleanup = getattr(error, 'cleanup', {'state': 'clean' if job.state == 'queued' else 'unknown'})
            job.state = 'cancelled' if cleanup.get('state') == 'clean' else 'indeterminate'
            job.result = ToolResult.fail('execution_cancelled' if job.state == 'cancelled' else 'INDETERMINATE',
                'Background command interrupted.', details={'stage': 'background_execution', 'cleanup': cleanup})
        except Exception as error:
            from forge.sessions.trajectory import exception_diagnostics
            job.state = 'indeterminate'
            job.result = ToolResult.fail('INDETERMINATE', f'Background command failed: {type(error).__name__}',
                details={'exception': exception_diagnostics(error), 'stage': 'background_execution'})
        finally:
            process_output.reset(token)
            for stream in job.decoders:
                job.feed(stream, b'', final=True)
            job.append_worker_tails()
            job.finished_at = monotonic()
            job.changed.set()
            self._finished(job)

    async def output(self, identity, *, after=0, wait_seconds=0, wait_for='output'):
        job = self.jobs.get(identity)
        if job is None:
            return ToolResult.fail('unknown_job', 'This job is not owned by the live session. Jobs are not replayed on resume.')
        if after > job.cursor:
            return ToolResult.fail('invalid_cursor', 'Output cursor is beyond the recorded job output.')
        if wait_for not in {'output', 'completion'}:
            return ToolResult.fail('invalid_arguments', 'wait_for must be output or completion.')
        started = monotonic()
        deadline = started + wait_seconds
        if self.caller_deadline is not None:
            deadline = min(deadline, self.caller_deadline)
        wait_expired = False
        while job.state in {'queued', 'running'} and (wait_for == 'completion' or after == job.cursor):
            remaining = deadline - monotonic()
            if remaining <= 0:
                wait_expired = True
                break
            job.changed.clear()
            try:
                await asyncio.wait_for(job.changed.wait(), remaining)
            except TimeoutError:
                wait_expired = True
                break
        chunks = [chunk for chunk in job.chunks if chunk['cursor'] > after]
        text = ''.join(f"[{chunk['stream']}] {chunk['text']}" for chunk in chunks)
        metadata = {'job_id': job.id, 'state': job.state, 'lifetime': job.lifetime, 'next_cursor': job.cursor,
                    'waited_seconds': monotonic() - started,
                    'wait_reason': ('completed' if job.state not in {'queued', 'running'} else
                        'caller_deadline' if wait_expired and deadline == self.caller_deadline else
                        'output' if wait_for == 'output' and job.cursor > after else 'wait_timeout'),
                    'output_truncated': job.output_truncated, 'elapsed_seconds': (job.finished_at or monotonic()) - job.started_at,
                    'exit_code': job.result.metadata.get('exit_code') if job.result else None}
        if job.result is not None:
            metadata['execution_result'] = {'success': job.result.success, 'summary': job.result.summary,
                'error_code': job.result.error.code if job.result.error else None,
                'error': asdict(job.result.error) if job.result.error else None}
            for key in ('timed_out', 'cleanup', 'output_incomplete'):
                if key in job.result.metadata:
                    metadata[key] = job.result.metadata[key]
            if not text and after == 0:
                text = job.result.content
        if job.state in {'failed', 'cancelled', 'indeterminate'}:
            return ToolResult.fail('INDETERMINATE' if job.state == 'indeterminate' else 'background_command_' + job.state,
                                   f'Background command {job.state}.',
                                   content=text, details=job.result.error.details if job.result and job.result.error else None,
                                   metadata=metadata)
        return ToolResult.ok(f'Background command {job.state}.', content=text, metadata=metadata)

    async def cancel(self, identity):
        job = self.jobs.get(identity)
        if job is None:
            return ToolResult.fail('unknown_job', 'This job is not owned by the live session.')
        if not job.task.done():
            job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        if job.result is None and job.task.cancelled():
            job.state = 'cancelled'
            job.finished_at = monotonic()
            job.result = ToolResult.fail('execution_cancelled', 'Job cancelled before dispatch.')
            job.changed.set()
            self._finished(job)
        result = await self.output(identity)
        if job.state == 'cancelled':
            return ToolResult.ok('Background command cancelled; partial effects may remain.',
                                 content=result.content, metadata=result.metadata)
        return result

    async def cancel_owner(self, owner):
        await asyncio.gather(*(self.cancel(job.id) for job in self.jobs.values()
                               if job.owner is owner and not job.task.done()))

    async def close(self):
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        return await asyncio.shield(self._closing)

    async def _close(self):
        await asyncio.gather(*(self.cancel(job.id) for job in self.jobs.values()))
        if any(job.record_error for job in self.jobs.values()):
            raise RuntimeError('Background job journal settlement failed')
