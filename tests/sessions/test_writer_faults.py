"""Journal failures before and after the first log write have different outcomes."""
import asyncio
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from forge.agents import AgentDefinition
from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.sessions.store import DEFAULT_INLINE_PAYLOAD_BYTES, SessionError, SessionStore
from forge.storage_paths import private_storage_path


LARGE = 'x' * (DEFAULT_INLINE_PAYLOAD_BYTES + 1)


@pytest.fixture
def store(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    return SessionStore(project, data_root=tmp_path / 'data')


def put(journal, text=LARGE):
    return journal.append('user_message', {'message': {'role': 'user', 'content': text}})


def head(journal):
    return journal.sequence, journal.parent_uuid


@contextmanager
def fail_replace(journal):
    replace = os.replace
    hits = []

    def full(src, dst, *args, **kwargs):
        if Path(dst).parent.samefile(journal.artifact_directory):
            hits.append(dst)
            raise OSError(errno.ENOSPC, 'artifact replace')
        return replace(src, dst, *args, **kwargs)

    with patch.object(os, 'replace', full):
        yield
    assert len(hits) == 1


@contextmanager
def fail_log_sync(journal, *, at=1):
    sync = os.fsync
    calls = []

    def fail(fd):
        if journal.path.exists() and os.path.samestat(os.fstat(fd), journal.path.stat()):
            calls.append(fd)
            if len(calls) == at:
                raise OSError(errno.EIO, 'log sync')
        return sync(fd)

    with patch.object(os, 'fsync', fail):
        yield
    assert len(calls) == at


def assert_frozen(journal):
    saved = journal.path.read_bytes()
    for operation in (journal.record_resumed, journal.commit):
        with pytest.raises(SessionError, match='(?i)reopen'):
            operation()
    assert journal.path.read_bytes() == saved


def test_artifact_replace_failure_preserves_head(store):
    journal = store.create(model='offline')
    confirmed = head(journal)
    saved = journal.path.read_bytes()
    with journal.capture_appends() as captured, fail_replace(journal):
        with pytest.raises(OSError) as exc:
            put(journal)
    assert exc.value.errno == errno.ENOSPC
    assert head(journal) == confirmed
    assert journal.path.read_bytes() == saved and captured == []
    assert not list(journal.artifact_directory.iterdir())
    assert put(journal, 'new action')['sequence'] == 2
    assert [m['content'] for m in store.load(journal.session_id).messages] == ['new action']


@pytest.mark.parametrize('content', ['visible', LARGE], ids=['inline', 'external'])
def test_failed_log_sync_blocks_same_writer(store, content):
    journal = store.create(model='offline')
    confirmed = head(journal)
    with journal.capture_appends() as captured, fail_log_sync(journal):
        with pytest.raises((OSError, SessionError)) as exc:
            put(journal, content)
    assert getattr(exc.value.__cause__ or exc.value, 'errno', None) == errno.EIO
    assert head(journal) == confirmed and captured == []
    assert_frozen(journal)
    state, reader = store.open(journal.session_id)
    assert state.info.sequence == reader.sequence == 2
    assert [m['content'] for m in state.messages] == [content]


@contextmanager
def fail_file_operation(journal, operation, *, artifact=False):
    """Fail one operation on the actual file object. All other I/O goes through."""
    original = Path.open
    hits = []

    def open_file(path, mode='r', *args, **kwargs):
        file = original(path, mode, *args, **kwargs)
        if artifact:
            target = path.parent == private_storage_path(journal.artifact_directory) and path.suffix == '.tmp'
        else:
            target = path == private_storage_path(journal.path) and 'a' in mode
        if not target:
            return file
        method = 'write' if operation in ('short', 'interrupt') else operation
        real = getattr(file, method)

        def fail(*args, **kwargs):
            setattr(file, method, real)
            hits.append(operation)
            if operation in ('short', 'interrupt'):
                written = real(args[0][:5])
                if operation == 'short':
                    return written
            if operation == 'close':
                real()
            raise BlockingIOError(errno.EAGAIN, 'file operation')

        setattr(file, method, fail)
        return file

    with patch.object(Path, 'open', open_file):
        yield
    assert hits == [operation]


@pytest.mark.parametrize('operation', ['interrupt', 'short', 'flush', 'close'])
def test_log_io_failure_never_becomes_lock_contention(store, operation):
    journal = store.create(model='offline')
    confirmed = head(journal)
    with journal.capture_appends() as captured, fail_file_operation(journal, operation):
        with pytest.raises((SessionError, OSError)) as exc:
            put(journal, 'new')
    assert 'another process' not in str(exc.value)
    assert (exc.value.__cause__ or exc.value).errno == (errno.EIO if operation == 'short' else errno.EAGAIN)
    assert head(journal) == confirmed and not captured
    assert_frozen(journal)


def test_temporary_write_failure_cleans_only_own_file(store):
    journal = store.create(model='offline')
    confirmed = head(journal)
    journal.artifact_directory.mkdir(parents=True)
    unrelated = journal.artifact_directory / 'unrelated.json.tmp'
    unrelated.write_bytes(b'keep')
    with fail_file_operation(journal, 'interrupt', artifact=True):
        with pytest.raises(BlockingIOError) as exc:
            put(journal)
    assert exc.value.errno == errno.EAGAIN
    assert head(journal) == confirmed
    assert list(journal.artifact_directory.iterdir()) == [unrelated]
    assert unrelated.read_bytes() == b'keep'
    assert put(journal, 'new')['sequence'] == 2


def test_artifact_fsync_failure_precedes_log_reference(store, monkeypatch):
    journal = store.create(model='offline')
    saved, confirmed = journal.path.read_bytes(), head(journal)
    sync = os.fsync
    hits = []

    def fail(fd):
        if any(os.path.samestat(os.fstat(fd), p.stat()) for p in journal.artifact_directory.glob('*.tmp')):
            hits.append(fd)
            raise OSError(errno.EIO, 'temporary file sync')
        sync(fd)

    with monkeypatch.context() as fault, journal.capture_appends() as captured:
        fault.setattr(os, 'fsync', fail)
        with pytest.raises(OSError) as exc:
            put(journal)
    assert len(hits) == 1 and exc.value.errno == errno.EIO
    assert journal.path.read_bytes() == saved and head(journal) == confirmed and not captured
    assert not list(journal.artifact_directory.iterdir())
    assert put(journal, 'next')['sequence'] == 2


def test_serialization_failure_does_not_advance_writer(store):
    journal = store.create(model='offline')
    confirmed = head(journal)
    circular = []
    circular.append(circular)
    with journal.capture_appends() as captured, pytest.raises(ValueError, match='Circular'):
        journal.append('invalid', {'cycle': circular})
    assert not captured and head(journal) == confirmed
    assert put(journal, 'ok')['parent_uuid'] == confirmed[1]


@pytest.mark.parametrize('unknown', [False, True])
def test_deferred_commit_confirms_only_the_successful_prefix(store, unknown):
    journal = store.create(model='offline', deferred=True)
    put(journal, 'second' if unknown else LARGE)
    fault = fail_log_sync(journal, at=2) if unknown else fail_replace(journal)
    with journal.capture_appends() as captured:
        with fault, pytest.raises((SessionError, OSError)) as exc:
            journal.commit()
        assert (exc.value.__cause__ or exc.value).errno == (errno.EIO if unknown else errno.ENOSPC)
        assert [item['type'] for item in captured] == ['session_started']
        assert head(journal) == (1, captured[0]['uuid'])
        assert journal.deferred and len(journal._pending) == 1
        if unknown:
            assert_frozen(journal)
            assert len(captured) == 1
        else:
            journal.commit()
            assert not journal.deferred
            assert [item['sequence'] for item in captured] == [1, 2]
    assert [row['type'] for row in store._read_records(journal.path)] == ['session_started', 'user_message']


@pytest.mark.parametrize('unknown', [False, True])
def test_failed_turn_start_keeps_previous_turn_and_tool_ids(store, unknown):
    journal = store.create(model='offline')
    journal.record_turn_started('first', None)
    journal.record_tool_started('one', 'lookup', {})
    journal.record_tool_completed('one', 'lookup', True)
    confirmed, turn = head(journal), journal.turn_id
    fault = fail_log_sync(journal) if unknown else fail_replace(journal)
    with fault, pytest.raises((SessionError, OSError)):
        journal.record_turn_started('next' if unknown else LARGE, None)
    assert head(journal) == confirmed and journal.turn_id == turn
    assert journal._tool_started_ids == journal._tool_completed_ids == {'one'}
    if unknown:
        with pytest.raises(SessionError, match='(?i)reopen'):
            journal.record_tool_started('one', 'lookup', {})
        with pytest.raises(SessionError, match='(?i)reopen'):
            journal.record_tool_completed('one', 'lookup', True)
        assert_frozen(journal)
    else:
        journal.record_tool_started('one', 'lookup', {})
        journal.record_tool_completed('one', 'lookup', True)
        assert head(journal) == confirmed
        journal.record_turn_started('independent', None)
        assert journal.turn_id != turn


def test_deferred_turn_state_follows_only_confirmed_events(store):
    journal = store.create(model='offline', deferred=True)
    journal.record_turn_started(LARGE, None)
    for _ in range(2):
        journal.record_tool_started('one', 'lookup', {})
        journal.record_tool_completed('one', 'lookup', True)
    with fail_replace(journal), pytest.raises(OSError):
        journal.commit()
    assert journal.sequence == 1 and not journal.turn_id
    assert not journal._tool_started_ids and not journal._tool_completed_ids
    journal.commit()
    rows = store._read_records(journal.path)
    assert [r['type'] for r in rows] == ['session_started', 'turn_started', 'tool_started', 'tool_completed']
    assert not rows[0]['turn_id'] and journal.turn_id
    assert {r['turn_id'] for r in rows[1:]} == {journal.turn_id}
    assert journal._tool_started_ids == journal._tool_completed_ids == {'one'}


@pytest.fixture
def offline_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('FORGE_DATA_DIR', str(tmp_path / 'settings'))
    monkeypatch.setattr('forge.config.FORGECODE_ENV_PATH', tmp_path / 'user.env')

    class Offline:
        model = 'offline'
        closed = False

        async def aclose(self):
            self.closed = True

    async def start():
        options = SessionOptions(agent=AgentDefinition.core(), data_root=tmp_path / 'data',
                                 config=ForgeConfig(api_key='unused', model_id='offline'))
        client = Offline()
        session = await HarnessSession.open(options, model_client_factory=lambda *a, **kw: client)
        return session, client

    return start


def test_sdk_preserves_first_disk_error_and_closes_client(offline_session):
    async def run():
        session, client = await offline_session()
        errors = []
        journal = session.journal
        with (
            patch.object(journal, 'append', wraps=journal.append) as append,
            fail_log_sync(journal),
            pytest.raises((SessionError, OSError)) as exc,
        ):
            async with session:
                try:
                    await session.run('fail before the model request')
                except (SessionError, OSError) as error:
                    errors.append(error)
                    raise
        assert client.closed and not session.running
        assert [call.args[0] for call in append.call_args_list] == ['turn_started']
        assert errors == [exc.value]
        assert getattr(exc.value.__cause__ or exc.value, 'errno', None) == errno.EIO
        assert_frozen(session.journal)

    asyncio.run(run())


def test_persistent_log_open_failure_does_not_replace_original_error(offline_session, monkeypatch):
    async def run():
        session, client = await offline_session()
        journal = session.journal
        saved, confirmed = journal.path.read_bytes(), head(journal)
        original = Path.open
        failures = []

        def full(path, mode='r', *args, **kwargs):
            if path == private_storage_path(journal.path) and 'a' in mode:
                failures.append(OSError(errno.ENOSPC, 'cannot open log for append'))
                raise failures[-1]
            return original(path, mode, *args, **kwargs)

        with monkeypatch.context() as fault, pytest.raises(OSError) as exc:
            fault.setattr(Path, 'open', full)
            async with session:
                await session.run('fail before first write')
        assert client.closed and not session.running
        assert exc.value is failures[0]
        assert any('record the turn error' in note for note in exc.value.__notes__)
        assert any('Session close' in note for note in exc.value.__notes__)
        assert head(journal) == confirmed and journal.path.read_bytes() == saved

    asyncio.run(run())


def test_close_sync_failure_without_prior_error_is_reported(offline_session):
    async def run():
        session, client = await offline_session()
        with fail_log_sync(session.journal), pytest.raises(SessionError, match='(?i)reopen') as exc:
            async with session:
                pass
        assert client.closed and exc.value.__cause__.errno == errno.EIO
        assert_frozen(session.journal)

    asyncio.run(run())


def test_large_message_sync_order_and_round_trip(store, monkeypatch):
    journal = store.create(model='offline', deferred=True)
    events = []
    sync, replace = os.fsync, os.replace
    directory = journal.artifact_directory

    def observe_sync(fd):
        info = os.fstat(fd)
        sync(fd)
        paths = {
            'log': journal.path, 'sessions': journal.path.parent,
            'artifacts': directory.parent, 'result directory': directory,
        }
        for label, path in paths.items():
            if path.exists() and os.path.samestat(info, path.stat()):
                events.append(label)
                return
        if directory.is_dir() and any(os.path.samestat(info, p.stat()) for p in directory.glob('*.tmp')):
            assert info.st_size > len(LARGE)
            events.append('temporary result')

    def observe_replace(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if Path(dst).parent.samefile(directory):
            events.append('replace')

    monkeypatch.setattr(os, 'fsync', observe_sync)
    monkeypatch.setattr(os, 'replace', observe_replace)
    journal.commit()
    created = events.copy()
    events.clear()
    with journal.capture_appends() as captured:
        result = put(journal)
    print('create:', created, 'large append:', events)
    assert captured == [result] and 'payload_ref' in result
    state, fresh = store.open(journal.session_id)
    assert state.messages == ({'role': 'user', 'content': LARGE},)
    assert head(fresh) == head(journal)
    if os.name == 'nt':
        assert events == ['temporary result', 'replace', 'log']
    else:
        assert created.index('log') < created.index('sessions')
        assert 'sessions' in events and 'artifacts' in events
        assert events.index('temporary result') < events.index('replace') < events.index('result directory')
        assert events[-1] == 'log'


# Windows syncs the artifact and log files, but has no POSIX directory fsync.
if os.name != 'nt':
    @pytest.mark.parametrize('stage', ['new-parent', 'after-replace', 'after-log'])
    def test_directory_sync_errors_are_not_ignored(store, monkeypatch, stage):
        journal = store.create(model='offline', deferred=stage == 'after-log')
        directory = journal.artifact_directory
        target = {'new-parent': directory.parent, 'after-replace': directory,
                  'after-log': journal.path.parent}[stage]
        confirmed = head(journal)
        hits = []
        sync = os.fsync

        def fail(fd):
            if target.exists() and os.path.samestat(os.fstat(fd), target.stat()):
                hits.append(target)
                raise OSError(errno.EIO, 'directory sync')
            sync(fd)

        with monkeypatch.context() as fault, journal.capture_appends() as captured:
            fault.setattr(os, 'fsync', fail)
            with pytest.raises((OSError, SessionError)) as exc:
                if stage == 'after-log':
                    journal.commit()
                else:
                    put(journal)
        assert hits == [target]
        assert (exc.value.__cause__ or exc.value).errno == errno.EIO
        assert head(journal) == confirmed and not captured
        if stage == 'after-log':
            assert_frozen(journal)
        else:
            assert b'payload_ref' not in journal.path.read_bytes()
            if stage == 'after-replace':
                assert len(list(directory.glob('*.json'))) == 1
            assert put(journal, 'independent')['sequence'] == 2
