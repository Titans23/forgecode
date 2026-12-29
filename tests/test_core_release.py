"""Release inputs must fail closed before invoking an installer."""
import json
from pathlib import Path
import sys

import pytest

from forge.core_artifact import runtime_lock
from scripts import check_core_release as release


@pytest.mark.parametrize('field,wrong', [
    ('version', '9.9.9'), ('repository', 'https://example.invalid/core'),
    ('filename', 'other.whl'), ('commit', 'f' * 40), ('sha256', 'b' * 64),
])
def test_mismatched_producer_fails_before_build(tmp_path, monkeypatch, field, wrong):
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'name': 'forge-core', **runtime_lock(), field: wrong}))
    monkeypatch.setattr(release, 'build_source', lambda *a: pytest.fail('unexpected build'))
    with pytest.raises(ValueError, match=field):
        release.rehearse(tmp_path, None, manifest)


def test_private_inputs_are_not_inherited(tmp_path, monkeypatch):
    for key in ('PYTHONPATH', 'VIRTUAL_ENV', 'CORE_REPO', 'FORGE_API_KEY', 'UV_PROJECT_ENVIRONMENT'):
        monkeypatch.setenv(key, 'not-inherited')
    monkeypatch.setattr(release.shutil, 'which', lambda name: str(Path(sys.executable).with_name(name)))
    monkeypatch.setattr(release.subprocess, 'check_output', lambda *a, **kw: str(tmp_path))
    env = release.isolated_environment(tmp_path, tmp_path)
    assert 'not-inherited' not in env.values()
    assert Path(env['LOCALAPPDATA']).is_dir()
    if sys.platform == 'win32':
        assert Path(env['LOCALAPPDATA']) == tmp_path / 'AppData/Local'
    assert env['UV_OFFLINE'] == env['UV_NO_INDEX'] == '1'
    assert env['npm_config_offline'] == 'true'
    (tmp_path / runtime_lock()['filename']).touch()
    with pytest.raises(ValueError, match='third-party'):
        release.isolated_environment(tmp_path, tmp_path)


def test_export_has_only_reviewed_wheel_and_build_inputs(tmp_path):
    root = tmp_path / 'source'
    wheel = release.build_source(root, runtime_lock())
    assert list(root.rglob('*.whl')) == [wheel]
    assert not any((root / name).exists() for name in ('.git', '.venv', 'node_modules', 'forge/_sandbox', '.env'))
    for name in ('setup.py', 'scripts/check_sdk_install.py', 'scripts/build_bridge.py', 'packaging/npm/lib/runtime.mjs'):
        assert (root / name).is_file()
