from __future__ import annotations

import json

import benchmark.cli as benchmark_cli
from benchmark.catalog import get_benchmark, ready_benchmarks
from benchmark.cli import main


def test_catalog_has_three_ready_harbor_benchmarks() -> None:
    assert [spec.key for spec in ready_benchmarks()] == [
        'aider-polyglot',
        'swe-bench-verified',
        'terminal-bench-2',
    ]
    assert get_benchmark('swe-bench-verified').dataset == (
        'swe-bench/swe-bench-verified'
    )


def test_catalog_json_is_machine_readable(capsys) -> None:
    assert main(['list', '--json']) == 0
    values = json.loads(capsys.readouterr().out)
    assert {value['key'] for value in values} >= {
        'aider-polyglot',
        'swe-bench-verified',
        'terminal-bench-2',
    }
    assert all('status' in value for value in values)


def test_run_dispatches_arguments_to_selected_ready_runner(monkeypatch) -> None:
    received: list[str] = []

    class FakeRunner:
        @staticmethod
        def main(argv) -> int:
            received.extend(argv)
            return 7

    monkeypatch.setattr(
        benchmark_cli.importlib,
        'import_module',
        lambda name: FakeRunner() if name == 'benchmark.harbor.run_terminal' else None,
    )

    assert main(['run', 'terminal-bench-2', '--n-tasks', '2']) == 7
    assert received == ['--n-tasks', '2']


def test_optional_runner_missing_only_blocks_harbor_operations(monkeypatch, tmp_path, capsys):
    from importlib import metadata
    import pytest
    from benchmark.harbor import run_dataset

    def absent(name):
        assert name == 'harbor'
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, 'version', absent)
    monkeypatch.setattr(run_dataset, 'effective_configuration', lambda _: pytest.fail('read credentials'))
    assert main(['list', '--json']) == 0
    assert json.loads(capsys.readouterr().out)
    plan = str(tmp_path / 'plan')
    for args in (['plan', 'source.json', '--output', plan], ['run', '--plan', plan],
                 ['run', 'terminal-bench-2', '--task', 'fixture']):
        with pytest.raises(SystemExit, match=r'forge-code\[evaluation\]'):
            main(args)
    assert not (tmp_path / 'plan').exists()


def test_discovery_does_not_load_optional_runners_or_yaml(tmp_path):
    import subprocess
    import sys
    code = """
import sys
import forge.api
assert not {'benchmark', 'evals', 'harbor', 'yaml'} & sys.modules.keys()
from benchmark.cli import main
assert main(['list', '--json']) == 0
assert 'benchmark.harbor' not in sys.modules
import evals.runner, evals.swe_lite_grader
assert not {'harbor', 'yaml', 'pytest', 'docker'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=tmp_path, check=True, timeout=30)
