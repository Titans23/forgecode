"""Local test selection and per-platform collection inventory. Never a CI gate."""
from collections import Counter
import json
from pathlib import Path
import sys


QUICK = (
    'tests/test_core_identity.py::test_public_values_are_reexports',
    'tests/test_dual_wheel.py::test_lock_matches_only_relative_core_and_distribution_pin',
    'tests/test_config.py::test_config_rejects_invalid_base_url',
    'tests/test_core_event_parity.py::test_event_and_payload_validation',
    'tests/runtime/test_permission_boundaries.py::test_allow_rule_cannot_authorize_a_second_uncovered_target',
    'tests/test_core_sdk.py::test_core_roundtrip_and_storage_scope',
    'tests/runtime/test_core_turn_boundary.py::test_read_only_round_trip',
)

# Explicit, conservative routes. Unmapped or shared changes require full regression.
_ROUTES = {
    'forge/config.py': ('tests/test_config.py', 'tests/test_model_selection.py', 'tests/test_cli.py'),
    'forge/runtime/model_registry.py': ('tests/test_model_selection.py', 'tests/runtime/test_model_boundary.py',
                                        'tests/runtime/test_native_providers.py', 'tests/runtime/test_transport_retry.py'),
    'forge/runtime/retry.py': ('tests/runtime/test_transport_retry.py', 'tests/runtime/test_native_providers.py',
                               'tests/runtime/test_model_client.py', 'tests/runtime/test_stream_diagnostics.py'),
    'forge/validation.py': ('tests/test_customization.py', 'tests/test_dual_wheel.py', 'tests/test_core_artifact.py'),
    'forge/delivery.py': ('tests/test_customization.py', 'tests/test_dual_wheel.py', 'tests/test_core_artifact.py'),
    'forge/cli.py': ('tests/test_cli.py', 'tests/test_stream_consumers.py', 'tests/test_core_sdk.py'),
    'evals/': ('tests/evals', 'tests/benchmark/test_runtime_entry.py'),
    'tests/evals/git_fixtures.py': ('tests/evals',),
    'benchmark/adapters/protocol.py': ('tests/benchmark', 'tests/implementation/integration/test_benchmark_adapters.py',
                                       'tests/implementation/integration/test_frozen_runspec.py'),
    'scripts/impl.py': ('tests/implementation/unit',),
    'scripts/evidence_gate.py': ('tests/implementation/unit',),
    'scripts/feedback.py': ('tests/implementation/unit',),
}


def related(root, changes):
    targets = list(QUICK)
    if not changes:
        return ['tests']
    for value in changes:
        file = (root / value).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            return ['tests']
        name = file.relative_to(root).as_posix()
        if (name.startswith('tests/') and file.match('test_*.py')
                and 'fixtures' not in file.relative_to(root).parts and not name.startswith('tests/native/')):
            targets.append(name)
            continue
        group = _ROUTES.get(name) or _ROUTES.get(name.split('/')[0] + '/')
        if group is None:
            return ['tests']
        targets.extend(group)
    # Avoid collecting the same function via a node ID and its file or directory.
    unique = dict.fromkeys(targets)
    return [t for t in unique if not any(t.startswith((p + '/', p + '::')) for p in unique)]


LAYERS = {'unit', 'filesystem', 'process', 'integration', 'evaluation', 'contract', 'packaging', 'native'}


def category(nodeid, fixtures, override=None):
    """Describe work for timing and scheduling. A label never authorizes omission."""
    path = nodeid.split('::', 1)[0]
    module = path.rsplit('/', 1)[-1]
    if path.startswith('tests/native/'):
        return 'native'
    if override is not None:
        if override not in LAYERS - {'native'}:
            raise ValueError(f'Unknown or reserved test layer: {override}')
        return override
    if module in {'test_npm_archive.py', 'test_bridge_assets.py', 'test_core_release.py',
                  'test_core_artifact.py', 'test_dual_wheel.py', 'test_release_version.py'}:
        return 'packaging'
    if module in {'test_contracts.py', 'test_contracts_parity.py', 'test_core_identity.py',
                  'test_core_event_parity.py', 'test_architecture_boundaries.py', 'test_contract_module_boundaries.py'}:
        return 'contract'
    if path.startswith(('tests/benchmark/', 'tests/evals/')):
        return 'evaluation'
    if any(k in nodeid for k in ('process', 'command_jobs', 'cleanup_receipt', 'worker',
                                  'fresh_interpreter', 'lost_command_receipt', 'deadline_stops_owned_command')):
        return 'process'
    if (path.startswith(('tests/implementation/integration/', 'tests/implementation/portable/'))
            or module in {'test_customization.py', 'test_api.py', 'test_cli.py', 'test_terminal.py',
                          'test_m2_agent_loop.py', 'test_workspace_completion.py', 'test_sandbox_modes.py'}):
        return 'integration'
    if 'tmp_path' in fixtures or 'tmp_path_factory' in fixtures or 'test_config' in path:
        return 'filesystem'
    return 'unit'


def item_layer(item):
    markers = getattr(item, 'iter_markers', None)
    mark = next(markers('forge_layer'), None) if markers else None
    if mark is not None and (len(mark.args) != 1 or mark.kwargs or not isinstance(mark.args[0], str)):
        raise ValueError('forge_layer requires a single layer name')
    return category(item.nodeid, item.fixturenames, mark.args[0] if mark else None)


def junit_id(nodeid):
    """Match pytest's JUnit class/name pair, keeping any :: inside parameters."""
    address, bracket, params = nodeid.partition('[')
    path, *classes, test = address.split('::')
    return '.'.join([path.removesuffix('.py').replace('/', '.'), *classes]), test + bracket + params


def pytest_addoption(parser):
    parser.addoption('--forge-inventory', help='Write test IDs and scheduling hints before running')


def pytest_collection_finish(session):
    target = session.config.getoption('--forge-inventory')
    if not target:
        return
    rows = {item.nodeid: item_layer(item) for item in session.items}
    if len(rows) != len(session.items):
        raise ValueError('Duplicate test IDs in selected suite')
    Path(target).write_text(json.dumps({
        'platform': sys.platform, 'counts': dict(Counter(rows.values())), 'tests': rows,
    }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
