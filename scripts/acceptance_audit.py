"""Check the terminal test catalog and recompute separately supplied platform evidence."""
import argparse
import ast
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OWNER_TASK = 'T01'
# One reviewed mapping for suite attribution, quality checks and release proofs.
CASES = {
    'T-API': (('tests/test_api.py',), ('portable',)),
    'T-CLI': (('tests/test_cli.py',), ('portable',)),
    'T-FILE-POLICY': (('tests/sessions/test_sandbox_modes.py', 'tests/runtime/test_dsh_access.py'),
                      ('windows', 'linux')),
    'T-EVAL': (('tests/evals/test_runner.py', 'tests/benchmark/test_catalog.py'), ('portable',)),
    'T-TRACE': (('tests/sessions/test_exports.py',), ('portable',)),
}
PROOFS = '.local/implementation/platform-proofs.json'


def covered_cases(targets):
    """A case is covered only when every referenced test module is selected."""
    paths = set(targets)
    def selected(ref):
        path = PurePosixPath(ref.partition('::')[0])
        return str(path) in paths or any(str(parent) in paths for parent in path.parents)
    return [key for key, (refs, _) in CASES.items() if refs and all(map(selected, refs))]


def mappings(proofs=None):
    if proofs is None:
        proofs = {}
    if not isinstance(proofs, dict) or proofs.keys() - CASES.keys():
        raise ValueError('Unknown acceptance case in platform proofs')
    cases = []
    for key, (refs, platforms) in CASES.items():
        links = proofs.get(key, {})
        if not isinstance(links, dict) or links.keys() - set(platforms):
            raise ValueError('Unexpected platform for ' + key)
        for ids in links.values():
            if (not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids)
                    or len(ids) != len(set(ids))):
                raise ValueError('Invalid platform evidence IDs for ' + key)
        cases.append({'id': key, 'implementation_test_refs': list(refs), 'required_platforms': list(platforms),
                      'platform_verification': {p: {'evidence_ids': ids} for p, ids in links.items()}})
    return cases


def check_mapping(root, cases):
    if not cases or {c['id'] for c in cases} != CASES.keys() or len(cases) != len(CASES):
        raise ValueError('The terminal acceptance set changed')
    for case in cases:
        refs = case.get('implementation_test_refs', [])
        if not refs or not case.get('required_platforms'):
            raise ValueError('Acceptance mapping missing: ' + case['id'])
        for ref in refs:
            relative, *symbols = ref.split('::')
            if not relative or '\\' in relative or ':' in relative or PurePosixPath(relative).is_absolute() or '..' in PurePosixPath(relative).parts:
                raise ValueError('Acceptance ref escapes repository-relative mapping: ' + case['id'])
            path = (root / relative).resolve(strict=True)
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                raise ValueError('Acceptance ref escapes repository: ' + case['id'])
            if symbols:
                if path.suffix != '.py':
                    raise ValueError('Test symbols require a Python source')
                tree = ast.parse(path.read_text(encoding='utf-8-sig'))
                names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
                if any(s.split('[')[0] not in names for s in symbols):
                    raise ValueError('Acceptance test symbol missing: ' + case['id'])


def audit_mapping(root, cases):
    from scripts.evidence_gate import load_evidence, check_evidence, source_fingerprint, windows_acceptance_evidence

    check_mapping(root, cases)
    result, proofs = [], {}
    fingerprint = None
    for case in cases:
        platforms = {}
        for platform in case['required_platforms']:
            declared = case['platform_verification'].get(platform, {})
            ids = declared.get('evidence_ids', [])
            reason = 'Actual required-platform evidence unavailable'
            if ids and declared.get('status', 'pass') == 'pass':
                try:
                    for identity in ids:
                        if identity not in proofs:
                            record = load_evidence(root, identity)
                            if fingerprint is None:
                                fingerprint = source_fingerprint(root)
                            if record.get('source_inventory_hash') != fingerprint:
                                raise ValueError('Evidence belongs to another source')
                            proofs[identity] = (record, check_evidence(root, record))
                        record, report = proofs[identity]
                        if record['status'] != 'pass' or case['id'] not in record['case_ids']:
                            raise ValueError('Case lacks actual passing verifier evidence')
                        if platform != 'portable' and (report.get('eligible_for_native_pass') is not True
                                or platform == 'windows' and not windows_acceptance_evidence(record)
                                or platform == 'linux' and record['platform'] != 'linux'):
                            raise ValueError('Development evidence cannot prove supported native acceptance')
                    reason = None
                except (OSError, ValueError, KeyError, TypeError, ET.ParseError, subprocess.CalledProcessError) as error:
                    reason = str(error) or type(error).__name__
            platforms[platform] = {'status': 'blocked' if reason else 'pass', 'reason': reason, 'evidence_ids': ids}
        result.append({'id': case['id'], 'test_refs': case['implementation_test_refs'], 'platforms': platforms})
    return result


def verify(root=ROOT):
    from scripts.evidence_gate import owned_file

    proofs = {}
    if (root / PROOFS).exists():
        proofs = json.loads(owned_file(root, PROOFS).read_bytes())
        if not isinstance(proofs, dict):
            raise ValueError('Expected a platform proof map')
    cases = audit_mapping(root, mappings(proofs))
    blocked = sum(p['status'] != 'pass' for c in cases for p in c['platforms'].values())
    return {'status':'blocked' if blocked else 'pass','reason':str(blocked)+' required platform proofs unavailable' if blocked else None,
        'eligible_for_native_pass':False,'scope':'current terminal mappings and recomputed existing proofs',
        'checks':[{'id':'terminal-real-test-mappings','status':'pass'},{'id':'required-platform-proofs','status':'blocked' if blocked else 'pass'}],
        'case_count':len(cases),'blocked_platform_proofs':blocked,'cases':cases}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    try:report=verify()
    except (OSError,ValueError,KeyError,SyntaxError) as error:report={'status':'fail','reason':str(error),'checks':[]}
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');print(json.dumps(report,ensure_ascii=False))
    return 0 if report['status']=='pass' else 2 if report['status']=='blocked' else 1
if __name__=='__main__':raise SystemExit(main())
