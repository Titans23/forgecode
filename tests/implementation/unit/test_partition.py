"""Scheduling and profiling must preserve complete, disjoint test sets."""
from hashlib import sha256
import json

import pytest

from scripts.test_partition import profile, summary


def test_profile_separates_wall_time_from_cases_and_marks_small_samples(tmp_path):
    report = tmp_path / 'cases.xml'
    report.write_text('<testsuite time="4"><testcase classname="tests.a" name="fast" time="1"/>'
                      '<testcase classname="tests.a" name="slow" time="2"/></testsuite>')
    stats = profile([[report], [report]])
    assert stats['modules']['tests.a'] == {'p50': 3, 'p95': None, 'samples': 2, 'max': 3}
    assert stats['suite_seconds_sum']['p50'] == 4
    assert stats['top100'] == ['tests.a::slow', 'tests.a::fast']
    assert summary(range(1, 21))['p95'] == 19
    with pytest.raises(ValueError, match='Overlapping'):
        profile([[report, report]])
    with pytest.raises(ValueError, match='No JUnit'):
        profile([[]])


def test_platform_specific_profiles_cannot_be_mixed(tmp_path):
    reports = []
    for platform in ('linux', 'win32'):
        folder = tmp_path / platform
        folder.mkdir()
        report = folder / 'junit.xml'
        report.write_text('<testsuite time="1"><testcase classname="tests.a" name="fast" time="1"/></testsuite>')
        (folder / 'inventory.json').write_text(json.dumps({'platform': platform}))
        assert profile([[report]])['platform'] == platform
        reports.append([report])
    with pytest.raises(ValueError, match='Separate platforms'):
        profile(reports)


@pytest.mark.parametrize('count', [2, 3])
def test_partition_uses_whole_modules_is_disjoint_and_input_order_independent(count):
    from scripts.test_partition import partition
    nodes = [f'tests/{file}.py::test_x[{i}]' for file in 'abcdef' for i in range(3)]
    costs = {'tests/a.py': 40, 'tests/b.py': 30}
    parts = partition(nodes, count, weights=costs)
    assert parts == partition(reversed(nodes), count, weights=costs)
    assert set.union(*parts) == set(nodes)
    assert sum(map(len, parts)) == len(nodes)
    assert all(part for part in parts)
    assert 'tests/a.py::test_x[0]' in parts[0] and 'tests/b.py::test_x[0]' in parts[1]
    for part in parts:
        assert all(set(nodes[i:i+3]) <= part or set(nodes[i:i+3]).isdisjoint(part)
                   for i in range(0, len(nodes), 3))


@pytest.mark.parametrize('nodes,count', [
    ([], 1), (['tests/a.py::a'], 2), (['tests/a.py::a'], 4), (['unknown'], 1),
    (['tests/a.py::a', 'tests/a.py::a'], 1)])
def test_partition_rejects_invalid_plans(nodes, count):
    from scripts.test_partition import partition
    with pytest.raises(ValueError):
        partition(nodes, count)


def test_invalid_weight_cannot_silently_hide_tests():
    from scripts.test_partition import partition
    with pytest.raises(ValueError):
        partition(['tests/a.py::a'], 1, weights={'tests/a.py': float('nan')})


def test_ci_summary_ranks_slow_modules_across_shards_without_showing_parameters(tmp_path):
    from scripts.ci_run import timing_summary

    target = 'windows-2025'
    result = {'platforms': {target: {'unit': 2, 'portable': 2}}, 'shards': 2}
    for index in (1, 2):
        bundle = tmp_path / f'portable-{target}-{index}'
        (bundle / 'ci').mkdir(parents=True)
        rows = [{'suite': 'quality'}] if index == 1 else []
        for suite, duration in [('unit', index), ('portable', 2 * index)]:
            key = f'{suite}-{index}'
            directory = bundle / 'implementation' / key
            directory.mkdir(parents=True)
            label = 'shared' if suite == 'portable' else key.replace('-', '_')
            (directory / 'junit.xml').write_text(
                f'<testsuite time="8"><testcase classname="tests.{label}" '
                f'name="test_{index}[private input]" time="{duration}"/></testsuite>')
            rows.append({'suite': suite, 'evidence_id': key, 'seconds': {'execute': 8}})
        (bundle / 'ci/run-portable.json').write_text(json.dumps({'evidence': rows}))
    output = tmp_path / 'summary.md'
    timing_summary(tmp_path, result, output)
    report = output.read_text(encoding='utf-8')
    assert '16.0, 16.0' in report
    assert report.index('tests.shared') < report.index('tests.unit_2') < report.index('tests.unit_1')
    assert 'tests.shared` | 6.0' in report and 'private input' not in report


@pytest.mark.parametrize('target,platform', [('ubuntu-24.04', 'linux'), ('windows-2025', 'win32')])
def test_platform_aggregates_only_matching_complete_partitions(tmp_path, target, platform):
    from scripts.evidence_gate import verify_platform
    from scripts.test_partition import partition
    from scripts.feedback import junit_id
    from tests.implementation.unit.test_gates import write

    inputs = dict(head='1' * 40, locks={'uv.lock': '2' * 64}, run_id='15', attempt='3')
    def verify():
        return verify_platform(tmp_path, target, 2, **inputs)
    for i in (1, 2):
        folder = tmp_path / f'portable-{target}-{i}'
        records = []
        for suite in (['contracts', 'quality'] if i == 1 else []) + ['unit', 'portable']:
            key = f'test-{suite}-{i}'
            directory = folder / 'implementation' / key
            directory.mkdir(parents=True)
            row = {'suite': suite, 'evidence_id': key, 'git_commit': inputs['head'],
                   'dependency_lock_hash': inputs['locks'], 'platform': platform,
                   'source_inventory_hash': 'a' * 64, 'prepared_source_hash': 'a' * 64,
                   'status': 'pass', 'exit_code': 0}
            if suite in {'unit', 'portable'}:
                expected = [f'tests/{suite}/test_{m}.py::test_ok' for m in ('a', 'b')]
                if suite == 'portable':
                    expected = ['tests/implementation/integration/test_' + name + '.py::test_ok'
                                for name in ('observability_client', 'process_worker')]
                    assert partition(expected, 2, platform='linux') != partition(expected, 2, platform='win32')
                node, = partition(expected, 2, platform=platform)[i - 1]
                module, name = junit_id(node)
                report = directory / 'junit.xml'
                report.write_text(f'<testsuite><testcase classname="{module}" name="{name}"/></testsuite>')
                inv = directory / 'inventory.json'
                write(inv, {'tests': {node: 'unit'}, 'platform': platform,
                            'shard': {'count': 2, 'index': i, 'expected': expected}})
                row.update(tests=dict(collected=1, skipped=0, errors=0, failures=0),
                           inventory_hash=sha256(inv.read_bytes()).hexdigest(), shard=[i, 2])
            else:
                report = directory / 'packaging.json'
                write(report, {'status': 'pass', 'checks': [{'status': 'pass'}]})
            row.update(report_hash=sha256(report.read_bytes()).hexdigest(),
                       report_ref='.local/' + report.relative_to(folder).as_posix())
            write(folder / 'implementation/evidence' / (key + '.json'), row)
            records.append(row)
        path = folder / 'ci/run-portable.json'
        receipt = dict(scope='partition', target=target, shard=[i, 2], run_id='15', attempt='3', evidence=records)
        write(path, receipt)
        if i == 1:
            with pytest.raises(FileNotFoundError):
                verify()
    assert verify() == {'unit': 2, 'portable': 2}
    other = 'windows-2025' if platform == 'linux' else 'ubuntu-24.04'
    for key, val in [('attempt', '4'), ('run_id', '16'), ('target', other),
                     ('shard', [1, 2]), ('scope', 'fast'), ('evidence', records[1:])]:
        write(path, {**receipt, key: val})
        with pytest.raises(ValueError):
            verify()
    write(path, receipt)
    for key in ('head', 'locks'):
        with pytest.raises(ValueError, match='source'):
            verify_platform(tmp_path, target, 2, **{**inputs, key: 'mismatch'})
    for file in (inv, report):
        raw = file.read_bytes()
        file.write_bytes(raw + b' ')
        with pytest.raises(ValueError, match='hash'):
            verify()
        file.write_bytes(raw)
    # Even a rehashed duplicate with unchanged counts cannot substitute for a missing test.
    rows = json.loads(inv.read_bytes())
    duplicate, = set(rows['shard']['expected']) - rows['tests'].keys()
    rows['tests'] = {duplicate: 'unit'}
    write(inv, rows)
    records[-1]['inventory_hash'] = sha256(inv.read_bytes()).hexdigest()
    write(folder / 'implementation/evidence' / (records[-1]['evidence_id'] + '.json'), records[-1])
    write(path, receipt)
    with pytest.raises(ValueError, match='IDs'):
        verify()
