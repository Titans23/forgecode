"""One product version across packaging and runtime; historical formats keep their identity."""
import json
from pathlib import Path
import tomllib

from forge import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_product_versions_and_local_workspace_dependency_match():
    assert __version__ == tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    for name in ('package.json', 'packaging/npm/package.json', 'packages/contracts/package.json', 'sandbox_bridge/package.json'):
        assert json.loads((ROOT / name).read_text())['version'] == __version__
    bridge = json.loads((ROOT / 'sandbox_bridge/package.json').read_text())
    assert bridge['dependencies']['@forgecode/contracts'] == __version__
    lock = json.loads((ROOT / 'package-lock.json').read_text())
    assert lock['version'] == lock['packages']['']['version'] == __version__
    package = next(item for item in tomllib.loads((ROOT / 'uv.lock').read_text())['package'] if item['name'] == 'forge-code')
    assert package['version'] == __version__


def test_export_never_labels_old_or_mixed_sessions_as_current(tmp_path):
    from forge.sessions.store import SessionJournal, SessionStore
    from forge.sessions.trajectory import journal_to_atif
    store = SessionStore(tmp_path, data_root=tmp_path.parent / (tmp_path.name + '-sessions'))
    identity = 'session-' + 'a' * 24
    journal = SessionJournal(store.directory / (identity + '.jsonl'), session_id=identity, project_root=tmp_path)
    journal.append('session_started', {'cwd': str(tmp_path), 'model': 'fixture', 'forge_version': '0.1.2'})
    journal.record_turn_started('historical fixture', None)
    journal.record_turn_cancelled('historical cancellation')
    original = journal.path.read_bytes()
    exported = journal_to_atif(journal.path)
    assert exported['agent']['version'] == '0.1.2'
    assert exported['extra']['exporter_version'] == __version__
    assert journal.path.read_bytes() == original
    # Resume through the actual ForgeCode adapter that supplies the product version.
    _, journal = store.open(identity)
    journal.record_resumed()
    exported = journal_to_atif(journal.path)
    assert exported['agent']['version'] == 'mixed'
    assert exported['extra']['recorded_agent_versions'] == ['0.1.2', __version__]
    unknown = SessionJournal(tmp_path / 'unknown.jsonl', session_id='session-' + 'b' * 24, project_root=tmp_path)
    unknown.append('session_started', {'cwd': str(tmp_path), 'model': 'fixture'})
    assert journal_to_atif(unknown.path)['agent']['version'] == 'unknown'


def test_export_identifies_a_core_writer_separately_from_forgecode(tmp_path):
    import forge_core
    from forge_core.sessions.store import SessionStore as CoreStore
    from forge.sessions.store import SessionStore
    from forge.sessions.trajectory import journal_to_atif

    scope, private = tmp_path / 'scope', tmp_path / 'data'
    core = CoreStore(scope, data_root=private)
    writer = core.create(model='fixture')
    writer.record_turn_started('old', None)
    writer.record_turn_cancelled()
    before = writer.path.read_bytes()
    exported = journal_to_atif(writer.path)
    assert exported['agent']['name'] == 'ForgeCore'
    assert exported['agent']['version'] == forge_core.__version__
    assert writer.path.read_bytes() == before
    _, app_writer = SessionStore(scope, data_root=private).open(writer.session_id)
    app_writer.record_resumed()
    mixed = journal_to_atif(writer.path)
    assert mixed['agent']['name'] == mixed['agent']['version'] == 'mixed'
    assert set(mixed['extra']['recorded_agent_versions']) == {__version__, forge_core.__version__}
