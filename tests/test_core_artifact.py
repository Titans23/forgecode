"""The reviewed lock, not caller-supplied metadata, identifies a Core build."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from forge.agents import AgentDefinition
from forge.validation import bindings, receipt_status, validate_acceptance


ROOT = Path(__file__).resolve().parents[1]
LAYOUT = {'layout_version': '1', 'events_version': '1',
          'layout_sha256': '899e60e4fae95e60ca9cf6a990bd8c5f13d7f214fbd24ed881a5a0f9b543b9ab'}


def test_change_to_core_alone_expires_receipt(tmp_path, monkeypatch):
    source = tmp_path / 'forge_core'
    source.mkdir()
    entry = source / '__init__.py'
    entry.write_text('# same version\n')
    monkeypatch.setitem(sys.modules, 'forge_core', SimpleNamespace(__file__=str(entry)))
    agent = AgentDefinition.core('sample')
    cases = validate_acceptance({'cases': []})
    before = bindings(agent, cases)
    import platform
    receipt = {'bindings': before, 'environment': {'python': platform.python_version(),
                'platform': sys.platform}, 'interface': {'status': 'passed'}, 'business': {'status': 'passed'}}
    assert receipt_status(receipt, agent, cases)['interface'] == 'passed'
    entry.write_text('# changed implementation\n')
    assert receipt_status(receipt, agent, cases) == {'interface': 'stale', 'business': 'stale'}


@pytest.fixture
def locked(tmp_path):
    from scripts.materialize_core import materialize

    lock = json.loads((ROOT / 'core-artifact.lock').read_bytes())
    for name in ('core-artifact.lock', 'pyproject.toml'):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    wheel = tmp_path / lock['filename']
    wheel.write_bytes((ROOT / '.core-dist' / wheel.name).read_bytes())
    installed = materialize(tmp_path, wheel)
    assert materialize(tmp_path) == installed
    return lock, wheel, installed


@pytest.mark.parametrize('field,value', [
    ('repository', 'https://example.invalid/forgecore'), ('commit', 'main'),
    ('version', '9.9.9'), ('filename', '../bad.whl'), ('sha256', '0' * 64),
])
def test_bad_lock_does_not_overwrite_cache(locked, field, value):
    from scripts.materialize_core import materialize

    lock, wheel, installed = locked
    (wheel.parent / 'core-artifact.lock').write_text(json.dumps({**lock, field: value}))
    with pytest.raises(ValueError):
        materialize(wheel.parent, wheel)
    assert installed.read_bytes() == wheel.read_bytes()


def test_same_name_changed_bytes_missing_or_wrong_path(locked):
    from scripts.materialize_core import materialize

    lock, wheel, installed = locked
    good = installed.read_bytes()
    wheel.write_bytes(good + b'corrupt')
    with pytest.raises(ValueError, match='digest'):
        materialize(wheel.parent, wheel)
    wheel.unlink()
    with pytest.raises(ValueError):
        materialize(wheel.parent, wheel)
    with pytest.raises(ValueError):
        materialize(wheel.parent, wheel.parent)
    assert installed.read_bytes() == good
    installed.write_bytes(b'bad cache')
    with pytest.raises(ValueError):
        materialize(wheel.parent)
    assert installed.read_bytes() == b'bad cache'


@pytest.mark.parametrize('mutation', ['traversal', 'metadata', 'sdk', 'extras', 'missing', 'gateway', 'extra', 'duplicate', 'absolute', 'link'])
def test_archive_checks_even_if_digest_matches(locked, mutation):
    from scripts.materialize_core import materialize
    from zipfile import ZipInfo

    lock, wheel, installed = locked
    original = installed.read_bytes()
    buf = BytesIO()
    with ZipFile(wheel) as source, ZipFile(buf, 'w') as output:
        for name in source.namelist():
            if mutation == 'missing' and name.endswith('_events.json'):
                continue
            if mutation == 'gateway' and name.endswith('/models/gateway.py'):
                continue
            data = source.read(name)
            if mutation == 'sdk' and name.endswith('/METADATA'):
                data = data.replace(b" ; extra == 'openai'", b"")
            if mutation == 'extras' and name.endswith('/METADATA'):
                data = data.replace(b"Provides-Extra: gemini", b"Provides-Extra: unexpected")
            if mutation == 'metadata' and name.endswith('/METADATA'):
                data = b'Name: forge-core\nVersion: 9.0\n'
            output.writestr(name, data)
        if mutation in ('traversal', 'extra', 'absolute', 'duplicate'):
            output.writestr({'traversal': 'forge_core/../escape.py', 'extra': 'forge/cli.py',
                             'absolute': '/outside.py', 'duplicate': 'forge_core/MESSAGES.py'}[mutation], b'')
        if mutation == 'link':
            entry = ZipInfo('forge_core/link.py')
            entry.external_attr = 0o120777 << 16
            output.writestr(entry, b'../../outside')
    wheel.write_bytes(buf.getvalue())
    lock['sha256'] = sha256(wheel.read_bytes()).hexdigest()
    (wheel.parent / 'core-artifact.lock').write_text(json.dumps(lock))
    with pytest.raises(ValueError):
        materialize(wheel.parent, wheel)
    assert installed.read_bytes() == original


def test_source_only_delivery_requires_preinstalled_runtime_and_reads_v1(tmp_path):
    from forge.delivery import export_agent, import_agent

    original = tmp_path / 'source.zip'
    agent = AgentDefinition.core('sample')
    manifest = export_agent(agent, {'cases': []}, original)
    assert manifest['schema_version'] == 'forge.agent.delivery.v2'
    assert manifest['sdk_artifact'] == 'preinstalled' and manifest['runtime_wheels'] == {}
    assert manifest['core_source_hash'] and manifest['sdk_source_hash']
    assert import_agent(original, tmp_path / 'source')['validation'] == 'unverified'
    legacy = tmp_path / 'legacy.zip'
    manifest['schema_version'] = 'forge.agent.delivery.v1'
    del manifest['core_source_hash'], manifest['runtime_wheels']
    with ZipFile(original) as source, ZipFile(legacy, 'w') as out:
        for path in source.namelist():
            out.writestr(path, json.dumps(manifest) if path == 'manifest.json' else source.read(path))
    assert not import_agent(legacy, tmp_path / 'legacy')['plugins_enabled']


@pytest.mark.parametrize('missing', ['forge-code', 'forge-core'])
def test_included_runtime_requires_both_wheels_even_with_updated_inventory(tmp_path, missing):
    from forge.delivery import export_agent, import_agent

    original = tmp_path / 'source.zip'
    agent = AgentDefinition.core('sample')
    manifest = export_agent(agent, {'cases': []}, original)
    manifest['sdk_artifact'] = 'included'
    manifest['runtime_wheels'] = {'forge-code': 'artifacts/forge_code-1-py3-none-any.whl',
                                  'forge-core': 'artifacts/forge_core-1-py3-none-any.whl'}
    invalid = tmp_path / 'partial.zip'
    with ZipFile(original) as source, ZipFile(invalid, 'w') as out:
        for path in manifest['files']:
            out.writestr(path, source.read(path))
        for package, path in manifest['runtime_wheels'].items():
            if package != missing:
                out.writestr(path, b'partial')
                manifest['files'][path] = sha256(b'partial').hexdigest()
        out.writestr('manifest.json', json.dumps(manifest))
    destination = tmp_path / 'out'
    with pytest.raises(ValueError, match='both SDK and Core'):
        import_agent(invalid, destination)
    assert not destination.exists()


def test_release_path_is_derived_from_reviewed_lock_and_bad_response_is_atomic(locked, monkeypatch):
    from scripts import materialize_core

    lock, wheel, installed = locked
    data = wheel.read_bytes()
    calls = []

    def download(url, *, timeout):
        calls.append((url, timeout))
        if url.endswith('manifest.json'):
            return BytesIO(json.dumps({'name': 'forge-core', **lock, **LAYOUT}).encode())
        return BytesIO(data if len(calls) == 2 else b'wrong')

    monkeypatch.setattr(materialize_core, 'urlopen', download)
    installed.unlink()
    assert materialize_core.from_release(wheel.parent) == installed
    base = f"{lock['repository']}/releases/download/v{lock['version']}"
    assert calls == [(base + '/manifest.json', 60), (base + '/' + wheel.name, 60)]
    with pytest.raises(ValueError, match='digest'):
        materialize_core.from_release(wheel.parent)
    assert installed.read_bytes() == data


def test_failed_replace_preserves_previous_artifact_and_cleans_temp(locked, monkeypatch):
    from scripts import materialize_core

    _, wheel, installed = locked

    def fail(source, target):
        raise OSError('replace failed')

    monkeypatch.setattr(materialize_core.os, 'replace', fail)
    with pytest.raises(OSError, match='replace failed'):
        materialize_core.materialize(wheel.parent, wheel)
    assert list(installed.parent.iterdir()) == [installed]
    assert installed.read_bytes() == wheel.read_bytes()


def test_release_refuses_valid_looking_commit_mismatch_before_wheel_download(locked, monkeypatch):
    from scripts import materialize_core

    lock, wheel, installed = locked
    original = installed.read_bytes()

    def download(url, *, timeout):
        assert url.endswith('/manifest.json')
        return BytesIO(json.dumps({'name': 'forge-core', **lock, 'commit': 'a' * 40}).encode())

    monkeypatch.setattr(materialize_core, 'urlopen', download)
    with pytest.raises(ValueError, match='commit'):
        materialize_core.from_release(wheel.parent)
    assert installed.read_bytes() == original


def test_source_setup_only_downloads_missing_core(locked, monkeypatch):
    from scripts import materialize_core

    lock, wheel, installed = locked
    (wheel.parent / 'uv.lock').write_bytes((ROOT / 'uv.lock').read_bytes())
    monkeypatch.setattr(materialize_core, 'ROOT', wheel.parent)
    monkeypatch.setattr(sys, 'argv', ['materialize_core.py', '--ensure'])
    downloads = []

    def download(url, *, timeout):
        downloads.append(url)
        if url.endswith('/manifest.json'):
            return BytesIO(json.dumps({'name': 'forge-core', **lock, **LAYOUT}).encode())
        return BytesIO(wheel.read_bytes())

    monkeypatch.setattr(materialize_core, 'urlopen', download)
    installed.unlink()
    materialize_core.main()
    assert installed.read_bytes() == wheel.read_bytes()
    materialize_core.main()
    installed.write_bytes(b'changed')
    with pytest.raises(SystemExit) as exc:
        materialize_core.main()
    assert exc.value.code != 0
    assert installed.read_bytes() == b'changed'
    assert len(downloads) == 2


@pytest.mark.parametrize('field', ['layout_version', 'events_version', 'layout_sha256'])
def test_reviewed_package_layout_cannot_be_downgraded(locked, field):
    from forge.core_artifact import verify_manifest
    lock, _, _ = locked
    manifest = {'name': 'forge-core', **lock, **LAYOUT}
    verify_manifest(json.dumps(manifest), lock)
    for invalid in ('2', '0' * 64, None):
        with pytest.raises(ValueError, match='layout'):
            verify_manifest(json.dumps({**manifest, field: invalid}), lock)


def test_record_binds_each_member_even_with_recomputed_wheel_hash(locked):
    from forge.core_artifact import validate_bytes
    lock, wheel, _ = locked
    stream = BytesIO()
    with ZipFile(wheel) as source, ZipFile(stream, 'w') as output:
        for member in source.namelist():
            data = source.read(member)
            output.writestr(member, data + b'\n' if member == 'forge_core/api.py' else data)
    data = stream.getvalue()
    with pytest.raises(ValueError, match='RECORD'):
        validate_bytes(data, {**lock, 'sha256': sha256(data).hexdigest()})
