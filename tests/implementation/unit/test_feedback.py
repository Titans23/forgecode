"""Local selection narrows only known changes and never replaces full CI."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts import feedback, impl


ROOT = Path(__file__).resolve().parents[3]


def test_quick_and_related_plans_are_local_and_cover_real_targets():
    quick = impl.feedback('quick', [], plan=True)
    assert quick['ci_evidence'] is False
    assert not {'quick', 'related'} & impl.SUITES.keys()
    assert any('permission' in target for target in quick['targets'])
    assert any('round_trip' in target for target in quick['targets'])
    for target in feedback.QUICK:
        file, symbol = target.split('::')
        assert 'def ' + symbol + '(' in (ROOT / file).read_text(encoding='utf-8')
    for group in feedback._ROUTES.values():
        for target in group:
            path, _, test = target.partition('::')
            assert (ROOT / path).exists()
            if test:
                assert 'def ' + test + '(' in (ROOT / path).read_text(encoding='utf-8')
    targets = feedback.related(ROOT, ['forge/config.py', 'tests/test_config.py', 'forge/config.py'])
    assert targets.count('tests/test_config.py') == 1
    assert not any(t.startswith('tests/test_config.py::') for t in targets)
    assert 'tests/test_model_selection.py' in targets
    assert 'tests/runtime/test_transport_retry.py' in feedback.related(ROOT, ['forge/runtime/providers.py'])
    strategy = 'forge/coding/model_strategy.py'
    assert {'tests/test_model_selection.py', 'tests/subagents/test_explore.py'} <= set(feedback.related(ROOT, [strategy]))
    assert feedback.ci_plan(ROOT, [('M', strategy)])['mode'] == 'full'


@pytest.mark.parametrize('change', ['unknown.py', 'forge/permissions/policy.py', 'core-artifact.lock',
                                   'forge/sessions/store.py', 'forge/runtime/agent_loop.py', 'forge/coding/agent.py', 'forge/sessions/controls.py', '../outside.py'])
def test_unknown_or_shared_changes_expand_the_whole_selection(change):
    assert feedback.related(ROOT, ['forge/config.py', change]) == ['tests']


def test_planning_does_not_run_tests_or_write_evidence(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(impl, '_new_output', lambda: pytest.fail('unexpected verification'))
    assert impl.main(['related', '--plan', str(tmp_path / 'test_outside.py')]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['targets'] == ['tests'] and report['status'] == 'planned'


def test_focused_plan_uses_real_smoke_nodes_and_no_gate(monkeypatch, capsys):
    monkeypatch.setattr(impl, '_prepare_selection', lambda: pytest.fail('plan cannot run checks'))
    assert impl.main(['focused', '--plan']) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan['status'] == 'planned' and not plan['ci_evidence']
    assert 'focused' not in impl.SUITES and len(plan['groups']) == 3
    for group in plan['groups']:
        assert len({target.partition('::')[0] for target in group}) == 1
        for target in group:
            path, symbol = target.split('::')
            assert 'def ' + symbol.partition('[')[0] + '(' in (ROOT / path).read_text('utf-8')
    assert any(target.endswith('[correct]') for target in plan['groups'][1])


def test_focused_paths_expand_without_selection_overlap():
    groups = feedback.focused_groups(ROOT, ['evals/runner.py', 'tests/evals/test_runner.py', 'forge/validation.py'])
    targets = [t for group in groups for t in group]
    assert 'tests/evals' in targets and not any(t.startswith('tests/evals/') for t in targets)
    assert 'tests/test_customization.py' in targets and not any('test_customization.py::' in t for t in targets)
    assert len(set(targets)) == len(targets)
    for path in ('forge/coding/agent.py', 'forge/permissions/policy.py', 'does-not-exist'):
        assert feedback.focused_groups(ROOT, ['forge/config.py', path]) == [['tests']]
    assert 'tests/test_customization.py' in feedback.related(ROOT, ['forge/development.py'])
    assert any('test_provider_configuration' in t for t in feedback.related(ROOT, ['forge/runtime/providers.py']))


@pytest.mark.parametrize('states, expected', [
    (['pass'] * 3, 'pass'), (['pass', 'blocked', 'pass'], 'blocked'), (['blocked', 'pass', 'fail'], 'fail')])
def test_focused_runs_each_group_once_and_propagates_nonpass(monkeypatch, states, expected):
    prepared = []
    groups = feedback.focused_groups(ROOT, [])
    monkeypatch.setattr(impl, '_prepare_selection', lambda: prepared.append(True))
    monkeypatch.setattr(impl, 'command', lambda args: 'abc')
    monkeypatch.setattr(impl, '_run_selection', lambda mode, targets: {
        'status': states[groups.index(targets)], 'targets': targets})
    report = impl.feedback('focused', [])
    assert report['status'] == expected and report['git_commit'] == 'abc' and not report['ci_evidence']
    assert [r['targets'] for r in report['groups']] == groups and prepared == [True]


def test_layers_are_advisory_and_native_is_reserved():
    examples = {'unit': 'a', 'packaging': 'test_npm_archive', 'contract': 'test_core_identity',
                'integration': 'test_api', 'evaluation': 'evals/test_runner', 'process': 'test_process_worker',
                'native': 'native/verify_terminal_native'}
    for layer, name in examples.items():
        assert feedback.category('tests/' + name + '.py::test_x', ()) == layer
    assert feedback.category('tests/a.py::test_x', (), 'integration') == 'integration'
    assert feedback.category('tests/native/verify.py::test_x', (), 'unit') == 'native'
    for unknown in ('native', 'typo'):
        with pytest.raises(ValueError):
            feedback.category('tests/a.py::test_x', (), unknown)


def test_inventory_is_platform_specific_and_rejects_duplicate_or_missing_cases(tmp_path):
    path = tmp_path / 'inventory.json'
    case = SimpleNamespace(nodeid='tests/test_basic.py::test_read', fixturenames=['tmp_path'])
    session = SimpleNamespace(config=SimpleNamespace(getoption=lambda key: path), items=[case, case])
    with pytest.raises(ValueError, match='Duplicate'):
        feedback.pytest_collection_finish(session)
    assert not path.exists()
    session.items.pop()
    feedback.pytest_collection_finish(session)
    inventory = json.loads(path.read_bytes())
    assert inventory['platform'] == sys.platform
    assert inventory['tests'] == {case.nodeid: 'filesystem'}
    assert feedback.junit_id('tests/a.py::Suite::test_x[a::b]') == ('tests.a.Suite', 'test_x[a::b]')
    (tmp_path / 'junit.xml').write_text('<testsuite><testcase classname="tests.test_basic" name="test_read"/></testsuite>')
    assert impl.pytest_outcome(0, tmp_path / 'junit.xml', inventory_path=path)[0] == 'pass'
    path.unlink()
    assert impl.pytest_outcome(0, tmp_path / 'junit.xml', inventory_path=path)[0] == 'fail'
    for change in ({'platform': 'different'}, {'tests': {}}, {'tests': {'tests/a.py::other': 'logic'}}):
        path.write_text(json.dumps({**inventory, **change}))
        assert impl.pytest_outcome(0, tmp_path / 'junit.xml', inventory_path=path)[0] == 'fail'


@pytest.mark.parametrize('change', [
    ('D', 'README.md'), ('R', 'forge/cli.py'), ('M', 'pyproject.toml'), ('M', 'scripts/feedback.py'),
    ('M', 'forge/runtime/model_registry.py'), ('M', 'forge/runtime/providers.py'), ('M', 'forge/sandbox/policy.py'),
    ('M', 'forge/tools/finish.py'), ('M', 'tests/sessions/test_sandbox_modes.py'),
    ('M', 'core-artifact.lock'), ('M', 'tests/git_fixtures.py'), ('M', 'tests/test_core_identity.py'),
    ('M', 'tests/native/verify_terminal_native.py'), ('M', '../README.md'), ('A', 'unknown.xyz')])
def test_ci_shared_or_unmapped_changes_require_full(change):
    assert feedback.ci_plan(ROOT, [('M', 'README.md'), change])['mode'] == 'full'


def test_focus_allows_one_area_and_includes_direct_tests():
    assert feedback.ci_plan(ROOT, [('M', 'README.md')])['mode'] == 'docs'
    for path, tests in feedback._FAST.items():
        plan = feedback.ci_plan(ROOT, [('M', path)])
        assert plan['mode'] == 'fast' and plan['reason']
        assert set(tests) <= set(plan['targets'])
        assert all(t in plan['targets'] or t.split('::')[0] in plan['targets'] for t in feedback.QUICK)
    changes = [('M', 'forge/cli.py'), ('M', 'tests/test_cli.py')]
    assert feedback.ci_plan(ROOT, changes)['targets'].count('tests/test_cli.py') == 1
    assert feedback.ci_plan(ROOT, [('M', 'tests/tools/test_base.py')])['mode'] == 'fast'
    assert feedback.ci_plan(ROOT, [*changes, ('M', 'forge/validation.py')])['mode'] == 'full'


def test_actual_git_range_handles_multi_commit_deletions_and_unknown_base(tmp_path):
    import subprocess
    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=t@example.test', *args],
                                       cwd=tmp_path, text=True).strip()
    git('init', '-q')
    path = tmp_path / 'README.md'
    path.write_text('initial')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    assert feedback.plan_range(tmp_path, base)['mode'] == 'full'
    path.write_text('edited')
    git('commit', '-qam', 'docs')
    assert feedback.plan_range(tmp_path, base)['mode'] == 'docs'
    git('mv', 'README.md', 'renamed.md')
    git('commit', '-qm', 'rename')
    for ref in (base, '', 'a' * 40, 'HEAD~1'):
        assert feedback.plan_range(tmp_path, ref)['mode'] == 'full'


def test_docs_check_rejects_missing_local_references(tmp_path, monkeypatch):
    feedback.check_docs(ROOT)
    monkeypatch.setattr(feedback, '_DOCS', {'README.md'})
    (tmp_path / 'README.md').write_text('[broken](missing.md)')
    with pytest.raises(ValueError, match='local reference'):
        feedback.check_docs(tmp_path)


def test_architecture_diagram_links_are_checked_as_docs(tmp_path, monkeypatch):
    name = 'docs/architecture-overview.svg'
    assert feedback.ci_plan(ROOT, [('M', name)])['mode'] == 'docs'
    monkeypatch.setattr(feedback, '_DOCS', {name})
    (tmp_path / 'docs').mkdir()
    (tmp_path / name).write_text("<svg><a href='missing.md'/></svg>")
    with pytest.raises(ValueError, match='local reference'):
        feedback.check_docs(tmp_path)


def test_workflow_plan_expands_unverified_events(tmp_path, monkeypatch):
    payload = tmp_path / 'event.json'
    env = {'GITHUB_EVENT_PATH': str(payload), 'GITHUB_EVENT_NAME': 'push'}
    assert feedback.workflow_plan(ROOT, env)['mode'] == 'full'
    payload.write_text(json.dumps({'before': 'a' * 40, 'pull_request': {'base': {'sha': 'b' * 40}}}))
    monkeypatch.setattr(feedback, 'plan_range', lambda root, base: {'mode': 'fast', 'base': base})
    assert feedback.workflow_plan(ROOT, env)['base'] == 'a' * 40
    assert feedback.workflow_plan(ROOT, dict(env, GITHUB_EVENT_NAME='pull_request'))['base'] == 'b' * 40
    for event in ('schedule', 'workflow_dispatch', 'unknown'):
        assert feedback.workflow_plan(ROOT, dict(env, GITHUB_EVENT_NAME=event))['mode'] == 'full'
    assert feedback.workflow_plan(ROOT, dict(env, GITHUB_REF='refs/tags/v1'))['mode'] == 'full'
    payload.write_text(json.dumps({'before': 'a' * 40, 'forced': True}))
    assert feedback.workflow_plan(ROOT, env)['mode'] == 'full'
