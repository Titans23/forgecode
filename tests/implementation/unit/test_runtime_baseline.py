import json

from scripts import runtime_baseline


def test_preflight_only_reports_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('FORGE_API_KEY', 'private-test-value')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime_baseline, 'ROOT', tmp_path)
    for name in ('pyproject.toml', 'forge/api.py', 'scripts/check_architecture.py'):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.touch()
    lock = tmp_path / 'uv.lock'
    lock.write_text(''.join(f'[[package]]\nname = "{name}"\nversion = "1"\n'
                            for name in runtime_baseline.PACKAGES))
    monkeypatch.setattr(runtime_baseline.metadata, 'version', lambda name: '1')
    assert runtime_baseline.main(['--check']) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['status'] == 'ready' and output['issues'] == []
    assert set(output) == {'status', 'python', 'platform', 'issues'}

    def version(name):
        if name == 'pytest':
            raise runtime_baseline.metadata.PackageNotFoundError('private-test-value')
        return 'private-test-value' if name == 'typer' else '1'

    monkeypatch.setattr(runtime_baseline.metadata, 'version', version)
    assert runtime_baseline.main(['--check']) == 1
    captured = capsys.readouterr()
    assert 'private-test-value' not in captured.out and not captured.err
    assert tmp_path.name not in captured.out
    output = json.loads(captured.out)
    assert output['status'] == 'blocked'
    assert set(output['issues']) == {'missing:pytest', 'lock_mismatch:typer'}


def test_unreadable_lock_does_not_print_its_contents(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime_baseline, 'ROOT', tmp_path)
    (tmp_path / 'uv.lock').write_text('private-test-value')
    assert runtime_baseline.main(['--check']) == 1
    captured = capsys.readouterr()
    assert 'private-test-value' not in captured.out and not captured.err
    assert 'unreadable_lock' in json.loads(captured.out)['issues']
