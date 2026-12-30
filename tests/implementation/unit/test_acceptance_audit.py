"""Acceptance inventory failures cannot become native pass."""
import json
from pathlib import Path
import pytest
from scripts.acceptance_audit import CASES, PROOFS, audit_mapping, mappings, verify
ROOT=Path(__file__).resolve().parents[3]

def cases():
    return mappings()


def test_complete_mapping_preserves_missing_native_proof():
    result = audit_mapping(ROOT, cases())
    assert len(result) == 5
    assert sum(len(c['platforms']) for c in result) == 6
    assert all(p['status'] == 'blocked' for c in result for p in c['platforms'].values())
    policy = next(c for c in result if c['id'] == 'T-FILE-POLICY')
    assert set(policy['platforms']) == {'windows', 'linux'}


@pytest.mark.parametrize('value', [
    {'T-UNKNOWN': {}}, {'T-API': {'linux': []}}, {'T-API': {'portable': 'pass'}},
    {'T-API': {'portable': ['same', 'same']}},
])
def test_untrusted_proof_index_cannot_redefine_the_catalog(value):
    with pytest.raises(ValueError):
        mappings(value)


def test_platform_proofs_are_optional_local_references(tmp_path):
    for refs, _ in CASES.values():
        for ref in refs:
            path = tmp_path / ref
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    assert verify(tmp_path)['blocked_platform_proofs'] == 6
    path = tmp_path / PROOFS
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'T-API': {'portable': ['missing']}}))
    assert verify(tmp_path)['blocked_platform_proofs'] == 6


def test_missing_case_or_test_mapping_refuses_acceptance():
    value=cases()
    with pytest.raises(ValueError,match='terminal acceptance set'):audit_mapping(ROOT,value[:-1])
    value[0]['implementation_test_refs']=[]
    with pytest.raises(ValueError,match='mapping missing'):audit_mapping(ROOT,value)

def test_mapping_refuses_nonexistent_symbol_and_external_file(tmp_path):
    value=cases()
    value[0]['implementation_test_refs']=['scripts/acceptance_audit.py::nonexistent_acceptance']
    with pytest.raises(ValueError,match='symbol missing'):audit_mapping(ROOT,value)
    external=tmp_path/'external.py';external.write_text('pass')
    for ref in (str(external),str(ROOT/'scripts/acceptance_audit.py'),'scripts/../scripts/acceptance_audit.py'):
        value[0]['implementation_test_refs']=[ref]
        with pytest.raises(ValueError,match='escapes'):audit_mapping(ROOT,value)
