import json
from pathlib import Path
import subprocess
import sys

from test_impl_audit import load_impl


def test_case_registry_references_real_tests():
    from scripts.acceptance_audit import CASES, covered_cases
    impl = load_impl()
    for references, platforms in CASES.values():
        assert references and platforms
        assert all((impl.ROOT / ref).is_file() for ref in references)
    assert set(covered_cases(impl.SUITES['unit'])) == set(CASES)
    assert set(covered_cases(impl.SUITES['regression'])) == set(CASES)
    assert not covered_cases(impl.SUITES['audit'])
    assert not covered_cases(['tests/runtime/test_dsh_access.py'])
    assert not covered_cases(['tests/test_api'])
    assert covered_cases(['tests/runtime', 'tests/sessions/test_sandbox_modes.py']) == ['T-FILE-POLICY']


def test_unknown_and_unimplemented_task_commands_cannot_pass(monkeypatch, capsys):
    impl = load_impl()
    original = impl.read_progress(impl.ROOT)
    progress = json.loads(json.dumps(original))
    progress['tasks']['F00']['verification_suites'] = ['unavailable']
    monkeypatch.setattr(impl, 'read_progress', lambda root: progress)
    assert impl.main(['verify', '--task', 'F00']) == 1
    assert 'Invalid verification suites' in capsys.readouterr().err
    result = subprocess.run([sys.executable, str(impl.ROOT / 'scripts/impl.py'), 'verify', '--task', 'F99'],
                            cwd=impl.ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 3


def test_task_selection_keeps_the_reviewed_scope_without_launching_nested_pytest(monkeypatch, capsys):
    impl = load_impl()
    calls = []
    def record(suite, task):
        calls.append((suite, task))
        return {'status': 'blocked'}
    monkeypatch.setattr(impl, 'verify', record)
    portable = ['audit', 'contracts', 'quality', 'unit', 'portable']
    for task, suites in [('F00', ['audit']), ('T01', portable), ('T02', portable[:3] + ['regression']),
                         ('T03', portable)]:
        calls.clear()
        assert impl.main(['verify', '--task', task]) == 2
        assert json.loads(capsys.readouterr().out)['task_id'] == task
        assert calls == [(suite, task) for suite in suites]


def test_implementation_gate_requires_all_tasks_and_untampered_evidence(tmp_path, monkeypatch):
    impl = load_impl()
    docs = tmp_path / 'docs' / 'implementation'
    docs.mkdir(parents=True)
    (tmp_path / '.local/implementation/evidence').mkdir(parents=True)
    task = {'title': 'Fixture', 'depends_on': [], 'chapters': [0], 'verification_suites': ['unit']}
    state = {'current_task': 'F00', 'tasks': {
        'F00': {**task, 'implementation_status': 'implemented', 'evidence_ids': ['test']},
        'F01': {**task, 'implementation_status': 'todo', 'evidence_ids': []}}}
    (docs / 'architecture.md').write_text('## 0. Fixture\n')
    (docs / 'progress.json').write_text(json.dumps(state))
    (tmp_path / '.local/implementation/evidence/test.json').write_text(json.dumps({'report_ref': 'missing.xml', 'report_hash': 'a' * 64}))
    monkeypatch.setattr(impl, 'DOCS', docs)
    monkeypatch.setattr(impl, 'ROOT', tmp_path)
    result = impl.gate('implementation')
    assert result['status'] == 'fail'
    assert result['incomplete_tasks'] == ['F01']
    assert result['missing_or_changed_evidence'] == ['test']
