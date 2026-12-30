"""Profile JUnit wall and case times. Historical observations only influence scheduling."""
import argparse
from collections import Counter, defaultdict
import json
from math import ceil, isfinite
from pathlib import Path
from statistics import median
import sys
import xml.etree.ElementTree as ET


# Coarse seconds from the slow modules in the L4 CI profiles. They are cost
# hints, never a test list. A new file always participates in the allocation.
COSTS = {
    'evals/test_runner.py': 84, 'evals/test_native_swe.py': 32,
    'runtime/test_m2_agent_loop.py': 20, 'test_customization.py': 20,
    'runtime/test_workspace_completion.py': 15, 'runtime/test_command_jobs.py': 17,
    'tools/test_process_git_patch.py': 12, 'test_api.py': 13, 'runtime/test_dsh_access.py': 10,
    'hooks/test_hook_process_ownership.py': 8, 'runtime/test_direct_coding.py': 9,
    'runtime/test_cleanup_receipt.py': 14, 'benchmark/test_service_handoff.py': 19,
    'sessions/test_sandbox_modes.py': 7, 'runtime/test_verification_guidance.py': 7,
    'runtime/test_turn_contract.py': 9, 'runtime/test_caller_deadline.py': 6,
    'runtime/test_parallel_mutations.py': 6, 'benchmark/test_runtime_entry.py': 6,
    'benchmark/test_driver_lifecycle.py': 5, 'evals/test_swe_lite_grader.py': 4,
    'implementation/integration/test_file_worker.py': 17,
    'implementation/integration/test_delivery_experiment.py': 9,
    'implementation/integration/test_bundles.py': 7,
    'implementation/integration/test_connections.py': 9,
    'implementation/integration/test_benchmark_adapters.py': 8,
    'implementation/integration/test_process_worker.py': 8,
    'implementation/integration/test_observation_views.py': 7,
    'implementation/integration/test_compatibility.py': 7,
    'implementation/integration/test_bound_approvals.py': 7,
    'implementation/integration/test_evaluations.py': 7,
}


# Relative weights from three complete Windows profiles, adjusted for removed setup.
# Keep the portable defaults on other platforms. Never read machine-local timings
# during collection: the verifier must reproduce the same plan on another host.
WINDOWS_COSTS = {
    'evals/test_runner.py': 76, 'evals/test_native_swe.py': 34, 'test_customization.py': 19,
    'implementation/integration/test_file_worker.py': 18,
    'implementation/integration/test_observability_client.py': 11,
}


def partition(nodeids, count, *, weights=None, platform=None):
    """Longest module first, stable on ties, keeping module fixtures together."""
    if type(count) is not int or not 1 <= count <= 3:
        raise ValueError('Expected one to three shards')
    modules = defaultdict(list)
    seen = set()
    for nodeid in nodeids:
        path, separator, case = nodeid.partition('::')
        if not separator or not case or not path.startswith('tests/') or nodeid in seen:
            raise ValueError('Invalid or duplicate test ID')
        seen.add(nodeid)
        modules[path].append(nodeid)
    if len(modules) < count:
        raise ValueError('Empty shard would hide a collection error')
    platform = sys.platform if platform is None else platform
    costs = COSTS | WINDOWS_COSTS if platform == 'win32' else COSTS

    def cost(path):
        # A profile may refine estimates but cannot add or remove a test.
        value = (weights or {}).get(path, costs.get(path[6:], max(1, min(len(modules[path]) / 8, 4))))
        if not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
            raise ValueError('Invalid module weight')
        return max(.01, value)

    loads = [0.] * count
    groups = [set() for _ in range(count)]
    for path in sorted(modules, key=lambda p: (-cost(p), p)):
        index = loads.index(min(loads))
        groups[index].update(modules[path])
        loads[index] += cost(path)
    return groups


def timings(path):
    root = ET.parse(path).getroot()
    suites = list(root.iter('testsuite'))
    cases = {}
    for test in root.iter('testcase'):
        key = test.attrib['classname'], test.attrib['name']
        seconds = float(test.attrib['time'])
        if key in cases or not isfinite(seconds) or seconds < 0:
            raise ValueError('Duplicate case or invalid test duration')
        cases[key] = seconds
    if not cases:
        raise ValueError('Empty timing report')
    return sum(float(s.attrib['time']) for s in suites), cases


def summary(values):
    samples = sorted(values)
    return {'samples': len(samples), 'p50': median(samples), 'max': samples[-1],
            'p95': samples[ceil(len(samples) * .95) - 1] if len(samples) >= 20 else None}


def profile(runs):
    """Each group is one platform run with disjoint JUnit reports."""
    walls = []
    platforms = set()
    cases, modules = defaultdict(list), defaultdict(list)
    for reports in runs:
        seen = set()
        costs = Counter()
        elapsed = 0
        for path in reports:
            inventory = Path(path).with_name('inventory.json')
            platform = json.loads(inventory.read_bytes())['platform'] if inventory.is_file() else None
            platforms.add(platform)
            if len(platforms) > 1:
                raise ValueError('Separate platforms and unlabelled reports before profiling')
            wall, tests = timings(path)
            if seen.intersection(tests):
                raise ValueError('Overlapping reports in one platform run')
            seen.update(tests)
            elapsed += wall
            for (module, name), seconds in tests.items():
                cases[module + '::' + name].append(seconds)
                costs[module] += seconds
        if not seen:
            raise ValueError('No JUnit reports for platform run')
        walls.append(elapsed)
        for module, seconds in costs.items():
            modules[module].append(seconds)
    ranked = sorted(cases, key=lambda key: (-median(cases[key]), key))
    return {'platform': next(iter(platforms), None), 'suite_seconds_sum': summary(walls), 'top100': ranked[:100],
            'modules': {key: summary(values) for key, values in modules.items()},
            'cases': {key: summary(cases[key]) for key in ranked}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, nargs='+', action='append', required=True,
                        help='JUnit files for one run. Repeat for the same platform.')
    print(json.dumps(profile(parser.parse_args().run), indent=2))
