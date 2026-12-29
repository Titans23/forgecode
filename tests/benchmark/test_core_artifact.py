"""The frozen and uploaded inputs must identify one offline application/Core pair."""
from hashlib import sha256
import json
from pathlib import Path
import shutil

import pytest

from benchmark.harbor import forgecode_agent as agent
from benchmark.harbor.snapshot import freeze_source, verify_frozen_source
from forge.core_artifact import runtime_lock


ROOT = Path(__file__).resolve().parents[2]
PIN = runtime_lock()
WHEEL = Path('.core-dist') / PIN['filename']


def fixture(root, *, legacy=False):
    for name in ('README.md', 'forge/__init__.py', 'benchmark/__init__.py',
                 'benchmark/harbor/__init__.py', 'benchmark/core/__init__.py'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'')
    if legacy:
        (root / 'pyproject.toml').write_text('[project]\nname="forge-code"\n')
    else:
        for name in ('forge/api.py', 'forge/core_artifact.py', 'benchmark/catalog.py',
                     'benchmark/harbor/run_forge.py', 'benchmark/adapters/harbor.py'):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text('# Offline package fixture')
        (root / WHEEL).parent.mkdir()
        for name in ('core-artifact.lock', 'pyproject.toml', 'uv.lock', WHEEL):
            shutil.copyfile(ROOT / name, root / name)
    return root


def manifest(path):
    return json.loads((path.parent / 'manifest.json').read_bytes())


def stage(path, logs):
    configuration = json.dumps({'source_manifest': manifest(path)})
    return agent.ForgeCodeHarborAgent(logs_dir=logs, source_dir=path,
        frozen_configuration=configuration)._stage_local_source()


def test_only_pinned_wheel_survives_both_copies_and_changes_identity(tmp_path):
    source = fixture(tmp_path / 'source')
    (source / '.core-dist/unrelated.whl').write_bytes(b'unrelated')
    frozen = freeze_source(source, tmp_path / 'snapshots')
    for root in (frozen, stage(frozen, tmp_path / 'logs')):
        assert (root / 'core-artifact.lock').read_bytes() == (ROOT / 'core-artifact.lock').read_bytes()
        assert list((root / '.core-dist').iterdir()) == [root / WHEEL]
        assert (root / WHEEL).read_bytes() == (ROOT / WHEEL).read_bytes()
        verify_frozen_source(root, manifest(frozen))
    # Only the scratch input changes, not an existing snapshot.
    new = (source / WHEEL).read_bytes() + b'new-zip-comment'
    (source / WHEEL).write_bytes(new)
    for name in ('core-artifact.lock', 'uv.lock'):
        path = source / name
        path.write_bytes(path.read_bytes().replace(PIN['sha256'].encode(), sha256(new).hexdigest().encode()))
    changed = freeze_source(source, tmp_path / 'snapshots')
    assert manifest(frozen)['content_sha256'] != manifest(changed)['content_sha256']


@pytest.mark.parametrize('change', ['missing', 'outside', 'stale', 'no-pin'])
def test_invalid_source_stops_before_capture(tmp_path, change):
    source = fixture(tmp_path / 'source')
    if change == 'missing':
        (source / WHEEL).unlink()
    elif change == 'no-pin':
        (source / 'core-artifact.lock').unlink()
    elif change == 'outside':
        path = source / 'pyproject.toml'
        path.write_bytes(path.read_bytes().replace(b'.core-dist/', b'../development/'))
    else:
        path = source / 'uv.lock'
        path.write_bytes(path.read_bytes().replace(PIN['sha256'].encode(), b'0' * 64))
    with pytest.raises(ValueError, match='Core'):
        freeze_source(source, tmp_path / 'snapshots')
    assert not (tmp_path / 'snapshots').exists()


@pytest.mark.parametrize('change', ['missing', 'tamper', 'extra'])
def test_refuse_changed_inventory_and_keep_legacy_readable(tmp_path, change):
    old = freeze_source(fixture(tmp_path / 'legacy', legacy=True), tmp_path / 'snapshots')
    original = {path: path.read_bytes() for path in old.parent.rglob('*') if path.is_file()}
    frozen = freeze_source(fixture(tmp_path / 'source'), tmp_path / 'snapshots')
    copy = tmp_path / 'damaged'
    shutil.copytree(frozen.parent, copy)
    wheel = copy / 'source' / WHEEL
    assert wheel.is_file()
    if change == 'missing':
        wheel.unlink()
    elif change == 'tamper':
        wheel.write_bytes(b'changed')
    else:
        (wheel.parent / 'extra.whl').write_bytes(b'extra')
    with pytest.raises(ValueError, match='Frozen source'):
        stage(copy / 'source', tmp_path / 'logs')
    verify_frozen_source(stage(old, tmp_path / 'legacy-logs'), manifest(old))
    assert all(path.read_bytes() == data for path, data in original.items())


def test_plugin_pins_do_not_replace_either_runtime():
    pins = 'Forge.Code==2\nforge_core==1\npackaging==26.0\n'
    assert agent._plugin_requirements(pins) == 'packaging==26.0\n'
    for entry in ('-r alternate.txt', 'forge-core @ file:///outside', './artifacts/forge_core-1.whl'):
        with pytest.raises(ValueError):
            agent._plugin_requirements(entry)


def test_install_commands_verify_local_core_and_preserve_legacy():
    source = '/installed-agent/forgecode-src'
    plain = agent._install_command(source, core_lock=PIN)
    frozen = agent._locked_install_command(source, core_lock=PIN)
    for command in (plain, frozen):
        assert PIN['sha256'] in command and WHEEL.as_posix() in command
    assert plain.index(PIN['filename']) < plain.index('--no-deps')
    assert plain.count(PIN['filename']) >= 3
    assert frozen.index(PIN['sha256']) < frozen.index('sync --frozen')
    assert '.core-dist' not in agent._install_command(source)


def test_capture_limits_each_read_to_observed_size_and_checks_twice(tmp_path, monkeypatch):
    from benchmark.adapters.protocol import capture_tree
    path = tmp_path / 'tiny'
    path.write_bytes(b'hi')
    real = Path.open
    reads = []

    def observe(self, *args, **kwargs):
        stream = real(self, *args, **kwargs)
        if self == path and args == ('rb',):
            read = stream.read
            def measured(size):
                reads.append(size)
                return read(size)
            stream.read = measured
        return stream

    monkeypatch.setattr(Path, 'open', observe)
    assert capture_tree(tmp_path) == {'tiny': b'hi'}
    assert reads == [3, 3]


@pytest.mark.parametrize('replacement', [b'', b'changed', b'xy'])
def test_capture_rejects_replacement_before_open(tmp_path, monkeypatch, replacement):
    from benchmark.adapters.protocol import file_bytes
    from forge.protocol import ContractError
    path = tmp_path / 'tiny'
    path.write_bytes(b'hi')
    changed = tmp_path / 'changed'
    changed.write_bytes(replacement)
    real = Path.open

    def replace(self, *args, **kwargs):
        if self == path:
            changed.replace(path)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', replace)
    with pytest.raises(ContractError, match='changed'):
        file_bytes(path)


def test_capture_retains_per_file_limit(tmp_path):
    from benchmark.adapters.protocol import file_bytes
    from forge.protocol import ContractError
    path = tmp_path / 'bounded'
    path.write_bytes(b'ab')
    assert file_bytes(path, limit=2) == b'ab'
    with pytest.raises(ContractError, match='bound'):
        file_bytes(path, limit=1)


def test_recapture_requires_original_bytes_and_keeps_provenance(tmp_path):
    source = fixture(tmp_path / 'source')
    (source / 'forge/.env').write_text('TEST_KEY=private-fixture')
    (source / 'benchmark/cli.py').write_text('def main(): return 0')
    frozen = freeze_source(source, tmp_path / 'first')
    record = manifest(frozen)
    assert not (frozen / 'forge/.env').exists()
    repeat = freeze_source(frozen, tmp_path / 'second', expected_manifest=record)
    assert manifest(repeat) == record
    staged = stage(repeat, tmp_path / 'logs')
    assert (staged / 'benchmark/cli.py').read_bytes() == (source / 'benchmark/cli.py').read_bytes()
    (frozen / 'forge/api.py').write_text('changed during preparation')
    with pytest.raises(ValueError, match='Frozen source'):
        freeze_source(frozen, tmp_path / 'stale', expected_manifest=record)
    assert not (tmp_path / 'stale').exists()
    verify_frozen_source(staged, record)


@pytest.mark.parametrize('change', ['extra-wheel', 'missing-entry', 'hidden-file'])
def test_consistent_hash_does_not_authorize_incomplete_or_extra_packages(tmp_path, change):
    frozen = freeze_source(fixture(tmp_path / 'source'), tmp_path / 'snapshots')
    if change == 'missing-entry':
        (frozen / 'benchmark/harbor/run_forge.py').unlink()
    elif change == 'extra-wheel':
        (frozen / 'forge/another.whl').write_bytes(b'not an approved input')
    else:
        (frozen / 'forge/.env').write_text('TEST_KEY=fixture')
    files = {p.relative_to(frozen).as_posix(): sha256(p.read_bytes()).hexdigest()
             for p in frozen.rglob('*') if p.is_file()}
    altered = {**manifest(frozen), 'files': files,
               'content_sha256': sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}
    with pytest.raises(ValueError, match='Frozen source'):
        verify_frozen_source(frozen, altered)


def test_changed_stage_is_not_replaced_or_uploaded(tmp_path, monkeypatch):
    import asyncio
    frozen = freeze_source(fixture(tmp_path / 'source'), tmp_path / 'snapshots')
    logs = tmp_path / 'logs'
    runner = agent.ForgeCodeHarborAgent(logs_dir=logs, source_dir=frozen,
        frozen_configuration=json.dumps({'source_manifest': manifest(frozen)}))
    staged = runner._stage_local_source()

    async def change_during_preparation(*args, **kwargs):
        (staged / 'forge/api.py').write_bytes(b'stale')

    class NoUpload:
        async def upload_dir(self, *args):
            pytest.fail('Only a verified directory can be uploaded')

    monkeypatch.setattr(runner, '_exec_install', change_during_preparation)
    with pytest.raises(ValueError, match='Frozen source'):
        asyncio.run(runner._prepare_install_spec(NoUpload()))
    with pytest.raises(ValueError, match='Frozen source'):
        runner._stage_local_source()
    assert (staged / 'forge/api.py').read_bytes() == b'stale'
    verify_frozen_source(frozen, manifest(frozen))
