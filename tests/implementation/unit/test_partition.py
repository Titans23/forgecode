"""Scheduling and profiling must preserve complete, disjoint test sets."""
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
