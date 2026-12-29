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
        assert all((ROOT / path).exists() for path in group)
    targets = feedback.related(ROOT, ['forge/config.py', 'tests/test_config.py', 'forge/config.py'])
    assert targets.count('tests/test_config.py') == 1
    assert not any(t.startswith('tests/test_config.py::') for t in targets)
    assert 'tests/test_model_selection.py' in targets
    assert 'tests/runtime/test_transport_retry.py' in feedback.related(ROOT, ['forge/runtime/retry.py'])


@pytest.mark.parametrize('change', ['unknown.py', 'forge/permissions/policy.py', 'core-artifact.lock',
                                   'forge/sessions/store.py', 'forge/runtime/agent_loop.py', '../outside.py'])
def test_unknown_or_shared_changes_expand_the_whole_selection(change):
    assert feedback.related(ROOT, ['forge/config.py', change]) == ['tests']


def test_planning_does_not_run_tests_or_write_evidence(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(impl, '_new_output', lambda: pytest.fail('unexpected verification'))
    assert impl.main(['related', '--plan', str(tmp_path / 'test_outside.py')]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['targets'] == ['tests'] and report['status'] == 'planned'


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
