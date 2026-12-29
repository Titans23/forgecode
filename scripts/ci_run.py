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


def fast(root, env):
    """Actual focused results, stored separately from full-suite evidence."""
    from hashlib import sha256
    from scripts.evidence_gate import dependency_hashes
    from scripts.feedback import ci_plan, workflow_plan
    from scripts.impl import run_selection

    plan = workflow_plan(root, env)
    probe = env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and env.get('FORGE_FAST_PROBE') == 'true'
    if probe:
        plan = ci_plan(root, [('M', 'forge/cli.py')])
    if plan['mode'] != 'fast':
        raise ValueError('No verified focused change set')
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    if head != env['GITHUB_SHA']:
        raise ValueError('Unexpected checkout for focused CI')
    fingerprint = source_fingerprint(root)
    locks = dependency_hashes(root)
    scope = 'fast-probe' if probe else 'fast-ci'
    result = run_selection(scope, plan['targets'])
    if source_fingerprint(root) != fingerprint or dependency_hashes(root) != locks:
        raise ValueError('Change during focused CI')
    folder = Path(result['output'])
    files = {p.name: sha256(p.read_bytes()).hexdigest() for p in
             (folder / 'inventory.json', folder / 'junit.xml') if p.is_file()}
    if result['status'] == 'pass' and len(files) != 2:
        raise ValueError('Missing focused CI reports')
    receipt = dict(scope=scope, plan=plan, git_commit=head, platform=sys.platform,
                   source_inventory_hash=fingerprint, dependency_lock_hash=locks,
                   run_id=env['GITHUB_RUN_ID'], attempt=env['GITHUB_RUN_ATTEMPT'],
                   reports=files, status=result['status'], tests=result['tests'])
    (folder / 'focused.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    print(json.dumps(receipt))
    return 0 if result['status'] == 'pass' else 1


def conclude(jobs):
    """Fail a missing, cancelled, skipped or failed required job, even on manual runs."""
    plan = jobs['plan']
    mode = plan['outputs']['mode']
    required = {'docs': set(), 'fast': {'fast'},
                'full': {'regression', 'dependency-security', 'sdk-and-customization'}}[mode]
    if plan['outputs'].get('probe') == 'true':
        required.add('fast')
    expected = {'plan', 'fast', 'regression', 'dependency-security', 'sdk-and-customization'}
    if set(jobs) != expected or any(job['result'] != ('success' if name in required | {'plan'} else 'skipped')
                                     for name, job in jobs.items()):
        raise ValueError('Incomplete or unexpected CI outcome')
    return {'scope': mode + '-ci', 'status': 'pass', 'required': sorted(required)}


def timing_summary(folder, result, output):
    """Report measured workload separately from end-to-end job latency."""
    from collections import Counter
    import re
    from scripts.evidence_gate import owned_file
    from scripts.test_partition import timings

    lines = ['### Full regression', '', '| Platform | Tests | Test seconds per shard | Max above mean |',
             '|---|---:|---|---:|']
    slow = ['', '### Slowest test modules by cumulative case time', '',
            '| Platform | Module | Seconds |', '|---|---|---:|']
    for target, counts in result['platforms'].items():
        times = []
        costs = Counter()
        for i in range(1, result['shards'] + 1):
            bundle = folder / f'portable-{target}-{i}'
            evidence = json.loads(owned_file(bundle, 'ci/run-portable.json').read_bytes())['evidence']
            rows = [row for row in evidence if row['suite'] in {'unit', 'portable'}]
            times.append(sum(row['seconds']['execute'] for row in rows))
            for row in rows:
                path = owned_file(bundle, f"implementation/{row['evidence_id']}/junit.xml")
                _, cases = timings(path)
                for (module, _), seconds in cases.items():
                    costs[module] += seconds
        skew = max(times) * len(times) / sum(times) - 1 if sum(times) else 0
        values = ', '.join(f'{value:.1f}' for value in times)
        lines.append(f'| {target} | {sum(counts.values())} | {values} | {skew:.1%} |')
        for module, seconds in costs.most_common(5):
            # Do not publish parameterized test names or raw markup in CI summaries.
            label = re.sub(r'[^\w.-]', '_', module)[:160]
            slow.append(f'| {target} | `{label}` | {seconds:.1f} |')
    with open(output, 'a', encoding='utf-8') as stream:
        print('\n'.join(lines + slow), file=stream)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--layer', choices=('portable', 'fast', 'conclude', 'native', 'packaged'), default='portable')
    p.add_argument('--shard', type=int, nargs=2, metavar=('INDEX', 'COUNT'))
    p.add_argument('--aggregate', type=int, choices=(2, 3))
    a = p.parse_args()
    if a.aggregate:
        if a.shard or a.layer != 'portable':
            p.error('Aggregation requires a complete portable matrix')
        from scripts.evidence_gate import aggregate
        result = aggregate(ROOT, ROOT / '.local/shards', a.aggregate,
                           run_id=os.environ['GITHUB_RUN_ID'], attempt=os.environ['GITHUB_RUN_ATTEMPT'])
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            timing_summary(ROOT / '.local/shards', result, os.environ['GITHUB_STEP_SUMMARY'])
        print(json.dumps(result))
        return 0
    if a.shard and (a.layer != 'portable' or not 1 <= a.shard[0] <= a.shard[1] <= 3):
        p.error('Invalid portable partition')
    if a.layer == 'fast':
        return fast(ROOT, os.environ)
    if a.layer == 'conclude':
        print(json.dumps(conclude(json.loads(os.environ['FORGE_RESULTS']))))
        return 0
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
