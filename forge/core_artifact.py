"""Read the reviewed Core pin and validate a wheel without importing its code."""

import base64
import csv
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from zipfile import BadZipFile, ZipFile


REPOSITORY = 'https://github.com/Titans23/forgecore'
LOCK_NAME = 'core-artifact.lock'
MAX_BYTES = 64 * 1024 * 1024


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate Core lock fields')
    return result


def parse_lock(raw):
    lock = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(lock, dict) or set(lock) != {'repository', 'version', 'commit', 'sha256', 'filename'}:
        raise ValueError('Invalid Core lock fields')
    if not all(isinstance(v, str) for v in lock.values()) or lock['repository'] != REPOSITORY:
        raise ValueError('Invalid Core repository')
    if not re.fullmatch('[0-9a-f]{40}', lock['commit']) or not re.fullmatch('[0-9a-f]{64}', lock['sha256']):
        raise ValueError('Invalid Core commit or digest')
    version = lock['version']
    if (not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+)?', version)
            or lock['filename'] != f'forge_core-{version}-py3-none-any.whl'):
        raise ValueError('Invalid Core version or wheel filename')
    return lock


# The release review authenticates this compact file-set commitment alongside
# the wheel digest. Never derive either value from a download at install time.
LAYOUT_SHA256 = '899e60e4fae95e60ca9cf6a990bd8c5f13d7f214fbd24ed881a5a0f9b543b9ab'


def _legacy(version):
    return tuple(map(int, version.split('.dev')[0].split('.'))) < (0, 1, 4)


def verify_manifest(raw, lock):
    """The build's provenance must agree with the independently reviewed consumer pin."""
    manifest = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(manifest, dict) or manifest.get('name') != 'forge-core':
        raise ValueError('Invalid Core build manifest')
    for key, expected in lock.items():
        if manifest.get(key) != expected:
            raise ValueError(f'Core build manifest differs from the reviewed {key}')
    if not _legacy(lock['version']):
        if (manifest.get('layout_version') != '1' or manifest.get('events_version') != '1'
                or manifest.get('layout_sha256') != LAYOUT_SHA256):
            raise ValueError('Core build manifest differs from the reviewed layout or event contract')


def runtime_lock():
    root = Path(__file__).resolve().parents[1]
    if (root / 'scripts/materialize_core.py').is_file():
        return parse_lock((root / LOCK_NAME).read_bytes())
    return parse_lock((Path(sys.prefix) / 'share/forge-code' / LOCK_NAME).read_bytes())


def _legacy_package():
    # Frozen for consumers of the pre-manifest layout.
    return {'forge_core/' + name for name in (
        'runtime/children.py',
        'api.py',
        'runtime/factory.py',
        'runtime/agent_loop.py',
        'runtime/deadline.py',
        'runtime/runner.py',
        'runtime/policy.py',
        'runtime/executor.py',
        'runtime/tool_batch.py',
        'runtime/ports.py',
        'observability/recorder.py',
        'observability/context_snapshots.py',
        'sessions/trajectory.py',
        'context/__init__.py',
        'context/manager.py',
        'context/compactor.py',
        'models/__init__.py',
        'models/client.py',
        'models/api.py',
        'models/capabilities.py',
        'models/routing.py',
        'models/providers/chat_stream.py',
        'models/providers/deepseek.py',
        'events/model.py',
        'events/conversation.py',
        'models/registry.py',
        'models/rate_limit.py',
        'models/health.py',
        'models/errors.py',
        'models/retry.py',
        'models/gateway.py',
        'models/providers/__init__.py',
        'models/providers/openai.py',
        'models/providers/anthropic.py',
        'models/providers/gemini.py',
        'events/__init__.py',
        'runtime/startup.py',
        'runtime/request_snapshot.py',
        'runtime/model_observation.py',
        'runtime/turn_state.py',
        'runtime/chat_stream.py',
        'runtime/capabilities.py',
        'agents.py',
        'hooks.py',
        'plugins.py',
        'observability/sanitize.py',
        'permissions/__init__.py',
        'permissions/policy.py',
        'permissions/context.py',
        'tools/__init__.py',
        'tools/registry.py',
        '__init__.py', 'py.typed', 'messages.py', 'tool_types.py', 'protocol.py', '_events.json',
        'identifiers.py', 'storage_paths.py', 'sessions/__init__.py', 'sessions/codec.py',
        'sessions/errors.py', 'sessions/store.py', 'sessions/inbox.py', 'sessions/locking.py',
        'runtime/__init__.py', 'runtime/state.py', 'observability/__init__.py',
        'observability/events.py', 'observability/usage.py', 'observability/options.py')}


def _verify_record(archive, info, required):
    record = f'{info}/RECORD'
    remaining = set(required)
    for row in csv.reader(archive.read(record).decode('utf-8').splitlines()):
        if len(row) != 3 or row[0] not in remaining:
            raise ValueError('Invalid Core RECORD entry')
        name, digest, size = row
        remaining.remove(name)
        if name == record:
            if digest or size:
                raise ValueError('Unexpected Core RECORD self-hash')
            continue
        data = archive.read(name)
        expected = base64.urlsafe_b64encode(sha256(data).digest()).rstrip(b'=').decode()
        if digest != 'sha256=' + expected or size != str(len(data)):
            raise ValueError('Core RECORD mismatch')
    if remaining:
        raise ValueError('Incomplete Core RECORD')


def _validate_archive(archive, version):
    info = f'forge_core-{version}.dist-info'
    required = {f'{info}/{name}' for name in ('METADATA', 'WHEEL', 'RECORD', 'licenses/LICENSE')}
    if _legacy(version):
        required.update(_legacy_package())
    else:
        package = {n for n in archive.namelist() if n.startswith('forge_core/') and not n.endswith('/')}
        if sha256('\n'.join(sorted(package)).encode()).hexdigest() != LAYOUT_SHA256:
            raise ValueError('Unexpected Core package layout')
        required.update(package)
    seen = set()
    entries = archive.infolist()
    if len(entries) > 4096 or sum(item.file_size for item in entries) > MAX_BYTES:
        raise ValueError('Oversized Core archive')
    for entry in entries:
        name = entry.filename
        path = PurePosixPath(name)
        kind = stat.S_IFMT(entry.external_attr >> 16)
        directory = entry.is_dir()
        if (name.casefold() in seen or name != entry.orig_filename or '\\' in name or ':' in name
                or name.startswith('/') or not path.parts or any(p.startswith('.') for p in path.parts)
                or name != path.as_posix() + ('/' if directory else '')
                or kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)):
            raise ValueError(f'Invalid Core archive path: {name}')
        seen.add(name.casefold())
        if directory:
            if entry.file_size or not any(p.startswith(name) for p in required):
                raise ValueError(f'Unexpected Core directory: {name}')
        elif name not in required:
            raise ValueError(f'Unexpected Core file: {name}')
    missing = required.difference(archive.namelist())
    if missing:
        raise ValueError(f'Missing Core files: {sorted(missing)}')
    if not _legacy(version):
        _verify_record(archive, info, required)
    meta = BytesParser().parsebytes(archive.read(f'{info}/METADATA'))
    if meta.get_all('Name') != ['forge-core'] or meta.get_all('Version') != [version]:
        raise ValueError('Core METADATA mismatch')
    expected = {
        'jsonschema==4.26.0', 'referencing>=0.37,<1',
        "anthropic>=0.116,<0.117 ; extra == 'anthropic'",
        "openai>=2.53,<3 ; extra == 'openai'",
        *(f"httpx>=0.28,<1 ; extra == '{name}'" for name in ('anthropic', 'openai', 'gemini')),
    }
    if (sorted(meta.get_all('Provides-Extra', [])) != ['anthropic', 'gemini', 'openai']
            or sorted(meta.get_all('Requires-Dist', [])) != sorted(expected)):
        raise ValueError('Core dependency metadata mismatch')
    if archive.testzip() is not None:
        raise ValueError('Corrupt Core archive')


def validate_bytes(raw, lock):
    if len(raw) > MAX_BYTES or sha256(raw).hexdigest() != lock['sha256']:
        raise ValueError('Core wheel digest mismatch')
    try:
        with ZipFile(BytesIO(raw)) as archive:
            _validate_archive(archive, lock['version'])
    except (BadZipFile, csv.Error) as error:
        raise ValueError('Invalid Core wheel') from error


def read_wheel(path, lock):
    path = Path(path)
    if path.name != lock['filename'] or not path.is_file() or path.is_symlink() or path.is_junction():
        raise ValueError(f"Expected regular locked Core wheel: {lock['filename']}")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError('Oversized Core wheel')
    raw = path.read_bytes()
    validate_bytes(raw, lock)
    return raw


def application_lock(archive, *, filename=None):
    """Read the application wheel's embedded pin and exact distribution requirement."""
    names = archive.namelist()
    if len(names) != len(set(names)) or any(p.startswith(('forge_core/', 'forge_core-')) for p in names):
        raise ValueError('Duplicate or overlapping application wheel members')
    pins = [name for name in names if name.endswith('.data/data/share/forge-code/' + LOCK_NAME)]
    metadata = [name for name in names if name.endswith('.dist-info/METADATA') and name.count('/') == 1]
    if len(pins) != 1 or len(metadata) != 1:
        raise ValueError('Application metadata or Core pin is missing or ambiguous')
    lock = parse_lock(archive.read(pins[0]))
    meta = BytesParser().parsebytes(archive.read(metadata[0]))
    versions = meta.get_all('Version', [])
    if meta.get_all('Name') != ['forge-code'] or len(versions) != 1:
        raise ValueError('Wrong application distribution identity')
    identity = 'forge_code-' + versions[0]
    if (metadata[0] != identity + '.dist-info/METADATA'
            or pins[0] != identity + '.data/data/share/forge-code/' + LOCK_NAME
            or filename is not None and filename != identity + '-py3-none-any.whl'):
        raise ValueError('Application filename or metadata differs from its identity')
    dependencies = meta.get_all('Requires-Dist', [])
    core = [item for item in dependencies if re.match(r'(?i)^forge[-_.]+core(?![\w.-])', item)]
    if ([item.replace(' ', '').lower() for item in core] != ['forge-core==' + lock['version']]
            or any('@' in item or '.core-dist' in item for item in dependencies)):
        raise ValueError('Application wheel must pin only the locked Core version')
    return lock


def verify_project_lock(root):
    """Cross-check all three reviewed inputs before copying or installing a runtime."""
    import tomllib
    root = Path(root)
    lock = parse_lock((root / LOCK_NAME).read_bytes())
    target = '.core-dist/' + lock['filename']
    project = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    deps = project['project']['dependencies']
    if (project['tool']['uv']['sources']['forge-core'] != {'path': target}
            or [p for p in deps if re.match(r'(?i)^forge[-_.]+core\b', p)] != ['forge-core==' + lock['version']]):
        raise ValueError('Core pin differs from pyproject.toml')
    packages = tomllib.loads((root / 'uv.lock').read_text(encoding='utf-8'))['package']
    apps = [p for p in packages if p['name'] == 'forge-code']
    if (len(apps) != 1 or apps[0]['version'] != project['project']['version']
            or [r for r in apps[0]['metadata']['requires-dist'] if r['name'] == 'forge-core']
            != [{'name': 'forge-core', 'path': target}]):
        raise ValueError('Application dependency differs from the Core path in uv.lock')
    items = [p for p in packages if p['name'] == 'forge-core']
    if (len(items) != 1 or items[0]['version'] != lock['version'] or items[0]['source'] != {'path': target}
            or items[0]['wheels'] != [{'filename': lock['filename'], 'hash': 'sha256:' + lock['sha256']}]):
        raise ValueError('Core pin differs from uv.lock')
    return lock
