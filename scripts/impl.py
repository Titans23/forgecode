"""Repository-owned implementation commands; never loads model credentials."""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
from time import perf_counter
import tomllib
import urllib.request
from uuid import uuid4
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.evidence_gate import source_fingerprint, evaluate_gate
DOCS = ROOT / 'docs' / 'implementation'
SYMBOLS = {
    'cli': ('forge/cli.py', ['main', 'create_session_runtime', 'render_streamed_turn']),
    'factory': ('forge/runtime/factory.py', ['create_runtime', 'load_runtime_mcp_servers']),
    'conversation_host': ('forge/runtime/agent_loop.py', ['Conversation.__init__']),
    'conversation': ('forge_core/runtime/agent_loop.py', ['Conversation.stream', 'Conversation.runtime_close']),
    'runner': ('forge_core/runtime/runner.py', ['TurnRunner.__init__', 'TurnRunner.run', 'TurnRunner._prepare_turn']),
    'executor_host': ('forge/runtime/executor.py', ['ToolExecutor.__init__']),
    'executor': ('forge_core/runtime/executor.py', ['ToolExecutor.execute', 'ToolExecutor._journal_started', 'ToolExecutor._outcome']),
    'shell': ('forge/tools/shell.py', ['RunCommandTool.__init__', 'RunCommandTool.execute', 'run_process', '_terminate_process_tree']),
    'file_tools': ('forge_core/tools/registry.py', ['ToolRegistry.execute']),
    'tool_paths': ('forge/tools/paths.py', ['resolve_repository_path', 'mutation_target_paths']),
    'context': ('forge_core/context/manager.py', ['ContextManager.prepare', 'ContextManager.compact_history']),
    'model_observation': ('forge_core/runtime/model_observation.py', ['ObservedModelClient.stream', 'observe_wire_request']),
    'model': ('forge_core/models/gateway.py', ['ModelGateway.stream', 'ProviderClient.stream', '_attempts']),
    'providers': ('forge_core/models/registry.py', ['ProviderRegistry.create', 'ProviderRegistry.bind']),
    'model_host': ('forge/runtime/factory.py', ['create_model_client']),
    'model_strategy': ('forge/coding/model_strategy.py', ['CodingModelStrategy.__call__', 'gateway_for_plan']),
    'event_projection': ('forge_core/events/__init__.py', ['event_dict']),
    'journal': ('forge_core/sessions/store.py', ['SessionJournal.append', 'SessionJournal._append_locked', 'SessionStore.create', 'SessionStore.open', 'SessionStore.load']),
    'benchmark_catalog': ('benchmark/catalog.py', ['BenchmarkSpec']),
    'benchmark_runner': ('benchmark/harbor/run_forge.py', ['run_turn', 'main']),
    'benchmark_results': ('benchmark/harbor/summarize.py', ['summarize_run', 'assess_trial']),
}
SUITES = {
    'audit': ['tests/implementation/unit/test_impl_audit.py'],
    'unit': ['tests/implementation/unit', *sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / 'tests').iterdir()
        if path.name not in {'implementation', 'native', 'fixtures', '__pycache__'}
        and (path.is_dir() or path.name.startswith('test_') and path.suffix == '.py'))],
    'portable': ['tests/implementation/portable', 'tests/implementation/integration'],
    'regression': ['tests'],
    'terminal-native': ['tests/native/verify_terminal_native.py'],
    'contracts': [], 'quality': [], 'security': [],
}
TASK_SUITES = {'F00': ['audit'], 'T01': ['audit', 'contracts', 'quality', 'unit', 'portable'],
               'T03': ['audit', 'contracts', 'quality', 'unit', 'portable'],
               'T02': ['audit', 'contracts', 'quality', 'regression']}
CASE_TESTS = {
    'T-API': ['tests/test_api.py'], 'T-CLI': ['tests/test_cli.py'],
    'T-SANDBOX': ['tests/native/verify_terminal_native.py'],
    'T-EVAL': ['tests/evals/test_runner.py', 'tests/benchmark/test_catalog.py'],
    'T-TRACE': ['tests/sessions/test_exports.py'],
}

class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(3, json.dumps({'status': 'invalid_configuration', 'reason': message}) + '\n')


def command(argv: list[str], root: Path = ROOT) -> str:
    result = subprocess.run(argv, cwd=root, capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=30)
    if result.returncode:
        raise RuntimeError(f'{argv[0]} exited {result.returncode}: {result.stderr.strip()}')
    return result.stdout.strip()


def symbol_map(root: Path, specs: dict = SYMBOLS) -> dict:
    """Read signatures without importing runtime factories or provider modules."""
    result = {}
    core = None
    for responsibility, (relative, requested) in specs.items():
        path = root / relative
        if relative.startswith('forge_core/'):
            if core is None:
                from forge.core_artifact import parse_lock
                pin = parse_lock((root / 'core-artifact.lock').read_bytes())
                try:
                    core = distribution('forge-core')
                except PackageNotFoundError as error:
                    raise ValueError('Install the locked ForgeCore wheel before auditing') from error
                if core.version != pin['version']:
                    raise ValueError('Installed ForgeCore version differs from core-artifact.lock')
            path = Path(core.locate_file(relative)).resolve(strict=True)
            if not path.is_relative_to(Path(sys.prefix).resolve()):
                raise ValueError('Audited ForgeCore source is outside the active environment')
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        found = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found[node.name] = node
                if isinstance(node, ast.ClassDef):
                    for member in node.body:
                        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            found[f'{node.name}.{member.name}'] = member
        records = {}
        for name in requested:
            if name not in found:
                raise ValueError(f'Audited symbol no longer exists: {relative}:{name}')
            node = found[name]
            if isinstance(node, ast.ClassDef):
                signature = f'class {node.name}'
            else:
                prefix = 'async def' if isinstance(node, ast.AsyncFunctionDef) else 'def'
                signature = f'{prefix} {node.name}({ast.unparse(node.args)})'
                if node.returns:
                    signature += f' -> {ast.unparse(node.returns)}'
            records[name] = {'line': node.lineno, 'signature': signature}
        result[responsibility] = {'path': relative, 'symbols': records}
    return result


def probe_tool(name: str) -> dict:
    executable = shutil.which(name)
    if executable is None:
        return {'status': 'blocked', 'version': None, 'reason': f'{name} not found on PATH'}
    try:
        version = command([executable, '--version'])
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
        return {'status': 'blocked', 'version': None, 'reason': type(error).__name__}
    return {'status': 'pass', 'version': version, 'path': executable}


def probe_network() -> dict:
    """Explicit development-only probe of a fixed public dependency registry."""
    try:
        request = urllib.request.Request('https://registry.npmjs.org/', method='HEAD')
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
        return {'status': 'pass' if status == 200 else 'blocked', 'http_status': status}
    except (OSError, TimeoutError) as error:
        return {'status': 'blocked', 'reason': type(error).__name__}


def doctor(check_network: bool = False) -> dict:
    tools = {name: probe_tool(name) for name in ('git', 'node', 'npm', 'uv')}
    tools['python'] = {'status': 'pass', 'version': platform.python_version(), 'path': sys.executable}
    # uv is optional for the existing installed Python environment.
    required = ('git', 'node', 'npm', 'python')
    report = {'scope': 'development', 'platform': platform.platform(), 'tools': tools,
              'status': 'blocked' if any(tools[name]['status'] == 'blocked' for name in required) else 'pass',
              'network': {'status': 'not_run', 'reason': 'Use --check-network to probe dependency access.'}}
    if check_network:
        report['network'] = probe_network()
        if report['network']['status'] == 'blocked':
            report['status'] = 'blocked'
    return report


def audit() -> dict:
    root = Path(command(['git', 'rev-parse', '--show-toplevel'])).resolve()
    if root != ROOT:
        raise ValueError('Script must belong to the audited repository root.')
    files = command(['git', 'ls-files']).splitlines()
    instructions = []
    for parent in [*reversed(ROOT.parents), ROOT]:
        for name in ('AGENTS.md', 'AGENTS.override.md'):
            path = parent / name
            if path.is_file():
                instructions.append(str(path))
    for directory, children, names in os.walk(ROOT):
        children[:] = sorted(set(children) - {'.git', '.venv', '.local', '.cache', 'node_modules', 'build', 'runs', 'update_implementation_pack'})
        for name in ('AGENTS.md', 'AGENTS.override.md'):
            path = Path(directory) / name
            if name in names and str(path) not in instructions:
                instructions.append(str(path))
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']
    return {'schema_version': 'forge.repository.audit.v1', 'repository_root': str(root),
            'git_commit': command(['git', 'rev-parse', 'HEAD']),
            'dirty_files': command(['git', 'status', '--short']).splitlines(),
            'tracked_file_count': len(files), 'instructions': instructions,
            'python_requirement': project['requires-python'],
            'entry_points': {**project['scripts'], 'module': 'python -m forge', 'benchmark': 'python -m benchmark'},
            'code_map': symbol_map(root), 'development': doctor()}


def task_status(backlog: dict, progress: dict) -> dict:
    ready, waiting = [], {}
    for task in backlog['tasks']:
        if progress.get('active_scope') == 'terminal-harness' and task.get('scope') != 'terminal-harness':
            continue
        if progress['tasks'][task['id']]['implementation_status'] == 'implemented':
            continue
        missing = [dep for dep in task['depends_on']
                   if progress['tasks'][dep]['implementation_status'] != 'implemented']
        if missing:
            waiting[task['id']] = missing
        else:
            ready.append(task['id'])
    return {'current_task': progress.get('current_task'), 'ready_tasks': ready,
            'waiting_tasks': waiting, 'gates': progress.get('gates', {})}


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def pytest_outcome(exit_code: int, report: Path, *, inventory_path=None) -> tuple[str, dict]:
    if not report.is_file():
        return 'fail', {'reason': 'pytest did not produce a JUnit report'}
    cases = list(ET.parse(report).iter('testcase'))
    counts = {'collected': len(cases), 'skipped': sum(c.find('skipped') is not None for c in cases),
              'failures': sum(c.find('failure') is not None for c in cases),
              'errors': sum(c.find('error') is not None for c in cases)}
    if not cases:
        return 'fail', {**counts, 'reason': 'No tests collected'}
    if exit_code or counts['failures'] or counts['errors']:
        return 'fail', counts
    if counts['skipped']:
        return 'blocked', {**counts, 'reason': 'Required tests were skipped; inspect JUnit report'}
    if inventory_path is not None:
        from scripts.feedback import junit_id
        if not inventory_path.is_file():
            return 'fail', {**counts, 'reason': 'Missing test inventory'}
        data = json.loads(inventory_path.read_bytes())
        expected = {junit_id(nodeid) for nodeid in data['tests']}
        actual = {(case.get('classname'), case.get('name')) for case in cases}
        if (data['platform'] != sys.platform or expected != actual
                or len(expected) != len(data['tests']) or len(actual) != len(cases)):
            return 'fail', {**counts, 'reason': 'Test inventory differs from the JUnit report'}
    return 'pass', counts


def _remove_passed_workspace(output: Path, owner: os.stat_result) -> None:
    """Only dispose of the scratch directory created by this verification."""
    path = output / 'tmp'
    if (path.resolve(strict=True) != ROOT.resolve() / '.local' / 'implementation' / output.name / 'tmp'
            or path.is_symlink() or path.is_junction() or not path.is_dir()
            or not os.path.samestat(owner, path.lstat())):
        raise ValueError('Verification workspace was redirected or replaced')

    # Use the same spelling as Journal writers only after verifying ownership.
    from forge.storage_paths import private_storage_path
    path = private_storage_path(path)

    def retry_readonly(function, name, error):
        # Windows Git fixtures contain read-only objects. Never chmod shared files.
        if os.name != 'nt' or function is not os.unlink or not isinstance(error, PermissionError):
            raise error
        file = Path(name)
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & stat.S_IWRITE
                or not file.resolve(strict=True).is_relative_to(path)):
            raise error
        file.chmod(stat.S_IWRITE | stat.S_IREAD)
        file.unlink()

    shutil.rmtree(path, onexc=retry_readonly)


def _new_output() -> Path:
    evidence_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
    output = ROOT / '.local' / 'implementation' / evidence_id
    if output.resolve() != ROOT.resolve() / '.local' / 'implementation' / evidence_id:
        raise ValueError('Verification output must stay in the repository')
    output.mkdir(parents=True)
    return output


def _test_command(output, targets, temporary, *, inventory):
    argv = [sys.executable, '-X', 'utf8', '-m', 'pytest']
    if inventory:
        argv += ['-p', 'scripts.feedback', '--forge-inventory', str(output / 'inventory.json')]
    return [*argv, *targets, '-q', '--tb=short', '--basetemp', str(temporary),
            '--junitxml', str(output / 'junit.xml')]


def feedback(mode, paths, *, plan=False):
    """Developer feedback never issues a gate evidence ID."""
    from scripts.feedback import QUICK, related
    targets = list(QUICK) if mode == 'quick' else related(ROOT, paths)
    if plan:
        return {'mode': mode, 'targets': targets, 'ci_evidence': False, 'status': 'planned'}
    return run_selection(mode, targets)


def run_selection(mode, targets):
    """A focused run never issues a full regression evidence ID."""
    from forge.core_artifact import verify_project_lock
    from scripts.materialize_core import materialize
    report = {'mode': mode, 'targets': targets, 'ci_evidence': False}
    verify_project_lock(ROOT)
    materialize(ROOT)
    output = _new_output()
    scratch = output / 'tmp'
    scratch.mkdir()
    owner = scratch.lstat()
    command = _test_command(output, targets, scratch / 'work', inventory=True)
    with (output / 'stdout.log').open('w', encoding='utf-8') as stdout, (output / 'stderr.log').open('w', encoding='utf-8') as stderr:
        try:
            code = subprocess.run(command, cwd=ROOT, stdout=stdout, stderr=stderr, timeout=1800).returncode
        except subprocess.TimeoutExpired:
            stderr.write('Focused test selection exceeded 1800 seconds.\n')
            code = 1
    status, counts = pytest_outcome(code, output / 'junit.xml', inventory_path=output / 'inventory.json')
    report.update(status=status, tests=counts, output=str(output))
    write_json(output / 'feedback.json', report)
    if status == 'pass':
        _remove_passed_workspace(output, owner)
    return report


def verify(suite: str, task_id: str | None = None, *, prepared_source_hash: str | None = None,
           shard: tuple[int, int] | None = None) -> dict:
    source_inventory_hash = source_fingerprint(ROOT)
    if prepared_source_hash is not None and prepared_source_hash != source_inventory_hash:
        raise ValueError("Prepared validation batch has changed source; prepare it again")
    if suite not in SUITES:
        raise ValueError('Verification suite is not shipped by the terminal bundle')
    output = _new_output()
    evidence_id = output.name
    inventory = prepared_source_hash is not None and suite in ('unit', 'portable')
    if shard and not inventory:
        raise ValueError('Only inventoried regression suites can be partitioned')
    native = False
    owner = None
    grouped = suite in ('contracts', 'quality', 'security')
    report_path = output / ('packaging.json' if grouped else 'junit.xml')
    unavailable = False
    if grouped:
        argv = [sys.executable, '-X', 'utf8', str(ROOT/'scripts/ci_checks.py'),
                '--suite', suite, '--output', str(report_path)]
        if prepared_source_hash:
            argv += ['--prepared-source-hash', prepared_source_hash]
    else:
        if suite == 'terminal-native':
            temporary = ROOT.parent / ('native-' + evidence_id)
        else:
            # pytest clears --basetemp on startup, so own its parent independently.
            scratch = output / 'tmp'
            scratch.mkdir()
            owner = scratch.lstat()
            temporary = scratch / 'work'
        argv = _test_command(output, SUITES[suite], temporary, inventory=inventory)
        if shard:
            argv.extend(['--forge-shard', f'{shard[0]}/{shard[1]}'])
    started = datetime.now(timezone.utc).isoformat()
    start_clock = perf_counter()
    execution_start = None
    # ci_run built and inventoried the bridge for this batch. The quality
    # verifier checks it again. Standalone verification still checks before use.
    preparation_commands = [] if prepared_source_hash is not None or suite == 'security' else [
        [sys.executable, str(ROOT/'scripts/build_bridge.py'), '--check', '--no-build']]
    head = command(['git', 'rev-parse', 'HEAD'])
    dirty = command(['git', 'diff', '--binary', 'HEAD'])
    dirty_hash = sha256(json.dumps([dirty, source_inventory_hash]).encode()).hexdigest()
    verification_timeout = 7200 if suite == 'performance' else 1800 if suite in ('regression', 'portable') else 900
    with (output / 'stdout.log').open('w', encoding='utf-8') as stdout, (output / 'stderr.log').open('w', encoding='utf-8') as stderr:
        if unavailable:
            exit_code = 1
            stderr.write('Suite verifier has not been implemented; no tests were run.\n')
        else:
            try:
                exit_code = 0
                for preparation in preparation_commands:
                    prepared = subprocess.run(preparation, cwd=ROOT, stdout=stdout, stderr=stderr, timeout=120)
                    if prepared.returncode:
                        exit_code = prepared.returncode
                        break
                if not exit_code:
                    execution_start = perf_counter()
                    result = subprocess.run(argv, cwd=ROOT, stdout=stdout, stderr=stderr, timeout=verification_timeout)
                    exit_code = result.returncode
            except subprocess.TimeoutExpired:
                exit_code = 1
                stderr.write(f'Verification exceeded {verification_timeout} seconds.\n')
    execution_end = perf_counter()
    if unavailable:
        status, counts = 'fail', {'collected': 0, 'reason': 'Suite verifier has not been implemented'}
    elif (suite in ('packaged', 'desktop', 'desktop-packaged','benchmark-harbor') or native or grouped) and report_path.is_file():
        result_report = json.loads(report_path.read_text(encoding='utf-8'))
        status = result_report['status']
        counts = {key: result_report[key] for key in ('development_smoke', 'reason', 'security_status', 'scope', 'eligible_for_native_pass') if key in result_report}
        counts['checks'] = len(result_report.get('checks', []))
        if status == 'pass' and (exit_code != 0 or not counts['checks']):
            status = 'fail'
        if (suite in ('desktop', 'desktop-packaged') or grouped) and status == 'pass' and any(check.get('status') != 'pass' for check in result_report.get('checks', [])):
            status = 'fail'
        if native and status == 'pass' and (result_report.get('eligible_for_native_pass') is not True or
                any(check.get('status') != 'pass' for check in result_report.get('checks', []))):
            status = 'fail'
    else:
        status, counts = pytest_outcome(exit_code, report_path,
                                        inventory_path=output / 'inventory.json' if inventory else None)
    from scripts.evidence_gate import dependency_hashes
    lock_hashes = dependency_hashes(ROOT)
    case_ids = [] if grouped or shard else [case for case, refs in CASE_TESTS.items()
        if any(any(ref.startswith(path) for path in SUITES[suite]) for ref in refs)]
    if source_fingerprint(ROOT)!=source_inventory_hash:
        status='fail'
        counts['reason']='Repository source changed during verification; rerun the suite'
    evidence = {'schema_version': 'forge.implementation.evidence.v1', 'evidence_id': evidence_id,
                'task_id': task_id, 'case_ids':case_ids,
                'suite': suite, 'git_commit': head,
                'dirty_hash': dirty_hash, 'source_inventory_hash':source_inventory_hash, 'platform': sys.platform, 'os_build': platform.platform(),
                'dependency_lock_hash': lock_hashes, 'command': argv, 'start': started,
                'preparation_commands': preparation_commands, 'prepared_source_hash': prepared_source_hash,
                'end': datetime.now(timezone.utc).isoformat(), 'exit_code': exit_code,
                'stdout_ref': (output / 'stdout.log').relative_to(ROOT).as_posix(),
                'stderr_ref': (output / 'stderr.log').relative_to(ROOT).as_posix(),
                'report_ref': report_path.relative_to(ROOT).as_posix(),
                'report_hash': sha256(report_path.read_bytes()).hexdigest() if report_path.exists() else None,
                'status': status, 'tests': counts}
    if inventory:
        inv = output / 'inventory.json'
        evidence['inventory_hash'] = sha256(inv.read_bytes()).hexdigest() if inv.is_file() else None
        evidence['shard'] = list(shard) if shard else None
    cleanup_start = perf_counter()
    if status == 'pass' and owner is not None:
        _remove_passed_workspace(output, owner)
    evidence['seconds'] = {'prepare': (execution_start or execution_end) - start_clock,
                           'execute': execution_end - (execution_start or execution_end),
                           'validate': cleanup_start - execution_end, 'cleanup': perf_counter() - cleanup_start}
    write_json(ROOT / '.local/implementation/evidence' / f'{evidence_id}.json', evidence)
    return evidence


def gate(name: str, evidence_ids=None) -> dict:
    return evaluate_gate(ROOT, name, evidence_ids)


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__)
    subs = parser.add_subparsers(dest='command', required=True)
    audit_parser = subs.add_parser('audit', help='Read actual repository symbols and toolchain')
    audit_parser.add_argument('--write', action='store_true', help='Save audit and code-map in .local/implementation/audit')
    doctor_parser = subs.add_parser('doctor', help='Diagnose development dependencies')
    doctor_parser.add_argument('--scope', choices=['development'], default='development')
    doctor_parser.add_argument('--check-network', action='store_true')
    subs.add_parser('status', help='Read task progress and dependency readiness')
    for mode in ('quick', 'related'):
        local = subs.add_parser(mode, help='Run local tests without issuing CI evidence')
        local.add_argument('--plan', action='store_true', help='Only show the selected tests')
        if mode == 'related':
            local.add_argument('paths', nargs='+', help='Changed files relative to the project root')
    contract_parser = subs.add_parser('contracts', help='Generate shared contracts or check drift')
    contract_parser.add_argument('--check', action='store_true')
    gate_parser = subs.add_parser('gate', help='Check implementation or release evidence without running tasks')
    gate_parser.add_argument('--name', choices=['implementation', 'release', 'ci'], required=True)
    gate_parser.add_argument('--evidence-id', action='append', help='Fresh CI verifier IDs; never infer success from historical checkout reports')
    verify_parser = subs.add_parser('verify', help='Run registered real tests and save evidence')
    selection = verify_parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--suite', choices=sorted(SUITES))
    selection.add_argument('--task', choices=[task['id'] for task in json.loads((DOCS / 'backlog.json').read_text(encoding='utf-8'))['tasks']])
    args = parser.parse_args(argv)
    try:
        if args.command in ('quick', 'related'):
            report = feedback(args.command, getattr(args, 'paths', []), plan=args.plan)
            if args.plan:
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0
        elif args.command == 'audit':
            report = audit()
            if args.write:
                write_json(ROOT / '.local/implementation/audit/repo-audit.json', report)
                write_json(ROOT / '.local/implementation/audit/code-map.json', report['code_map'])
        elif args.command == 'doctor':
            report = doctor(args.check_network)
        elif args.command == 'status':
            report = task_status(json.loads((DOCS / 'backlog.json').read_text(encoding='utf-8')),
                                 json.loads((DOCS / 'progress.json').read_text(encoding='utf-8')))
        elif args.command == 'contracts':
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/check_contracts.py'), *(['--check'] if args.check else [])], cwd=ROOT)
            return result.returncode
        elif args.command == 'gate':
            report = gate(args.name, args.evidence_id)
        else:
            if args.task:
                if args.task not in TASK_SUITES:
                    print(json.dumps({'status': 'fail', 'task_id': args.task, 'reason': 'Task test bindings are not implemented'}))
                    return 1
                evidence = [verify(suite, args.task) for suite in TASK_SUITES[args.task]]
                states = [item['status'] for item in evidence]
                report = {'status': 'fail' if 'fail' in states else 'blocked' if 'blocked' in states else 'pass',
                          'task_id': args.task, 'evidence': evidence}
            else:
                report = verify(args.suite)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return {'fail': 1, 'blocked': 2}.get(report.get('status'), 0)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(json.dumps({'status': 'fail', 'reason': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
