"""Application RPC contracts and compatibility imports for shared event validation."""

from enum import StrEnum
from hashlib import sha256
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from forge_core.protocol import (
    MAX_FRAME_BYTES as MAX_FRAME_BYTES,
    MAX_DEPTH as MAX_DEPTH,
    MAX_SAFE_INTEGER as MAX_SAFE_INTEGER,
    ContractError as ContractError,
    strict_loads as strict_loads,
    canonical_hash as canonical_hash,
    validate_event as validate_event,
    EVENTS as EVENTS,
    check_tree as check_tree,
    absolute_references as absolute_references,
    compiled_schema as compiled_schema,
)

_check_tree = check_tree
_absolute_references = absolute_references

_source = (Path(__file__).parent / 'application' / '_generated_contracts.json').read_text(encoding='utf-8')
_BUNDLE = json.loads(_source)
_MANIFEST_HASH = sha256(_source.encode('utf-8')).hexdigest()
del _source
METHODS = _BUNDLE['methods']
BRIDGE_METHODS = _BUNDLE['bridge_methods']
_SCHEMAS = _BUNDLE['schemas']
ErrorKind = StrEnum('ErrorKind', {kind: kind for kind in _SCHEMAS['business-error']['properties']['data']['properties']['kind']['enum']})
_REGISTRY = Registry().with_resources((schema['$id'], Resource.from_contents(schema)) for schema in _SCHEMAS.values())
_VALIDATORS = {}


def manifest_hash():
    """The handshake identifies the exact bundle loaded by these validators."""
    return _MANIFEST_HASH


def _compiled_schema(key):
    if key == 'event-envelope' or key.startswith('event.'):
        return compiled_schema(key)
    return _SCHEMAS[key]


def validate(name: str, value):
    _check_tree(value)
    return _validate_contract(name, value)


def _validate_contract(name: str, value):
    """Validate an already checked JSON tree; callers must check the full value first."""
    key = name.removeprefix('schemas/').removesuffix('.schema.json')
    if key not in _VALIDATORS:
        if key not in _SCHEMAS:
            raise ContractError('Unknown contract schema')
        _VALIDATORS[key] = Draft202012Validator(_compiled_schema(key), registry=_REGISTRY, format_checker=FormatChecker())
    error = next(_VALIDATORS[key].iter_errors(value), None)
    if error:
        # Do not include payload values, secrets, or jsonschema's full instance in errors.
        raise ContractError(f'Contract {key}: {error.validator} failed at /' + '/'.join(map(str, error.absolute_path)))
    if key == 'run-spec':
        if set(value['dataset']['task_ids']) != set(value['dataset']['task_revisions']):
            raise ContractError('Task revisions must match the selected task set')
        if value['budget']['trial_wall_seconds'] < value['budget']['attempt_wall_seconds']:
            raise ContractError('Trial wall budget cannot be smaller than attempt budget')
    if key == 'bundle-manifest':
        paths = [entry['path'].lower() for entry in value['contents']]
        if len(paths) != len(set(paths)):
            raise ContractError('Bundle content paths conflict')
        if sum(entry['size_bytes'] for entry in value['contents']) != value['total_size_bytes']:
            raise ContractError('Bundle total size differs from content inventory')
    if key in ('evaluation.validate.request', 'evaluation.create_run.request'):
        validate('run-spec', value['spec'])
    if key == 'bundle.export.result':
        validate('bundle-manifest', value['manifest'])
    if key == 'event-notification' and len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > 65536:
        raise ContractError('Event batch exceeds 64 KiB')
    return value


def validate_request(request, principal: str):
    validate('rpc-request', request)
    method = METHODS.get(request['method'])
    if method is None:
        raise ContractError('Unknown RPC method', kind='NOT_FOUND', code=-32601)
    if principal not in ('main', 'renderer') or (method['audience'] == 'main' and principal != 'main'):
        raise ContractError('Method requires a trusted Main channel', kind='UNAUTHORIZED', code=-32010)
    if method['mutation'] and 'id' not in request:
        raise ContractError('Mutation requires a request ID')
    validate(method['request_schema'], request['params'])
    return request
