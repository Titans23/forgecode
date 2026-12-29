import json
from pathlib import Path
import shutil
import subprocess

from forge.application.models import ContractError, ErrorKind, canonical_hash, strict_loads, validate, validate_request

ROOT = Path(__file__).resolve().parents[3]


def test_python_and_typescript_validate_the_same_real_fixtures_and_hash():
    directory = ROOT / 'contracts/v1'
    manifest = json.loads((directory / 'examples.manifest.json').read_text())
    cases = [{'schema': item['schema'], 'raw': (directory / item['example']).read_text(encoding='utf-8')}
             for item in manifest['examples']]
    cases += [{'schema': item['schema'], 'raw': json.dumps(item['value'])}
              for item in json.loads((directory / 'method-fixtures.json').read_text())['cases']]
    cases += [{'schema': item['schema'], 'raw': json.dumps(item['value'])}
              for item in json.loads((directory / 'additional-fixtures.json').read_text())['cases']]
    from copy import deepcopy
    # The historical wire format remains readable. No execution capability is advertised.
    features = ('read_isolation', 'write_isolation', 'direct_network_isolation', 'dns_isolation',
                'socket_isolation', 'process_cleanup', 'memory', 'disk', 'pids')
    capability = {'platform': 'unsupported', 'backend': 'strict-unavailable', 'backend_version': 'unavailable',
        'read_isolation': 'unavailable', 'write_isolation': False, 'direct_network_isolation': False,
        'dns_isolation': False, 'socket_isolation': False, 'process_cleanup': False,
        'resource_enforcement': {k: 'unavailable' for k in ('memory', 'disk', 'pids')},
        'readiness': 'unavailable', 'issues': ['Unsupported'], 'measured_at_utc': '2026-01-01T00:00:00Z',
        'verification': {k: {'status': 'unsupported', 'evidence_refs': []} for k in features}}
    cases.append({'schema': 'capability-report', 'raw': json.dumps(capability)})
    for invalid in ({'status': 'verified', 'evidence_refs': []}, {'status': 'invented', 'evidence_refs': ['x']},
                    {'status': 'unsupported', 'evidence_refs': [], 'permission': True}):
        value = deepcopy(capability)
        value['verification']['dns_isolation'] = invalid
        cases.append({'schema': 'capability-report', 'raw': json.dumps(value)})
    cases += [{'schema': None, 'raw': raw} for raw in [
        '{"a":1,"a":2}', '{"x":NaN}', '{"x":1e999}', '"\\ud800"',
        '[' * 33 + '0' + ']' * 33, '{"n":9007199254740992}',
        '"' + 'x' * 1048576 + '"', '{"n":1.0}',
    ]]
    command = {'mode': 'argv', 'argv': ['program', ''], 'cwd': str(ROOT), 'environment': {},
               'deadline_utc': '2026-10-07T00:00:00Z', 'output_limit_bytes': 1024}
    cases += [{'schema': 'command-spec', 'raw': json.dumps(command)},
              {'schema': 'command-spec', 'raw': json.dumps({**command, 'argv': ['']})}]
    value = {'budget': '2.5', '\U00010000': [1, 2], '\ue000': '中文'}
    requests = []
    for fixture in json.loads((directory / 'method-fixtures.json').read_text())['cases']:
        if fixture['expected'] != 'valid' or not fixture['schema'].endswith('.request'):
            continue
        for principal in ('main', 'renderer'):
            requests.append({'request': {'jsonrpc': '2.0', 'id': 'r1', 'method': fixture['schema'].removesuffix('.request'), 'params': fixture['value']}, 'principal': principal})
    for method in ('__proto__', 'constructor', 'unknown'):
        requests.append({'request': {'jsonrpc': '2.0', 'id': 'r1', 'method': method, 'params': {}}, 'principal': 'renderer'})
    node = shutil.which('node')
    assert node, 'Contract parity requires the Node development toolchain.'
    result = subprocess.run([node, str(ROOT / 'packages/contracts/dist/index.js'), '--verify-fixtures'],
                            input=json.dumps({'cases': cases, 'hash_value': value, 'requests': requests}, ensure_ascii=False),
                            capture_output=True, text=True, encoding='utf-8', cwd=ROOT)
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    expected = []
    for case in cases:
        try:
            payload = strict_loads(case['raw'])
            if case['schema']:
                validate(case['schema'], payload)
            expected.append(True)
        except ContractError:
            expected.append(False)
    assert actual['valid'] == expected
    assert actual['hash'] == canonical_hash(value)
    assert actual['error_kinds'] == [kind.value for kind in ErrorKind]
    expected_requests = []
    for item in requests:
        try:
            validate_request(item['request'], item['principal'])
            expected_requests.append('valid')
        except ContractError as error:
            expected_requests.append(error.kind)
    assert actual['requests'] == expected_requests


def test_lightweight_policy_uses_shared_contract_without_srt():
    policy = json.loads((ROOT/'contracts/v1/examples/sandbox-policy.valid.json').read_text(encoding='utf-8'))
    policy['filesystem']['read_mode'] = 'host_default'
    policy['network'].update(mode='inherit', allowed_domains=[], dns_isolation_required=False)
    from forge.permissions.workspace import require_workspace_policy
    require_workspace_policy(policy)
    program = """import fs from 'node:fs';
import {validate} from './packages/contracts/dist/index.js';
const policy=JSON.parse(fs.readFileSync(0,'utf8'));validate('sandbox-policy',policy);console.log(JSON.stringify(policy));"""
    result=subprocess.run([shutil.which('node'),'--input-type=module','-e',program],input=json.dumps(policy),
        capture_output=True,text=True,encoding='utf-8',cwd=ROOT,timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == policy


def test_detached_contract_package_reads_its_own_schema_and_rejects_build_drift(tmp_path):
    from hashlib import sha256
    from scripts.check_contracts import generated_files
    from forge.engine.methods import manifest_hash

    package = ROOT / 'packages/contracts'
    source = ROOT / 'forge/application/_generated_contracts.json'
    assert not (package / 'src/generated/schemas.json').exists()
    emitted = generated_files()
    assert emitted == generated_files()
    raw = source.read_bytes()
    assert raw == emitted[source].encode() == (package / 'dist/generated/schemas.json').read_bytes()
    assert sha256(raw).hexdigest() == manifest_hash()

    # Check the actual npm file selection, including workspace ignore rules.
    import tarfile
    command = [shutil.which('npm'), 'pack', '--workspace', '@forgecode/contracts',
               '--offline', '--ignore-scripts', '--pack-destination', str(tmp_path), '--json']
    packed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
    archive, = json.loads(packed.stdout)
    with tarfile.open(tmp_path / archive['filename']) as tar:
        files = {member.name for member in tar.getmembers() if member.isfile()}
        assert all(name == 'package/package.json' or name.startswith('package/dist/') for name in files)
        for entry in json.loads((package / 'package.json').read_bytes())['exports'].values():
            assert all('package/' + name.removeprefix('./') in files for name in entry.values())
        assert tar.extractfile('package/dist/generated/schemas.json').read() == raw

    # Copy only compiled consumers. They must work before a source tree exists.
    detached = tmp_path / 'packages/contracts'
    shutil.copytree(package / 'dist', detached / 'dist')
    shutil.copy2(package / 'package.json', detached)
    program = """import { METHODS, EVENTS, MANIFEST_HASH } from './dist/core.js';
console.log(JSON.stringify([Object.keys(METHODS).sort(), Object.keys(EVENTS).sort(), MANIFEST_HASH]));"""
    proc = subprocess.run([shutil.which('node'), '--input-type=module', '-e', program],
                          cwd=detached, capture_output=True, text=True, check=True, timeout=20)
    bundle = json.loads(raw)
    assert json.loads(proc.stdout) == [sorted(bundle['methods']), sorted(bundle['events']), manifest_hash()]

    shutil.copy2(package / 'emit.mjs', detached)
    damaged = tmp_path / 'forge/application/_generated_contracts.json'
    damaged.parent.mkdir(parents=True)
    damaged.write_bytes(raw + b' ')
    proc = subprocess.run([shutil.which('node'), 'emit.mjs'], cwd=detached,
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode != 0 and 'schemas and generated types differ' in proc.stderr
    assert (detached / 'dist/generated/schemas.json').read_bytes() == raw
