"""Run fresh offline CI evidence or explicitly protected native/packaged jobs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts.impl import verify, gate
from scripts.evidence_gate import source_fingerprint


def trusted_native_dispatch(environment):
    return environment.get('GITHUB_EVENT_NAME')=='workflow_dispatch' and environment.get('GITHUB_REPOSITORY')=='Titans23/forgecode' and environment.get('GITHUB_REF')=='refs/heads/main'


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--layer', choices=('portable', 'native', 'packaged'), default='portable')
    p.add_argument('--shard', type=int, nargs=2, metavar=('INDEX', 'COUNT'))
    p.add_argument('--aggregate', type=int, choices=(2, 3))
    a = p.parse_args()
    if a.aggregate:
        if a.shard or a.layer != 'portable':
            p.error('Aggregation requires a complete portable matrix')
        from scripts.evidence_gate import aggregate
        result = aggregate(ROOT, ROOT / '.local/shards', a.aggregate,
                           run_id=os.environ['GITHUB_RUN_ID'], attempt=os.environ['GITHUB_RUN_ATTEMPT'])
        print(json.dumps(result))
        return 0
    if a.shard and (a.layer != 'portable' or not 1 <= a.shard[0] <= a.shard[1] <= 3):
        p.error('Invalid portable partition')
    if a.layer!='portable' and not trusted_native_dispatch(os.environ):
        print(json.dumps({'status':'blocked','reason':'Native/packaged CI requires trusted main manual dispatch; no privileged operations started'}));return 2
    if a.layer=='packaged':
        from scripts.package_cli import build
        result = build(ROOT / '.local/terminal')
        output = ROOT / '.local/ci/wheel.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        return 0
    subprocess.run([sys.executable,str(ROOT/'scripts/build_bridge.py')],cwd=ROOT,check=True)
    suites=['contracts','quality','unit','portable'] if a.layer=='portable' else ['terminal-native']
    if a.shard and a.shard[0] != 1:
        suites = ['unit', 'portable']
    records=[];output=ROOT/'.local/ci'/('run-'+a.layer+'.json');output.parent.mkdir(parents=True,exist_ok=True)
    prepared_source_hash = source_fingerprint(ROOT)
    for suite in suites:
        part = tuple(a.shard) if a.shard and suite in ('unit', 'portable') else None
        record = verify(suite, 'T01', prepared_source_hash=prepared_source_hash, shard=part)
        records.append(record)
        output.write_text(json.dumps({'layer':a.layer,'evidence':records},indent=2)+'\n',encoding='utf-8')
        if record['status']!='pass':print(json.dumps({'status':record['status'],'suite':suite,'evidence_id':record['evidence_id']}));return 2 if record['status']=='blocked' else 1
    # Generated JS and node_modules are outside Git's source fingerprint.
    subprocess.run([sys.executable,str(ROOT/'scripts/build_bridge.py'),'--check','--no-build'],cwd=ROOT,check=True)
    if a.shard:
        if source_fingerprint(ROOT) != prepared_source_hash:
            raise ValueError('Source changed before shard completion')
        report = {'scope': 'partition', 'shard': a.shard, 'evidence': records,
                  'target': os.environ['FORGE_CI_OS'], 'run_id': os.environ['GITHUB_RUN_ID'],
                  'attempt': os.environ['GITHUB_RUN_ATTEMPT']}
        output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({'status': 'pass', 'scope': 'partition', 'shard': a.shard}))
        return 0
    result=gate('ci',[r['evidence_id'] for r in records]) if a.layer=='portable' else {'status':'pass','scope':'actual '+a.layer+' checks; release gate remains separate'}
    output.write_text(json.dumps({'layer':a.layer,'evidence':records,'gate':result},indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result));return {'pass':0,'blocked':2,'fail':1}[result['status']]
if __name__=='__main__':raise SystemExit(main())
