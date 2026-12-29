"""Profile JUnit wall and case times. Historical observations only influence scheduling."""
import argparse
from collections import Counter, defaultdict
import json
from math import ceil, isfinite
from pathlib import Path
from statistics import median
import xml.etree.ElementTree as ET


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
    cases, modules = defaultdict(list), defaultdict(list)
    for reports in runs:
        seen = set()
        costs = Counter()
        elapsed = 0
        for path in reports:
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
    return {'suite_seconds_sum': summary(walls), 'top100': ranked[:100],
            'modules': {key: summary(values) for key, values in modules.items()},
            'cases': {key: summary(cases[key]) for key in ranked}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, nargs='+', action='append', required=True,
                        help='JUnit files for one run. Repeat for the same platform.')
    print(json.dumps(profile(parser.parse_args().run), indent=2))
