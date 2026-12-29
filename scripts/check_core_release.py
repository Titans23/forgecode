"""Rehearse a pinned Core release without a Core checkout, network or real model."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from forge.core_artifact import read_wheel, verify_manifest, verify_project_lock
from scripts.materialize_core import materialize


def build_source(destination, lock):
    """Export only build inputs. Never copy credential files, local state or cached wheels."""
    paths = ['forge', 'evals', 'benchmark', 'licenses', 'packaging/npm', 'packages/contracts',
             'sandbox_bridge', 'LICENSE', 'THIRD_PARTY_NOTICES.md', 'README.md', 'MANIFEST.in', 'setup.py',
             'core-artifact.lock', 'uv.lock', 'pyproject.toml', '.python-version', 'package.json',
             'package-lock.json', 'scripts/build_bridge.py', 'scripts/check_architecture.py',
             'scripts/check_wheel.py', 'scripts/check_sdk_install.py', 'scripts/evidence_gate.py',
             'scripts/materialize_core.py', 'scripts/package_cli.py', 'scripts/__init__.py']
    names = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others',
                                     '--exclude-standard', '--', *paths], cwd=ROOT, timeout=30)
    destination.mkdir()
    for name in set(names.decode().split('\0')) - {''}:
        path = ROOT / name
        if (not path.is_file() or path.suffix not in {
                '.py', '.json', '.ts', '.mjs', '.md', '.sql', '.sh', '.txt', '.toml', '.yaml', '.lock', '.in'}
                and name not in {'LICENSE', '.python-version'}):
            continue
        if (path.resolve() != path or any(part in {'node_modules', 'dist', '_sandbox', '__pycache__'}
                or part.startswith('.') and part != '.python-version' or part.casefold() == 'credentials.json'
                for part in Path(name).parts)):
            raise ValueError(f'Unexpected build input: {name}')
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    if verify_project_lock(destination) != lock:
        raise ValueError('Core changed during source export')
    return materialize(destination, materialize(ROOT))


def isolated_environment(work, deps):
    """Keep tool locations and prepared caches, never inherit model or source settings."""
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE'}}
    tools = [shutil.which(name) for name in ('node', 'npm', 'uv', 'git')]
    if not all(tools):
        raise ValueError('Development Node, npm, uv and Git are required')
    npm_cache = subprocess.check_output([tools[1], 'config', 'get', 'cache'], cwd=work,
                                        text=True, timeout=30).strip()
    path = [str(Path(tool).parent) for tool in tools]
    local_data = work
    if os.name == 'nt':
        path.append(str(Path(os.environ['SYSTEMROOT']) / 'System32'))
        # The OS known-folder lookup requires an existing Local directory under
        # the isolated USERPROFILE, even when only checking file permissions.
        local_data = work / 'AppData' / 'Local'
        local_data.mkdir(parents=True, exist_ok=True)
    else:
        path.extend(os.defpath.split(os.pathsep))
    env.update(PATH=os.pathsep.join(dict.fromkeys(path)), HOME=str(work), USERPROFILE=str(work),
               LOCALAPPDATA=str(local_data), APPDATA=str(work), TMPDIR=str(work), TEMP=str(work), TMP=str(work),
               FORGE_DATA_DIR=str(work / 'data'), PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1',
               UV_OFFLINE='1', UV_PYTHON_DOWNLOADS='never', UV_PYTHON=sys._base_executable,
               UV_LINK_MODE='copy', npm_config_offline='true', npm_config_cache=npm_cache,
               npm_config_audit='false', npm_config_fund='false')
    if deps:
        if not deps.is_dir() or any(re.match(r'(?i)forge[-_.]+(?:code|core)[-_.]', p.name) for p in deps.iterdir()):
            raise ValueError('Use a directory containing only third-party wheels')
        env.update(UV_NO_INDEX='1', UV_FIND_LINKS=deps.as_uri(), UV_NO_CACHE='1')
    else:
        env['UV_CACHE_DIR'] = subprocess.check_output([tools[2], 'cache', 'dir'], text=True, timeout=15).strip()
    return env


# Execute the same real file tool and synthetic model stream in each isolated interpreter.
EVALUATION_PROBE = """import asyncio, importlib.util, json, sys
from dataclasses import asdict
from pathlib import Path

from forge.api import HarnessSession, RunProfile, SessionOptions
from forge.config import ForgeConfig
from forge.sessions.trajectory import journal_to_openai
from forge_core.events import ModelResponseCompleted, ModelTextDelta, ModelToolCallCompleted, ModelUsageUpdate, TokenUsage, ToolCall
from benchmark.adapters.protocol import classify_result
from benchmark.harbor.summarize import export_trajectories

root = Path(sys.argv[1])
root.mkdir()
project = root / 'repo'
project.mkdir()
(project / 'sample.txt').write_text('record-17', encoding='utf-8')


class Offline:
    model = 'scripted'
    calls = 0

    async def stream(self, **kwargs):
        self.calls += 1
        yield ModelUsageUpdate(TokenUsage(7, 2), usage_is_final=True)
        if self.calls == 1:
            yield ModelToolCallCompleted(ToolCall(0, 'read', 'read_file', {'path': 'sample.txt'}))
            yield ModelResponseCompleted('tool_use')
        else:
            assert any(item.get('tool_use_id') == 'read' and 'record-17' in item['content']
                       for row in kwargs['messages'] if isinstance(row['content'], list)
                       for item in row['content'])
            yield ModelTextDelta('record-17')
            yield ModelResponseCompleted('end_turn')


async def check():
    options = SessionOptions(project, data_root=root / 'job/trial/agent/state',
                             config=ForgeConfig(api_key='unused', model_id='scripted'), profile=RunProfile.evaluation())
    async with await HarnessSession.open(options, model_client_factory=lambda *a, **k: Offline()) as session:
        result = await session.run('Read sample.txt')
    assert session.cleanup['state'] == 'clean'
    journal = session.journal.path
    before = journal.read_bytes()
    rows = journal_to_openai(journal)
    assert len(rows) == 2
    tool = rows[0]['messages'][-1]['tool_calls'][0]['function']
    assert tool['name'] == 'read_file'
    assert result.model_calls == 2 and result.usage == TokenUsage(14, 4)
    (root / 'experiment.json').write_text(json.dumps({'run_id': 'offline', 'dataset': 'fixture'}))
    assert export_trajectories(root, root / 'export', format='openai')['usage'] == 'evaluation-only'
    assert before == journal.read_bytes()
    reward = int(result.text == (project / 'sample.txt').read_text())
    grade = classify_result({'verifier_result': {'rewards': {'reward': reward}}}, {'status': result.status})
    assert grade['grade_result'] == 'pass'
    failed = classify_result({'exception_info': {'exception_type': 'VerifierError'}})
    assert failed['category'] == 'grader_failure'
    assert 'harbor' not in sys.modules
    if importlib.util.find_spec('harbor'):
        assert export_trajectories(root, root / 'atif', format='atif')['usage'] == 'evaluation-only'
    else:
        try:
            export_trajectories(root, root / 'atif', format='atif')
        except ValueError as exc:
            assert 'forge-code[evaluation]' in str(exc)
        else:
            raise AssertionError('Missing ATIF validator was ignored')
        assert not (root / 'atif').exists()
    assert before == journal.read_bytes()
    output = {'tool': tool, 'usage': asdict(result.usage), 'grade': grade['grade_result'],
              'failure': failed['category'], 'model_api_calls': 0}
    (root / 'facts.json').write_text(json.dumps(output, sort_keys=True), encoding='utf-8')
    print(json.dumps(output, sort_keys=True))


asyncio.run(check())"""


def stage_evaluation(source, work):
    from benchmark.harbor.forgecode_agent import ForgeCodeHarborAgent
    from benchmark.harbor.snapshot import freeze_source
    frozen = freeze_source(source, work / 'snapshots')
    manifest = json.loads((frozen.parent / 'manifest.json').read_bytes())
    agent = ForgeCodeHarborAgent(logs_dir=work / 'logs', source_dir=frozen,
                                 frozen_configuration=json.dumps({'source_manifest': manifest}))
    stage = agent._stage_local_source()
    return stage, manifest


def rehearse(work, deps, manifest):
    lock = verify_project_lock(ROOT)
    if manifest:
        verify_manifest(manifest.read_bytes(), lock)
    source = work / 'src'
    core = build_source(source, lock)
    env = isolated_environment(work, deps)
    python = sys._base_executable

    def run(*command, cwd=work):
        with (work / 'commands.log').open('a', encoding='utf-8') as stream:
            print(json.dumps(list(map(str, command))), file=stream, flush=True)
            subprocess.run(command, cwd=cwd, env=env, check=True, timeout=600,
                           stdout=stream, stderr=subprocess.STDOUT)

    def install(name, *requirements):
        root = work / name
        run('uv', 'venv', '--python', python, root)
        exe = root / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        run('uv', 'pip', 'install', '--python', exe, *requirements)
        run('uv', 'pip', 'check', '--python', exe)
        return exe

    run('uv', 'lock', '--check', cwd=source)
    stage, frozen = stage_evaluation(source, work)
    if verify_project_lock(stage) != lock:
        raise ValueError('Evaluation pin changed before installation')
    solo = install('core-only', core)
    run(solo, '-IB', '-c', """import importlib.util, sys, forge_core
from pathlib import Path
from importlib.resources import files
assert importlib.util.find_spec('forge') is None
assert files('forge_core').joinpath('_events.json').is_file()
assert Path(forge_core.__file__).is_relative_to(sys.prefix)
print(forge_core.__file__)""")
    # Only the disposable export is seeded with leftovers from older releases.
    for directory in ('forge/_sandbox', 'build/lib/forge/_sandbox'):
        stale = source / directory / 'node_modules/retired'
        stale.mkdir(parents=True)
        (stale / 'index.js').write_bytes(b'throw new Error("retired bundle")')
    run(python, '-IBS', source / 'scripts/package_cli.py', '--output-dir', work / 'npm', cwd=source)
    npm = json.loads((work / 'npm/npm-package-report.json').read_bytes())
    if npm['core'] != lock:
        raise ValueError('npm pin changed')
    app = work / npm['wheel']['wheel']
    native = work / 'npm' / npm['native']['wheel']
    with tarfile.open(npm['archive']) as package:
        if package.extractfile('package/assets/' + native.name).read() != native.read_bytes():
            raise ValueError('npm native component changed')
        constraints = work / 'terminal.txt'
        constraints.write_bytes(package.extractfile('package/assets/constraints.txt').read())
        if package.extractfile('package/assets/' + core.name).read() != read_wheel(core, lock):
            raise ValueError('npm Core wheel changed')
        app.write_bytes(package.extractfile('package/assets/' + app.name).read())
    if sha256(app.read_bytes()).hexdigest() != npm['wheel']['sha256']:
        raise ValueError('npm application wheel changed')
    run(python, '-IBS', source / 'scripts/check_sdk_install.py', '--output', work / 'sdk',
        '--app-wheel', app, *(['--deps', deps] if deps else []), cwd=source)
    sdk = json.loads((work / 'sdk/result.json').read_bytes())
    if not sdk['same_bindings'] or (work / 'sdk/wheels' / core.name).read_bytes() != read_wheel(core, lock):
        raise ValueError('SDK delivery changed')
    terminal = install('terminal', core, str(app) + '[terminal]', '--constraints', constraints)
    run(terminal, '-IB', '-m', 'forge', '--version')
    run(terminal, '-IB', '-c', '''import asyncio, os, shutil, sys
from pathlib import Path
from forge.api import HarnessSession, SessionOptions
from forge.config import ForgeConfig
from forge.runtime.state import ToolCall

# A task interpreter, no Node or inherited tool directories.
os.environ['PATH'] = str(Path(sys.executable).parent)
assert shutil.which('node') is None
async def main():
    root = Path.cwd() / 'light-workspace'
    root.mkdir()
    settings = SessionOptions(root, data_root=root.parent / 'light-data',
        config=ForgeConfig(api_key='offline-only', model_id='no-model-called'))
    async with await HarnessSession.open(settings) as session:
        registry = session.conversation.registry
        async def tool(name, **arguments):
            return await session.backend.execute(ToolCall(0, name, name, arguments), registry)
        result = await tool('run_command', command='python -', stdin='print("offline host")')
        assert result.success and 'offline host' in result.content, result
        assert not {'forge.sandbox.launcher', 'forge.sandbox.dsh_session'} & sys.modules.keys()
        (root / 'note.txt').write_text('local')
        await session.set_sandbox('read-only')
        assert (await tool('read_file', path='note.txt')).success
        assert 'forge.sandbox.launcher' not in sys.modules
        for mode in ('read-only', 'workspace-write'):
            await session.set_sandbox(mode)
            result = await tool('run_command', command='echo unexpected > started')
            assert result.error.code == 'SANDBOX_UNAVAILABLE' and 'forge-code-native' in result.content, result
            assert not result.error.details['command_started'] and not (root / 'started').exists()
            assert session.backend.mode == mode
    assert session.cleanup['state'] == 'clean'
asyncio.run(main())''')
    run('uv', 'pip', 'install', '--python', terminal, native)
    run('uv', 'pip', 'check', '--python', terminal)
    run(terminal, '-IB', '-c', 'from forge.sandbox.launcher import verify_runtime; print(verify_runtime())')
    # The no-deps branch installs its dependencies and pinned Core first.
    from benchmark.harbor.snapshot import verify_frozen_source
    verify_frozen_source(stage, frozen)
    staged_core = stage / '.core-dist' / core.name
    pins = work / 'evaluation.txt'
    run('uv', 'export', '--frozen', '--no-dev', '--no-emit-project', '--no-emit-package', 'forge-core',
        '--no-hashes', '--no-header', '--extra', 'coding', '--extra', 'anthropic', '--extra', 'openai',
        '--extra', 'gemini', '--extra', 'validation', '--output-file', pins, cwd=stage)
    evaluation = install('evaluation', staged_core, '-r', pins)
    run('uv', 'pip', 'install', '--python', evaluation, '--no-deps', stage)
    run('uv', 'pip', 'check', '--python', evaluation)
    run(evaluation, '-IB', '-c', """from pathlib import Path
import sys, forge, forge_core, benchmark.harbor
from forge.runtime.state import ToolCall
from forge_core.runtime.state import ToolCall as CoreToolCall
assert ToolCall is CoreToolCall
for module in (forge, forge_core, benchmark.harbor):
    assert Path(module.__file__).is_relative_to(sys.prefix)
    print(module.__file__)""")
    facts = []
    for name, interpreter in (('host', sys.executable), ('terminal', terminal), ('staged', evaluation)):
        output = work / ('sample-' + name)
        run(interpreter, '-IB', '-c', EVALUATION_PROBE, output)
        facts.append(json.loads((output / 'facts.json').read_bytes()))
    if not facts[0] == facts[1] == facts[2]:
        raise ValueError('Evaluation tool, usage or grading facts diverged between installations')
    return {'status': 'passed', 'platform': sys.platform, 'core': lock, 'app': npm['wheel'],
            'offline_fixture': facts[0], 'native': npm['native'],
            'npm_sha256': npm['sha256'], 'sdk': sdk, 'source_sha256': frozen['content_sha256'],
            'scope': 'local packages and offline evaluation assembly', 'published': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='new directory outside the checkout')
    parser.add_argument('--deps', type=Path, help='offline third-party wheels, otherwise use prepared uv cache')
    parser.add_argument('--manifest', type=Path, help='compare independent Core build provenance to the reviewed pin')
    args = parser.parse_args()
    parent = args.output.resolve().parent if args.output else Path(tempfile.gettempdir()).resolve()
    if parent.is_relative_to(ROOT):
        parser.error('Output must be outside the checkout')
    if args.output:
        work = args.output.resolve()
        work.mkdir(parents=True, exist_ok=False)
    else:
        work = Path(tempfile.mkdtemp(prefix='forge-release-', dir=parent))
    print(work, flush=True)
    result = rehearse(work, args.deps.resolve(strict=True) if args.deps else None, args.manifest)
    (work / 'result.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
