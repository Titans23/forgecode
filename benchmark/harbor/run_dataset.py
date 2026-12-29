'''Run a ForgeCode Harbor agent against a registered Harbor dataset.'''

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Sequence
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit

from forge.config import ForgeConfig, model_environment


PROJECT_ROOT = Path(__file__).resolve().parents[2]
AGENT = 'benchmark.harbor.forgecode_agent:ForgeCodeHarborAgent'
from benchmark.catalog import ready_benchmarks
DATASETS = tuple(spec.dataset for spec in ready_benchmarks() if spec.dataset)


def evaluation_directory() -> Path:
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'forgecode/evaluation'


def container_base_url(value: str) -> str:
    '''Make a host-loopback provider reachable from a Docker task.'''
    parsed = urlsplit(value)
    if parsed.hostname not in {'localhost', '127.0.0.1'}:
        return value.rstrip('/')
    port = f':{parsed.port}' if parsed.port is not None else ''
    return urlunsplit(
        (parsed.scheme, f'host.docker.internal{port}', parsed.path,
         parsed.query, parsed.fragment)
    ).rstrip('/')


def local_provider_available(value: str, timeout_seconds: float = 2) -> bool:
    '''Return whether a configured host-loopback provider is listening.'''
    parsed = urlsplit(value)
    if parsed.hostname not in {'localhost', '127.0.0.1'}:
        return True
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        with socket.create_connection(
            (parsed.hostname, port), timeout=timeout_seconds
        ):
            return True
    except OSError:
        return False




def configured_values(env_file: Path) -> dict[str, str]:
    return model_environment(env_file)


def harbor_executable() -> str:
    candidate = Path(sys.executable).with_name('harbor.exe' if os.name == 'nt' else 'harbor')
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError('Missing Harbor executable. Install forge-code[evaluation] in this environment.')


def build_parser(
    *,
    default_dataset: str | None = None,
    default_output_dir: Path | None = None,
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Run ForgeCode on a Harbor-registered benchmark dataset.'
    )
    parser.add_argument('--dataset', choices=DATASETS, default=default_dataset, required=default_dataset is None)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--task', action='append', default=[])
    selection.add_argument('--n-tasks', type=int)
    selection.add_argument('--all', action='store_true')
    parser.add_argument('--dataset-ref', default='latest', help='Resolved to an immutable digest before launch.')
    parser.add_argument('--taskset-dir', type=Path, help='Reuse a previously frozen official taskset after verifying its bytes.')
    parser.add_argument('--concurrency', type=int, default=1)
    parser.add_argument('--setup-concurrency', type=int, default=4,
                        help='Maximum concurrent environment preparation/install phases within the trial limit.')
    parser.add_argument('--max-retries', type=int, default=0)
    parser.add_argument('--model')
    parser.add_argument('--reasoning-effort')
    parser.add_argument('--provider', choices=['anthropic', 'openai_responses', 'openai_chat', 'deepseek', 'gemini'])
    parser.add_argument('--launch-plan', type=Path, help='Frozen CLI launch plan; the V4 scheduler is unchanged.')
    parser.add_argument('--trust-plugins', action='store_true')
    parser.add_argument('--completion-policy', choices=('normal', 'strict'), default=None,
                        help='Optional Forge verification gate; official grading is always separate.')
    parser.add_argument('--base-url')
    parser.add_argument('--max-output-tokens', type=int)
    parser.add_argument('--context-window', type=int)
    parser.add_argument('--env-file', type=Path, default=Path.cwd() / '.env')
    parser.add_argument(
        '--output-dir', type=Path,
        default=default_output_dir,
    )
    parser.add_argument(
        '--cache-dir',
        type=Path,
        default=evaluation_directory() / 'cache',
        help='Harbor/uv cache directory outside the checkout.',
    )
    parser.add_argument('--agent', choices=[AGENT, 'oracle'], default=AGENT)
    parser.add_argument('--source-dir', type=Path, default=PROJECT_ROOT,
                        help='Source checkout to freeze for a controlled baseline/candidate comparison.')
    parser.add_argument('--agent-setup-timeout-multiplier', type=int, default=12)
    parser.add_argument('--timeout-multiplier', type=float)
    parser.add_argument('--force-build', action='store_true')
    preparation = parser.add_mutually_exclusive_group()
    preparation.add_argument('--prepare-only', action='store_true',
                             help='Cache installed task images without model access; write prepared-images.json.')
    preparation.add_argument('--prepared-images', type=Path,
                             help='Require previously prepared images matching this frozen source.')
    parser.add_argument('--dry-run', action='store_true')
    return parser


def preconditions(source: Path) -> dict:
    try:
        harbor_version = version('harbor')
    except PackageNotFoundError:
        harbor_version = None
    try:
        harbor_executable()
        command_ready = True
    except RuntimeError:
        command_ready = False
    docker_ready = False
    if shutil.which('docker'):
        try:
            docker_ready = subprocess.run(['docker', 'info', '--format', '{{.ServerVersion}}'],
                capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {'linux': sys.platform == 'linux', 'harbor_0_18_0': harbor_version == '0.18.0',
            'harbor_command': command_ready,
            'docker_access': docker_ready, 'source_lock': (source / 'uv.lock').is_file()}


def effective_configuration(args) -> tuple[ForgeConfig | None, dict]:
    overrides = {key: str(value) for key, value in {
        'FORGE_PROVIDER': args.provider, 'FORGE_MODEL': args.model, 'FORGE_BASE_URL': args.base_url,
        'FORGE_REASONING_EFFORT': args.reasoning_effort, 'MODEL_MAX_TOKENS': args.max_output_tokens,
        'MODEL_CONTEXT_WINDOW': args.context_window}.items() if value is not None}
    launch_plan = None
    if args.launch_plan:
        from benchmark.harbor.platform import load_plan
        from forge.config import ModelSelection
        plan_path, launch_plan = load_plan(args.launch_plan)
        if launch_plan['composition']['definition']['plugins'] and not args.trust_plugins:
            raise ValueError('Frozen plugin composition requires --trust-plugins')
        if args.prepare_only or args.prepared_images or args.force_build:
            raise ValueError('Frozen plans use official task images directly')
        if (args.source_dir.resolve() != (plan_path.parent / launch_plan['source']).resolve()
                or args.taskset_dir is None or args.taskset_dir.resolve() != plan_path.parent / 'tasks'
                or args.dataset_ref != launch_plan['taskset']['version']
                or any(value is not None for value in (args.model, args.provider, args.base_url, args.max_output_tokens,
                                                       args.context_window, args.reasoning_effort))):
            raise ValueError('Frozen plan source, tasks and model settings cannot be overridden')
        if args.agent != AGENT or args.all or args.n_tasks is not None:
            raise ValueError('Frozen plans require the selected ForgeCode agent and exact task list')
        credentials = model_environment(args.env_file, normalize_aliases=False)
        config = ModelSelection(**launch_plan['model']).resolve(credentials)
        if ('FORGECODE_API_KEY' in launch_plan['credential_references']
                and credentials.get('FORGECODE_API_KEY', '').strip() != config.api_key):
            raise ValueError('FORGECODE_API_KEY is reserved for the frozen primary credential')
        roles = launch_plan['composition']['definition'].get('role_models', {})
        for alias in set(roles.values()) - {'default', ''}:
            ModelSelection(**launch_plan['models'][alias]).resolve(credentials)
    else:
        config = None if args.agent == 'oracle' or args.prepare_only else ForgeConfig.from_env(model_environment(args.env_file, overrides))
    model = {key: value for key, value in asdict(config).items() if key != 'api_key'} if config else None
    from benchmark.harbor.run_forge import EVALUATION_EXECUTION
    manifest = {'schema_version': 'forge.evaluation.v1', 'dataset': args.dataset,
        'dataset_ref': args.dataset_ref, 'selection': {'tasks': args.task, 'n_tasks': args.n_tasks, 'all': args.all},
        'harbor_version': '0.18.0', 'usage': 'evaluation-only', 'model': model,
        'agent': args.agent, 'concurrency': args.concurrency,
        'setup_concurrency': min(args.setup_concurrency, args.concurrency),
        'attempts': 1, 'task_retries': args.max_retries,
        'harness_budgets': False, 'completion_policy': args.completion_policy or 'normal',
        'execution': dict(EVALUATION_EXECUTION),
        'timeout_multiplier': args.timeout_multiplier or 1,
        'agent_setup_timeout_multiplier': args.agent_setup_timeout_multiplier,
        'grader': {'harbor_version': '0.18.0', 'protocol': 'official-task-verifier',
                   'env': {'UV_HTTP_TIMEOUT': '120', 'UV_CACHE_DIR': '/opt/forgecode-cache',
                           'UV_PYTHON_INSTALL_DIR': '/opt/forgecode-cache/python'}},
        'parameters': {'temperature': None, 'top_p': None, 'max_output_tokens': config.max_tokens,
                       'reasoning_effort': config.reasoning_effort} if config else None,
        'harness': {'max_context_tokens': model['context_window'], 'compaction_enabled': True,
                    'max_delivery_repairs': 2, 'explore_enabled': True,
                    'trusted_extensions_enabled': False} if config else None}
    if launch_plan:
        from benchmark.harbor.platform import runtime_bundle
        if launch_plan.get('execution', EVALUATION_EXECUTION) != EVALUATION_EXECUTION:
            raise ValueError('Frozen plan execution policy cannot be overridden')
        if args.dataset != launch_plan['dataset'] or args.task != list(launch_plan['taskset']['tasks']):
            raise ValueError('Launch arguments differ from frozen task conditions')
        if args.max_retries != 0 or args.concurrency != 1 or args.timeout_multiplier not in (None, 1) or args.agent_setup_timeout_multiplier != 12:
            raise ValueError('Launch protocol differs from frozen plan')
        if 'run_policy' in launch_plan:
            policy = launch_plan['run_policy']
            if (config.request_timeout_seconds != policy['request_timeout_seconds']
                    or manifest['grader']['protocol'] != policy['grader'] or manifest['usage'] != policy['usage']):
                raise ValueError('Frozen model, accounting or grader policy differs from runtime')
            manifest['run_policy'] = policy
        manifest['harness'].update(launch_plan['harness'])
        completion = launch_plan.get('completion_policy', 'strict')
        if args.completion_policy is not None and args.completion_policy != completion:
            raise ValueError('Completion policy differs from frozen plan')
        manifest['completion_policy'] = completion
        manifest['composition'] = runtime_bundle(args.launch_plan, expected_hash=launch_plan['plan_hash'])
        manifest['source_manifest'] = launch_plan['source_manifest']
    proxy = model_environment(args.env_file, normalize_aliases=False).get('FORGECODE_EVALUATION_PROXY')
    if proxy:
        endpoint = urlsplit(proxy)
        if (endpoint.scheme not in {'http', 'https'} or not endpoint.hostname or endpoint.username is not None
                or endpoint.password is not None or endpoint.path not in {'', '/'} or endpoint.query or endpoint.fragment
                or any(ch.isspace() for ch in proxy)):
            raise ValueError('FORGECODE_EVALUATION_PROXY requires an HTTP(S) endpoint without credentials, query or path.')
        _ = endpoint.port  # Validate before storing the endpoint in the public manifest.
        manifest['evaluation_proxy'] = proxy
    return config, manifest


def frozen_job(args, manifest, taskset, source, output):
    """Use the pinned Harbor models, with no moving dataset resolution at launch."""
    from harbor.models.job.config import JobConfig, RetryConfig
    from harbor.models.metric.config import MetricConfig
    from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TaskConfig, VerifierConfig
    from benchmark.adapters.materialize import resolve_task
    frozen = {key: manifest[key] for key in ('run_id', 'parameters', 'harness', 'source_manifest', 'model')}
    frozen['completion_policy'] = manifest.get('completion_policy', 'strict')
    if 'run_policy' in manifest:
        frozen['run_policy'] = manifest['run_policy']
    if manifest.get('composition'):
        frozen['composition'] = json.loads(json.dumps(manifest['composition']))
        for selection in frozen['composition']['models'].values():
            if selection.get('base_url'):
                selection['base_url'] = container_base_url(selection['base_url'])
    if manifest.get('prepared_images'):
        frozen['prepared_images'] = True
    if frozen['model']:
        frozen['model'] = {**frozen['model'], 'base_url': container_base_url(frozen['model']['base_url'])}
    model = frozen['model']
    env = {'FORGECODE_API_KEY': '${FORGECODE_API_KEY}',
           'FORGECODE_PROVIDER': model['provider'], 'FORGECODE_MODEL': model['model_id'],
           'FORGECODE_BASE_URL': model['base_url'], 'FORGECODE_MODEL_MAX_TOKENS': str(model['max_tokens']),
           'FORGECODE_CONTEXT_WINDOW': str(model['context_window']),
           'FORGECODE_REASONING_EFFORT': model['reasoning_effort'] or '',
           'MODEL_REQUEST_TIMEOUT_SECONDS': str(model['request_timeout_seconds'])} if model else {}
    agent = AgentConfig(name='oracle') if args.agent == 'oracle' else AgentConfig(import_path=AGENT,
        model_name=model['model_id'], env=env,
        kwargs={'source_dir': str(source), 'frozen_configuration': json.dumps(frozen)})
    if frozen.get('composition'):
        agent.env.update({name: '${' + name + '}' for name in frozen['composition']['credential_references']})
    mounts = [] if manifest.get('prepared_image_mapping') else [
        {'type': 'bind', 'source': str(args.cache_dir.resolve()), 'target': '/opt/forgecode-cache'}]
    return JobConfig(job_name='job', jobs_dir=output, n_attempts=1, n_concurrent_trials=args.concurrency,
        metrics=[MetricConfig()],
        verifier=VerifierConfig(env=manifest['grader']['env']),
        retry=RetryConfig(max_retries=args.max_retries), timeout_multiplier=args.timeout_multiplier or 1,
        agent_setup_timeout_multiplier=args.agent_setup_timeout_multiplier,
        environment=EnvironmentConfig(import_path='benchmark.adapters.docker:EvaluationDockerEnvironment',
            kwargs={'receipt_path': str(output / 'resources.jsonl'),
                    'setup_concurrency': manifest['setup_concurrency'],
                    **({'evaluation_proxy': manifest['evaluation_proxy']} if manifest.get('evaluation_proxy') else {}),
                    'prepared_images': manifest.get('prepared_image_mapping', {})},
            force_build=args.force_build, mounts=mounts),
        agents=[agent], tasks=[TaskConfig(path=resolve_task(output / 'tasks', taskset, name),
                                          source=args.dataset) for name in taskset['tasks']])


def main(argv: Sequence[str] | None = None, *, default_dataset: str | None = None,
         default_output_dir: Path | None = None) -> int:
    parser = build_parser(default_dataset=default_dataset, default_output_dir=default_output_dir)
    args = parser.parse_args(argv)
    for name in ('concurrency', 'setup_concurrency', 'agent_setup_timeout_multiplier'):
        if getattr(args, name) < 1:
            parser.error(f'--{name.replace("_", "-")} must be positive')
    if args.n_tasks is not None and args.n_tasks < 1 or args.max_retries < 0:
        parser.error('Task count must be positive and retries non-negative.')
    if args.timeout_multiplier is not None and not 0 < args.timeout_multiplier <= 1:
        parser.error('Timeout multiplier must be in (0, 1]; official benchmark deadlines cannot be extended.')
    if (args.prepare_only or args.prepared_images) and (args.agent == 'oracle' or args.force_build):
        parser.error('Prepared images require the ForgeCode agent and prebuilt official task images.')
    if not args.dry_run or args.launch_plan:
        from benchmark import require_harbor
        require_harbor()
    try:
        config, manifest = effective_configuration(args)
    except ValueError as error:
        parser.error(str(error))
    checks = preconditions(args.source_dir)
    output = (args.output_dir or evaluation_directory() / (
        datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid4().hex[:8])).expanduser().resolve()
    if args.dry_run:
        print(json.dumps({**manifest, 'output_dir': str(output), 'preconditions': checks,
                          'ready': all(checks.values()), 'model_calls': 0}, indent=2))
        return 0
    if not all(checks.values()):
        hint = '' if checks['harbor_command'] else '. Install forge-code[evaluation] in this environment.'
        parser.error('Unmet prerequisites: ' + ', '.join(key for key, ready in checks.items() if not ready) + hint)
    if config and not local_provider_available(config.base_url):
        parser.error('The configured local model provider is not listening.')
    from benchmark.adapters.materialize import materialize_dataset, reuse_taskset
    from benchmark.harbor.snapshot import freeze_source
    from benchmark.harbor.controller import run_controller
    output.mkdir(parents=True, exist_ok=False)
    manifest['run_id'] = 'run-' + str(uuid4())
    selection = dict(dataset=args.dataset, ref=args.dataset_ref, task_names=args.task,
                     n_tasks=args.n_tasks, destination=output / 'tasks')
    taskset = (reuse_taskset(args.taskset_dir, **selection) if args.taskset_dir else
               asyncio.run(materialize_dataset(**selection)))
    source = freeze_source(args.source_dir, output / '.source-snapshots',
                           expected_manifest=manifest.get('source_manifest'))
    driver = source if args.source_dir.resolve() == PROJECT_ROOT else freeze_source(PROJECT_ROOT, output / '.driver-snapshots')
    manifest.update(source_manifest=json.loads((source.parent / 'manifest.json').read_text(encoding='utf-8')),
                    driver_manifest=json.loads((driver.parent / 'manifest.json').read_text(encoding='utf-8')),
                    taskset=taskset)
    if args.prepare_only or args.prepared_images:
        from benchmark.harbor.prepare import prepare_images, task_images, validate_prepared
        images = task_images(output / 'tasks', taskset)
        from benchmark.harbor.verifier_cache import verifier_specs
        specs = verifier_specs(output / 'tasks', taskset)
        if args.prepare_only:
            prepare_images(source, manifest['source_manifest'], images, args.cache_dir,
                           output / 'prepared-images.json', verifier_dependencies=specs)
            print(f'Prepared images: {output / "prepared-images.json"}', flush=True)
            return 0
        prepared = json.loads(args.prepared_images.read_text(encoding='utf-8'))
        if (not prepared.get('verifier_cache_image_id') or not prepared.get('verifier_bootstrap')
                or any(s not in prepared.get('verifier_dependencies', []) for s in specs)):
            raise ValueError('Prepared images lack the selected verifier dependency cache; prepare again')
        manifest['grader']['env']['FORGECODE_VERIFIER_CACHE'] = '1'
        manifest['prepared_image_mapping'] = validate_prepared(prepared, manifest['source_manifest']['content_sha256'], images)
        manifest['prepared_images'] = prepared
    job = frozen_job(args, manifest, taskset, source, output)
    if not manifest.get('prepared_images'):
        from benchmark.harbor.verifier_cache import INSTALLER_URL
        scripts = (task.path / 'tests/test.sh' for task in job.tasks)
        if any(path.is_file() and INSTALLER_URL in path.read_text(encoding='utf-8', errors='replace') for path in scripts):
            directory = output / '.official-bin'
            directory.mkdir()
            shim = directory / 'curl'
            shim.write_text((driver / 'benchmark/harbor/verifier_curl.sh').read_text(encoding='utf-8'), newline='\n')
            shim.chmod(0o755)
            manifest['grader']['env']['FORGECODE_VERIFIER_BOOTSTRAP'] = '1'
            job.verifier.env['FORGECODE_VERIFIER_BOOTSTRAP'] = '1'
            job.environment.mounts.append({'type': 'bind', 'source': str(directory),
                                           'target': '/opt/forgecode-official-bin', 'read_only': True})
    (output / 'experiment.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    configuration = output / 'harbor.json'
    # All credentials here are templates. Preserve numeric *_TOKENS settings;
    # Harbor's default sensitive-key serializer otherwise redacts them too.
    configuration.write_text(job.model_dump_json(indent=2, context={'redact_sensitive_env': False}) + '\n', encoding='utf-8')
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    command = [harbor_executable(), 'run', '--config', str(configuration), '-y']
    command += ['--plugin', 'benchmark.harbor.deadline_plugin:ForgeCodeDeadlinePlugin']
    env = {**os.environ, 'PYTHONPATH': str(driver), 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    if config:
        env['FORGECODE_API_KEY'] = config.api_key
    if manifest.get('composition'):
        values = model_environment(args.env_file, normalize_aliases=False)
        for name in manifest['composition']['credential_references']:
            if name in values and name != 'FORGECODE_API_KEY':
                env[name] = values[name]
    print(f'Frozen evaluation: {output}', flush=True)
    return run_controller(command, cwd=output, env=env, output_dir=output,
                          metadata={'run_id': manifest['run_id'], 'experiment': 'experiment.json', 'supports_drain': True})


if __name__ == '__main__':
    raise SystemExit(main())
