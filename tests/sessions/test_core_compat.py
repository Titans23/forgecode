"""Cross-version Journal invariants using only synthetic, offline histories."""

from dataclasses import replace
from hashlib import sha256
import json

import pytest

from forge import __version__
from forge.runtime.state import TokenUsage, TurnResult
from forge.sessions.inbox import SessionInbox
from forge.sessions.store import SessionCorruptError, SessionError, SessionStore
from forge.sessions.trajectory import journal_events, journal_to_openai
from forge.tasks.state import ActiveTask


def neutral(store, *, size=256001):
    journal = store.create(model='offline', name='neutral')
    journal.record_turn_started('取消', None)
    journal.record_tool_started('same', 'lookup', {})
    journal.record_turn_cancelled('user')
    journal.record_turn_started('查单', None)
    user = {'role': 'user', 'content': '查单'}
    call = {'role': 'assistant', 'content': [
        {'type': 'tool_use', 'id': 'same', 'name': 'lookup', 'input': {}}]}
    answer = {'role': 'user', 'content': [
        {'type': 'tool_result', 'tool_use_id': 'same', 'content': 'WAITING'}]}
    journal.record_user_message(user, None)
    journal.record_assistant_message(call)
    journal.record_tool_started('same', 'lookup', {})
    journal.inline_payload_bytes = 128
    journal.record_tool_completed('same', 'lookup', True, result={'content': 'x' * size})
    journal.inline_payload_bytes = 256000
    journal.record_tool_result_message(answer, None)
    journal.record_turn_completed([user, call, answer], None, TurnResult('WAITING', TokenUsage(2, 1)))
    pending = SessionInbox(lambda: journal).queue('稍后处理', follow_up=True)
    return journal, pending


def coding(store):
    journal = store.create(model='offline', name='coding')
    task = ActiveTask(id='task-a', goal='检查范围', scope_hints=('src/**',),
                      scope_source='explicit', workspace_paths=('src/ok.py',))
    journal.record_turn_started('检查', task)
    journal.record_user_message({'role': 'user', 'content': '检查'}, task)
    journal.append('permissions_changed', {'sandbox_mode': 'workspace-write', 'approval_policy': 'ask'})
    journal.record_checkpoint_created('cp', [{'role': 'user', 'content': 'before'}], task)
    journal.record_turn_completed([], task, TurnResult('ok', TokenUsage(1, 0),
                                  changed_paths=('outside', 'src/new.py', '@tool:read')))
    journal.append('task_state', {'task': {'id': task.id, 'goal': task.goal}})
    return journal, task


def legacy(store):
    journal = store.create(model='offline', name='legacy')
    journal.record_user_message({'role': 'user', 'content': '旧记录'}, None)
    rows = store._read_records(journal.path)
    journal.path.write_bytes(b''.join(json.dumps(dict(r, schema_version=1)).encode() + b'\n' for r in rows))
    return journal


def test_neutral_snapshot_fork_and_read_only_export(tmp_path):
    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private')
    journal, identity = neutral(store)
    before = sha256(journal.path.read_bytes()).digest()
    state, writer = store.open(journal.session_id)
    rows = journal_events(journal.path)
    assert rows[0]['payload']['forge_version'] == __version__
    assert all(r['schema_version'] == 2 and r['session_id'] == journal.session_id for r in rows)
    assert [r['sequence'] for r in rows] == list(range(1, len(rows) + 1))
    assert [r['parent_uuid'] for r in rows] == [None] + [r['uuid'] for r in rows[:-1]]
    assert writer.sequence == state.info.sequence == len(rows)
    assert writer.parent_uuid == rows[-1]['uuid']
    assert state.pending_inputs[0]['id'] == identity
    assert [m['role'] for m in state.messages] == ['user', 'assistant', 'user']
    first, second = (r['turn_id'] for r in rows if r['type'] == 'turn_started')
    assert first != second and state.indeterminate_tools[0]['turn_id'] == first
    done, = (r for r in rows if r['type'] == 'tool_completed')
    assert done['turn_id'] == second and done['payload']['result']['content'] == 'x' * 256001
    branch = store.fork(state, messages=list(state.messages), model='offline', task=None)
    ancestry = journal_events(branch.path)[1]['payload']
    assert ancestry['source_session_id'] == journal.session_id
    assert ancestry['source_sequence'] == writer.sequence
    assert store.load(branch.session_id).messages == state.messages
    assert store.transcript(branch.session_id)[0] == store.transcript(journal.session_id)[0]
    journal_to_openai(journal.path)
    assert sha256(journal.path.read_bytes()).digest() == before


def test_task_scope_checkpoint_and_approval(tmp_path):
    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private')
    journal, task = coding(store)
    state = store.load(journal.session_id)
    assert state.active_task == replace(task, workspace_paths=('src/ok.py', 'src/new.py'))
    assert (state.sandbox_mode, state.approval_policy) == ('workspace-write', 'ask')
    assert store.checkpoint_state(journal.session_id, 'cp') == ([{'role': 'user', 'content': 'before'}], task)
    assert journal.path.read_bytes()
    journal.record_task_state(ActiveTask(id='task-b', goal='new'))
    assert store.load(journal.session_id).active_task.scope_hints == ()


def test_legacy_requires_explicit_fork(tmp_path):
    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private')
    journal = legacy(store)
    original = journal.path.read_bytes()
    state, writer = store.open(journal.session_id)
    assert writer.read_only
    with pytest.raises(SessionError, match='read-only'):
        writer.record_resumed()
    child = store.fork(state, messages=list(state.messages), task=None, model='offline')
    child.record_resumed()
    assert journal.path.read_bytes() == original
    assert store.load(child.session_id).messages == state.messages


@pytest.mark.parametrize('failure', ['missing', 'changed', 'escape'])
def test_bad_external_tool_payload_is_not_a_success(tmp_path, failure):
    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private')
    journal, _ = neutral(store, size=144)
    records = store._read_records(journal.path)
    ref = next(row['payload_ref'] for row in records if row['type'] == 'tool_completed')
    artifact = journal.path.parent / ref['path']
    if failure == 'missing':
        artifact.unlink()
    elif failure == 'changed':
        artifact.write_bytes(b'{}')
    else:
        ref['path'] = '../escape.json'
        (journal.path.parent.parent / 'escape.json').write_bytes(artifact.read_bytes())
        journal.path.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in records))
    original = journal.path.read_bytes()
    with pytest.raises(SessionCorruptError):
        store.open(journal.session_id)
    with pytest.raises(SessionCorruptError):
        journal_to_openai(journal.path)
    assert journal.path.read_bytes() == original


def test_coding_codec_is_used_for_replay_fork_and_checkpoint(tmp_path):
    from forge.coding.codec import CodingCodec, migrate_replayed_task_scope, sanitize_task_workspace_paths
    from forge.sessions import store as api

    calls = []

    class Observed(CodingCodec):
        def decode(self, payload):
            calls.append('decode')
            return super().decode(payload)

        def replay(self, current, previous):
            calls.append('replay')
            return super().replay(current, previous)

    assert api.migrate_replayed_task_scope is migrate_replayed_task_scope
    assert api.sanitize_task_workspace_paths is sanitize_task_workspace_paths
    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private', codec=Observed())
    journal, task = coding(store)
    state, reopened = store.open(journal.session_id)
    assert journal.codec is reopened.codec is store.codec
    assert state.active_task.workspace_paths == ('src/ok.py', 'src/new.py')
    assert calls.count('replay') == 3 and calls.count('decode') >= 3
    assert store.checkpoint_state(journal.session_id, 'cp')[1] == task
    child = store.fork(state, task=state.active_task, messages=[], model='offline')
    assert store.load(child.session_id).active_task == state.active_task
    assert any('task-a [in_progress]' in row['summary'] for row in store.history(child.session_id))
    previous = replace(task, workspace_paths=('src/ok.py', 'outside', '@tool:read'))
    assert store.codec.replay(ActiveTask(task.id, task.goal), previous) == task
    assert store.codec.replay(ActiveTask('other', 'goal'), previous).workspace_paths == ()


def test_storage_types_and_legacy_helpers_are_shared():
    from forge import identifiers, storage_paths
    from forge.sessions import inbox, locking, store
    from forge.sessions.errors import CheckpointError
    from forge_core import identifiers as core_ids, storage_paths as core_paths
    from forge_core.sessions import inbox as core_inbox, locking as core_locking, store as core_store

    assert issubclass(store.SessionStore, core_store.SessionStore)
    for name in ('SessionJournal', 'SessionState', 'SessionInfo', 'SessionError',
                 'SessionWriteUncertainError', 'SessionNotFoundError', 'SessionCorruptError',
                 'project_storage_key', 'tool_pair_matches'):
        assert getattr(store, name) is getattr(core_store, name)
    assert not issubclass(CheckpointError, store.SessionError)
    assert inbox.SessionInbox is core_inbox.SessionInbox
    assert locking.exclusive_append is core_locking.exclusive_append
    assert storage_paths.private_storage_path is core_paths.private_storage_path
    for name in ('new_id', 'encoded', 'utc_now'):
        assert getattr(identifiers, name) is getattr(core_ids, name)


def test_forgecode_writer_hits_core_sync_once(tmp_path, monkeypatch):
    from forge_core.sessions import store as core_store

    store = SessionStore(tmp_path / 'scope', data_root=tmp_path / 'private')
    writer = store.create(model='offline')
    initial = writer.sequence, writer.parent_uuid
    calls = []

    def fail_sync(file, data):
        calls.append(file.name)
        file.close()
        raise OSError('injected in Core')

    with monkeypatch.context() as fault:
        fault.setattr(core_store, '_write_and_sync', fail_sync)
        with pytest.raises(core_store.SessionWriteUncertainError) as caught:
            writer.record_resumed()
        assert 'injected in Core' in str(caught.value.__cause__)
        with pytest.raises(core_store.SessionWriteUncertainError):
            writer.commit()
        with pytest.raises(core_store.SessionWriteUncertainError):
            writer.record_resumed()
    assert len(calls) == 1 and (writer.sequence, writer.parent_uuid) == initial
    assert store.open(writer.session_id)[0].info.sequence == initial[0]


def test_core_reads_only_the_opaque_tasks_from_coding_history(tmp_path):
    from forge_core.sessions.store import SessionStore as CoreStore, UnsupportedDomainError

    scope, data = tmp_path / 'scope', tmp_path / 'data'
    app = SessionStore(scope, data_root=data)
    journal, task = coding(app)
    saved = journal.path.read_bytes()
    reader = CoreStore(scope, data_root=data)
    state, writer = reader.open(journal.session_id)
    assert writer.read_only and state.active_task is None
    assert state.unsupported_tasks[0].payload == json.loads(json.dumps(task.as_dict()))
    assert state.unsupported_tasks[0].event_type == 'turn_started'
    with pytest.raises(UnsupportedDomainError):
        writer.record_resumed()
    with pytest.raises(UnsupportedDomainError):
        reader.fork(state, task=None, model='offline', messages=[])
    assert journal.path.read_bytes() == saved
    assert app.open(journal.session_id)[0].active_task.scope_hints == task.scope_hints


def test_legacy_environment_home_and_project_key(tmp_path, monkeypatch):
    from pathlib import Path
    from forge.sessions.store import project_storage_key

    root = tmp_path / 'scope'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    monkeypatch.delenv('FORGE_DATA_DIR', raising=False)
    assert SessionStore(root).data_root == (tmp_path / 'home/.forge').resolve()
    private = tmp_path / 'configured'
    monkeypatch.setenv('FORGE_DATA_DIR', str(private))
    expected = private / 'projects' / project_storage_key(root.resolve()) / 'sessions'
    assert SessionStore(root).directory == expected
    assert SessionStore(root, data_root=tmp_path / 'explicit').data_root == tmp_path / 'explicit'
    assert not private.exists()


def test_coding_runtime_rejects_private_data_inside_the_workspace(tmp_path):
    import asyncio
    from forge.api import HarnessSession, SessionOptions
    from forge.config import ForgeConfig

    data = tmp_path / 'private'
    options = SessionOptions(tmp_path, data_root=data, config=ForgeConfig(api_key='fixture', model_id='offline'))

    def no_model(*args, **kwargs):
        pytest.fail('Storage separation must be checked before creating the client')

    with pytest.raises(ValueError, match='storage and workspace must be separate'):
        asyncio.run(HarnessSession.open(options, model_client_factory=no_model))
    assert not data.exists()
