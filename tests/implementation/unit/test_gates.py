"""Real report files exercise gate decisions; no simulated native acceptance."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import pytest
from scripts.acceptance_audit import CASES, PROOFS
from tests.implementation.unit.test_impl_audit import load_impl


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def test_changed_experiment_budget_invalidates_source_evidence_but_private_notes_do_not(tmp_path):
    from scripts.evidence_gate import source_fingerprint
    root=tmp_path/'owned-repository'
    subprocess.run(['git','init','--quiet',str(root)],check=True,capture_output=True)
    configuration=root/'experiments/delivery-repair.json'
    write(configuration,{'budget':{'max_model_requests_per_attempt':40}})
    before=source_fingerprint(root)
    write(root/'.local/diagnostic.json',{'note':'private observation'})
    assert source_fingerprint(root)==before
    write(configuration,{'budget':{'max_model_requests_per_attempt':41}})
    assert source_fingerprint(root)!=before


@pytest.mark.parametrize('relative', ['core-artifact.lock', 'setup.py', 'packaging/npm/bin/forge.mjs', 'packaging/npm/lib/tools.json', 'scripts/package_cli.py'])
def test_changed_npm_installer_invalidates_source_evidence(tmp_path, relative):
    from scripts.evidence_gate import source_fingerprint
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True, capture_output=True)
    script = tmp_path / relative
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text('first version\n', encoding='utf-8')
    before = source_fingerprint(tmp_path)
    script.write_text('changed version\n', encoding='utf-8')
    assert source_fingerprint(tmp_path) != before


def gate_repo(tmp_path, monkeypatch, *, xml='<testcase classname="tests.test_api" name="test_actual"/>', declared='pass', exit_code=0, with_lock=True):
    impl = load_impl()
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    monkeypatch.setattr(impl, 'DOCS', tmp_path/'docs/implementation')
    report = tmp_path/'.local/implementation/first/junit.xml'
    report.parent.mkdir(parents=True)
    report.write_text('<testsuites><testsuite>'+xml+'</testsuite></testsuites>')
    record = {'schema_version':'forge.implementation.evidence.v1','evidence_id':'first','task_id':'F00',
        'suite':'unit','case_ids':['T-API'],'git_commit':'a'*40,'dirty_hash':'b'*64,
        'platform':sys.platform,'os_build':'Windows-10-10.0.19045-SP0','start':'2026-10-07T00:00:00+00:00',
        'end':'2026-10-07T00:01:00+00:00','command':['python','-m','pytest'],'exit_code':exit_code,
        'report_ref':report.relative_to(tmp_path).as_posix(),'report_hash':sha256(report.read_bytes()).hexdigest(),
        'status':declared,'tests':{'collected':1,'skipped':0,'failures':0,'errors':0}}
    progress = {'current_task': 'F00', 'tasks': {'F00': {
        'title': 'Fixture', 'implementation_status': 'implemented', 'depends_on': [], 'chapters': [0],
        'verification_suites': ['unit'], 'evidence_ids': ['first'], 'blocked_reasons': []}}}
    write(impl.DOCS/'progress.json', progress)
    (impl.DOCS / 'architecture.md').write_text('## 0. Fixture\n')
    for refs, _ in CASES.values():
        for ref in refs:
            path = tmp_path / ref
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('def test_actual(): pass\n')
    proofs = {'T-API': {'portable': ['first']}}
    write(tmp_path / PROOFS, proofs)
    if with_lock:
        write(tmp_path/'release-lock.json', {'resolution_status':'resolved','security':{'status':'pass'}})
    write(tmp_path/'release-manifest.json', {'channel':'production','project_license_status':'present','signature':{'status':'verified'}})
    subprocess.run(['git', 'init', '--quiet', str(tmp_path)], check=True, capture_output=True)
    record['source_inventory_hash'] = impl.source_fingerprint(tmp_path)
    write(impl.ROOT/'.local/implementation/evidence/first.json', record)
    return impl, record, progress, proofs


def test_declared_pass_cannot_hide_zero_actual_tests(tmp_path, monkeypatch):
    impl, *_ = gate_repo(tmp_path, monkeypatch, xml='')
    assert impl.gate('implementation')['status']=='fail'


@pytest.mark.parametrize('xml', ['<testcase><skipped/></testcase>', '<testcase><failure/></testcase>', '<testcase><error/></testcase>'])
def test_declared_pass_cannot_hide_required_skip_or_failure(tmp_path, monkeypatch, xml):
    impl, *_ = gate_repo(tmp_path, monkeypatch, xml=xml)
    assert impl.gate('implementation')['status']!='pass'


def test_missing_supported_windows_machine_blocks_release(tmp_path, monkeypatch):
    impl, record, progress, proofs = gate_repo(tmp_path, monkeypatch)
    blocked = impl.gate('release')['blocked_dependencies']
    assert any(reason.startswith('T-FILE-POLICY/windows:') for reason in blocked)
    assert not any(reason.startswith('T-API/portable:') for reason in blocked)
    proofs['T-FILE-POLICY'] = {'windows': ['first']}
    record['case_ids'].append('T-FILE-POLICY')
    write(tmp_path / PROOFS, proofs)
    write(tmp_path / '.local/implementation/evidence/first.json', record)
    assert any('Development evidence' in reason for reason in impl.gate('release')['blocked_dependencies'])


def test_missing_release_metadata_blocks_without_crashing(tmp_path, monkeypatch):
    impl, *_ = gate_repo(tmp_path, monkeypatch, with_lock=False)
    result = impl.gate('release')
    assert result['status'] == 'blocked'
    assert not result['errors']
    assert 'Dependency resolution/security remains blocked' in result['blocked_dependencies']


def test_registered_task_evidence_must_cover_its_own_suites(tmp_path, monkeypatch):
    impl, record, progress, _ = gate_repo(tmp_path, monkeypatch)
    progress['tasks']['F00']['verification_suites'] = ['unit', 'quality']
    write(impl.DOCS / 'progress.json', progress)
    status = impl.gate('implementation')
    assert status['status'] == 'blocked' and 'F00: missing quality evidence' in status['blocked_dependencies']
    progress['tasks']['F00']['verification_suites'] = ['unit']
    write(impl.DOCS / 'progress.json', progress)
    assert impl.gate('implementation')['status'] == 'pass'
    (tmp_path / 'tests/test_api.py').write_text('def test_different(): pass\n')
    assert impl.gate('implementation')['status'] == 'fail'
    assert 'T-API/portable: Evidence belongs to another source' in impl.gate('release')['blocked_dependencies']


def test_changed_report_cannot_attest_to_pass(tmp_path, monkeypatch):
    impl, record, *_ = gate_repo(tmp_path, monkeypatch)
    (tmp_path/record['report_ref']).write_text('<testsuites/>')
    assert impl.gate('implementation')['status']=='fail'


def test_missing_report_cannot_attest_to_pass(tmp_path, monkeypatch):
    impl, record, *_ = gate_repo(tmp_path, monkeypatch)
    (tmp_path/record['report_ref']).unlink()
    assert impl.gate('implementation')['status']=='fail'


def test_latest_success_supersedes_historical_failure_without_erasing_it(tmp_path, monkeypatch):
    impl, old, progress, _ = gate_repo(tmp_path, monkeypatch, xml='<testcase><failure/></testcase>', declared='fail', exit_code=1)
    report=tmp_path/'.local/implementation/second/junit.xml';report.parent.mkdir()
    report.write_text('<testsuites><testsuite><testcase name="actual"/></testsuite></testsuites>')
    new={**old,'evidence_id':'second','start':'2026-10-07T00:02:00+00:00','end':'2026-10-07T00:03:00+00:00',
        'exit_code':0,'status':'pass','report_ref':report.relative_to(tmp_path).as_posix(),'report_hash':sha256(report.read_bytes()).hexdigest()}
    write(impl.ROOT/'.local/implementation/evidence/second.json',new)
    progress['tasks']['F00'].update(evidence_ids=['first','second'],verification={'unit':'pass'})
    write(impl.DOCS/'progress.json',progress)
    assert impl.gate('implementation')['status']=='pass'
    assert (impl.ROOT/'.local/implementation/evidence/first.json').is_file()


def test_latest_failure_is_never_replaced_by_older_success(tmp_path, monkeypatch):
    impl, old, progress, _=gate_repo(tmp_path,monkeypatch)
    new={**old,'evidence_id':'second','start':'2026-10-07T00:02:00+00:00','status':'fail','exit_code':1}
    write(impl.ROOT/'.local/implementation/evidence/second.json',new)
    progress['tasks']['F00']['evidence_ids'].append('second');write(impl.DOCS/'progress.json',progress)
    assert impl.gate('implementation')['status']=='fail'


def test_junit_counts_are_recomputed_not_trusted(tmp_path,monkeypatch):
    impl,record,*_=gate_repo(tmp_path,monkeypatch)
    record['tests']['collected']=2000
    write(impl.ROOT/'.local/implementation/evidence/first.json',record)
    assert impl.gate('implementation')['status']=='fail'


def test_registered_suite_rejects_wrong_report_format(tmp_path,monkeypatch):
    impl,record,*_=gate_repo(tmp_path,monkeypatch)
    record['suite']='quality';write(impl.ROOT/'.local/implementation/evidence/first.json',record)
    assert impl.gate('implementation')['status']=='fail'


def test_terminal_native_verifier_uses_junit_without_claiming_release_acceptance(tmp_path, monkeypatch):
    from scripts.evidence_gate import check_evidence
    impl, record, *_ = gate_repo(tmp_path, monkeypatch)
    record['suite'] = 'terminal-native'
    result = check_evidence(tmp_path, record)
    assert result['status'] == 'pass'
    assert result['counts']['collected'] == 1
    assert result.get('eligible_for_native_pass') is not True


def test_owned_report_path_cannot_escape_repository(tmp_path,monkeypatch):
    impl,record,*_=gate_repo(tmp_path,monkeypatch)
    record['report_ref']='../outside.xml';write(impl.ROOT/'.local/implementation/evidence/first.json',record)
    assert impl.gate('implementation')['status']=='fail'


def test_json_native_declaration_needs_actual_eligible_checks(tmp_path,monkeypatch):
    impl,record,*_=gate_repo(tmp_path,monkeypatch)
    report=tmp_path/'.local/implementation/first/native.json'
    write(report,{'status':'pass','checks':[{'status':'pass'}],'eligible_for_native_pass':False})
    record.update(suite='sandbox-windows',report_ref=report.relative_to(tmp_path).as_posix(),report_hash=sha256(report.read_bytes()).hexdigest())
    write(impl.ROOT/'.local/implementation/evidence/first.json',record)
    assert impl.gate('implementation')['status']=='fail'


def test_unknown_json_verdict_cannot_establish_pass(tmp_path,monkeypatch):
    impl,record,*_=gate_repo(tmp_path,monkeypatch)
    report=tmp_path/'.local/implementation/first/quality.json'
    write(report,{'status':'unknown','checks':[{'status':'pass'}]})
    record.update(suite='quality',status='unknown',report_ref=report.relative_to(tmp_path).as_posix(),report_hash=sha256(report.read_bytes()).hexdigest())
    write(impl.ROOT/'.local/implementation/evidence/first.json',record)
    assert impl.gate('implementation')['status']=='fail'
