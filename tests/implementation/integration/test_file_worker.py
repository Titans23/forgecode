"""Actual isolated-interpreter helper IO. These portable tests never claim an OS sandbox."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import pytest

from forge.application.models import canonical_hash
from forge.engine.persistence import new_id
from forge.release.processes import foreign_environment


def helper_environment(control):
    return {**foreign_environment(), 'HOME': str(control), 'USERPROFILE': str(control),
            'TMP': str(control), 'TEMP': str(control), 'TMPDIR': str(control)}


def fixture(tmp_path):
    root = tmp_path / '中文 project'
    root.mkdir()
    control = tmp_path / 'control'
    control.mkdir()
    outside = tmp_path / 'synthetic-private'
    outside.mkdir()
    (outside / 'secret.txt').write_text('synthetic-sensitive')
    info = root.stat()
    workspace = {'id': new_id('ws'), 'canonical_path': str(root), 'file_identity': f'{info.st_dev}:{info.st_ino}'}
    policy = {'schema_version': 'forge.sandbox.policy.v1', 'policy_id': new_id('policy'), 'workspace_id': workspace['id'],
        'filesystem': {'read_mode': 'backend_default_with_protected_paths', 'read_roots': [str(root)],
            'write_roots': [str(root)], 'protected_paths': [str(control), str(outside)],
            'deny_overrides_allow': True, 'reject_unsafe_links': True},
        'network': {'mode': 'deny_direct', 'allowed_domains': [], 'dns_isolation_required': False},
        'limits': {'memory_bytes': None, 'disk_bytes': None, 'pids': None, 'wall_time_seconds': 30,
            'command_output_bytes': 1048576, 'session_artifact_bytes': 104857600},
        'environment_keys': [], 'fallback': 'deny', 'session_mutation': 'replace_session'}
    return root, control, workspace, policy


def invoke(control, workspace, policy, operation='tool', **values):
    request = {'schema_version': 'forge.file-worker.request.v1', 'request_id': new_id('exec'), 'workspace': workspace,
        'policy': policy, 'policy_hash': canonical_hash(policy), 'operation': operation, **values}
    child = subprocess.run([sys.executable, '-I', '-B', '-m', 'forge.engine', 'file-worker'],
        input=json.dumps(request).encode(), cwd=Path(__file__).resolve().parents[3], env=helper_environment(control),
        capture_output=True, timeout=30)
    assert child.returncode in (0, 2), child.stderr.decode(errors='replace')
    result = json.loads(child.stdout)
    assert result['request_id'] == request['request_id'] and result['policy_hash'] == request['policy_hash']
    return result


@pytest.mark.parametrize('timeout,wall_limit', [({}, 1), ({'timeout_seconds': 0.2}, 30)])
def test_session_service_worker_enforces_policy_and_explicit_timeouts(tmp_path, timeout, wall_limit):
    _, control, workspace, policy = fixture(tmp_path)
    policy['execution_mode'] = 'full-access'
    policy['limits']['wall_time_seconds'] = wall_limit
    result = invoke(control, workspace, policy, name='run_command', arguments={
        'command': f'"{sys.executable}" -', 'stdin': 'import time; time.sleep(60)',
        'lifetime': 'session', **timeout})
    assert result['status'] == 'ok', result
    assert result['result']['error']['code'] == 'command_timeout'
    assert result['result']['metadata']['timed_out']


def test_early_worker_bootstrap_never_loads_engine_server_model_or_credentials(tmp_path):
    _, control, workspace, policy = fixture(tmp_path)
    (control / 'config.json').write_text('{"api_key":"synthetic-private-key"}')
    result = invoke(control, workspace, policy, 'bootstrap')
    assert result['status'] == 'ok'
    assert not {'forge.engine.rpc', 'forge.application.services', 'forge.config', 'forge.runtime.providers'} & set(result['result']['loaded_modules'])
    assert 'synthetic-private-key' not in json.dumps(result)


def test_worker_real_write_read_search_and_owned_metadata(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    write = invoke(control, workspace, policy, name='write_file', arguments={'path': 'a.txt', 'content': 'hello 中文\r\n'})
    assert write['status'] == 'ok' and write['result']['success']
    assert (root / 'a.txt').read_bytes() == 'hello 中文\r\n'.encode()
    read = invoke(control, workspace, policy, name='read_file', arguments={'path': 'a.txt'})
    assert read['result']['metadata']['sha256'] == sha256((root / 'a.txt').read_bytes()).hexdigest()
    search = invoke(control, workspace, policy, name='grep', arguments={'pattern': 'hello', 'path': '.'})
    assert search['result']['success'] and 'hello' in search['result']['content']
    assert write['observations']['a.txt']['sha256'] == read['result']['metadata']['sha256']


def test_trusted_helper_drains_large_checkpoint_without_truncating_or_blocking(tmp_path):
    import asyncio
    import base64
    from forge.tools.file_client import FileWorkerClient
    root, control, workspace, policy = fixture(tmp_path)
    content = b'large checkpoint line\n' * 16000
    (root / 'large.txt').write_bytes(content)
    async def run():
        client = FileWorkerClient(workspace, policy, local_control=control)
        try:
            result = await asyncio.wait_for(client.snapshot(('large.txt',), include_content=True), 15)
            value = result['files']['large.txt']
            assert result['complete'] and base64.b64decode(value['content_base64']) == content
            assert value['sha256'] == sha256(content).hexdigest()
        finally:
            assert (await client.close())['state'] == 'clean'
    asyncio.run(run())


def test_real_helper_requests_overlap_and_keep_their_output(tmp_path):
    import asyncio
    from forge.tools.file_client import FileWorkerClient
    root, control, workspace, policy = fixture(tmp_path)
    policy['execution_mode'] = 'full-access'
    (root / 'overlap.py').write_text(
        "import sys, time\nfrom pathlib import Path\n"
        "Path('ready-' + sys.argv[1]).touch()\n"
        "while not Path('release').exists(): time.sleep(.01)\n"
        "print(sys.argv[1])\n")
    async def run():
        client = FileWorkerClient(workspace, policy, local_control=control)
        try:
            calls = [asyncio.create_task(client.request('tool', name='run_command', arguments={
                'command': f'"{sys.executable}" overlap.py {value}',
                'timeout_seconds': 10})) for value in (12345, 67890)]
            async with asyncio.timeout(10):
                while not all((root / f'ready-{value}').exists() for value in (12345, 67890)):
                    await asyncio.sleep(.01)
                assert len(client._owners) == 2
                (root / 'release').touch()
            results = await asyncio.gather(*calls)
            assert all(result['result']['success'] for result in results)
            assert '12345' in results[0]['result']['content']
            assert '67890' not in results[0]['result']['content']
            assert '67890' in results[1]['result']['content']
        finally:
            assert (await client.close())['state'] == 'clean'
            assert not client._owners and not client._requests
    asyncio.run(run())


@pytest.mark.parametrize('tool', ['run_command', 'verify'])
@pytest.mark.parametrize('launcher', [False, True])
def test_host_commands_keep_task_interpreter_and_environment(tmp_path, monkeypatch, tool, launcher):
    import asyncio
    import os
    import venv
    from forge.tools.file_client import FileWorkerClient

    _, control, workspace, policy = fixture(tmp_path)
    policy['execution_mode'] = 'full-access'
    task_env = tmp_path / 'task-python'
    venv.EnvBuilder(with_pip=False).create(task_env)
    binaries = task_env / ('Scripts' if os.name == 'nt' else 'bin')
    python = binaries / ('python.exe' if os.name == 'nt' else 'python')
    site = subprocess.check_output([str(python), '-c',
        'import sysconfig; print(sysconfig.get_path("purelib"))'], text=True).strip()
    (Path(site) / 'task_dependency.py').write_text('value = "task dependency"\n')
    task_home = tmp_path / 'task-home'
    task_temp = tmp_path / 'task-temp'
    task_home.mkdir()
    task_temp.mkdir()
    monkeypatch.setenv('PATH', str(binaries) + os.pathsep + os.environ.get('PATH', ''))
    if launcher:
        monkeypatch.setenv('FORGE_TASK_PATH', os.environ['PATH'])
        monkeypatch.setenv('PATH', str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('HOME', str(task_home))
    monkeypatch.setenv('TMPDIR', str(task_temp))
    monkeypatch.setenv('FORGE_TASK_SETTING', 'task setting')
    monkeypatch.setenv('FORGE_TEST_API_KEY', 'synthetic-private-key')
    script = ('import json, os, sys, task_dependency\n'
        'print(json.dumps(dict(prefix=sys.prefix, dependency=task_dependency.value, '
        'path=os.environ["PATH"], home=os.environ["HOME"], temp=os.environ["TMPDIR"], '
        'setting=os.environ["FORGE_TASK_SETTING"], secret="FORGE_TEST_API_KEY" in os.environ, '
        'launcher_marker="FORGE_TASK_PATH" in os.environ)))')

    async def run():
        client = FileWorkerClient(workspace, policy, local_control=control)
        try:
            reply = await client.request('tool', name=tool,
                arguments={'command': 'python -', 'stdin': script, 'timeout_seconds': 15})
            result = reply['result']
            assert result['success'], result
            observed = json.loads(result['metadata']['stdout'])
            assert Path(observed['prefix']) == task_env
            assert observed['dependency'] == 'task dependency'
            assert observed['path'].split(os.pathsep)[0] == str(binaries)
            assert not observed['launcher_marker']
            assert observed['home'] == str(task_home) and observed['temp'] == str(task_temp)
            assert observed['setting'] == 'task setting' and not observed['secret']
        finally:
            assert (await client.close())['state'] == 'clean'
    asyncio.run(run())


def test_parent_file_worker_remains_usable_after_explore(tmp_path):
    import asyncio
    from forge.tools.file_client import FileWorkerClient
    from forge.tools.file_backend import FileToolBackend
    from forge.subagents.explore import ExploreRepositoryTool
    from forge.tools.base import ToolRegistry
    from forge.tools.filesystem import ReadFileTool
    from forge.runtime.state import ToolCall
    from tests.subagents.test_explore import FakeExploreClient, valid_report
    root, control, workspace, policy = fixture(tmp_path)
    (root / 'after.txt').write_text('parent still works')
    async def run():
        backend = FileToolBackend(FileWorkerClient(workspace, policy, local_control=control))
        explore = ExploreRepositoryTool(root, client_factory=lambda: FakeExploreClient(valid_report()),
                                        tool_backend=backend)
        registry = ToolRegistry([explore, ReadFileTool(root)])
        try:
            result = await backend.execute(ToolCall(0, 'child', 'explore_repository', {'question': 'Inspect'}), registry)
            assert result.success
            result = await backend.execute(ToolCall(0, 'parent', 'read_file', {'path': 'after.txt'}), registry)
            assert result.success and 'parent still works' in result.content
        finally:
            assert (await backend.close())['state'] == 'clean'
    asyncio.run(run())


def test_stale_patch_does_not_overwrite_external_edit(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    target = root / 'public.py'
    target.write_text('old\n')
    expected = sha256(target.read_bytes()).hexdigest()
    target.write_text('user edit\n')
    result = invoke(control, workspace, policy, name='apply_patch', arguments={'patch': '*** Begin Patch\n*** Update File: public.py\n@@\n-old\n+new\n*** End Patch'}, expected_hashes={'public.py': expected})
    assert result['status'] == 'error' and result['error']['code'] == 'STALE_FILE'
    assert target.read_text() == 'user edit\n'


def test_validated_atomic_patch_retains_original_tool_result_schema(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    target = root / 'public.py'
    target.write_text('old\n')
    result = invoke(control, workspace, policy, name='apply_patch', arguments={'patch': '*** Begin Patch\n*** Update File: public.py\n@@\n-old\n+new\n*** End Patch'}, expected_hashes={'public.py': sha256(target.read_bytes()).hexdigest()})
    assert result['status'] == 'ok' and result['result']['success']
    assert target.read_text() == 'new\n'
    assert set(result['result']) == {'success', 'summary', 'content', 'error', 'metadata'}
    assert result['observations']['public.py']['sha256'] == sha256(target.read_bytes()).hexdigest()


def test_image_worker_provider_context_and_journal_preserve_visual_input(tmp_path):
    import base64
    from forge.tools.base import ToolResult
    from forge.runtime.agent_loop import build_tool_result_message
    from forge.runtime.state import ToolCall
    from forge.runtime.providers import responses_input, chat_messages
    from forge.runtime.model_client import ModelProtocolError
    from forge.context.compactor import persist_large_tool_results, CompactionConfig, cheap_compact
    from forge.context.manager import measure_messages
    from forge.sessions.store import SessionStore
    root, control, workspace, policy = fixture(tmp_path)
    encoded = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='
    (root / 'image.png').write_bytes(base64.b64decode(encoded))
    reply = invoke(control, workspace, policy, name='view_image', arguments={'path': 'image.png'})
    assert reply['status'] == 'ok' and reply['result']['success']
    call = ToolCall(0, 'image-call', 'view_image', {'path': 'image.png'})
    message = build_tool_result_message([(call, ToolResult(**reply['result']))])
    assert message['content'][0]['content'][1]['source']['data'] == encoded
    assert encoded not in message['content'][0]['content'][0]['text']
    assert responses_input([message])[0]['output'][1]['image_url'] == 'data:image/png;base64,' + encoded
    with pytest.raises(ModelProtocolError, match='does not support image'):
        chat_messages([message])
    store = SessionStore(root, data_root=control / 'sessions')
    journal = store.create(model='fixture')
    journal.record_user_message({'role': 'user', 'content': 'Inspect image.png'}, None)
    journal.record_assistant_message({'role': 'assistant', 'content': [
        {'type': 'tool_use', 'id': 'image-call', 'name': 'view_image', 'input': {'path': 'image.png'}}]})
    journal.record_tool_result_message(message, None)
    assert store.load(journal.session_id).messages[-1] == message
    assert persist_large_tool_results([message], control / 'artifacts', CompactionConfig(tool_result_inline_limit=10)) == []
    assert message['content'][0]['content'][1]['type'] == 'image'
    assert measure_messages([message])[0] > 8192
    messages = [{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'image-call', 'name': 'view_image'}]},
                message, {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'image-call', 'content': 'recent'}]}]
    prepared = cheap_compact(messages, control / 'artifacts').messages
    assert prepared[1]['content'][0]['content'][1]['source']['data'] == encoded
    assert encoded in str(store.load(journal.session_id).messages)
    denied = invoke(control, workspace, policy, name='view_image', arguments={'path': '../synthetic-private/secret.txt'})
    assert denied['status'] == 'error' and denied['error']['code'] == 'POLICY_DENIED'


@pytest.mark.parametrize('path', ['.env', '.git/config', '.forge/state.json', '../synthetic-private/secret.txt', '../control/config.json'])
def test_worker_protected_reads_are_real_denials(tmp_path, path):
    root, control, workspace, policy = fixture(tmp_path)
    (root / '.env').write_text('synthetic-env')
    result = invoke(control, workspace, policy, name='read_file', arguments={'path': path})
    assert result['status'] == 'error' and result['error']['code'] == 'POLICY_DENIED'
    assert 'synthetic-env' not in json.dumps(result) and 'synthetic-sensitive' not in json.dumps(result)


def test_scan_and_checkpoint_snapshot_only_read_authorized_content(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    (root / 'a.txt').write_text('public')
    (root / '.env').write_text('synthetic-env')
    secret = root / 'private'
    secret.mkdir()
    (secret / 'secret.txt').write_text('synthetic-sensitive')
    policy['filesystem']['protected_paths'].append(str(secret))
    scan = invoke(control, workspace, policy, 'scan')
    assert scan['result']['complete'] and set(scan['result']['files']) == {'a.txt'}
    snapshot = invoke(control, workspace, policy, 'snapshot', paths=['a.txt', 'missing.txt'])
    assert snapshot['result']['files']['a.txt']['content_base64'] == 'cHVibGlj'
    assert not snapshot['result']['files']['missing.txt']['exists']
    assert 'synthetic-sensitive' not in json.dumps([scan, snapshot])


def test_worker_rejects_hardlinks_and_incomplete_observer_does_not_claim_clean(tmp_path):
    import os
    root, control, workspace, policy = fixture(tmp_path)
    source = root / 'a.txt'
    source.write_text('public')
    os.link(source, root / 'b.txt')
    read = invoke(control, workspace, policy, name='read_file', arguments={'path': 'b.txt'})
    assert read['status'] == 'error' and read['error']['code'] == 'POLICY_DENIED'
    scan = invoke(control, workspace, policy, 'scan')
    assert not scan['result']['complete']


def test_recursive_delete_cannot_erase_protected_descendant(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    directory = root / 'folder'
    directory.mkdir()
    (directory / '.env').write_text('synthetic-env')
    (directory / 'a.txt').write_text('public')
    result = invoke(control, workspace, policy, name='remove_directory', arguments={'path': 'folder', 'recursive': True})
    assert result['status'] == 'error' and result['error']['code'] == 'POLICY_DENIED'
    assert (directory / 'a.txt').read_text() == 'public'


def test_real_helper_backend_observer_checkpoint_and_external_edit(tmp_path, monkeypatch):
    import asyncio
    from forge.permissions.policy import PermissionManager
    from forge.runtime.agent_loop import mutation_target_paths
    from forge.runtime.executor import ToolExecutor
    from forge.runtime.state import ToolCall
    from forge.tools.file_client import FileWorkerClient
    from forge.tools.file_backend import FileToolBackend
    from forge.sessions.checkpoint import CheckpointError, CheckpointStore
    from forge.sessions.store import SessionStore
    from forge.tools import create_default_registry
    root, control, workspace, policy = fixture(tmp_path)
    (root / 'a.txt').write_text('old\n')
    original = (root / 'a.txt').read_bytes()
    client = FileWorkerClient(workspace, policy, local_control=control)
    backend = FileToolBackend(client)
    backend.check_ready(policy, required_mode='local-trusted')
    with pytest.raises(Exception):
        backend.check_ready(policy, required_mode='strict')
    registry = create_default_registry(root, tool_backend=backend)
    tracker = registry.workspace_tracker
    checkpoints = CheckpointStore(root, control / 'checkpoints')
    journal = SessionStore(root, data_root=control / 'sessions').create(model='scripted', provider='anthropic')
    def forbidden(*args, **kwargs):
        pytest.fail('Control plane attempted task-content IO')
    monkeypatch.setattr('forge.runtime.workspace.fingerprint_path', forbidden)
    monkeypatch.setattr(checkpoints, '_snapshot', forbidden)
    executor = ToolExecutor(registry, PermissionManager(root, mode='auto', load_stored_rules=False),
        workspace_tracker=tracker, checkpoint_store=checkpoints, backend=backend,
        session_journal=journal, path_resolver=lambda call: mutation_target_paths(call, maximum=None))
    async def scenario():
        await tracker.begin_turn()
        assert tracker.available
        read = await executor.execute(ToolCall(0, 'read', 'read_file', {'path': 'a.txt'}))
        assert read.result.success and read.result.metadata['execution_boundary'] == 'local-trusted-file-worker'
        checkpoint = checkpoints.begin()
        patch = {'patch': '*** Begin Patch\n*** Update File: a.txt\n@@\n-old\n+new\n*** End Patch'}
        edit = await executor.execute(ToolCall(0, 'edit', 'apply_patch', patch), checkpoint_id=checkpoint)
        assert edit.result.success and edit.workspace_change.revision == 1
        assert tracker.changed_paths == ('a.txt',)
        metadata = json.loads((checkpoints.directory / (checkpoint + '.json')).read_text(encoding='utf-8'))
        assert metadata['files']['a.txt']['before_sha256'] == sha256(original).hexdigest()
        assert (checkpoints.blob_directory / sha256(original).hexdigest()).read_bytes() == original
        with pytest.raises(CheckpointError):
            checkpoints.restore(checkpoint)
        (root / 'a.txt').write_text('user edit\n')
        stale = await executor.execute(ToolCall(0, 'stale', 'apply_patch', {'patch':
            '*** Begin Patch\n*** Update File: a.txt\n@@\n-user edit\n+overwrite\n*** End Patch'}), checkpoint_id=checkpoint)
        assert not stale.result.success and stale.result.error.code == 'STALE_FILE'
        assert (root / 'a.txt').read_text() == 'user edit\n'
        assert tracker.revision >= 2
        assert journal.path.exists() and journal.path.is_relative_to(control)
    asyncio.run(scenario())


def test_recursive_checkpoint_collects_real_authorized_descendant_bytes(tmp_path):
    root, control, workspace, policy = fixture(tmp_path)
    folder = root / 'folder'
    folder.mkdir()
    (folder / 'a.txt').write_text('public')
    result = invoke(control, workspace, policy, 'snapshot', paths=['folder'], recursive=True)
    assert set(result['result']['files']) == {'folder', 'folder/a.txt'}
    assert result['result']['files']['folder/a.txt']['content_base64'] == 'cHVibGlj'


def test_real_harness_preserves_read_answer_completion_through_helper(tmp_path):
    import asyncio
    from forge.config import ForgeConfig
    from forge.engine.test_profile import ScriptedModelClient
    from forge.permissions.policy import PermissionManager
    from forge.runtime.dependencies import RuntimeBindings
    from forge.runtime.factory import create_runtime
    from forge.runtime.state import TurnCompleted
    from forge.tools.file_client import FileWorkerClient
    from forge.tools.file_backend import FileToolBackend
    root, control, workspace, policy = fixture(tmp_path)
    (root / 'value.txt').write_text('B')
    config = ForgeConfig(api_key='synthetic-private-model-key', model_id='scripted-test', max_tokens=1024)
    responses = [{'usage': {'input_tokens': 11, 'output_tokens': 3}, 'tool_calls': [
        {'id': 'read', 'name': 'read_file', 'arguments': {'path': 'value.txt'}}]},
        {'usage': {'input_tokens': 12, 'output_tokens': 4}, 'tool_calls': [
        {'id': 'finish', 'name': 'finish_task', 'arguments': {'task_kind': 'answer', 'status': 'completed', 'summary': 'The value is B.'}}]}]
    backend = FileToolBackend(FileWorkerClient(workspace, policy, local_control=control))
    bindings = RuntimeBindings(config=config, data_root=control / 'harness', backend=backend,
        model_client_factory=lambda cfg, **kwargs: ScriptedModelClient(cfg, responses, **kwargs),
        permission_manager=PermissionManager(root, mode='auto', load_stored_rules=False), trusted_extensions=False,
        task_relation='new',  )
    async def scenario():
        conversation, journal, _ = create_runtime(root, bindings=bindings)
        try:
            events = [event async for event in conversation.stream('Read value.txt and answer.')]
            terminal = next(event for event in events if isinstance(event, TurnCompleted))
            assert terminal.result.status == 'completed'
            assert conversation.workspace_tracker.observer is backend.observer
            assert journal.path.is_relative_to(control)
        finally:
            await conversation.runtime_close()
    asyncio.run(scenario())


@pytest.mark.parametrize('raw', [b'[]', b'{"a":1,"a":2}', b'{"operation":"bootstrap"}'])
def test_invalid_worker_frames_return_one_bounded_error_without_server(tmp_path, raw):
    _, control, _, _ = fixture(tmp_path)
    child = subprocess.run([sys.executable, '-I', '-B', '-m', 'forge.engine', 'file-worker'],
        input=raw, cwd=Path(__file__).resolve().parents[3], env=helper_environment(control), capture_output=True, timeout=30)
    assert child.returncode == 2
    result = json.loads(child.stdout)
    assert result['status'] == 'error' and result['error']['code'] == 'INVALID_PARAMS'


@pytest.mark.parametrize('mode', [None, 'read-only', 'workspace-write'])
def test_worker_refuses_unscoped_and_restricted_processes_before_dispatch(tmp_path, mode):
    root, control, workspace, policy = fixture(tmp_path)
    if mode is not None:
        policy['execution_mode'] = mode
    result = invoke(control, workspace, policy, name='run_command',
                    arguments={'command': 'echo invalid > must-not-start'})
    assert result['status'] == 'error' and result['error']['code'] == 'SANDBOX_UNAVAILABLE'
    assert not (root / 'must-not-start').exists()
