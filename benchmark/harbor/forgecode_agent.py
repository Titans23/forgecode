'''Harbor installed-agent adapter for the current ForgeCode checkout.'''

from __future__ import annotations

import math
import asyncio
import json
import re
from pathlib import Path
import shlex
import shutil
from time import monotonic
from typing import Final, override
from uuid import uuid4

from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from forge.config import DEFAULT_MODEL_CONTEXT_WINDOW, DEFAULT_MODEL_MAX_TOKENS


_AGENT_ROOT: Final = '/opt/forgecode-agent'
_REMOTE_SOURCE_DIR: Final = '/installed-agent/forgecode-src'
_CACHE_DIR: Final = '/opt/forgecode-cache'
_INSTRUCTION_PATH: Final = '/tmp/forgecode-benchmark-instruction.txt'
_MAX_PATCH_BYTES = 100 * 1024 * 1024
_PATCH_CAPTURE_SECONDS = 30
_INSTALL_LOG_CHAR_LIMIT = 1024 * 1024


_BENCHMARK_EXECUTION_GUIDANCE: Final = '''

[Public benchmark execution]
This is a disposable task container. Within the task's permissions, commands may
build supplied source, install dependencies and generate output files or datasets.
Preserve supplied inputs, simulators and tests unless the task permits changes.
Create the requested artifacts at the exact paths.

Choose a focused behavioral check appropriate to the task and remaining time.
After it passes, repeat or broaden checks only for a relevant change or unresolved
failure. Do not spend the remaining task time repeating unchanged expensive checks.
A test entrypoint must actually execute its tests, not merely import definitions.
Assert required thresholds against the specification or independent reference;
do not mask failures or weaken expectations. Missing executables may need building.
Investigate a concrete recovery step before stopping.

Official verifiers independently grade the result after your turn. Requirement IDs
and JSON output_checks are optional here; assertions inside an executed test are
valid checks. Explain untested requirements honestly; internal completion is not
an official passing grade.
'''


class ForgeCodeHarborAgent(BaseInstalledAgent):
    '''Install ForgeCode in each task and run one non-interactive turn.'''

    def __init__(
        self,
        *args,
        install_retries: int | str = 5,
        install_retry_delay_seconds: float | str = 20,
        source_dir: str | Path | None = None,
        package: str | None = None,
        frozen_configuration: str | None = None,
        **kwargs,
    ) -> None:
        removed = {'max_model_calls', 'max_tool_calls', 'max_turn_seconds'} & kwargs.keys()
        if removed:
            raise ValueError('Harness budgets have been removed: ' + ', '.join(sorted(removed)))
        super().__init__(*args, **kwargs)
        self._install_retries = _positive_int(
            install_retries, 'install_retries'
        )
        self._install_retry_delay_seconds = _positive_float(
            install_retry_delay_seconds, 'install_retry_delay_seconds'
        )
        self._source_dir = (
            Path(source_dir).expanduser().resolve()
            if source_dir is not None
            else _default_source_dir()
        )
        self._package = package
        self._frozen_configuration = json.loads(frozen_configuration) if frozen_configuration else None
        if package is not None and self._frozen_configuration:
            raise ValueError('A bound RunSpec requires its frozen local source, not a package override.')
        self._phase_deadline: float | None = None
        self._patch_baseline: str | None = None

    def set_phase_timeout(self, seconds: float | None) -> None:
        self._phase_deadline = None if seconds is None else monotonic() + _positive_float(seconds, 'phase_timeout')
        self._patch_baseline = None

    def effective_turn_seconds(self) -> float:
        # Official task deadline owns cancellation; leave time for log export.
        if self._phase_deadline is None:
            raise ValueError('An official Harbor phase deadline is required.')
        remaining = self._phase_deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError('Harbor phase deadline expired before agent launch.')
        # Leave time for interpreter startup, supervisor shutdown and log export.
        reserve = min(30.0, remaining / 2)
        return remaining - reserve

    @staticmethod
    @override
    def name() -> str:
        return 'forgecode'

    @override
    def get_version_command(self) -> str | None:
        return (
            f'{shlex.quote(_venv_python())} -c '
            '"from importlib.metadata import version; '
            "print(version('forge-code'))\""
        )

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        if (self._frozen_configuration or {}).get('prepared_images'):
            from benchmark.harbor.prepare import installed_check
            digest = self._frozen_configuration['source_manifest']['content_sha256']
            await self._exec_install(environment, command=installed_check(digest))
            return
        from benchmark.harbor.snapshot import verified_core
        install_spec = await self._prepare_install_spec(environment)
        core = verified_core(self.logs_dir / 'forgecode-source') if self._package is None else None
        user = shlex.quote(str(environment.default_user or 'root'))
        apt_setup = ''
        if self._frozen_configuration:
            import certifi
            ca_file = '/installed-agent/forge-apt-bootstrap-ca.pem'
            await environment.upload_file(Path(certifi.where()), ca_file)
            transport = Path(__file__).with_name('apt_transport.sh').read_text(encoding='utf-8')
            apt_setup = shlex.join(['bash', '-c', transport, 'apt-transport', '/etc/apt',
                                    '/etc/ssl/certs/ca-certificates.crt', ca_file]) + '; ' + _prerequisite_install_command()
        await self._exec_install(
            environment,
            user='root',
            command=(
                'set -euo pipefail; '
                + apt_setup
                + f'mkdir -p {shlex.quote(_AGENT_ROOT)} '
                f'{shlex.quote(_AGENT_ROOT + "/bin")} '
                f'{shlex.quote(_CACHE_DIR)}; '
                f'chown -R {user}:{user} {shlex.quote(_AGENT_ROOT)}; '
                f'chown {user}:{user} {shlex.quote(_CACHE_DIR)}'
            ),
        )
        await self._exec_install(
            environment,
            command=_locked_install_command(install_spec, core_lock=core) if self._frozen_configuration else _install_command(
                install_spec,
                core_lock=core, retries=self._install_retries,
                retry_delay_seconds=self._install_retry_delay_seconds,
            ),
        )
        composition = (self._frozen_configuration or {}).get('composition')
        if composition:
            requirements = _plugin_requirements(composition['dependencies'])
            if not requirements:
                return
            path = self.logs_dir / 'plugin-requirements.lock'
            path.write_text(requirements, encoding='utf-8')
            remote = _AGENT_ROOT + '/plugin-requirements.lock'
            await environment.upload_file(path, remote)
            await self._exec_install(environment, command=f'{shlex.quote(_AGENT_ROOT + "/bin/uv")} pip install --no-deps '
                f'--python {shlex.quote(_venv_python())} --cache-dir {shlex.quote(_CACHE_DIR)} -r {shlex.quote(remote)}')

    async def _exec_install(self, environment: BaseEnvironment, command: str, *, user: str | int | None = None):
        """Retain installation output before Harbor truncates its exception text."""
        from forge.sessions.trajectory import exception_diagnostics, redact_text
        result = None
        started = monotonic()
        self.logger.debug('Running command: %s', redact_text(command), extra={'user': str(user)})
        try:
            result = await environment.exec(command=f'set -o pipefail; {command}', user=user)
            if result.return_code != 0:
                raise self._classify_exec_error(command, result)
            return result
        except BaseException as error:
            report = {'command': _install_log_text(command), 'user': user,
                      'duration_seconds': round(monotonic() - started, 3),
                      'return_code': result.return_code if result is not None else None,
                      'output_available': result is not None,
                      'stdout': _install_log_text(result.stdout) if result is not None else None,
                      'stderr': _install_log_text(result.stderr) if result is not None else None,
                      'exception': exception_diagnostics(error)}
            try:
                directory = self.logs_dir / 'setup'
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / f'install-error-{uuid4().hex}.json'
                target.write_text(json.dumps(report, ensure_ascii=False) + '\n', encoding='utf-8')
                error.add_note(f'Installation diagnostics: {target}')
            except OSError as log_error:
                self.logger.warning('Installation diagnostics could not be saved: %s', redact_text(str(log_error)))
            raise

    @with_prompt_template
    @override
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        context.metadata = {**(context.metadata or {}), 'harness_budgets': False,
                            'official_task_seconds_remaining': self.effective_turn_seconds(),
                            'outer_deadline_bound': self._phase_deadline is not None}
        resume = instruction.startswith(
            'The tests are correct. Do not modify the tests.'
        )
        instruction_file = self.logs_dir / 'forgecode-benchmark-instruction.txt'
        instruction_file.write_text(
            instruction.rstrip()
            + _BENCHMARK_EXECUTION_GUIDANCE,
            encoding='utf-8',
        )
        await environment.upload_file(instruction_file, _INSTRUCTION_PATH)
        if self._frozen_configuration:
            if 'run_id' in self._frozen_configuration:
                self._frozen_configuration['harbor_trial_id'] = str(self.context_id or self.logs_dir.parent.name)
                self._frozen_configuration['scope'] = {
                    'run_id': self._frozen_configuration['run_id'],
                    'trial_id': 'trial-' + str(uuid4()),
                    'trace_id': uuid4().hex, 'span_id': uuid4().hex[:16],
                }
                self._frozen_configuration['attempt_id'] = 'attempt-' + str(uuid4())
            frozen=self.logs_dir/'forgecode-harness.json'
            frozen.write_text(json.dumps(self._frozen_configuration),encoding='utf-8')
            await environment.upload_file(frozen,'/installed-agent/forgecode-harness.json')
            baseline_file = self.logs_dir / 'forgecode-patch-baseline.txt'
            if resume and baseline_file.is_file():
                baseline = baseline_file.read_text().strip()
            else:
                result = await environment.exec(command='set -e; ' + _git_baseline_command() + 'git rev-parse HEAD')
                baseline = (result.stdout or '').strip().splitlines()[-1] if result.stdout else ''
                if result.return_code != 0 or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', baseline):
                    raise RuntimeError('Pre-agent Git baseline unavailable: ' + str(getattr(result, 'stderr', '') or result.stdout)[-4096:])
                baseline_file.write_text(baseline + '\n', encoding='utf-8')
            self._patch_baseline = baseline
        await self.exec_as_agent(environment,
            command=self._run_command(resume=resume, message_file=_INSTRUCTION_PATH),
            env={'FORGECODE_DISABLE_GLOBAL_SKILLS': '1'})

    async def capture_patch(self, environment):
        # Called by the phase adapter AFTER Harbor's agent clock, BEFORE grading.
        # Archival failure must not replace the agent result or prevent grading.
        from forge.sessions.trajectory import redact_text
        baseline, self._patch_baseline = self._patch_baseline, None
        if baseline is None:
            return
        started = monotonic()
        diagnostic = {'phase': 'patch_capture', 'baseline': baseline,
                      'timeout_seconds': _PATCH_CAPTURE_SECONDS, 'status': 'failed'}
        patch_path = self.logs_dir/'forgecode-pregrade.patch'
        try:
            # A failed new capture must never expose a previous attempt's patch.
            patch_path.unlink(missing_ok=True)
            command = (f'{shlex.quote(_venv_python())} -I -m benchmark.harbor.process_supervisor '
                       f'--timeout-seconds {_PATCH_CAPTURE_SECONDS} -- bash -c '
                       + shlex.quote(_patch_capture_command(baseline)))
            # The in-container supervisor owns Git descendants; transport gets
            # an extra ten seconds for cleanup and delivery of the final result.
            async with asyncio.timeout(_PATCH_CAPTURE_SECONDS + 10):
                result = await environment.exec(command=command, timeout_sec=_PATCH_CAPTURE_SECONDS + 10)
            patch = (result.stdout or '').encode()
            omitted = re.fullmatch(rb'FORGECODE_PATCH_BYTES ([0-9]+)\s*', patch) if result.return_code == 0 else None
            diagnostic.update(return_code=result.return_code,
                status=('timed_out' if result.return_code == 124 else 'failed') if result.return_code
                       else 'omitted_size_limit' if omitted else 'captured',
                patch_bytes=int(omitted[1]) if omitted else len(patch), patch_bytes_exact=not bool(omitted),
                stderr=redact_text(getattr(result, 'stderr', '') or '')[-4096:],
                error_output=redact_text(result.stdout or '')[-4096:] if result.return_code else '')
            if result.return_code == 0 and not omitted:
                patch_path.write_bytes(patch)
        except asyncio.CancelledError:
            diagnostic['status'] = 'cancelled'
            raise
        except Exception as error:
            diagnostic.update(status='timed_out' if isinstance(error, TimeoutError) else 'failed',
                              exception_type=type(error).__name__, message=redact_text(str(error))[:2000])
        finally:
            diagnostic['duration_seconds'] = round(monotonic() - started, 3)
            try:
                (self.logs_dir/'forgecode-patch-capture.json').write_text(json.dumps(diagnostic), encoding='utf-8')
            except OSError:
                self.logger.warning('Patch capture diagnostics could not be persisted; agent result is unchanged.')

    async def _prepare_install_spec(self, environment: BaseEnvironment) -> str:
        if self._package is not None:
            return self._package
        staged = self._stage_local_source()
        await self._exec_install(
            environment,
            user='root',
            command=(
                'set -euo pipefail; '
                f'rm -rf {shlex.quote(_REMOTE_SOURCE_DIR)}; '
                f'mkdir -p {shlex.quote(_REMOTE_SOURCE_DIR)}'
            ),
        )
        await environment.upload_dir(staged, _REMOTE_SOURCE_DIR)
        user = shlex.quote(str(environment.default_user or 'root'))
        await self._exec_install(
            environment,
            user='root',
            command=(
                f'chown -R {user}:{user} '
                f'{shlex.quote(_REMOTE_SOURCE_DIR)}'
            ),
        )
        return _REMOTE_SOURCE_DIR

    def _stage_local_source(self) -> Path:
        source = self._source_dir
        if source is None:
            raise ValueError('No local ForgeCode source directory is available.')
        plan = (self._frozen_configuration or {}).get('plan')
        manifest = (self._frozen_configuration or {}).get('source_manifest')
        if plan:
            from benchmark.adapters.harbor import export_runspec
            expected = export_runspec(plan['spec'], plan['resolved_snapshots'])
            if plan['spec_hash'] != expected['spec_hash']:
                raise ValueError('Frozen plan hash changed before staging')
            manifest = plan['resolved_snapshots']['source']['manifest']
        if manifest is not None:
            from benchmark.harbor.snapshot import verify_frozen_source
            verify_frozen_source(source, manifest)
        required = (
            source / 'pyproject.toml',
            source / 'README.md',
            source / 'forge',
            source / 'benchmark',
        )
        missing = [str(path) for path in required if not path.exists()]
        if missing:
            raise ValueError(
                'ForgeCode source directory is incomplete; missing '
                + ', '.join(missing)
            )

        from benchmark.harbor.snapshot import verified_core
        core = verified_core(source)
        staged = self.logs_dir / 'forgecode-source'
        if staged.exists():
            shutil.rmtree(staged)
        staged.mkdir(parents=True)
        shutil.copy2(source / 'pyproject.toml', staged / 'pyproject.toml')
        shutil.copy2(source / 'README.md', staged / 'README.md')
        for name in ('LICENSE', 'THIRD_PARTY_NOTICES.md'):
            if (source / name).is_file():
                shutil.copy2(source / name, staged / name)
        if (source / 'licenses').is_dir():
            shutil.copytree(source / 'licenses', staged / 'licenses')
        shutil.copytree(
            source / 'forge',
            staged / 'forge',
            ignore=_ignore_source_artifacts,
        )
        staged_benchmark = staged / 'benchmark'
        staged_benchmark.mkdir()
        shutil.copy2(
            source / 'benchmark' / '__init__.py',
            staged_benchmark / '__init__.py',
        )
        shutil.copytree(
            source / 'benchmark' / 'harbor',
            staged_benchmark / 'harbor',
            ignore=_ignore_source_artifacts,
        )
        for relative in ('benchmark/core','benchmark/adapters'):
            if (source/relative).exists():
                shutil.copytree(source/relative,staged/relative,ignore=_ignore_source_artifacts)
        if (source/'uv.lock').is_file():
            shutil.copy2(source/'uv.lock',staged/'uv.lock')
        if core:
            shutil.copy2(source / 'core-artifact.lock', staged)
            (staged / '.core-dist').mkdir()
            shutil.copy2(source / '.core-dist' / core['filename'], staged / '.core-dist')
        if verified_core(staged) != core:
            raise ValueError('Core pin changed before upload')
        if (source/'benchmark/catalog.py').is_file():
            shutil.copy2(source/'benchmark/catalog.py',staged/'benchmark/catalog.py')
        if manifest is not None:
            verify_frozen_source(staged, manifest)
        return staged

    def _run_command(
        self,
        instruction: str | None = None,
        *,
        resume: bool = False,
        message_file: str | None = None,
    ) -> str:
        if (instruction is None) == (message_file is None):
            raise ValueError(
                'Provide exactly one of instruction or message_file.'
            )
        resume_arg = '--resume ' if resume else ''
        log_name = 'forgecode-repair.txt' if resume else 'forgecode.txt'
        effective_seconds = self.effective_turn_seconds()
        # Only the official deadline stops the agent; the supervisor owns its
        # process tree and cleanup. No independent cumulative Harness timeout.
        watchdog_timeout = format(effective_seconds, 'g')
        baseline = '' if resume or self._frozen_configuration else _git_baseline_command()
        message_arg = (
            f'--message-file {shlex.quote(message_file)}'
            if message_file is not None
            else f'--message {shlex.quote(instruction or "")}'
        )
        return (
            'set -o pipefail; '
            # 两层 Python 都隔离导入路径，任务中的 benchmark.py 不得遮蔽已安装包。
            f'{baseline}'
            'export FORGE_DATA_DIR=/logs/agent/forgecode-state; '
            'export FORGE_SERVICE_HANDOFF_DIR=/logs/agent/forge-services; '
            'export ANTHROPIC_API_KEY="${FORGECODE_API_KEY}"; '
            'export FORGE_API_KEY="${FORGECODE_API_KEY}"; '
            'export FORGE_PROVIDER="${FORGECODE_PROVIDER:-anthropic}"; '
            'export FORGE_REASONING_EFFORT="${FORGECODE_REASONING_EFFORT:-}"; '
            'export MODEL_ID="${FORGECODE_MODEL}"; '
            'export FORGE_MODEL="${FORGECODE_MODEL}"; '
            'export ANTHROPIC_BASE_URL="${FORGECODE_BASE_URL}"; '
            'export FORGE_BASE_URL="${FORGECODE_BASE_URL}"; '
            f'export MODEL_MAX_TOKENS="${{FORGECODE_MODEL_MAX_TOKENS:-{DEFAULT_MODEL_MAX_TOKENS}}}"; '
            f'export MODEL_CONTEXT_WINDOW="${{FORGECODE_CONTEXT_WINDOW:-{DEFAULT_MODEL_CONTEXT_WINDOW}}}"; '
            f'{shlex.quote(_venv_python())} -I -m benchmark.harbor.process_supervisor '
            f'--timeout-seconds {shlex.quote(watchdog_timeout)} --shutdown-grace-seconds 10 '
            '--service-receipts /logs/agent/forge-services -- '
            f'{shlex.quote(_venv_python())} -I -m benchmark.harbor.run_forge '
            '--project . '
            + ('--frozen-configuration /installed-agent/forgecode-harness.json --result-file /logs/agent/forgecode-result.json ' if self._frozen_configuration else '')
            +
            f'{resume_arg}'
            f'{message_arg} '
            f'2>&1 | tee /logs/agent/{log_name}; '
            'FORGECODE_EXIT="${PIPESTATUS[0]}"; '
            'FORGECODE_TIMED_OUT=false; '
            'if [ "$FORGECODE_EXIT" -eq 124 ]; then '
            '  FORGECODE_TIMED_OUT=true; '
            'fi; '
            'printf \'{"exit_code":%s,"timed_out":%s}\\n\' '
            '  "$FORGECODE_EXIT" "$FORGECODE_TIMED_OUT" '
            '  > /logs/agent/forgecode-status.json.tmp; '
            'mv /logs/agent/forgecode-status.json.tmp '
            '  /logs/agent/forgecode-status.json; '
            'if find /logs/agent/forgecode-state -path "*/sessions/*.jsonl" '
            '  -type f -print -quit 2>/dev/null | grep -q .; then '
            '  find /logs/agent/forgecode-state -path "*/sessions/*.jsonl" '
            '    -type f -exec cp {} /logs/agent/ \\;; '
            'fi; '
            'exit "$FORGECODE_EXIT"'
        )


class LegacyBaselineHarborAgent(ForgeCodeHarborAgent):
    '''Evaluation-only bootstrap for the frozen eff5909 API, never a product kernel.

    The old source runs unchanged. Only installation constraints and its older
    command-line deadline interface are adapted for a controlled comparison.
    '''

    def _stage_local_source(self) -> Path:
        staged = super()._stage_local_source()
        lock = Path(__file__).with_name('runtime-requirements.txt')
        shutil.copy2(lock, staged / 'benchmark' / 'harbor' / lock.name)
        supervisor = Path(__file__).with_name('process_supervisor.py')
        shutil.copy2(supervisor, staged / 'benchmark' / 'harbor' / supervisor.name)
        return staged


def _install_log_text(value: str | None) -> dict | None:
    from forge.sessions.trajectory import redact_text
    if value is None:
        return None
    safe = redact_text(value)
    truncated = len(safe) > _INSTALL_LOG_CHAR_LIMIT
    text = (safe[:_INSTALL_LOG_CHAR_LIMIT // 2] + '\n[output omitted]\n'
            + safe[-_INSTALL_LOG_CHAR_LIMIT // 2:]) if truncated else safe
    return {'text': text, 'characters': len(safe), 'truncated': truncated}


def _patch_capture_command(baseline: str) -> str:
    # Runtime checkpoints may leave the working index locked on interruption.
    # Collection owns a separate index and never stages into the Agent's index.
    return (
        'set -eo pipefail; capture_dir=$(mktemp -d); '
        'trap \'rm -f "$capture_dir/index" "$capture_dir/index.lock" "$capture_dir/stderr" "$capture_dir/patch"; rmdir "$capture_dir"\' EXIT; '
        'export GIT_INDEX_FILE="$capture_dir/index"; '
        'capture_status=0; { git -c core.hooksPath=/dev/null read-tree ' + shlex.quote(baseline) + ' && '
        'git -c core.hooksPath=/dev/null -c core.fsmonitor=false add --intent-to-add -- . && '
        'git --no-pager -c core.fsmonitor=false -c core.hooksPath=/dev/null '
        'diff --no-ext-diff --no-textconv --binary ' + shlex.quote(baseline) + ' | '
        # Stop reading at the limit. SIGPIPE from Git is expected only when the
        # bounded file proves overflow; other Git failures remain failures.
        f'head -c {_MAX_PATCH_BYTES + 1} >"$capture_dir/patch"; '
        '} 2>"$capture_dir/stderr" || capture_status=$?; '
        'patch_bytes=0; if [ -f "$capture_dir/patch" ]; then patch_bytes=$(wc -c <"$capture_dir/patch"); fi; '
        f'if [ "$patch_bytes" -gt {_MAX_PATCH_BYTES} ] && '
        '{ [ "$capture_status" -eq 0 ] || [ "$capture_status" -eq 141 ]; }; then '
        'echo "FORGECODE_PATCH_BYTES $patch_bytes"; '
        'elif [ "$capture_status" -ne 0 ]; then cat "$capture_dir/stderr"; exit "$capture_status"; '
        'else cat "$capture_dir/patch"; fi'
    )


def _git_baseline_command() -> str:
    return (
        "find . -type f \\( -name '*.sh' -o -name gradlew \\) "
        "  -exec sed -i 's/\\r$//' {} \\; 2>/dev/null || true; "
        'if command -v git >/dev/null 2>&1 && '
        '  ! git rev-parse --verify HEAD >/dev/null 2>&1; then '
        '  git init --quiet; '
        '  git config user.email forgecode-harbor@example.test; '
        '  git config user.name "ForgeCode Harbor"; '
        '  git config core.whitespace cr-at-eol; '
        "  printf '\\n.forge/\\n.gradle/\\nbuild/\\ndist/\\nnode_modules/"
        "\\ntarget/\\ncoverage/\\n__pycache__/\\n.pytest_cache/\\n' "
        '    >> .git/info/exclude; '
        '  git add -A; '
        '  git commit --quiet --allow-empty -m "Harbor evaluation baseline"; '
        'fi; '
    )


def _plugin_requirements(pins: str) -> str:
    """Delivery already includes transitive pins. Never resolve a replacement runtime."""
    result = []
    for line in pins.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9_.+!-]+)', line.strip())
        if not match:
            raise ValueError('Expected a pinned plugin dependency')
        if re.sub('[-_.]+', '-', match[1]).lower() not in {'forge-code', 'forge-core'}:
            result.append(match[0] + '\n')
    return ''.join(result)


def _core_install_inputs(source: str, lock: dict | None) -> tuple[str, str]:
    if not lock:
        return '', ''
    path = source + '/.core-dist/' + lock['filename']
    checksum = shlex.quote(lock['sha256'] + '  ' + path)
    return f'printf "%s\\n" {checksum} | sha256sum -c -; ', shlex.quote(path)


def _install_command(
    install_spec: str,
    *,
    retries: int = 3,
    retry_delay_seconds: float = 5,
    core_lock: dict | None = None,
) -> str:
    verify, wheel = _core_install_inputs(install_spec, core_lock)
    install_core = ('"$UV_BIN" pip install --python "$AGENT_ROOT/.venv/bin/python" '
                    f'--cache-dir "$CACHE_DIR" {wheel} && ') if wheel else ''
    return (
        'set -euo pipefail; '
        f'{verify}AGENT_ROOT={shlex.quote(_AGENT_ROOT)}; '
        f'CACHE_DIR={shlex.quote(_CACHE_DIR)}; '
        'export UV_PYTHON_INSTALL_DIR="$CACHE_DIR/python"; '
        'UV_BIN="$AGENT_ROOT/bin/uv"; '
        'attempt=1; '
        'while true; do '
        '  if [ ! -x "$UV_BIN" ]; then '
        '    if [ -f "$CACHE_DIR/bin/uv" ]; then '
        '      cp "$CACHE_DIR/bin/uv" "$UV_BIN"; chmod 755 "$UV_BIN"; '
        '    elif command -v curl >/dev/null 2>&1; then '
        '      if curl -LsSf https://astral.sh/uv/install.sh | '
        '        UV_UNMANAGED_INSTALL="$AGENT_ROOT/bin" sh; then :; fi; '
        '    elif command -v wget >/dev/null 2>&1; then '
        '      if wget -qO- https://astral.sh/uv/install.sh | '
        '        UV_UNMANAGED_INSTALL="$AGENT_ROOT/bin" sh; then :; fi; '
        '    else echo "ForgeCode setup requires cached uv, curl, or wget." >&2; exit 64; fi; '
        '  fi; '
        '  if "$UV_BIN" python install 3.12.11 && '
        '    PYTHON_BIN="$("$UV_BIN" python find 3.12.11)"; then '
        '    if "$UV_BIN" venv "$AGENT_ROOT/.venv" '
        '      --python "$PYTHON_BIN" --clear && '
        f'      if [ -f {shlex.quote(install_spec + "/benchmark/harbor/runtime-requirements.txt")} ]; then '
        '        "$UV_BIN" pip install --require-hashes '
        '        --python "$AGENT_ROOT/.venv/bin/python" --cache-dir "$CACHE_DIR" '
        f'        -r {shlex.quote(install_spec + "/benchmark/harbor/runtime-requirements.txt")} && '
        f'        {install_core}"$UV_BIN" pip install --no-deps '
        '        --python "$AGENT_ROOT/.venv/bin/python" --cache-dir "$CACHE_DIR" '
        f'        {shlex.quote(install_spec)}; '
        '      else "$UV_BIN" pip install '
        '      --python "$AGENT_ROOT/.venv/bin/python" '
        '      --cache-dir "$CACHE_DIR" '
        f'      {wheel} {shlex.quote(install_spec)}; fi; then break; fi; '
        '  fi; '
        f'  if [ "$attempt" -ge {retries} ]; then exit 1; fi; '
        f'  sleep "$((attempt * {retry_delay_seconds:g}))"; '
        '  attempt="$((attempt + 1))"; '
        'done'
    )


def _prerequisite_install_command() -> str:
    from benchmark.harbor.prepare import bullseye_security_archive

    # Official public task images include minimal Debian/Ubuntu environments.
    # curl bootstraps pinned uv; git captures the baseline and final patch.
    return ('if ! command -v curl >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then '
        + bullseye_security_archive() +
        'forge_apt() { local attempt=1 output code; while true; do '
        'if output=$(apt-get -o Acquire::Retries=0 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 '
        '-o Acquire::http::No-Cache=true -o Acquire::https::No-Cache=true -o Acquire::PDiffs=false "$@" 2>&1); '
        'then printf "%s\\n" "$output"; return 0; else code=$?; fi; printf "%s\\n" "$output"; '
        'case "$output" in *"Hash Sum mismatch"*|*"File has unexpected size"*|*"Temporary failure resolving"*|'
        '*"Could not connect"*|*"Connection failed"*|*"Connection timed out"*) ;; '
        '*) [[ "$output" =~ (^|[[:space:]])(502[[:blank:]]+Bad[[:blank:]]+Gateway|503[[:blank:]]+Service)([[:space:]]|$) ]] '
        '|| return "$code";; esac; '
        'if [ "$attempt" -ge 3 ]; then return "$code"; fi; '
        'printf "ForgeCode prerequisite retry %s/2\\n" "$attempt"; sleep "$((attempt * 2))"; '
        'attempt="$((attempt + 1))"; done; }; '
        'forge_apt -o APT::Update::Error-Mode=any update; '
        'DEBIAN_FRONTEND=noninteractive forge_apt install -y --no-install-recommends ca-certificates curl git; '
        'fi; ')


def _locked_install_command(source: str, *, core_lock: dict | None = None) -> str:
    verify, _ = _core_install_inputs(source, core_lock)
    from benchmark.harbor.prepare import UV_VERSION
    # SHA-256 of the uv member of the official static Linux release archives
    # (x86_64 and aarch64 respectively). No trust is placed in a cache receipt.
    bootstrap = shlex.join(['bash', '-c', Path(__file__).with_name('install_uv.sh').read_text(encoding='utf-8'),
        'install-uv', UV_VERSION, _CACHE_DIR, _AGENT_ROOT + '/bin/uv',
        '6470fe2ab573e01f703fd76cada1952f7755dd0fc7f2f6ac0bee1d5f8ba4413e',
        '81c5580512517a912bad0057062d689fa74163772d43b013ee670e11fd524380'])
    return ('set -euo pipefail; '
        f'{verify}export UV_PROJECT_ENVIRONMENT={shlex.quote(_AGENT_ROOT+"/.venv")}; '
        f'export UV_PYTHON_INSTALL_DIR={shlex.quote(_CACHE_DIR+"/python")}; '
        f'UV_BIN={shlex.quote(_AGENT_ROOT+"/bin/uv")}; '
        'export UV_HTTP_RETRIES=2 UV_HTTP_TIMEOUT=60; '
        f'{bootstrap}; '
        '"$UV_BIN" --version | grep -Eq "^uv 0[.]12[.]5( |$)"; '
        '"$UV_BIN" python install 3.12.13; '
        f'"$UV_BIN" sync --frozen --no-dev --no-editable --extra coding --extra anthropic --extra openai --extra gemini --extra validation --python 3.12.13 --project {shlex.quote(source)} '
        f'--cache-dir {shlex.quote(_CACHE_DIR)}')


def _default_source_dir() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    return root if (root / 'pyproject.toml').is_file() else None


def _ignore_source_artifacts(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name == '__pycache__' or name.endswith(('.pyc', '.pyo'))
    }


def _venv_python() -> str:
    return f'{_AGENT_ROOT}/.venv/bin/python'


def _positive_int(value: int | str, name: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} must be a positive integer') from exc
    if parsed <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return parsed


def _positive_float(value: float | str, name: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} must be a positive number') from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f'{name} must be a positive number')
    return parsed
