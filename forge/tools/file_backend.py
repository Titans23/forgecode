"""Host tools, file-only permissions and one-operation approvals."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
from uuid import uuid4

from forge.execution import ExecutionRequest, ExecutionSetup
from forge.permissions.workspace import compile_policy, require_workspace_policy
from forge.tools.file_client import FileWorkerClient

from forge.protocol import ContractError, canonical_hash, validate
from forge.tools.base import ToolError, ToolRegistry, ToolResult


FILE_TOOLS = frozenset({'list_directory', 'find_files', 'read_file', 'view_image', 'grep', 'create_directory',
    'remove_directory', 'write_file', 'write_file_chunk', 'replace_text', 'apply_patch', 'git_status', 'git_diff', 'git_log'})
PROCESS_TOOLS = frozenset({'run_command', 'verify'})


PROCESS_REQUIRED = PROCESS_TOOLS | {'git_status', 'git_diff', 'git_log'}
UNAVAILABLE = 'Restricted process execution is unavailable. The command did not start.'


def process_unavailable():
    return ToolResult.fail('SANDBOX_UNAVAILABLE', UNAVAILABLE,
        summary='当前文件权限不支持启动进程，命令未执行。',
        details={'command_started': False, 'retry_with_unchanged_permissions': False,
                 'next_step': 'Continue with file tools. Do not retry or change permissions automatically.'},
        metadata={'execution_boundary': 'file-policy', 'sandbox_covered': False})


class FileToolBackend:
    def __init__(self, client):
        self.observer = client
        self.mode = 'local-trusted'
        self._observed = {}
        from forge.file_mutations import FileMutationLocks
        self.file_mutations = FileMutationLocks()

    def check_ready(self, policy, *, required_mode):
        if self.mode != required_mode or canonical_hash(policy) != self.observer.policy_hash:
            raise ContractError('Tool backend does not match the frozen execution policy', kind='SANDBOX_UNAVAILABLE', code=-32010)
        from forge.runtime.local_backend import LocalTrustedBackend
        LocalTrustedBackend().check_ready(policy, required_mode=required_mode)

    async def snapshot(self, paths, *, recursive=False):
        snapshot = await self.observer.snapshot(paths, recursive=recursive, include_content=True)
        if not snapshot['complete']:
            raise ContractError('Authorized checkpoint observation is incomplete', kind='INDETERMINATE', code=-32010)
        return snapshot

    @staticmethod
    def _plugin_call(call, registry):
        return (isinstance(registry, ToolRegistry)
                and registry.provenance(call.name).get('source') == 'trusted_plugin')

    async def execute(self, call, registry):
        # Resolve host extensions before looking up the worker's fixed wire names.
        if self._plugin_call(call, registry):
            from forge.plugins import PluginTool
            if type(registry.implementation(call.name)) is PluginTool and self.mode != 'strict':
                return await registry.execute(call.name, call.arguments)
            return ToolResult.fail('CAPABILITY_UNSATISFIED', 'Host plugin execution is unavailable.',
                metadata={'sandbox_covered': False, 'extension_provenance': registry.provenance(call.name)})
        if call.name in {'job_output', 'job_kill'}:
            from forge.tools.jobs import JobOutputTool, JobKillTool
            if isinstance(registry.implementation(call.name), (JobOutputTool, JobKillTool)):
                return await registry.execute(call.name, call.arguments)
        if call.name in FILE_TOOLS | PROCESS_TOOLS:
            validation = registry.validate(call.name, call.arguments)
            if validation is not None:
                return validation
            try:
                from forge.tools.paths import mutation_target_paths
                import os
                from pathlib import Path
                def target_path(path):
                    candidate = Path(self.observer.workspace['canonical_path']) / path
                    return (candidate.resolve(strict=False) if self.observer.policy.get('execution_mode')
                            else Path(os.path.abspath(candidate)))
                targets = ({target_path(path) for path in mutation_target_paths(call, maximum=None)}
                           if registry.effect(call.name) == 'workspace_write' else set())
                expected = {path: digest for path, digest in self._observed.items()
                    if target_path(path) in targets}
                for target in targets:
                    if not any(target_path(path) == target for path in expected):
                        expected[str(target)] = None  # Unobserved targets may only be created, not overwritten.
                from forge.process_output import process_output
                output = process_output.get()
                verification = ({'verification_mode': 'strict' if registry.implementation(call.name).strict else 'normal'}
                                if call.name == 'verify' else {})
                reply = await self.observer.request('tool', name=call.name, arguments=call.arguments,
                    expected_hashes=expected, **verification, **({'on_output': output} if output is not None else {}))
                raw = reply['result']
                validate('file-worker.tool-result', raw)
                error = ToolError(**raw['error']) if raw['error'] is not None else None
                result = ToolResult(**{**raw, 'error': error})
                if call.name == 'verify':
                    tracker = registry.implementation(call.name).tracker
                    result = replace(result, metadata={**result.metadata,
                        'workspace_revision': tracker.revision, 'environment_epoch': tracker.environment_epoch})
                for path, value in reply['observations'].items():
                    self._observed[path] = value['sha256']
                return replace(result, metadata={**result.metadata, 'execution_boundary':
                    self.mode + '-file-worker'})
            except ContractError as error:
                from forge.sessions.trajectory import exception_diagnostics, redact_text, sanitize
                details = {**error.details}
                details.setdefault('exception', exception_diagnostics(error))
                if error.kind in {'SANDBOX_UNAVAILABLE', 'HELPER_NOT_STARTED'}:
                    details['command_started'] = False
                details = sanitize(details)
                facts = {key: details[key] for key in ('cleanup', 'exit_code', 'timed_out', 'output_incomplete')
                         if key in details}
                return ToolResult.fail(error.kind, redact_text(str(error)), details=details,
                    metadata={'execution_boundary': self.mode + '-file-worker', **facts})
        # These tools mutate trusted task state or dispatch Explore with this same
        # backend. A different backend would bypass the parent session policy.
        safe_control = {'finish_task', 'review_delivery', 'load_skill', 'read_skill_resource',
            'task_get', 'task_plan', 'task_update', 'task_revise_requirement', 'read_context_artifact'}
        if call.name == 'explore_repository':
            from forge.subagents.explore import ExploreRepositoryTool
            implementation = registry.implementation(call.name)
            if type(implementation) is not ExploreRepositoryTool or implementation.tool_backend is not self:
                return ToolResult.fail('CAPABILITY_UNSATISFIED', 'Explore must use the parent tool backend.')
            return await registry.execute(call.name, call.arguments)
        if call.name in safe_control and registry.provenance(call.name).get('source') == 'builtin':
            return await registry.execute(call.name, call.arguments)
        if self.mode == 'local-trusted':
            result = await registry.execute(call.name, call.arguments)
            return replace(result, metadata={**result.metadata, 'execution_boundary': 'local-trusted-host',
                'sandbox_covered': False})
        return ToolResult.fail('CAPABILITY_UNSATISFIED', 'This tool has no restricted implementation for the prepared session.',
            metadata={'sandbox_covered': False, 'extension_provenance': registry.provenance(call.name)})

    async def close(self):
        return await self.observer.close()


class PolicyToolBackend(FileToolBackend):
    def __init__(self, client, *, mode_factory=None):
        super().__init__(client)
        self.mode = client.policy['execution_mode']
        self._mode_factory = mode_factory
        self._temporary = set()
        self._temporary_reports = []
        self._closing = None

    def check_ready(self, policy, *, required_mode):
        # This admits the trusted file policy, not an untested OS capability.
        require_workspace_policy(policy)
        if (required_mode not in ('read-only', 'workspace-write') or self.mode != required_mode
                or canonical_hash(policy) != self.observer.policy_hash):
            raise ContractError('File policy differs from the requested execution mode',
                                kind='CAPABILITY_UNSATISFIED', code=-32010)

    async def prepare_process(self):
        """Existing evaluators must stop before requesting a model or launching a process."""
        raise ContractError(UNAVAILABLE, kind='SANDBOX_UNAVAILABLE', code=-32010,
                            details={'command_started': False})

    async def execute(self, call, registry):
        if self._closing is not None:
            return ToolResult.fail('SANDBOX_UNAVAILABLE', 'Execution session is closed')
        if self._plugin_call(call, registry):
            return await super().execute(call, registry)
        if call.name in PROCESS_REQUIRED:
            invalid = registry.validate(call.name, call.arguments)
            return invalid if invalid is not None else process_unavailable()
        result = await super().execute(call, registry)
        if call.name in FILE_TOOLS:
            result = replace(result, metadata={**result.metadata,
                'execution_boundary': self.mode + '-file-policy', 'sandbox_covered': False})
        return result

    async def probe_process(self):
        return await self.prepare_process()

    def open_approved(self, mode):
        if self._closing is not None or self._mode_factory is None:
            raise ContractError('Execution provider is closed or cannot widen', kind='SANDBOX_UNAVAILABLE')
        if mode not in {'read-only': ('workspace-write', 'full-access'), 'workspace-write': ('full-access',)}.get(self.mode, ()):
            raise ContractError('Requested mode is not wider than the current mode', kind='POLICY_DENIED')
        backend = self._mode_factory(mode)
        if hasattr(backend, '_observed'):
            backend._observed.update(self._observed)
        self._temporary.add(backend)
        return backend

    async def close_approved(self, backend):
        try:
            report = await backend.close()
        except Exception as error:
            report = {'state': 'unknown', 'reason': type(error).__name__}
        self._temporary_reports.append(report)
        if hasattr(backend, '_observed'):
            self._observed.update(backend._observed)
        self._temporary.discard(backend)
        return report

    async def close(self):
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        return await asyncio.shield(self._closing)

    async def _close(self):
        reports = [await self.observer.close()]
        for backend in list(self._temporary):
            reports.append(await backend.close())
        reports.extend(self._temporary_reports)
        states = {report.get('state', 'unknown') for report in reports}
        return {'state': 'unknown' if 'unknown' in states else 'residual' if 'residual' in states else 'clean',
                'scope': 'file-policy', 'reports': reports}


def platform_temp_roots():
    return tuple(dict.fromkeys(path.resolve() for path in (Path('/tmp'), Path(tempfile.gettempdir())) if path.is_dir()))


def _policy(request):
    root, data = request.root, request.data_root
    identity = 'turn-' + str(uuid4())
    control = data / 'file-helpers' / identity
    info = root.stat()
    workspace = {'id': 'ws-' + str(uuid4()), 'canonical_path': str(root),
        'file_identity': f'{info.st_dev}:{info.st_ino}'}
    temp_roots = platform_temp_roots()
    writes = () if request.mode == 'read-only' else ((root, *temp_roots) if request.write_roots is None else request.write_roots)
    policy = {'schema_version': 'forge.sandbox.policy.v1', 'policy_id': 'policy-' + str(uuid4()),
        'execution_mode': request.mode,
        'workspace_id': workspace['id'], 'filesystem': {'read_mode': 'host_default',
            'read_roots': [str(root), *(str(Path(p).resolve(strict=True)) for p in request.read_roots)],
            'write_roots': [str(Path(p).resolve(strict=True)) for p in writes],
            'protected_paths': [], 'deny_overrides_allow': True, 'reject_unsafe_links': True},
        'network': {'mode': 'inherit', 'allowed_domains': [], 'dns_isolation_required': False},
        'limits': {'memory_bytes': None, 'disk_bytes': None, 'pids': None,
            'wall_time_seconds': None, 'command_output_bytes': 1048576,
            'session_artifact_bytes': 16777216}, 'environment_keys': [], 'fallback': 'deny',
        'session_mutation': 'replace_session'}
    policy = compile_policy(policy, workspace, control_roots=(control, data),
        temporary_roots=temp_roots,
        audit_workspace=request.mode != 'full-access').value
    return workspace, policy, control


async def open_host_execution(request: ExecutionRequest) -> ExecutionSetup:
    if request.mode != 'full-access':
        raise ContractError('Host execution requires full-access', kind='SANDBOX_UNAVAILABLE')
    workspace, policy, control = _policy(request)
    return ExecutionSetup(FileToolBackend(FileWorkerClient(workspace, policy, local_control=control)), policy)


async def open_file_execution(request: ExecutionRequest) -> ExecutionSetup:
    if request.mode not in {'read-only', 'workspace-write'}:
        raise ContractError('Unsupported file access mode', kind='SANDBOX_UNAVAILABLE')
    workspace, policy, control = _policy(request)
    temporary_roots = platform_temp_roots()

    def open_for_mode(mode):
        # Retain the frozen workspace identity and limits; never mutate the standing policy.
        temporary = deepcopy(policy)
        temporary['policy_id'] = 'policy-' + str(uuid4())
        temporary['execution_mode'] = mode
        if mode == 'read-only':
            temporary['filesystem']['write_roots'] = []
        elif mode == 'workspace-write':
            temporary['filesystem']['write_roots'] = [str(path) for path in
                ((request.root, *temporary_roots) if request.write_roots is None else request.write_roots)]
        turn_id = 'turn-' + str(uuid4())
        call_control = request.data_root / 'file-helpers' / turn_id
        temporary = compile_policy(temporary, workspace, control_roots=(call_control, request.data_root),
                                   temporary_roots=temporary_roots,
                                   audit_workspace=mode != 'full-access').value
        client = FileWorkerClient(workspace, temporary, local_control=call_control)
        if mode == 'full-access':
            backend = FileToolBackend(client)
            backend.check_ready(temporary, required_mode='local-trusted')
            return backend
        return PolicyToolBackend(client)

    return ExecutionSetup(PolicyToolBackend(FileWorkerClient(workspace, policy, local_control=control),
                                            mode_factory=open_for_mode), policy)
