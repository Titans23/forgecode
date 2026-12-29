"""F00 uses real subprocesses and an isolated repository, without model calls."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys


SCRIPT = Path(__file__).resolve().parents[3] / 'scripts' / 'impl.py'


def load_impl():
    spec = importlib.util.spec_from_file_location('forge_impl', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audit_discovers_root_from_another_cwd_and_preserves_user_files(tmp_path):
    # Use a real checkout: other suite runners may append evidence to the shared
    # repository while this audit is running. Its user's Git/content state must
    # remain unchanged, including staged, unstaged and untracked modifications.
    repository=tmp_path/'repository'
    # Share read-only Git objects; the fixture still owns its index and worktree.
    subprocess.run(['git','-c','core.longpaths=true','clone','--quiet','--local','--shared',str(SCRIPT.parent.parent),str(repository)],check=True)
    tracked=repository/'README.md';tracked.write_bytes(b'controlled staged user edit\r\n')
    subprocess.run(['git','add','README.md'],cwd=repository,check=True)
    tracked.write_bytes(tracked.read_bytes()+b'controlled unstaged user edit\r\n')
    untracked=repository/'user.bin';untracked.write_bytes(b'\x00\xffcontrolled untracked content\r\n')
    original={p:p.read_bytes() for p in (tracked,untracked)}
    before = subprocess.check_output(['git', 'status', '--porcelain=v1', '-z'], cwd=repository)
    assert b'MM README.md\x00' in before and b'?? user.bin\x00' in before
    result = subprocess.run([sys.executable, str(repository/'scripts/impl.py'), 'audit'], cwd=tmp_path,
                            capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
    audit = json.loads(result.stdout)
    assert Path(audit['repository_root']) == repository
    assert len(audit['git_commit']) == 40
    assert audit['code_map']['conversation_host']['path'] == 'forge/runtime/agent_loop.py'
    assert audit['code_map']['conversation']['path'] == 'forge_core/runtime/agent_loop.py'
    assert audit['code_map']['conversation']['symbols']['Conversation.stream']['signature'].startswith('async def stream(')
    after = subprocess.check_output(['git', 'status', '--porcelain=v1', '-z'], cwd=repository)
    assert after == before
    assert all(p.read_bytes()==content for p,content in original.items())


def test_audit_reads_actual_signatures_and_leaves_dirty_file_bytes_unchanged(tmp_path):
    impl = load_impl()
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    source = tmp_path / 'source.py'
    source.write_text('class Example:\n    async def run(self, value: str, *, count=3):\n        return value\n', encoding='utf-8')
    dirty = tmp_path / 'user.bin'
    dirty.write_bytes(b'\x00\xffuser work\r\n')
    original = dirty.read_bytes()
    mapping = impl.symbol_map(tmp_path, {'example': ('source.py', ['Example.run'])})
    assert mapping['example']['symbols']['Example.run']['signature'] == 'async def run(self, value: str, *, count=3)'
    assert dirty.read_bytes() == original


def test_audit_rejects_an_installed_core_with_a_different_version(tmp_path, monkeypatch):
    from types import SimpleNamespace
    impl = load_impl()
    lock = SCRIPT.parent.parent / 'core-artifact.lock'
    (tmp_path / lock.name).write_bytes(lock.read_bytes())
    monkeypatch.setattr(impl, 'distribution', lambda name: SimpleNamespace(version='0.0.0'))
    import pytest
    with pytest.raises(ValueError, match='version differs'):
        impl.symbol_map(tmp_path, {'conversation': impl.SYMBOLS['conversation']})


def test_missing_node_is_blocked_without_a_fabricated_version(monkeypatch):
    impl = load_impl()
    monkeypatch.setattr(impl.shutil, 'which', lambda name: None)
    result = impl.probe_tool('node')
    assert result['status'] == 'blocked'
    assert result['version'] is None
    assert 'not found' in result['reason']


def test_network_failure_is_blocked(monkeypatch):
    impl = load_impl()
    def unavailable(*args, **kwargs):
        raise OSError('offline')
    monkeypatch.setattr(impl.urllib.request, 'urlopen', unavailable)
    result = impl.probe_network()
    assert result['status'] == 'blocked'
    assert result['reason'] == 'OSError'


def test_status_reports_only_dependency_ready_tasks():
    impl = load_impl()
    report = impl.task_status(
        {'tasks': [{'id': 'F00', 'depends_on': []}, {'id': 'F01', 'depends_on': ['F00']},
                   {'id': 'F02', 'depends_on': ['F01']}]},
        {'tasks': {'F00': {'implementation_status': 'implemented'},
                   'F01': {'implementation_status': 'todo'}, 'F02': {'implementation_status': 'todo'}}})
    assert report['ready_tasks'] == ['F01']
    assert report['waiting_tasks'] == {'F02': ['F01']}


def test_empty_or_skipped_required_tests_cannot_report_pass(tmp_path):
    impl = load_impl()
    report = tmp_path / 'junit.xml'
    report.write_text('<testsuites><testsuite tests="0"/></testsuites>')
    assert impl.pytest_outcome(0, report)[0] == 'fail'
    report.write_text('<testsuites><testsuite><testcase><skipped/></testcase></testsuite></testsuites>')
    assert impl.pytest_outcome(0, report)[0] == 'blocked'


def test_invalid_command_has_specified_usage_exit_code(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), 'unknown'], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == 3
    assert json.loads(result.stderr)['status'] == 'invalid_configuration'


def test_verify_keeps_real_reports_local_and_gate_can_read_them(tmp_path, monkeypatch):
    from scripts.evidence_gate import check_evidence, load_evidence
    impl = load_impl()
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    monkeypatch.setattr(impl, 'DOCS', tmp_path / 'docs/implementation')
    monkeypatch.setitem(impl.SUITES, 'unit', ['tests/test_example.py'])
    (tmp_path / 'tests').mkdir()
    sample = tmp_path / 'tests/test_example.py'
    sample.write_text("def test_actual(tmp_path): (tmp_path / 'trace.txt').write_text('fixture')\n")
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/build_bridge.py').write_text('# No bridge needed by this isolated report-storage fixture.\n')
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True)
    subprocess.run(['git', '-c', 'user.name=Report test', '-c', 'user.email=report@example.invalid',
                    'commit', '-qm', 'fixture'], cwd=tmp_path, check=True)

    neighbor = tmp_path / '.local/implementation/prior/tmp/note.txt'
    neighbor.parent.mkdir(parents=True)
    neighbor.write_text('unrelated')
    for _ in range(2):
        record = impl.verify('unit')
        assert record['status'] == 'pass'
        assert record['seconds']['execute'] > 0
        assert all(value >= 0 for value in record['seconds'].values())
        assert not (tmp_path / record['report_ref']).parent.joinpath('tmp').exists()
        assert (tmp_path / record['stdout_ref']).is_file()
        assert (tmp_path / record['stderr_ref']).is_file()
    sample.write_text("def test_actual(tmp_path):\n    (tmp_path / 'trace.txt').write_text('failure')\n    assert False\n")
    failure = impl.verify('unit')
    assert failure['status'] == 'fail'
    failed_dir = (tmp_path / failure['report_ref']).parent
    assert any(p.read_text() == 'failure' for p in (failed_dir / 'tmp').rglob('trace.txt'))
    assert check_evidence(tmp_path, failure)['status'] == 'fail'
    assert neighbor.read_text() == 'unrelated'
    saved = load_evidence(tmp_path, record['evidence_id'])
    assert saved == record
    assert check_evidence(tmp_path, saved)['counts']['collected'] == 1
    assert not (tmp_path / 'docs').exists()
    (tmp_path / record['report_ref']).write_text('<testsuites/>')
    import pytest
    with pytest.raises(ValueError, match='hash changed'):
        check_evidence(tmp_path, saved)


def test_cleanup_handles_long_checkpoint_paths_and_readonly_git_objects(tmp_path, monkeypatch):
    import os
    import stat
    from forge.storage_paths import private_storage_path
    impl = load_impl()
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    output = tmp_path / '.local/implementation/test-run'
    owned = output / 'tmp'
    owned.mkdir(parents=True)
    original = owned.lstat()
    blob = private_storage_path(owned / ('a' * 90) / ('b' * 90) / ('c' * 90) / 'blob')
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b'checkpoint')
    if os.name == 'nt':
        blob.chmod(stat.S_IREAD)
    try:
        impl._remove_passed_workspace(output, original)
        assert not owned.exists()
    finally:
        if blob.exists():
            blob.chmod(stat.S_IREAD | stat.S_IWRITE)
            blob.unlink()


def test_cleanup_refuses_replaced_or_unrelated_workspace(tmp_path, monkeypatch):
    import pytest
    impl = load_impl()
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    output = tmp_path / '.local/implementation/test-run'
    owned = output / 'tmp'
    owned.mkdir(parents=True)
    original = owned.lstat()
    owned.rename(output / 'original')
    owned.mkdir()
    (owned / 'note').write_text('preserve')
    with pytest.raises(ValueError, match='redirected or replaced'):
        impl._remove_passed_workspace(output, original)
    assert (owned / 'note').read_text() == 'preserve'
    outside = tmp_path / 'unrelated/tmp'
    outside.mkdir(parents=True)
    with pytest.raises(ValueError, match='redirected or replaced'):
        impl._remove_passed_workspace(outside.parent, outside.lstat())
    assert outside.is_dir()


def test_explicit_audit_output_does_not_create_documentation(tmp_path, monkeypatch):
    impl = load_impl()
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    # Keep the actual task registry for argument parsing; only redirect outputs.
    monkeypatch.setattr(impl, 'audit', lambda: {'code_map': {'fixture': 'signature'}})
    assert impl.main(['audit', '--write']) == 0
    assert json.loads((tmp_path / '.local/implementation/audit/code-map.json').read_text()) == {'fixture': 'signature'}
    assert not (tmp_path / 'docs').exists()
