"""The preview, archive and job queue have different output limits."""
import asyncio
from hashlib import sha256

from forge.process_output import process_output
from forge.runtime.jobs import CommandJob, CommandJobs
from forge.tools.paths import file_access_guard
from forge.tools.shell import _read_bounded


def test_local_job_receives_output_past_preview_limit(tmp_path):
    async def run():
        jobs = CommandJobs()
        job = CommandJob('job', 'call', None, 'synthetic', state='running')
        jobs.jobs[job.id] = job
        stream = asyncio.StreamReader()
        token = process_output.set(job.feed)
        try:
            reader = asyncio.create_task(_read_bounded(stream, 32, tmp_path))
            stream.feed_data(b'A' * 32)
            first = await jobs.output(job.id, wait_seconds=3)
            assert first.content == '[stdout] ' + 'A' * 32
            cursor = first.metadata['next_cursor']
            stream.feed_data(b'LAST')
            stream.feed_eof()
            preview, total, truncated, ref = await asyncio.wait_for(reader, 3)
        finally:
            process_output.reset(token)
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

        raw = b'A' * 32 + b'LAST'
        assert total == len(raw) and truncated and preview == b'A' * 28 + b'LAST'
        assert ref == sha256(raw).hexdigest()
        assert (tmp_path / '.forge/context/tool-results' / f'{ref}.txt').read_bytes() == raw
        # No terminal ToolResult is available to fill in the missing output.
        latest = await jobs.output(job.id, after=cursor)
        assert latest.content == '[stdout] LAST'
        assert latest.metadata['next_cursor'] > cursor
        assert (await jobs.output(job.id, after=latest.metadata['next_cursor'])).content == ''

    asyncio.run(run())


def test_local_job_keeps_split_utf8_past_limit_without_archive():
    async def run():
        job = CommandJob('job', 'call', None, 'synthetic')
        stream = asyncio.StreamReader()
        token = process_output.set(job.feed)
        try:
            reader = asyncio.create_task(_read_bounded(stream, 4, None, stream_name='stderr'))
            raw = 'ABC中文'.encode()
            stream.feed_data(raw[:4])
            await asyncio.wait_for(job.changed.wait(), 2)
            assert job.chunks[-1]['text'] == 'ABC'
            stream.feed_data(raw[4:])
            stream.feed_eof()
            assert await asyncio.wait_for(reader, 2) == (raw[:2] + raw[-2:], len(raw), True, None)
            assert job.chunks[-1]['text'] == '中文'
            assert job.received_bytes == {'stdout': 0, 'stderr': len(raw)}
        finally:
            process_output.reset(token)
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(run())


def test_forwarding_limits_and_internal_diagnostics(tmp_path):
    async def read(data, sink, *, emit=True, guarded=False, root=None):
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        token = process_output.set(sink)
        guard = file_access_guard.set(object() if guarded else None)
        try:
            return await _read_bounded(stream, 4, root, stream_name='stderr', emit_output=emit)
        finally:
            file_access_guard.reset(guard)
            process_output.reset(token)

    async def run():
        job = CommandJob('job', 'call', None, 'synthetic')
        await read(b'internal diagnostic', job.feed, emit=False)
        assert not job.chunks and job.received_bytes['stderr'] == 0
        frames = []
        await read(b'1234LAST', lambda name, data: frames.append((name, data)))
        assert frames == [('stderr', b'1234')]
        await read(b'1234LAST', job.feed, guarded=True)
        assert job.received_bytes['stderr'] == 4 and job.chunks[-1]['text'] == '1234'
        assert await read(b'1234', None, root=tmp_path) == (b'1234', 4, False, None)
        assert not (tmp_path / '.forge').exists()

    asyncio.run(run())
