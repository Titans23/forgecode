"""Standard ZIP/source delivery with explicit files, dependency pins and receipts."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit
import zipfile

from forge.agents import AgentDefinition
from forge.core_artifact import application_lock, read_wheel, runtime_lock, validate_bytes
from forge.validation import bindings, dependency_versions, digest, plugin_files, relative_file, validate_acceptance


def portable(value):
    """Reject literal credentials in configuration. References remain ordinary strings."""
    if isinstance(value, dict):
        for key, item in value.items():
            secret = re.search(r'(^|_)(api_key|password|secret|token|credential|authorization)($|_)', key, re.I)
            if secret and not key.endswith(('_env', '_ref')) and item:
                raise ValueError(f'Use a credential environment reference for {key}')
            portable(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            portable(item)
    elif isinstance(value, str) and value.startswith(('https://', 'http://')):
        url = urlsplit(value)
        if url.username or url.password or url.query or url.fragment:
            raise ValueError('Portable endpoints must not embed credentials or query parameters')


def load_definition(path, *, trust=False):
    path = Path(path).resolve(strict=True)
    value = json.loads(path.read_text(encoding='utf-8'))
    agent = AgentDefinition.from_dict(value.get('agent', value))
    specs = []
    for spec in agent.plugins:
        source = spec.source if spec.source.startswith('entrypoint:') else str((path.parent / spec.source).resolve(strict=True))
        specs.append(replace(spec, source=source, trusted=trust))
    return replace(agent, plugins=tuple(specs))


def _wheel_source(wheel, package):
    prefix = package + '/'
    return digest({name.removeprefix(prefix): sha256(wheel.read(name)).hexdigest()
                   for name in wheel.namelist() if name.startswith(prefix)
                   and Path(name).suffix in {'.py', '.md', '.json', '.sql', '.typed'}
                   and '_sandbox' not in PurePosixPath(name).parts and '__pycache__' not in PurePosixPath(name).parts})


def _check_pair(sdk, core, sdk_hash, core_hash):
    with zipfile.ZipFile(BytesIO(sdk)) as wheel:
        lock = application_lock(wheel)
        if _wheel_source(wheel, 'forge') != sdk_hash:
            raise ValueError('SDK wheel source does not match the checked runtime')
    validate_bytes(core, lock)
    with zipfile.ZipFile(BytesIO(core)) as wheel:
        if _wheel_source(wheel, 'forge_core') != core_hash:
            raise ValueError('Core wheel source does not match the checked runtime')
    return lock


def _validate_delivery_runtime(manifest, files):
    artifacts = manifest.get('runtime_wheels')
    included = {name for name in files if name.endswith('.whl')}
    if manifest.get('sdk_artifact') == 'preinstalled' and artifacts == {} and not included:
        return
    if (manifest.get('sdk_artifact') != 'included' or not isinstance(artifacts, dict)
            or set(artifacts) != {'forge-code', 'forge-core'}):
        raise ValueError('Delivery requires both SDK and Core wheels')
    sdk, core = artifacts['forge-code'], artifacts['forge-core']
    if (len(included) != 2 or {sdk, core} != included or not sdk.startswith('artifacts/forge_code-')
            or not core.startswith('artifacts/forge_core-')):
        raise ValueError('Delivery requires both SDK and Core wheels')
    lock = _check_pair(files[sdk], files[core], manifest['sdk_source_hash'], manifest['core_source_hash'])
    lines = files['requirements.lock'].decode('utf-8').splitlines()
    if (core != 'artifacts/' + lock['filename'] or
            any(lines.count('./' + name) != 1 for name in included)
            or any(re.match(r'(?i)^forge[-_.]+(?:core|code)\b', line.strip()) for line in lines)):
        raise ValueError('Delivery wheel paths do not match the dependency lock')


def export_agent(definition, acceptance, destination, *, receipt=None, models=None, sdk_wheel=None):
    acceptance = validate_acceptance(acceptance)
    portable(definition.as_dict())
    portable(models or {})
    portable(acceptance)
    current = bindings(definition, acceptance)
    files, specs = {}, []
    for index, spec in enumerate(definition.plugins):
        if spec.source.startswith('entrypoint:'):
            specs.append(replace(spec, trusted=False))
            continue
        root = f'plugins/{index}'
        for name, raw in plugin_files(spec.source).items():
            # Selected source is public delivery material; common embedded key forms are rejected.
            if re.search(rb'(?:api[_-]?key|password|secret|access[_-]?token)\s*[=:]\s*[\x22\x27][^\x22\x27\r\n]{4,}', raw, re.I):
                raise ValueError(f'Possible embedded credential in {name}; use environment references')
            files[f'{root}/{name}'] = raw
        specs.append(replace(spec, source=root, trusted=False))
    agent = replace(definition, plugins=tuple(specs))
    delivery_dependencies = dependency_versions(definition, sdk_extras=('cli', 'validation') if sdk_wheel else ())
    artifacts = {}
    if sdk_wheel:
        sdk_wheel = Path(sdk_wheel)
        if sdk_wheel.suffix != '.whl' or not sdk_wheel.name.startswith('forge_code-'):
            raise ValueError('SDK artifact must be a standard wheel')
        lock = runtime_lock()
        core_wheel = sdk_wheel.parent / lock['filename']
        if not core_wheel.exists():
            core_wheel = Path(__file__).resolve().parents[1] / '.core-dist' / lock['filename']
        sdk = sdk_wheel.read_bytes()
        core = read_wheel(core_wheel, lock)
        if _check_pair(sdk, core, current['sdk'], current['core']) != lock:
            raise ValueError('The SDK wheel requires a different Core build')
        artifacts = {'forge-code': 'artifacts/' + sdk_wheel.name, 'forge-core': 'artifacts/' + core_wheel.name}
        relative_file(artifacts['forge-code'])
        files[artifacts['forge-code']] = sdk
        files[artifacts['forge-core']] = core
    requirements = ''.join(('./' + artifacts[name] if name in artifacts else f'{name}=={version}') + '\n'
                           for name, version in delivery_dependencies.items())
    files['requirements.lock'] = requirements.encode()
    files['agent.json'] = json.dumps(agent.as_dict(), indent=2).encode()
    files['acceptance.json'] = json.dumps(acceptance, indent=2).encode()
    files['models.json'] = json.dumps(models or {}, indent=2).encode()
    if receipt:
        if receipt.get('bindings') != current:
            raise ValueError('Receipt is stale for this source/configuration/acceptance')
        # No raw candidate output, sessions or environment values are exported.
        public_receipt = {k: receipt.get(k) for k in ('schema_version', 'status', 'bindings', 'environment', 'source_unchanged')}
        public_receipt.update(interface={'status': receipt.get('interface', {}).get('status', 'unverified')},
                              business={'status': receipt.get('business', {}).get('status', 'unverified')},
                              model_evaluation={'status': 'unverified', 'api_calls': 0})
        files['validation.json'] = json.dumps(public_receipt, indent=2).encode()
    manifest = {'schema_version': 'forge.agent.delivery.v2', 'agent': 'agent.json', 'acceptance': 'acceptance.json',
        'dependencies': 'requirements.lock', 'sdk_source_hash': current['sdk'],
        'core_source_hash': current['core'], 'runtime_wheels': artifacts,
        'sdk_artifact': 'included' if sdk_wheel else 'preinstalled',
        'files': {name: sha256(raw).hexdigest() for name, raw in files.items()},
        'validation': 'source-environment evidence only; import requires fresh checks',
        'credentials': 'environment references only; no settings, environment files or sessions collected'}
    files['manifest.json'] = json.dumps(manifest, indent=2).encode()
    destination = Path(destination)
    with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    return manifest


def import_agent(archive_path, destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError('Import requires a new directory')
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        names = [i.filename for i in entries]
        if len(set(n.casefold() for n in names)) != len(names) or len(names) > 2000 or sum(i.file_size for i in entries) > 50_000_000:
            raise ValueError('Duplicate or oversized delivery entries')
        for item in entries:
            relative_file(item.filename)
            if item.is_dir() or (item.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError('Delivery entries must be regular files')
        files = {name: archive.read(name) for name in names}
    manifest = json.loads(files.pop('manifest.json'))
    if manifest.get('schema_version') not in {'forge.agent.delivery.v1', 'forge.agent.delivery.v2'} or manifest.get('files') != {
            name: sha256(raw).hexdigest() for name, raw in files.items()}:
        raise ValueError('Delivery manifest does not match artifact bytes')
    if manifest['schema_version'] == 'forge.agent.delivery.v2':
        _validate_delivery_runtime(manifest, files)
    agent = AgentDefinition.from_dict(json.loads(files['agent.json']))
    portable(agent.as_dict())
    portable(json.loads(files['models.json']))
    validate_acceptance(json.loads(files['acceptance.json']))
    for spec in agent.plugins:
        if spec.trusted:
            raise ValueError('Imported plugins must remain disabled/untrusted')
        if not spec.source.startswith('entrypoint:'):
            relative_file(spec.source)
            if spec.source + '/forge-plugin.json' not in files:
                raise ValueError('Plugin source is missing from delivery')
    destination.mkdir(parents=True)
    for name, raw in files.items():
        target = destination.joinpath(*PurePosixPath(name).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    (destination / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return {'status': 'imported', 'directory': str(destination), 'plugins_enabled': False,
            'validation': 'unverified', 'next': 'Install requirements.lock with pip/uv; configure referenced credentials; agent check --trust'}
