"""Synthetic workflow/report documents test control decisions, never native claims."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import pytest
import yaml
from scripts.quality import check_workflow, scan_secrets
from scripts.feedback import check_dependency_graph, read_progress
from scripts.ci_run import trusted_package_dispatch
from scripts.evidence_gate import source_fingerprint, evaluate_gate
from tests.implementation.unit.test_gates import gate_repo, write

ROOT=Path(__file__).resolve().parents[3]
PIN='11d5960a326750d5838078e36cf38b85af677262'


def workflow_file(tmp_path, *, events=None, native=False, protected=False, pinned=True):
    job={'runs-on':['self-hosted','forgecode-windows10-x64'] if native else 'ubuntu-22.04',
        'steps':[{'uses':'actions/checkout@'+(PIN if pinned else 'v4'),'with':{'persist-credentials':False}}]}
    if protected:job.update(environment='forgecode-native-acceptance',**{'if':"github.event_name == 'workflow_dispatch' && github.repository == 'Titans23/forgecode' && github.ref == 'refs/heads/main'"})
    path=tmp_path/'workflow.yml';path.write_text(yaml.safe_dump({'on':events or {'pull_request':{}},'permissions':{'contents':'read'},'jobs':{'check':job}}),encoding='utf-8')
    return path


def test_task_dependency_cycle_and_unknown_dependency_are_rejected():
    with pytest.raises(ValueError, match='cycle'):
        check_dependency_graph({'a': {'depends_on': ['b']}, 'b': {'depends_on': ['a']}})
    with pytest.raises(ValueError, match='Unknown'):
        check_dependency_graph({'a': {'depends_on': ['missing']}})
    check_dependency_graph({'a': {'depends_on': []}, 'b': {'depends_on': ['a']}})


@pytest.mark.parametrize('invalid', ['duplicate', 'current_task', 'chapters', 'verification_suites'])
def test_progress_rejects_invalid_task_definitions(tmp_path, invalid):
    progress = read_progress(ROOT)
    docs = tmp_path / 'docs/implementation'
    docs.mkdir(parents=True)
    (docs / 'architecture.md').write_bytes((ROOT / 'docs/implementation/architecture.md').read_bytes())
    if invalid == 'current_task':
        progress['current_task'] = 'missing'
    elif invalid in ('chapters', 'verification_suites'):
        progress['tasks']['F00'][invalid] = [99] if invalid == 'chapters' else []
    data = json.dumps(progress)
    if invalid == 'duplicate':
        data = data.replace('"F00":', '"F00": {}, "F00":', 1)
    (docs / 'progress.json').write_text(data, encoding='utf-8')
    with pytest.raises(ValueError):
        read_progress(tmp_path)


@pytest.mark.parametrize('events',[{'pull_request':{}},{'pull_request_target':{}},{'workflow_run':{}}])
def test_untrusted_pr_cannot_use_native_or_secret_runner(tmp_path,events):
    with pytest.raises(ValueError):check_workflow(workflow_file(tmp_path,events=events,native=True,protected=True))


def test_only_protected_manual_native_workflow_is_accepted(tmp_path):
    check_workflow(workflow_file(tmp_path,events={'workflow_dispatch':{}},native=True,protected=True))
    with pytest.raises(ValueError,match='protected'):check_workflow(workflow_file(tmp_path,events={'workflow_dispatch':{}},native=True))


def test_floating_action_pin_is_rejected(tmp_path):
    with pytest.raises(ValueError,match='commit SHA'):check_workflow(workflow_file(tmp_path,pinned=False))


def test_repository_workflows_have_no_pr_secret_paths():
    from fnmatch import fnmatch
    workflows=list((ROOT/'.github/workflows').glob('*.yml'))
    assert len(workflows)>=2
    for path in workflows:check_workflow(path)
    portable=yaml.load((ROOT/'.github/workflows/portable.yml').read_text(),Loader=yaml.BaseLoader)
    full = yaml.load((ROOT/'.github/workflows/full-regression.yml').read_text(), Loader=yaml.BaseLoader)
    assert set(full['on']) == {'workflow_call'}
    assert portable['jobs']['regression']['uses'] == './.github/workflows/full-regression.yml'
    assert set(full['jobs']['portable']['strategy']['matrix']['os']) == {'ubuntu-22.04','ubuntu-24.04','windows-2025'}
    assert full['jobs']['portable']['strategy']['matrix']['shard'] == ['1', '2', '3']
    assert full['jobs']['aggregate']['needs'] == 'portable'
    assert '--aggregate 3' in json.dumps(full['jobs']['aggregate'])
    assert 'build_bridge.py' not in json.dumps(portable['jobs']['fast'])
    release = yaml.load((ROOT/'.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    assert set(release['on']) == {'workflow_dispatch'}
    assert 'npm publish' not in json.dumps(release) and 'uv publish' not in json.dumps(release)
    rehearsal = [step.get('run', '') for step in release['jobs']['rehearsal']['steps']]
    stage, = [i for i, step in enumerate(rehearsal) if 'pip download' in step]
    install, = [i for i, step in enumerate(rehearsal) if 'scripts/check_core_release.py' in step]
    assert stage < install and '--require-hashes' in rehearsal[stage]
    assert '--no-emit-package forge-core' in rehearsal[stage] and '--deps' in rehearsal[install]
    assert set(portable['jobs']['result']['needs']) == set(portable['jobs']) - {'result'}
    assert 'secrets.' not in (ROOT/'.github/workflows/portable.yml').read_text()
    assert any('impl.py verify --suite security' in s.get('run','') for s in portable['jobs']['dependency-security']['steps'])
    assert 'build_bridge.py' not in json.dumps(portable['jobs']['dependency-security'])
    for path in workflows:
        workflow=yaml.load(path.read_text(),Loader=yaml.BaseLoader)
        for job in workflow['jobs'].values():
            if 'uses' in job:
                assert job['uses'] == './.github/workflows/full-regression.yml'
                assert (ROOT / job['uses']) in workflows
                continue
            for step in job['steps']:
                if not step.get('uses','').startswith('actions/upload-artifact@'):
                    continue
                options=step['with'];patterns=options['path'].splitlines()
                assert options['include-hidden-files']=='true'
                assert all(pattern.startswith('.local/') for pattern in patterns)
                if path.name == 'pi-comparison.yml':
                    assert patterns == ['.local/ci/pi-comparison/comparison.json']
                else:
                    assert any(fnmatch('.local/implementation/evidence/run.json',pattern) for pattern in patterns)
                if options['name'].startswith(('portable-', 'native-')):
                    assert any(fnmatch('.local/implementation/run/junit.xml',pattern) for pattern in patterns)


def test_ci_packaging_guard_rejects_fork_pr_even_with_valid_labels():
    trusted={'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REPOSITORY':'Titans23/forgecode','GITHUB_REF':'refs/heads/main'}
    assert trusted_package_dispatch(trusted)
    for field,value in [('GITHUB_EVENT_NAME','pull_request'),('GITHUB_REPOSITORY','fork/forgecode'),('GITHUB_REF','refs/pull/1/merge')]:
        assert not trusted_package_dispatch({**trusted,field:value})


def test_secret_scanner_returns_only_location_without_secret_bytes(tmp_path):
    secret='sk-'+'A'*52
    path=tmp_path/'source.py';path.write_text("key = '"+secret+"'\n")
    findings=scan_secrets(path)
    assert len(findings)==1 and findings[0]['line']==1
    assert secret not in json.dumps(findings)


def fresh_records(tmp_path,monkeypatch):
    impl,original,_,_=gate_repo(tmp_path,monkeypatch)
    subprocess.run(['git','init','-q',str(tmp_path)],check=True)
    subprocess.run(['git','add','tests/test_example.py'],cwd=tmp_path,check=True)
    subprocess.run(['git','-c','user.name=Gate test','-c','user.email=gate@example.invalid','commit','-qm','fixture'],cwd=tmp_path,check=True)
    head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=tmp_path,text=True).strip()
    fingerprint=source_fingerprint(tmp_path);ids=[]
    for suite in ('contracts','quality','unit','portable'):
        identity='fresh-'+suite
        record={**original,'evidence_id':identity,'suite':suite,'platform':sys.platform,'git_commit':head,'source_inventory_hash':fingerprint}
        if suite in ('contracts','quality'):
            report=tmp_path/'.local/implementation'/identity/'packaging.json'
            write(report,{'status':'pass','checks':[{'name':'synthetic verdict fixture','status':'pass'}]})
            record.update(report_ref=report.relative_to(tmp_path).as_posix(),report_hash=sha256(report.read_bytes()).hexdigest())
        write(impl.ROOT/('.local/implementation/evidence/'+identity+'.json'),record);ids.append(identity)
    return ids


def test_ci_requires_fresh_full_suite_ids_not_historical_checkout(tmp_path,monkeypatch):
    ids=fresh_records(tmp_path,monkeypatch)
    assert evaluate_gate(tmp_path,'ci',ids)['status']=='pass'
    assert evaluate_gate(tmp_path,'ci',ids + ids[:1])['status']=='fail'
    clone = tmp_path / '.local/implementation/evidence/duplicate.json'
    item = json.loads((clone.parent / (ids[0] + '.json')).read_bytes())
    write(clone, {**item, 'evidence_id': 'duplicate'})
    assert evaluate_gate(tmp_path, 'ci', ids + ['duplicate'])['status'] == 'fail'
    write(clone, {**item, 'evidence_id': 'duplicate', 'git_commit': '0' * 40})
    assert evaluate_gate(tmp_path, 'ci', ['duplicate', *ids[1:]])['status'] == 'fail'
    assert evaluate_gate(tmp_path,'ci',ids[:-1])['status']=='fail'
    assert evaluate_gate(tmp_path,'ci')['status']=='fail'


def test_ci_rejects_changed_source_and_another_platform(tmp_path,monkeypatch):
    ids=fresh_records(tmp_path,monkeypatch)
    source=tmp_path/'tests/test_example.py';before=source.read_bytes();source.write_text('def test_changed(): pass\n')
    assert evaluate_gate(tmp_path,'ci',ids)['status']=='fail'
    source.write_bytes(before)
    path=tmp_path/'.local/implementation/evidence'/(''+ids[0]+'.json')
    record=json.loads(path.read_bytes());record['platform']='darwin';write(path,record)
    assert evaluate_gate(tmp_path,'ci',ids)['status']=='fail'

def test_prepared_batch_builds_contracts_once_for_all_suites(monkeypatch, tmp_path):
    from scripts import ci_run
    seen = []
    monkeypatch.setattr(ci_run, 'ROOT', tmp_path)
    monkeypatch.setattr(ci_run, 'source_fingerprint', lambda root: 'source')
    monkeypatch.setattr(ci_run, 'verify', lambda suite, *a, **kw: (
        seen.append((suite, kw['prepared_source_hash'])) or {'status': 'pass', 'evidence_id': suite}))
    monkeypatch.setattr(ci_run, 'gate', lambda *a: {'status': 'pass'})
    monkeypatch.setattr(ci_run.subprocess, 'run', lambda argv, **kw: seen.append(argv[2:]))
    monkeypatch.setattr(sys, 'argv', ['ci_run.py'])
    assert ci_run.main() == 0
    assert seen == [['build', '--workspace', '@forgecode/contracts'], ('contracts', 'source'), ('quality', 'source'), ('unit', 'source'),
                    ('portable', 'source')]


def test_prepared_batch_refuses_source_changed_after_build(tmp_path,monkeypatch):
    from scripts import impl,ci_checks
    monkeypatch.setattr(impl,'source_fingerprint',lambda root:'current-source')
    monkeypatch.setattr(ci_checks,'source_fingerprint',lambda root:'current-source')
    with pytest.raises(ValueError,match='changed source'):impl.verify('unit',prepared_source_hash='stale-source')
    with pytest.raises(ValueError,match='source changed'):ci_checks.run('quality',tmp_path/'report.json','stale-source')


def test_deleted_source_is_removed_from_fingerprint(tmp_path):
    subprocess.run(['git','init','-q',str(tmp_path)],check=True)
    (tmp_path/'forge').mkdir();source=tmp_path/'forge/unused.py';source.write_text('obsolete = True\n')
    subprocess.run(['git','add','forge/unused.py'],cwd=tmp_path,check=True)
    previous=source_fingerprint(tmp_path)
    source.unlink()
    assert source_fingerprint(tmp_path)!=previous


def test_default_ci_includes_all_portable_feature_test_files():
    from scripts.impl import SUITES
    selected = SUITES['unit'] + SUITES['portable']
    missing = []
    for path in (ROOT / 'tests').rglob('test_*.py'):
        relative = path.relative_to(ROOT).as_posix()
        if '/fixtures/' in relative or '/native/' in relative:
            continue
        if relative.startswith('tests/implementation/') and not any(
                relative.startswith(f'tests/implementation/{group}/') for group in ('unit', 'portable', 'integration')):
            continue  # Implementation harness fixtures are not feature tests.
        if not any(relative == entry or relative.startswith(entry + '/') for entry in selected):
            missing.append(relative)
    assert missing == []


@pytest.mark.parametrize('mode,required', [
    ('docs', set()), ('fast', {'fast'}), ('full', {'regression', 'dependency-security', 'sdk-and-customization'})])
def test_final_result_distinguishes_required_skipped_and_cancelled_jobs(mode, required):
    from scripts.ci_run import conclude
    jobs = {name: {'result': 'success' if name in required else 'skipped'}
            for name in ('fast', 'regression', 'dependency-security', 'sdk-and-customization')}
    jobs['plan'] = {'result': 'success', 'outputs': {'mode': mode}}
    assert conclude(jobs)['scope'] == mode + '-ci'
    for name in required | {'plan'}:
        for status in ('failure', 'skipped', 'cancelled'):
            with pytest.raises(ValueError):
                conclude({**jobs, name: {**jobs[name], 'result': status}})
    if mode == 'full':
        jobs['plan']['outputs']['probe'] = 'true'
        with pytest.raises(ValueError):
            conclude(jobs)
        jobs['fast']['result'] = 'success'
        assert conclude(jobs)['scope'] == 'full-ci'


def test_focused_mode_cannot_narrow_a_full_selection_or_use_the_wrong_checkout(monkeypatch):
    from scripts import ci_run, feedback
    env = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_SHA': '0' * 40}
    with pytest.raises(ValueError, match='No verified'):
        ci_run.fast(ROOT, env)
    monkeypatch.setattr(feedback, 'workflow_plan', lambda *a: {'mode': 'fast'})
    with pytest.raises(ValueError, match='checkout'):
        ci_run.fast(ROOT, env)


def test_shard_cannot_substitute_for_a_complete_local_suite(tmp_path, monkeypatch):
    ids = fresh_records(tmp_path, monkeypatch)
    path = tmp_path / '.local/implementation/evidence/fresh-unit.json'
    write(path, {**json.loads(path.read_bytes()), 'shard': [1, 3]})
    assert evaluate_gate(tmp_path, 'ci', ids)['status'] == 'fail'


def test_pi_comparison_is_manual_and_sdk_checks_remain_in_portable():
    workflows = ROOT / '.github/workflows'
    portable = yaml.load((workflows / 'portable.yml').read_text(), Loader=yaml.BaseLoader)
    sdk = portable['jobs']['sdk-and-customization']
    assert 'check_sdk_install.py' in json.dumps(sdk)
    assert 'benchmark/comparison' not in json.dumps(portable)
    assert 'benchmark.comparison.workflow' not in json.dumps(portable)
    comparison = yaml.load((workflows / 'pi-comparison.yml').read_text(), Loader=yaml.BaseLoader)
    assert set(comparison['on']) == {'workflow_dispatch'}
    steps = comparison['jobs']['compare']['steps']
    assert any(step.get('working-directory') == 'benchmark/comparison'
               and 'npm ci --ignore-scripts' in step.get('run', '') for step in steps)
    assert any('benchmark.comparison.workflow' in step.get('run', '') for step in steps)
    assert any(step.get('uses', '').startswith('actions/upload-artifact@') for step in steps)
    notice = (ROOT / 'benchmark/comparison/LICENSE.pi').read_text(encoding='utf-8')
    assert 'Copyright (c) 2025 Mario Zechner' in notice and 'Permission is hereby granted' in notice
