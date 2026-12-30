"""Plan changes and inventory actual tests. Selection alone never certifies a gate."""
from collections import Counter
import json
import os
from pathlib import Path
import sys
import re
import subprocess


QUICK = (
    'tests/test_core_identity.py::test_public_values_are_reexports',
    'tests/test_dual_wheel.py::test_lock_matches_only_relative_core_and_distribution_pin',
    'tests/test_config.py::test_config_rejects_invalid_base_url',
    'tests/test_core_event_parity.py::test_event_and_payload_validation',
    'tests/runtime/test_permission_boundaries.py::test_allow_rule_cannot_authorize_a_second_uncovered_target',
    'tests/test_core_sdk.py::test_core_roundtrip_and_storage_scope',
    'tests/runtime/test_core_turn_boundary.py::test_read_only_round_trip',
)

# Explicit local smoke checks. Parameterized tests run all rows unless a row is named.
_RUNNER = 'tests/evals/test_runner.py'
_NATIVE = 'tests/evals/test_native_swe.py'
_PLUGINS = 'tests/test_customization.py'
_FOCUSED = {
    _RUNNER: (
        'test_cached_projects_do_not_share_git_state_or_hidden_files',
        'test_load_case_validates_real_yaml',
        'test_prepared_fixture_uses_commit_and_hides_tests',
        'test_run_case_passes_with_fake_agent_and_independent_hidden_test',
        'test_public_prompt_distinguishes_syntax_and_forbidden_test_edits',
        'test_eval_repair_is_explicit_bounded_integer_with_zero_default',
        'test_restricted_evaluation_never_falls_back_or_requests_model',
        'test_cancelled_model_closes_client_and_persists_failed_attempt',
        'test_fixture_scope_cannot_escape_owned_directory',
        'test_router_initialization_failure_closes_already_created_model',
        'test_hidden_restore_rejects_agent_created_hardlink',
        'test_run_case_preserves_trajectory_when_model_fails',
        'test_missing_yaml_explains_local_case_extra',
    ),
    _NATIVE: (
        'test_native_case_preserves_explicit_behavior_requirements',
        'test_shared_runner_independent_grading_and_invalid_attempts[correct]',
        'test_candidate_roundtrip_preserves_additions_deletions_and_content_hashes',
        'test_shared_factory_zero_retries_makes_one_transport_attempt',
    ),
    _PLUGINS: (
        'test_independent_business_check_and_layered_expiration',
        'test_import_rejects_traversal_before_creating_destination',
        'test_cli_requires_explicit_trust',
        'test_restricted_development_stops_before_writing_or_requesting_a_model',
        'test_development_requires_separate_host_opt_in',
    ),
}


def focused_groups(root, changes):
    """Keep module ownership disjoint. Broader changes take precedence over smoke IDs."""
    extra = related(root, changes) if changes else []
    if extra == ['tests']:
        return [extra]
    targets = _unique([*extra, *(f'{path}::{name}' for path, names in _FOCUSED.items() for name in names)])
    groups = [[], [], []]
    for target in targets:
        path = target.partition('::')[0]
        index = 0 if path in (_RUNNER, 'tests/evals') else 1 if path == _NATIVE else 2
        groups[index].append(target)
    return [group for group in groups if group]


_PROVIDER_CHECKS = (
    _RUNNER + '::test_run_case_passes_with_fake_agent_and_independent_hidden_test',
    _RUNNER + '::test_provider_configuration_uses_shared_resolver_and_factory',
    _RUNNER + '::test_case_opt_in_behavior_policy_reaches_real_shared_completion_gate',
)

# Explicit, conservative routes. Unmapped or shared changes require full regression.
_ROUTES = {
    'forge/development.py': (_PLUGINS, 'tests/test_plugins.py'),
    'forge/plugin_cli.py': ('tests/test_customization.py', 'tests/test_plugins.py', 'tests/test_cli.py'),
    'forge/tools/finish.py': ('tests/tools/test_finish.py', 'tests/runtime/test_workspace_completion.py',
                              'tests/runtime/test_turn_contract.py'),
    'forge/tools/search.py': ('tests/tools/test_filesystem_search.py', 'tests/tools/test_search_budget.py',
                              'tests/runtime/test_permission_boundaries.py'),
    'forge/config.py': (*_PROVIDER_CHECKS, 'tests/test_config.py', 'tests/test_model_selection.py', 'tests/test_cli.py'),
    'forge/coding/model_strategy.py': ('tests/test_model_selection.py', 'tests/subagents/test_explore.py',
                                       'tests/test_core_identity.py', 'tests/runtime/test_shared_usage.py'),
    'forge/runtime/model_registry.py': ('tests/test_model_selection.py', 'tests/runtime/test_model_boundary.py',
                                        'tests/runtime/test_native_providers.py', 'tests/runtime/test_transport_retry.py'),
    'forge/runtime/providers.py': (*_PROVIDER_CHECKS,
                                   'tests/runtime/test_transport_retry.py', 'tests/runtime/test_native_providers.py',
                               'tests/runtime/test_model_client.py', 'tests/runtime/test_stream_diagnostics.py'),
    'forge/validation.py': ('tests/test_customization.py', 'tests/test_dual_wheel.py', 'tests/test_core_artifact.py'),
    'forge/delivery.py': ('tests/test_customization.py', 'tests/test_dual_wheel.py', 'tests/test_core_artifact.py'),
    'forge/cli.py': ('tests/test_cli.py', 'tests/test_stream_consumers.py', 'tests/test_core_sdk.py',
                     'tests/sessions/test_sandbox_modes.py::test_missing_component_preserves_file_policy_and_resumed_restrictions',
                     'tests/sessions/test_sandbox_modes.py::test_resume_replays_mode_and_approval_without_leaking_to_new_session'),
    'evals/': ('tests/evals', 'tests/benchmark/test_runtime_entry.py'),
    'benchmark/adapters/protocol.py': ('tests/benchmark', 'tests/implementation/integration/test_benchmark_adapters.py',
                                       'tests/implementation/integration/test_frozen_runspec.py'),
    'scripts/impl.py': ('tests/implementation/unit',),
    'scripts/evidence_gate.py': ('tests/implementation/unit',),
    'scripts/feedback.py': ('tests/implementation/unit',),
}


# Paths explicitly covered by focused regression. Local related() may be
# narrower than CI, e.g. model and shared configuration changes always go full.
_FAST = {name: _ROUTES[name] for name in (
    'forge/cli.py', 'forge/validation.py', 'forge/delivery.py', 'forge/plugin_cli.py',
    'forge/tools/search.py', 'benchmark/adapters/protocol.py')}
_FAST['forge/cli.py'] = tuple(dict.fromkeys(t.split('::')[0] for t in _ROUTES['forge/cli.py']))
_DOCS = {'README.md', 'docs/README.md', 'docs/install/terminal-quickstart.md',
         'docs/implementation/architecture.md', 'benchmark/README.md',
         'docs/architecture-guide.html', 'docs/architecture-overview.svg', 'docs/why-forgecode.html'}
_TEST_AREAS = {'tests/tools', 'tests/skills', 'tests/context', 'tests/tasks'}
_FOCUSED_TESTS = {'tests/test_cli.py', 'tests/test_plugins.py', 'tests/test_stream_consumers.py',
                  'tests/test_customization.py', 'tests/test_terminal.py',
                  'tests/runtime/test_turn_contract.py', 'tests/sessions/test_lifecycle.py',
                  'tests/benchmark/test_uv_bootstrap.py',
                  'tests/benchmark/test_driver_lifecycle.py'}


def _unique(targets):
    unique = dict.fromkeys(targets)
    return [t for t in unique if not any(t.startswith((p + '/', p + '::')) for p in unique)]


def ci_plan(root, changes):
    """Accept only regular, known added/modified files. Unknown risk expands."""
    files = sorted(changes)
    def result(mode, reason, targets=()):
        return {'mode': mode, 'reason': reason, 'changes': files, 'targets': list(targets)}
    if not files:
        return result('full', 'No verified change range')
    targets = list(QUICK)
    areas = set()
    for status, name in files:
        path = root / name
        if (status not in {'A', 'M'} or not path.is_file() or path.resolve() != path
                or not path.is_relative_to(root) or '..' in path.parts or '\\' in name):
            return result('full', 'Deleted, moved or untrusted input')
        if name in _DOCS:
            continue
        if name in _FAST:
            targets.extend(_FAST[name])
            areas.add(name)
        elif ((name in _FOCUSED_TESTS or path.relative_to(root).parent.as_posix() in _TEST_AREAS)
              and re.fullmatch(r'test_[a-zA-Z0-9_]+\.py', path.name)):
            targets.append(name)
            areas.add(name)
        else:
            return result('full', 'Shared or unmapped path: ' + name)
    if not areas:
        return result('docs', 'Documentation only')
    # An implementation and its direct tests are one change, independent
    # changes use the complete gate regardless of Git's path ordering.
    covered = {test for name in areas for test in _FAST.get(name, ())}
    independent = [p for p in areas if not any(p == t or p.startswith(t + '/') for t in covered)]
    selected = _unique(targets)
    if len(independent) != 1 or not all((root / t.split('::')[0]).exists() for t in selected):
        return result('full', 'Multiple areas or missing regression targets')
    return result('fast', 'Focused checks for ' + independent[0], selected)


def plan_range(root, base, head='HEAD'):
    """Diff against the exact pushed/merged tree. No shell or revision expressions."""
    if not re.fullmatch('[0-9a-f]{40}', base or '') or not (head == 'HEAD' or re.fullmatch('[0-9a-f]{40}', head)):
        return ci_plan(root, [])
    try:
        subprocess.run(['git', 'merge-base', '--is-ancestor', base, head], cwd=root, check=True,
                       capture_output=True, timeout=20)
        raw = subprocess.check_output(['git', 'diff', '--no-ext-diff', '--no-renames', '--name-status',
                                       '-z', base, head, '--'], cwd=root, timeout=20)
        fields = raw.decode().split('\0')
        if fields.pop() or len(fields) % 2:
            return ci_plan(root, [])
        return ci_plan(root, zip(fields[::2], fields[1::2]))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ci_plan(root, [])


def workflow_plan(root, env):
    event = env.get('GITHUB_EVENT_NAME')
    if event not in {'push', 'pull_request'} or env.get('GITHUB_REF', '').startswith('refs/tags/'):
        return ci_plan(root, [])
    try:
        data = json.loads(Path(env['GITHUB_EVENT_PATH']).read_bytes())
        base = data['before'] if event == 'push' else data['pull_request']['base']['sha']
        if data.get('forced') or data.get('deleted'):
            return ci_plan(root, [])
        return plan_range(root, base)
    except (OSError, KeyError, TypeError, ValueError):
        return ci_plan(root, [])


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Duplicate field or task ID in progress.json')
    return fields


def read_progress(root):
    """The status command and both CI checks consume the same task graph."""
    directory = root / 'docs/implementation'
    progress = json.loads((directory / 'progress.json').read_bytes(), object_pairs_hook=_unique_fields)
    tasks = progress.get('tasks')
    if not isinstance(tasks, dict) or not tasks or progress.get('current_task') not in tasks:
        raise ValueError('Missing tasks or unknown current task')
    chapters = set(re.findall(r'^## (\d+)\.', (directory / 'architecture.md').read_text('utf-8'), re.M))
    for key, task in tasks.items():
        if not isinstance(task, dict) or not task.get('title') or not task.get('implementation_status'):
            raise ValueError(f'Incomplete task: {key}')
        for field in ('depends_on', 'verification_suites', 'evidence_ids'):
            values = task.get(field)
            if (not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values)
                    or len(set(values)) != len(values)):
                raise ValueError(f'Invalid {field} for {key}')
        if not task['verification_suites']:
            raise ValueError(f'Missing verification suites for {key}')
        refs = task.get('chapters')
        if not isinstance(refs, list) or not refs or any(str(n) not in chapters for n in refs):
            raise ValueError(f'Invalid architecture chapter for {key}')
    check_dependency_graph(tasks)
    return progress


def check_dependency_graph(tasks):
    active, done = set(), set()

    def visit(key):
        if key not in tasks:
            raise ValueError(f'Unknown dependency: {key}')
        if key in active:
            raise ValueError(f'Task dependency cycle: {key}')
        if key in done:
            return
        active.add(key)
        for dependency in tasks[key]['depends_on']:
            visit(dependency)
        active.remove(key)
        done.add(key)

    for key in tasks:
        visit(key)


def check_docs(root):
    """Check local destinations without executing documents or following external links."""
    from urllib.parse import unquote, urlsplit
    for name in sorted(_DOCS):
        path = root / name
        if path.resolve() != path:
            raise ValueError('Unexpected redirect: ' + name)
        text = path.read_text(encoding='utf-8')
        if path.suffix == '.svg':
            from xml.etree import ElementTree
            refs = [value for item in ElementTree.fromstring(text).iter()
                    for key, value in item.attrib.items() if key.rsplit('}', 1)[-1] in ('href', 'src')]
        else:
            pattern = r'(?:href|src)="([^"]+)"' if path.suffix == '.html' else r'\]\(([^)]+)\)'
            refs = re.findall(pattern, text)
        for ref in refs:
            dest = urlsplit(ref)
            if dest.scheme in ('http', 'https', 'mailto') or not dest.path:
                continue
            target = (path.parent / unquote(dest.path)).resolve()
            if dest.scheme or dest.netloc or not target.is_relative_to(root) or not target.exists():
                raise ValueError(f'Invalid local reference in {name}: {ref}')
    read_progress(root)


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
    return _unique(targets)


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
    parser.addoption('--forge-shard', help='One-based partition index/count for full CI')
    parser.addoption('--forge-inventory', help='Write test IDs and scheduling hints before running')


def pytest_collection_modifyitems(session, config, items):
    spec = config.getoption('--forge-shard')
    if not spec:
        return
    from scripts.test_partition import partition
    index, count = map(int, spec.split('/'))
    if not 1 <= index <= count:
        raise ValueError('Invalid shard index')
    expected = [item.nodeid for item in items]
    selected = partition(expected, count)[index - 1]
    session._forge_plan = {'index': index, 'count': count, 'expected': expected}
    rejected = [item for item in items if item.nodeid not in selected]
    items[:] = [item for item in items if item.nodeid in selected]
    config.hook.pytest_deselected(items=rejected)


def pytest_collection_finish(session):
    target = session.config.getoption('--forge-inventory')
    if not target:
        return
    rows = {item.nodeid: item_layer(item) for item in session.items}
    if len(rows) != len(session.items):
        raise ValueError('Duplicate test IDs in selected suite')
    Path(target).write_text(json.dumps({
        'shard': getattr(session, '_forge_plan', None),
        'platform': sys.platform, 'counts': dict(Counter(rows.values())), 'tests': rows,
    }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    repo = Path(__file__).resolve().parents[1]
    plan = workflow_plan(repo, os.environ)
    check_docs(repo)
    print(json.dumps(plan))
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            print('mode=' + plan['mode'], file=stream)
            from hashlib import sha256
            print('evaluation=' + ('true' if 'tests/benchmark' in plan['targets'] or
                                     any(t.startswith('tests/benchmark/') for t in plan['targets']) else 'false'), file=stream)
            print('area=' + sha256(json.dumps(plan['targets']).encode()).hexdigest()[:16], file=stream)
            print('probe=' + ('true' if os.environ.get('FORGE_FAST_PROBE') == 'true' else 'false'), file=stream)
