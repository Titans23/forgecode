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

from forge.sandbox.assets import MANIFEST, VERSION, host_target, native_filename
from scripts.build_bridge import native_wheel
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


@pytest.fixture(scope='module')
def native(tmp_path_factory):
    return native_wheel(json.loads((ROOT / MANIFEST).read_bytes()), tmp_path_factory.mktemp('native')).read_bytes()


def add_control_files(wheel, *, omit=None, replace=None):
    for pattern in ('application/*.py', 'application/_generated_contracts.json', 'engine/*.py', 'engine/migrations/*.sql'):
        for path in (ROOT / 'forge').glob(pattern):
            name = path.relative_to(ROOT).as_posix()
            if name != omit:
                wheel.writestr(name, b'changed' if name == replace else path.read_bytes())


def archive(tmp_path, additional=(), *, change=None, native=b'fixture'):
    output = tmp_path / 'package.tgz'
    pin = (ROOT / 'core-artifact.lock').read_bytes()
    lock = json.loads(pin)
    sdk = io.BytesIO()
    with zipfile.ZipFile(sdk, 'w', compression=zipfile.ZIP_DEFLATED) as wheel:
        add_control_files(wheel)
        wheel.writestr('forge_code-1.0.0.data/data/share/forge-code/core-artifact.lock', pin)
        wheel.writestr('forge_code-1.0.0.dist-info/METADATA',
                       'Name: forge-code\nVersion: 1.0.0\nRequires-Dist: forge-core==' + lock['version'] + '\n')
    assets = 'package/assets/'
    core = assets + lock['filename']
    files = dict.fromkeys(['package/bin/forge.mjs', 'package/lib/install.mjs', 'package/lib/runtime.mjs',
                           'package/LICENSE', 'package/THIRD_PARTY_NOTICES.md', 'package/licenses/pi.txt',
                           'package/licenses/deepseek-harness.txt', *additional], b'fixture')
    files[core] = (ROOT / '.core-dist' / lock['filename']).read_bytes()
    files[assets + native_filename()] = native
    files[assets + APP] = sdk.getvalue()
    files['package/lib/tools.json'] = b'{}'
    pins = ('forge-core==' + lock['version'] + '\n').encode()
    files[assets + 'constraints.txt'] = pins
    files[assets + 'runtime.json'] = json.dumps({
        'wheel': {'file': APP, 'sha256': sha256(sdk.getvalue()).hexdigest()},
        'core': {'file': lock['filename'], 'sha256': lock['sha256']},
        'native': {'file': native_filename(), 'version': VERSION, 'target': host_target(),
                   'sha256': sha256(native).hexdigest()},
        'constraints_sha256': sha256(pins).hexdigest(), 'tools_sha256': sha256(b'{}').hexdigest()
    }).encode()
    if change == 'remove':
        del files[core]
    if change == 'replace':
        files[core] += b'changed'
    if change == 'native':
        files[assets + native_filename()] += b'changed'
    if change == 'app':
        files[assets + APP] += b'changed'
    with tarfile.open(output, 'w:gz') as package:
        for name, value in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(value)
            package.addfile(entry, io.BytesIO(value))
    return output


@pytest.mark.parametrize('change', ['remove', 'replace', 'app', 'native'])
def test_all_wheel_bytes_are_required(tmp_path, change):
    with pytest.raises(ValueError, match='incomplete|digest'):
        check_archive(archive(tmp_path, change=change), APP)


@pytest.mark.parametrize('name', ['package/assets/.env', 'package/lib/.env.production',
                                  'package/lib/.npmrc', 'package/lib/credentials.json'])
def test_private_files_refuse_distribution(tmp_path, name):
    with pytest.raises(ValueError, match='Private'):
        check_archive(archive(tmp_path, [name]), APP)


def test_runtime_payload_is_required(tmp_path, native):
    output = archive(tmp_path, native=native)
    assert check_archive(output, APP) == 13
    with pytest.raises(ValueError, match='incomplete'):
        check_archive(output, 'missing.whl')


@pytest.mark.parametrize(('extra', 'reason'), [
    ('forge/extra/node_modules/loader.js', 'Node assets'),
    ('forge/_sandbox/sandbox_bridge/dist/workspace-runner.js', 'Node assets'),
    ('extensions/qwen_tool_distillation.py', 'Retired'),
    ('forge/training.py', 'Retired'),
    ('forge/training/__init__.py', 'Retired'),
    ('forge/distillation.py', 'Retired'),
    ('distillation/teacher.py', 'Retired'),
    ('forge/tools/qwen_tool_distillation.py', 'Retired'),
    ('forge/runtime/model_budget.py', 'Retired'),
    ('forge/sandbox/windows_python_compat.py', 'Retired'),
    ('benchmark/analysis/probe_journal_cost.py', 'Retired'),
])
def test_wheel_rejects_retired_source_and_uninventoried_assets(tmp_path, extra, reason):
    from scripts.check_wheel import check
    output = tmp_path / 'fixture.whl'
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr(extra, b'retired code')
    with pytest.raises(ValueError, match=reason):
        check(output)


def test_native_wheel_rejects_unlisted_files_and_digest_changes(tmp_path, native):
    from scripts.check_wheel import check
    path = tmp_path / native_filename()
    path.write_bytes(native)
    assert check(path)['sandbox_files'] > 0
    with zipfile.ZipFile(path, 'a') as archive:
        archive.writestr('forge_code_native/node_modules/extra.js', b'unreviewed')
    with pytest.raises(ValueError, match='inventory'):
        check(path)
    with zipfile.ZipFile(io.BytesIO(native)) as source, zipfile.ZipFile(path, 'w') as output:
        for entry in source.infolist():
            raw = source.read(entry)
            output.writestr(entry, raw + b'changed' if entry.filename.endswith('/dist/native-session.js') else raw)
    with pytest.raises(ValueError, match='hash differs'):
        check(path)


@pytest.mark.parametrize(('key', 'value', 'reason'), [
    ('component_version', '0.0.0', 'version'), ('protocol', 'wrong', 'protocol'),
    ('target', 'wrong', 'platform'), ('files', [], 'integrity'),
])
def test_native_component_must_match_the_application_pin(tmp_path, native, key, value, reason):
    from forge.protocol import ContractError
    from forge.sandbox.launcher import verify_runtime
    with zipfile.ZipFile(io.BytesIO(native)) as archive:
        manifest = json.loads(archive.read('forge_code_native/' + MANIFEST))
    path = tmp_path / MANIFEST
    path.parent.mkdir()
    path.write_text(json.dumps({**manifest, key: value}))
    with pytest.raises(ContractError, match=reason):
        verify_runtime(tmp_path)


@pytest.mark.parametrize('path', [
    'forge/application/_generated_contracts.json', 'forge/application/legacy_import.py',
    'forge/engine/migrations/015_legacy_imports.sql', 'forge/engine/__main__.py',
])
@pytest.mark.parametrize('change', ['omit', 'replace'])
def test_combined_wheel_requires_current_history_and_rpc_inputs(tmp_path, path, change):
    from scripts.check_wheel import check
    wheel = tmp_path / 'fixture.whl'
    with zipfile.ZipFile(wheel, 'w') as artifact:
        add_control_files(artifact, **{change: path})
    with pytest.raises(ValueError, match='History'):
        check(wheel)
