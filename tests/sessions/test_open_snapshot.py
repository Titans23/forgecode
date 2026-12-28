"""A resumed conversation and its writer must use the same Journal branch."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from forge.agents import AgentDefinition
from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.sessions.store import (
    SessionCorruptError, SessionError, SessionJournal, SessionNotFoundError, SessionStore,
)
from forge.storage_paths import private_storage_path


@pytest.fixture
def store(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    return SessionStore(project, data_root=tmp_path / 'data')


def put(journal, text):
    return journal.append('user_message', {'message': {'role': 'user', 'content': text}})


def messages(state):
    return [message['content'] for message in state.messages]


@contextmanager
def insert_b_after_read(journal):
    """Pause after the real read, without holding a write lock or faking any records."""
    read = SessionStore._read_records
    inserted = []

    def interleave(path):
        records = read(path)
        if path == journal.path and not inserted:
            assert records[-1]['sequence'] == 2
            event = pool.submit(put, journal, 'B').result(timeout=5)
            assert event['sequence'] == 3
            inserted.append(path.read_bytes())
        return records

    with ThreadPoolExecutor(max_workers=1) as pool:
        with patch.object(SessionStore, '_read_records', staticmethod(interleave)):
            yield inserted
    assert len(inserted) == 1 and journal.sequence == 3


def test_open_keeps_state_and_head_together(store):
    original = store.create(model='offline')
    a = put(original, 'A')
    with insert_b_after_read(original) as inserted:
        state, writer = store.open(original.session_id)

    assert state.info.sequence == writer.sequence
    if writer.sequence == 2:
        assert messages(state) == ['A']
        assert writer.parent_uuid == a['uuid']
        with pytest.raises(SessionError, match='Session changed'):
            writer.record_resumed()
        assert original.path.read_bytes() == inserted[0]
    else:
        assert writer.sequence == 3 and messages(state) == ['A', 'B']
        assert writer.parent_uuid == original.parent_uuid
        writer.record_resumed()
        assert store._read_records(original.path)[-1]['parent_uuid'] == original.parent_uuid
    reopened, current = store.open(original.session_id)
    assert messages(reopened) == ['A', 'B']
    assert reopened.info.sequence == current.sequence


def test_append_after_open_rejects_stale_writer(store):
    original = store.create(model='offline')
    put(original, 'A')
    _, stale = store.open(original.session_id)
    put(original, 'B')
    saved = original.path.read_bytes()
    with pytest.raises(SessionError, match='Session changed'):
        stale.record_resumed()
    assert original.path.read_bytes() == saved


def test_sdk_never_records_resume_with_missing_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('FORGE_DATA_DIR', str(tmp_path / 'settings'))
    monkeypatch.setattr('forge.config.FORGECODE_ENV_PATH', tmp_path / 'user.env')
    data = tmp_path / 'data'
    opts = SessionOptions(agent=AgentDefinition.core('sample'), data_root=data,
                          config=ForgeConfig(api_key='unused', model_id='offline'))
    store = SessionStore(data / 'agents' / 'sample', data_root=data)
    original = store.create(model='offline')
    put(original, 'A')

    class Offline:
        model = 'offline'

        async def aclose(self):
            pass

    def resume():
        return HarnessSession.open(opts, resume_identifier=original.session_id,
                                   model_client_factory=lambda *args, **kwargs: Offline())

    async def run():
        with insert_b_after_read(original) as inserted:
            try:
                session = await resume()
            except SessionError as error:
                assert 'Session changed' in str(error)
                session = None
        if session is None:
            assert original.path.read_bytes() == inserted[0]
        else:
            async with session:
                assert messages(session.conversation) == ['A', 'B']

        async with await resume() as reopened:
            assert messages(reopened.conversation) == ['A', 'B']
        events = [row['type'] for row in store._read_records(original.path)]
        assert events.count('session_resumed') == (1 if session is None else 2)

    asyncio.run(run())


def test_open_by_id_reads_log_once(store, monkeypatch):
    journal = store.create(model='offline')
    put(journal, 'A')
    reads = []
    original_open = Path.open

    def count_reads(path, mode='r', *args, **kwargs):
        if 'r' in mode and private_storage_path(path) == private_storage_path(journal.path):
            reads.append(mode)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', count_reads)
    with patch.object(SessionStore, '_read_records', wraps=SessionStore._read_records) as parse:
        store.open(journal.session_id)
    assert len(reads) == 1
    parse.assert_called_once_with(journal.path)


def test_named_and_latest_snapshots_skip_empty_only_for_latest(store):
    journal = store.create(model='offline', name='sample')
    with pytest.raises(SessionNotFoundError):
        store.open()
    assert store.open('sample')[0].messages == ()
    put(journal, 'A')
    store.create(model='offline', name='empty')
    for selector in (' sample ', None):
        state, writer = store.open(selector)
        assert messages(state) == ['A']
        assert state.info.sequence == writer.sequence == 2
        assert writer.parent_uuid == journal.parent_uuid
    assert store.latest() == store.load('sample')
    store.create(model='offline', name='sample')
    with pytest.raises(SessionError, match='Multiple sessions'):
        store.open('sample')
    assert store.open(journal.session_id)[0].info.name == 'sample'


def test_legacy_snapshot_stays_read_only(store):
    journal = store.create(model='offline')
    put(journal, 'A')
    records = store._read_records(journal.path)
    legacy = b''.join(json.dumps(dict(row, schema_version=1)).encode() + b'\n' for row in records)
    journal.path.write_bytes(legacy)
    state, writer = store.open(journal.session_id)
    assert messages(state) == ['A'] and writer.read_only
    with pytest.raises(SessionError, match='read-only'):
        writer.record_resumed()
    assert journal.path.read_bytes() == legacy


def test_tool_id_deduplication_is_local_to_the_last_turn(store):
    journal = store.create(model='offline')
    journal.record_turn_started('first', None)
    journal.record_tool_started('same', 'lookup', {})
    journal.record_tool_completed('same', 'lookup', True)
    journal.record_turn_started('second', None)
    _, writer = store.open(journal.session_id)
    assert writer.turn_id == journal.turn_id
    writer.record_tool_started('same', 'lookup', {})
    writer.record_tool_completed('same', 'lookup', True)
    assert writer.sequence == journal.sequence + 2
    _, reopened = store.open(journal.session_id)
    reopened.record_tool_started('same', 'lookup', {})
    reopened.record_tool_completed('same', 'lookup', True)
    assert reopened.sequence == writer.sequence


@pytest.mark.parametrize('side_last', [False, True])
def test_only_the_selected_branch_supplies_writer_state(store, tmp_path, side_last):
    main = store.create(model='offline')
    main.record_turn_started('shared', None)
    prefix = main.path.read_bytes()
    side_path = tmp_path / 'side.jsonl'
    side_path.write_bytes(prefix)
    side = SessionJournal(side_path, project_root=store.project_root, session_id=main.session_id,
                          sequence=main.sequence, parent_uuid=main.parent_uuid)
    side.record_tool_started('side-only', 'lookup', {})
    side.record_tool_completed('side-only', 'lookup', True)
    if side_last:
        side.record_turn_started('other', None)

    put(main, 'A')
    main.record_tool_started('main-only', 'lookup', {})
    main.record_tool_completed('main-only', 'lookup', True)
    put(main, 'B')
    # Both branches descend from the same turn. The longer one wins in either file order.
    left = main.path.read_bytes()[len(prefix):]
    right = side_path.read_bytes()[len(prefix):]
    saved = prefix + (left + right if side_last else right + left)
    main.path.write_bytes(saved)

    state, writer = store.open(main.session_id)
    assert messages(state) == ['A', 'B']
    assert writer.sequence == state.info.sequence == main.sequence
    assert writer.parent_uuid == main.parent_uuid
    assert writer.turn_id == main.turn_id
    if side_last:
        with pytest.raises(SessionError, match='Session changed'):
            writer.record_resumed()
        assert main.path.read_bytes() == saved
    else:
        writer.record_tool_started('main-only', 'lookup', {})
        writer.record_tool_completed('main-only', 'lookup', True)
        assert writer.sequence == main.sequence
        writer.record_tool_started('side-only', 'lookup', {})
        writer.record_tool_completed('side-only', 'lookup', True)
        assert writer.sequence == main.sequence + 2


def test_partial_tail_can_be_read_but_not_extended(store):
    journal = store.create(model='offline')
    put(journal, 'A')
    saved = journal.path.read_bytes() + b'{"sequence":'
    journal.path.write_bytes(saved)
    state, writer = store.open(journal.session_id)
    assert messages(state) == ['A']
    assert state.info.sequence == writer.sequence == 2
    with pytest.raises(SessionError, match='Cannot validate session append head'):
        writer.record_resumed()
    assert journal.path.read_bytes() == saved


def test_corrupt_middle_fails_without_rewriting(store):
    journal = store.create(model='offline')
    put(journal, 'A')
    put(journal, 'B')
    first, _, last = journal.path.read_bytes().splitlines(keepends=True)
    saved = first + b'{broken\n' + last
    journal.path.write_bytes(saved)
    with pytest.raises(SessionCorruptError, match='Invalid JSON'):
        store.open(journal.session_id)
    assert journal.path.read_bytes() == saved
