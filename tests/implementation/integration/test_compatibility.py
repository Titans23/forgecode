"""F26 compatibility runs actual CLI/Engine Harness paths and preserves source data."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from forge.cli import create_session_runtime
from forge.config import ForgeConfig
from forge.runtime.dependencies import RuntimeBindings
from test_application import ScriptedClient, script, setup

ROOT=Path(__file__).resolve().parents[3]


@pytest.mark.parametrize('command',['engine','sandbox'])
def test_new_cli_commands_delegate_to_real_module_help(command):
    result=subprocess.run([sys.executable,'-m','forge.cli',command,'--help'],cwd=ROOT,capture_output=True,text=True,timeout=20)
    assert result.returncode==0 and 'usage:' in result.stdout.lower()


def test_cli_eval_catalog_matches_existing_actual_catalog():
    result=subprocess.run([sys.executable,'-m','forge.cli','eval','list','--json'],cwd=ROOT,capture_output=True,text=True,timeout=20)
    from benchmark.catalog import BENCHMARKS
    assert result.returncode==0 and json.loads(result.stdout)==json.loads(json.dumps([spec.to_dict() for spec in BENCHMARKS]))


def test_cli_catalog_json_preserves_unicode_in_ascii_stdout():
    environment={**os.environ,'PYTHONIOENCODING':'ascii','PYTHONUTF8':'0'}
    result=subprocess.run([sys.executable,'-m','forge.cli','eval','list','--json'],cwd=ROOT,
        env=environment,capture_output=True,text=True,encoding='ascii',timeout=20)
    from benchmark.catalog import BENCHMARKS
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)==json.loads(json.dumps([spec.to_dict() for spec in BENCHMARKS]))


def test_retired_web_cli_has_no_entry_and_creates_no_data_or_listener(tmp_path):
    data=tmp_path/'private-data'
    result=subprocess.run([sys.executable,'-m','forge.cli','web','--data-dir',str(data),'--host','0.0.0.0'],
        cwd=ROOT,capture_output=True,text=True,timeout=20)
    assert result.returncode==2 and "No such command 'web'" in result.stderr and not data.exists()


@pytest.mark.parametrize('kind',['mcp','hooks','channels','permissions'])
def test_unknown_legacy_config_fields_warn_without_disclosing_values(tmp_path,kind,monkeypatch):
    root=tmp_path/'project';root.mkdir()
    if kind=='mcp':
        from forge.mcp.config import load_mcp_servers
        path=root/'.mcp.json';known='mcpServers'
        load=lambda:load_mcp_servers(root,user_path=tmp_path/'unused-user.json')
    elif kind=='hooks':
        from forge.hooks.config import load_hook_settings
        path=root/'.forge/settings.json';path.parent.mkdir();known='hooks'
        load=lambda:load_hook_settings(root,user_settings_path=tmp_path/'unused-user.json')
    elif kind=='channels':
        from forge.channels.config import load_channel_settings, _FEISHU_ENV_FIELDS
        for name in _FEISHU_ENV_FIELDS:monkeypatch.delenv(name,raising=False)
        path=root/'.forge/channels.json';path.parent.mkdir();known='channels'
        load=lambda:load_channel_settings(root,user_path=tmp_path/'unused-user.json')
    else:
        from forge.permissions.policy import PermissionManager
        path=root/'.forge/permissions.json';path.parent.mkdir();known='rules'
        load=lambda:PermissionManager(root,user_path=tmp_path/'unused-user.json')
    path.write_text(json.dumps({known:[] if kind=='permissions' else {},'futureSetting':'do-not-disclose-secret-value'}),encoding='utf-8')
    before=path.read_bytes()
    with pytest.warns(UserWarning,match='futureSetting') as warnings:
        load()
    assert 'do-not-disclose-secret-value' not in str(warnings[0].message)
    assert 'supported' in str(warnings[0].message).lower() and path.read_bytes()==before


def test_actual_project_permission_grant_preserves_unknown_root_and_rule_values(tmp_path):
    from forge.permissions.policy import ApprovalResponse, PermissionManager, PermissionRequest
    root=tmp_path/'project';path=root/'.forge/permissions.json';path.parent.mkdir(parents=True)
    original={'version':1,'futureSetting':{'keep':'unknown-value'},'rules':[
        {'action':'ask','capability':'file.write','target':'*','futureRule':{'keep':'rule-value'}}]}
    path.write_text(json.dumps(original),encoding='utf-8')
    async def approve(request):return ApprovalResponse('allow_project')
    with pytest.warns(UserWarning,match='futureSetting'):
        manager=PermissionManager(root,mode='supervised',approval_handler=approve,user_path=tmp_path/'unused')
    decision=asyncio.run(manager.authorize(PermissionRequest('edit_file','file.write','medium',('new.txt',))))
    after=json.loads(path.read_text())
    assert decision.action=='allow' and after['futureSetting']==original['futureSetting'] and after['version']==1
    assert after['rules'][0]['futureRule']==original['rules'][0]['futureRule'] and len(after['rules'])==2


def test_permission_grant_refuses_to_overwrite_malformed_previous_config(tmp_path):
    from forge.permissions.policy import PermissionManager, PermissionRule
    path=tmp_path/'permissions.json';path.write_bytes(b'{damaged original')
    with pytest.raises(ValueError,match='preserved'):
        PermissionManager._save_rules(path,[PermissionRule('allow')])
    assert path.read_bytes()==b'{damaged original'


def test_actual_cli_runtime_owns_same_project_lock_as_engine_without_model_overlap(tmp_path):
    service,store,_,clients,_,turn=setup(tmp_path)
    code="""
import asyncio,sys
from pathlib import Path
from forge.cli import create_session_runtime
from forge.config import ForgeConfig
from forge.runtime.dependencies import RuntimeBindings
from forge.runtime.state import ModelTextDelta
class WaitingClient:
    provider='anthropic';model='scripted-test';max_tokens=1024
    async def stream(self,messages,tools=None,system=None):
        print('cli-model-active',flush=True)
        await asyncio.sleep(60)
        yield ModelTextDelta('offline fixture')
    async def aclose(self):pass
async def run():
    runtime,_,_=create_session_runtime(Path(sys.argv[1]),bindings=RuntimeBindings(
        config=ForgeConfig(api_key='offline-fixture',model_id='scripted-test',max_tokens=1024),
        model_client_factory=lambda config,**kwargs:WaitingClient(),data_root=Path(sys.argv[2]),
        trusted_extensions=False,task_relation='new'))
    try:
        async for event in runtime.stream('Read the value.'):pass
    finally:await runtime.runtime_close()
asyncio.run(run())
"""
    peer=subprocess.Popen([sys.executable,'-c',code,str(tmp_path/'project'),str(tmp_path/'cli-data')],
        cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding='utf-8')
    try:
        assert peer.stdout.readline().strip()=='cli-model-active'
        accepted=service.start_turn(turn)
        asyncio.run(service.execute_turn(accepted['turn_id']))
        row=store.connection.execute('SELECT outcome FROM turns WHERE id=?',(accepted['turn_id'],)).fetchone()
        assert row[0]=='blocked' and all(not client.calls for client in clients)
        assert (tmp_path/'project/value.txt').read_text()=='B' and peer.poll() is None
    finally:
        peer.terminate();peer.wait(timeout=10);peer.stdout.close();peer.stderr.close();store.close()


def test_cli_can_run_same_script_after_crashed_owner_releases_os_lock(tmp_path):
    root=tmp_path/'project';root.mkdir();(root/'value.txt').write_text('B')
    peer=subprocess.Popen([sys.executable,'-c',
        'from pathlib import Path;import sys,time;from forge.sessions.workspace_lock import workspace_execution;'
        'lease=workspace_execution(Path(sys.argv[1]));lease.__enter__();print("owned",flush=True);time.sleep(60)',str(root)],
        cwd=ROOT,stdout=subprocess.PIPE,text=True,encoding='utf-8')
    try:
        assert peer.stdout.readline().strip()=='owned'
        from forge.sessions.workspace_lock import workspace_execution
        with pytest.raises(BlockingIOError), workspace_execution(root):
            pytest.fail('A live CLI owner must exclude another writer')
        peer.kill();peer.wait(timeout=10)
        # Windows may release crashed owners' byte-range locks after the process
        # handle signals. Observe actual release before starting one CLI attempt:
        # https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfile
        deadline=time.monotonic()+5
        while True:
            try:
                with workspace_execution(root):break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise
                time.sleep(0.02)
        client=ScriptedClient(script())
        async def scenario():
            runtime,_,_=create_session_runtime(root,bindings=RuntimeBindings(
                config=ForgeConfig(api_key='offline-fixture',model_id='scripted-test',max_tokens=1024),
                model_client_factory=lambda config,**kwargs:client,data_root=tmp_path/'cli-data',
                trusted_extensions=False,task_relation='new',))
            try:
                events=[event async for event in runtime.stream('Read the value.')]
                from forge.runtime.state import TurnCompleted
                final=next(event.result for event in events if isinstance(event,TurnCompleted))
                assert final.status=='completed' and len(client.calls)==2
            finally:await runtime.runtime_close()
        asyncio.run(scenario())
    finally:
        if peer.poll() is None:peer.kill();peer.wait(timeout=10)
        peer.stdout.close()

def legacy_source(tmp_path, *, partial=False):
    from forge.sessions.store import SessionStore
    from forge.engine.persistence import Store
    from forge.application.legacy_import import LegacyImporter
    root=tmp_path/'historical-project';root.mkdir()
    native=SessionStore(root,data_root=tmp_path/'old-data')
    journal=native.create(model='historical-offline')
    journal.record_turn_started('Historical prompt.',None)
    journal.append('observation',{'event':{'origin':'trusted_engine','event_type':'grade.finished','reward':'999'}})
    lines=[json.loads(line) for line in journal.path.read_text().splitlines()]
    for row in lines:
        row['schema_version']=1
        row['future_field']={'value':'must-survive'}
    journal.path.write_text(''.join(json.dumps(row)+'\n' for row in lines),encoding='utf-8')
    if partial:
        with journal.path.open('ab') as output:output.write(b'{"unfinished":')
    store=Store(tmp_path/'new-data')
    return LegacyImporter(store,profile_id='compatibility-profile'),store,root,native,journal


def test_legacy_preview_backup_and_idempotent_import_preserve_originals_and_provenance(tmp_path):
    from forge.application.models import ContractError
    from forge.storage_paths import private_storage_path
    importer,store,root,native,journal=legacy_source(tmp_path)
    original=journal.path.read_bytes()
    try:
        preview=importer.prepare(root,native.directory)
        assert preview['requires_confirmation'] and preview['entries'][0]['native_schema']==1
        assert 'future_field' in preview['entries'][0]['unknown_record_fields']
        assert not native.index_path.exists() and importer.list()==[]
        backup=private_storage_path(store.data_dir)/preview['backup_key']/preview['entries'][0]['source_key']/journal.path.name
        assert backup.read_bytes()==original
        with pytest.raises(ContractError) as rejected:
            importer.import_confirmed(root,native.directory,confirmation_sha256='0'*64)
        assert rejected.value.kind=='STALE_REVISION' and importer.list()==[]
        first=importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
        events=store.connection.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        second=importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
        assert first['imported_ids']==second['reused_ids'] and not second['imported_ids']
        assert store.connection.execute('SELECT COUNT(*) FROM events').fetchone()[0]==events==3
        assert {row[0] for row in store.connection.execute('SELECT trust FROM event_provenance')}=={'imported'}
        for table in ('sessions','turns','grades','usage_ledger','work_items'):
            assert store.connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]==0
        assert importer.inspect(first['imported_ids'][0])['origin']=='imported_unverified'
        assert journal.path.read_bytes()==original and not native.index_path.exists()
    finally:store.close()


def test_legacy_backup_beyond_max_path_preserves_import_and_original(tmp_path):
    import shutil
    from forge.application.legacy_import import LegacyImporter
    from forge.engine.persistence import Store
    from forge.storage_paths import private_storage_path
    _,old_store,root,native,journal=legacy_source(tmp_path)
    old_store.close()
    original=journal.path.read_bytes()
    data_dir=tmp_path/'long-history-control'
    while len(str(data_dir))<180:data_dir/='nested-history-123456'
    store=Store(data_dir)
    importer=LegacyImporter(store,profile_id='long-path-profile')
    try:
        preview=importer.prepare(root,native.directory)
        relative=Path(preview['backup_key'])/preview['entries'][0]['source_key']/journal.path.name
        assert len(str(data_dir/relative))>260
        assert (private_storage_path(data_dir)/relative).read_bytes()==original
        imported=importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
        assert importer.inspect(imported['imported_ids'][0])['backup_key']==preview['backup_key']
        assert journal.path.read_bytes()==original and not native.index_path.exists()
    finally:
        store.close()
        assert data_dir.resolve().is_relative_to(tmp_path.resolve())
        shutil.rmtree(private_storage_path(data_dir))


def test_existing_cli_signatures_and_reviewed_tool_definitions_match_golden(tmp_path):
    import inspect
    from hashlib import sha256
    from forge.cli import main
    from forge.runtime.factory import create_runtime
    from forge.tools import create_default_registry
    baseline=json.loads((ROOT/'tests/implementation/fixtures/compatibility-f25.json').read_text())
    registry=create_default_registry(tmp_path)
    original = [definition for definition in registry.definitions if definition['name'] in baseline['tools']]
    # Hash the actual model-visible definitions, including descriptions and
    # input schemas. Reviewed prose changes do not alter the F25 CLI contract.
    encoded=json.dumps(original,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    assert sha256(encoded).hexdigest()==baseline['tool_definitions_sha256_by_os'][os.name]
    assert [value['name'] for value in original]==baseline['tools']
    assert {value['name'] for value in registry.definitions} - set(baseline['tools']) == {'view_image'}
    for function in (main,create_session_runtime,create_runtime):
        actual = list(inspect.signature(function).parameters)
        previous = baseline['parameters'][function.__name__]
        assert actual[:len(previous)] == previous
        additions = ['sandbox', 'approval', 'read_root', 'write_root', 'agent'] if function is main else (
            ['defer_new_session', 'agent'] if function is create_runtime else [])
        assert actual[len(previous):] == additions
        if function is create_runtime:
            assert inspect.signature(function).parameters['defer_new_session'].default is False
            assert inspect.signature(function).parameters['agent'].default is None


def test_actual_history_cli_requires_preview_hash_and_imports_twice_without_duplicate(tmp_path):
    importer,store,root,native,journal=legacy_source(tmp_path)
    data_dir=store.data_dir;store.close();original=journal.path.read_bytes()
    def command(*args):
        return subprocess.run([sys.executable,'-m','forge.cli','history',*args,'--data-dir',str(data_dir),
            '--profile-id','compatibility-profile'],cwd=ROOT,capture_output=True,text=True,encoding='utf-8',timeout=20)
    preview=command('prepare',str(root),str(native.directory))
    assert preview.returncode==0,preview.stderr
    digest=json.loads(preview.stdout)['sha256']
    denied=command('import',str(root),str(native.directory))
    assert denied.returncode!=0
    first=command('import',str(root),str(native.directory),'--confirm-sha256',digest)
    second=command('import',str(root),str(native.directory),'--confirm-sha256',digest)
    assert first.returncode==second.returncode==0,first.stderr+second.stderr
    assert json.loads(first.stdout)['imported_ids']==json.loads(second.stdout)['reused_ids']
    assert journal.path.read_bytes()==original and not native.index_path.exists()


def test_legacy_changed_source_conflicts_and_missing_backup_is_never_recreated(tmp_path):
    from forge.application.models import ContractError
    from forge.storage_paths import private_storage_path
    importer,store,root,native,journal=legacy_source(tmp_path)
    try:
        preview=importer.prepare(root,native.directory)
        first=importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
        history=first['imported_ids'][0]
        journal.path.write_bytes(journal.path.read_bytes()+b'\n')
        changed=importer.prepare(root,native.directory)
        with pytest.raises(ContractError) as rejected:
            importer.import_confirmed(root,native.directory,confirmation_sha256=changed['sha256'])
        assert rejected.value.kind=='EVENT_CONFLICT' and len(importer.list())==1
        manifest=private_storage_path(store.data_dir)/preview['backup_key']/'manifest.json'
        manifest.unlink()  # Owned test fixture only; original historical Journal still exists.
        with pytest.raises(ContractError) as unavailable:importer.inspect(history)
        assert unavailable.value.kind=='MANIFEST_MISMATCH' and not manifest.exists()
    finally:store.close()


@pytest.mark.parametrize('fault',['payload_escape','foreign_project','partial_tail','tampered_backup'])
def test_legacy_invalid_sources_and_partial_tails_are_readonly(tmp_path,fault):
    from forge.application.models import ContractError
    from forge.storage_paths import private_storage_path
    importer,store,root,native,journal=legacy_source(tmp_path,partial=fault=='partial_tail')
    try:
        if fault in ('payload_escape','foreign_project'):
            rows=[json.loads(line) for line in journal.path.read_text().splitlines()]
            if fault=='foreign_project':rows[0]['payload']['cwd']=str(tmp_path)
            else:
                rows[-1].pop('payload')
                rows[-1]['payload_ref']={'path':'../outside.json','sha256':'0'*64}
            journal.path.write_text(''.join(json.dumps(row)+'\n' for row in rows),encoding='utf-8')
            original=journal.path.read_bytes()
            with pytest.raises(ContractError):importer.prepare(root,native.directory)
            assert importer.list()==[] and journal.path.read_bytes()==original
        else:
            original=journal.path.read_bytes();preview=importer.prepare(root,native.directory)
            if fault=='partial_tail':
                assert preview['entries'][0]['state']=='partial_tail'
                result=importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
                assert importer.inspect(result['imported_ids'][0])['journal_state']=='partial_tail'
            else:
                target=private_storage_path(store.data_dir)/preview['backup_key']/preview['entries'][0]['source_key']/journal.path.name
                target.write_bytes(b'tampered backup')
                with pytest.raises(ContractError) as rejected:
                    importer.import_confirmed(root,native.directory,confirmation_sha256=preview['sha256'])
                assert rejected.value.kind=='MANIFEST_MISMATCH' and importer.list()==[]
            assert journal.path.read_bytes()==original and not native.index_path.exists()
    finally:store.close()


def test_history_reader_never_initializes_or_migrates_storage(tmp_path):
    import sqlite3
    from forge.application.legacy_import import LegacyImporter
    from forge.protocol import ContractError

    directory = tmp_path / 'archive'
    reader = LegacyImporter(profile_id='history', data_dir=directory)
    assert reader.list() == [] and not directory.exists()
    directory.mkdir()
    path = directory / 'engine.sqlite3'
    db = sqlite3.connect(path)
    try:
        db.execute('CREATE TABLE historical_sample(value TEXT)')
        db.execute('PRAGMA user_version=1')
        db.commit()
    finally:
        db.close()
    original = path.read_bytes()
    with pytest.raises(ContractError) as error:
        reader.list()
    assert error.value.kind == 'INCOMPATIBLE_PROTOCOL'
    assert list(directory.iterdir()) == [path] and path.read_bytes() == original


def test_offline_history_verifies_before_opening_writer_and_never_reconciles_other_work(tmp_path):
    import sqlite3
    from forge.application.legacy_import import LegacyImporter
    from forge.engine.persistence import Store
    from forge.protocol import ContractError

    _, store, project, native, journal = legacy_source(tmp_path)
    store.close()
    data = tmp_path / 'target'
    tool = LegacyImporter(profile_id='user', data_dir=data)
    original = journal.path.read_bytes()
    plan = tool.prepare(project, native.directory)
    db = data / 'engine.sqlite3'
    assert not db.exists()
    with pytest.raises(ContractError, match='not confirmed'):
        tool.import_confirmed(project, native.directory, confirmation_sha256='0' * 64)
    assert not db.exists()
    with Store(data) as active:
        active.connection.execute("INSERT INTO work_items(id,kind,business_id,state,owner_epoch) "
                                  "VALUES('held','turn','old-turn','running','old-owner')")
        assert tool.list() == []
    result = tool.import_confirmed(project, native.directory, confirmation_sha256=plan['sha256'])
    key, = result['imported_ids']
    raw = db.read_bytes()
    before = {p.name for p in data.iterdir()}
    assert tool.inspect(key)['origin'] == 'imported_unverified'
    assert tool.list()[0]['id'] == key
    assert LegacyImporter(profile_id='other', data_dir=data).list() == []
    assert db.read_bytes() == raw
    assert {p.name for p in data.iterdir()} == before
    connection = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
    try:
        assert connection.execute("SELECT state FROM work_items WHERE id='held'").fetchone() == ('running',)
    finally:
        connection.close()
    backup = data / plan['backup_key'] / 'manifest.json'
    backup.unlink()
    with pytest.raises((ContractError, OSError)):
        tool.import_confirmed(project, native.directory, confirmation_sha256=plan['sha256'])
    assert not backup.exists() and journal.path.read_bytes() == original


def test_failed_history_projection_rolls_back_workspace_and_retries_once(tmp_path, monkeypatch):
    from forge.application.legacy_import import LegacyImporter

    importer, store, project, native, journal = legacy_source(tmp_path)
    original = journal.path.read_bytes()
    try:
        plan = importer.prepare(project, native.directory)
        observer = LegacyImporter(data_dir=store.data_dir, profile_id=importer.profile_id)
        original_insert = store._insert_event

        def interrupt(*args, **kwargs):
            original_insert(*args, **kwargs)
            assert observer.list() == []
            raise OSError('simulated interruption')

        with monkeypatch.context() as patch:
            patch.setattr(store, '_insert_event', interrupt)
            with pytest.raises(OSError, match='simulated interruption'):
                importer.import_confirmed(project, native.directory, confirmation_sha256=plan['sha256'])
        for table in ('workspaces', 'legacy_imports', 'events', 'event_provenance'):
            assert store.connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
        result = importer.import_confirmed(project, native.directory, confirmation_sha256=plan['sha256'])
        assert observer.inspect(result['imported_ids'][0])['readonly']
        assert len(observer.list()) == 1
        assert journal.path.read_bytes() == original
    finally:
        store.close()


def test_history_reader_is_independent_of_online_engine_and_does_not_parse_rpc_catalog(tmp_path):
    importer, store, project, native, _ = legacy_source(tmp_path)
    try:
        preview = importer.prepare(project, native.directory)
        key, = importer.import_confirmed(project, native.directory, confirmation_sha256=preview['sha256'])['imported_ids']
        data = store.data_dir
    finally:
        store.close()
    source = """
import sys
from pathlib import Path
class BlockEngine:
    def find_spec(self, fullname, *args):
        if fullname in {'forge.engine', 'forge.protocol', 'forge.application.services'}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, BlockEngine())
from forge.application.legacy_import import LegacyImporter
reader = LegacyImporter(data_dir=Path(sys.argv[1]), profile_id='compatibility-profile')
assert reader.list()[0]['id'] == sys.argv[2]
assert reader.inspect(sys.argv[2])['readonly']
"""
    subprocess.run([sys.executable, '-IB', '-c', source, str(data), key], cwd=tmp_path, check=True, timeout=30)


def test_invalid_confirmation_and_damaged_backup_never_construct_a_writer(tmp_path, monkeypatch):
    from forge.application.legacy_import import LegacyImporter
    from forge.protocol import ContractError
    _, store, project, native, journal = legacy_source(tmp_path)
    store.close()
    directory = tmp_path / 'history-only'
    importer = LegacyImporter(data_dir=directory, profile_id='test-preview')
    monkeypatch.setattr('forge.engine.persistence.Store', lambda *a, **k: pytest.fail('writer opened'))
    original = journal.path.read_bytes()
    plan = importer.prepare(project, native.directory)
    with pytest.raises(ContractError) as wrong:
        importer.import_confirmed(project, native.directory, confirmation_sha256='0' * 64)
    assert wrong.value.kind == 'STALE_REVISION'
    backup = importer.backup_root.parent / plan['backup_key'] / plan['entries'][0]['source_key'] / journal.path.name
    backup.write_bytes(b'incomplete')
    with pytest.raises(ContractError) as damaged:
        importer.import_confirmed(project, native.directory, confirmation_sha256=plan['sha256'])
    assert damaged.value.kind == 'MANIFEST_MISMATCH'
    assert not (directory / 'engine.sqlite3').exists()
    assert journal.path.read_bytes() == original
