"""A distributable package must carry its runtime and exclude private configuration."""
import io
import tarfile
import json
import shutil
import tomllib
import zipfile
from hashlib import sha256

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from scripts.package_cli import ROOT, check_archive, export_terminal_constraints


def test_terminal_install_constraints_include_locked_optional_dependencies(tmp_path, monkeypatch):
    monkeypatch.setenv('UV_OFFLINE', '1')
    uv = shutil.which('uv')
    assert uv is not None, 'The development environment requires uv.'
    constraints = tmp_path / 'constraints.txt'
    export_terminal_constraints(uv, constraints)
    assert '.core-dist' not in constraints.read_text(encoding='utf-8')
    assert str(ROOT) not in constraints.read_text(encoding='utf-8')
    exported = [Requirement(line) for line in constraints.read_text(encoding='utf-8').splitlines()
                if line.strip() and not line.lstrip().startswith('#')]
    by_name = {canonicalize_name(requirement.name): requirement for requirement in exported}
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']
    extras = project['optional-dependencies']
    terminal_extras = Requirement(extras['terminal'][0]).extras
    required = project['dependencies'] + [item for extra in terminal_extras for item in extras[extra]]
    assert {canonicalize_name(Requirement(item).name) for item in required} <= by_name.keys()
    locked = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))['package']
    pins = {(canonicalize_name(package['name']), package['version']) for package in locked}
    for requirement in exported:
        specifier, = requirement.specifier
        assert specifier.operator == '=='
        assert (canonicalize_name(requirement.name), specifier.version) in pins


APP = 'forge_code-1.0.0-py3-none-any.whl'


def archive(tmp_path, additional=(), *, change=None):
    output = tmp_path / 'package.tgz'
    pin = (ROOT / 'core-artifact.lock').read_bytes()
    lock = json.loads(pin)
    sdk = io.BytesIO()
    with zipfile.ZipFile(sdk, 'w') as wheel:
        wheel.writestr('forge_code-1.0.0.data/data/share/forge-code/core-artifact.lock', pin)
        wheel.writestr('forge_code-1.0.0.dist-info/METADATA',
                       'Name: forge-code\nVersion: 1.0.0\nRequires-Dist: forge-core==' + lock['version'] + '\n')
    assets = 'package/assets/'
    core = assets + lock['filename']
    files = dict.fromkeys(['package/bin/forge.mjs', 'package/lib/install.mjs', 'package/lib/runtime.mjs',
                           'package/LICENSE', 'package/THIRD_PARTY_NOTICES.md', 'package/licenses/pi.txt',
                           'package/licenses/deepseek-harness.txt', *additional], b'fixture')
    files[core] = (ROOT / '.core-dist' / lock['filename']).read_bytes()
    files[assets + APP] = sdk.getvalue()
    files['package/lib/tools.json'] = b'{}'
    pins = ('forge-core==' + lock['version'] + '\n').encode()
    files[assets + 'constraints.txt'] = pins
    files[assets + 'runtime.json'] = json.dumps({
        'wheel': {'file': APP, 'sha256': sha256(sdk.getvalue()).hexdigest()},
        'core': {'file': lock['filename'], 'sha256': lock['sha256']},
        'constraints_sha256': sha256(pins).hexdigest(), 'tools_sha256': sha256(b'{}').hexdigest()
    }).encode()
    if change == 'remove':
        del files[core]
    if change == 'replace':
        files[core] += b'changed'
    if change == 'app':
        files[assets + APP] += b'changed'
    with tarfile.open(output, 'w:gz') as package:
        for name, value in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(value)
            package.addfile(entry, io.BytesIO(value))
    return output


@pytest.mark.parametrize('change', ['remove', 'replace', 'app'])
def test_both_wheel_bytes_are_required(tmp_path, change):
    with pytest.raises(ValueError, match='incomplete|digest'):
        check_archive(archive(tmp_path, change=change), APP)


@pytest.mark.parametrize('name', ['package/assets/.env', 'package/lib/.env.production',
                                  'package/lib/.npmrc', 'package/lib/credentials.json'])
def test_private_files_refuse_distribution(tmp_path, name):
    with pytest.raises(ValueError, match='Private'):
        check_archive(archive(tmp_path, [name]), APP)


def test_runtime_payload_is_required(tmp_path):
    output = archive(tmp_path)
    assert check_archive(output, APP) == 12
    with pytest.raises(ValueError, match='incomplete'):
        check_archive(output, 'missing.whl')


@pytest.mark.parametrize(('extra', 'reason'), [
    (None, None),
    ('forge/_sandbox/sandbox_bridge/dist/workspace-runner.js', 'outside its verified inventory'),
    ('extensions/qwen_tool_distillation.py', 'Retired'),
    ('forge/training.py', 'Retired'),
    ('forge/runtime/model_budget.py', 'Retired'),
    ('forge/sandbox/windows_python_compat.py', 'Retired'),
    ('benchmark/analysis/probe_journal_cost.py', 'Retired'),
])
def test_wheel_rejects_retired_source_and_uninventoried_assets(tmp_path, extra, reason):
    from scripts.check_wheel import check
    output = tmp_path / 'fixture.whl'
    prefix = 'forge/_sandbox/'
    payload = b'export {}'
    manifest = {'schema_version': 'forge.bridge.runtime.v1', 'package_lock_sha256': sha256(b'{}').hexdigest(),
                'files': [{'path': 'sandbox_bridge/dist/native-session.js', 'sha256': sha256(payload).hexdigest()}]}
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr(prefix + 'package-lock.json', '{}')
        archive.writestr(prefix + 'sandbox_bridge/runtime-manifest.json', json.dumps(manifest))
        archive.writestr(prefix + 'sandbox_bridge/dist/native-session.js', payload)
        if extra:
            archive.writestr(extra, b'retired code')
    if extra:
        with pytest.raises(ValueError, match=reason):
            check(output)
    else:
        assert check(output)['status'] == 'pass'


def test_bundle_discards_retired_assets_and_preserves_sources(tmp_path, monkeypatch):
    from scripts import build_bridge
    monkeypatch.setattr(build_bridge, 'ROOT', tmp_path)
    (tmp_path / 'package-lock.json').write_text('{}')
    asset = tmp_path / 'sandbox_bridge/dist/current.js'
    asset.parent.mkdir(parents=True)
    asset.write_text('export {}')
    destination = tmp_path / 'forge/_sandbox'
    destination.mkdir(parents=True)
    retired = destination / 'retired.js'
    retired.write_text('obsolete')
    build_bridge.bundle_python({'files': [{'path': 'sandbox_bridge/dist/current.js', 'sha256': build_bridge.digest(asset)}]})
    assert not retired.exists()
    assert asset.read_text() == (destination / 'sandbox_bridge/dist/current.js').read_text() == 'export {}'
    assert (destination / 'node_modules/@forgecode/contracts/index.js').is_file()
