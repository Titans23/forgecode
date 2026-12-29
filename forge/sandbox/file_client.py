"""Fixed helper invocation shared by native file tools and their observer."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from uuid import uuid4

from forge.protocol import ContractError, MAX_FRAME_BYTES, canonical_hash, strict_loads, validate


WORKER_ROOT = Path(__file__).resolve().parents[2]


def worker_argv():
    return [sys.executable, 'file-worker'] if getattr(sys, 'frozen', False) else [sys.executable, '-I', '-B', '-m', 'forge.workers', 'file-worker']


def _combined_cleanup(outer, reply):
    """A nested report may downgrade, but never certify, the owner's cleanup."""
    if outer.get('state') == 'transferred':
        return outer
    result = reply.get('result') if reply.get('status') == 'ok' else reply
    if not isinstance(result, dict):
        return outer
    error = result.get('error')
    for source in (result.get('metadata'), error.get('details') if isinstance(error, dict) else None):
        if isinstance(source, dict) and 'cleanup' in source:
            inner = source['cleanup']
            if not isinstance(inner, dict) or inner.get('state') != 'clean':
                return {'state': 'unknown', 'scope': 'owned-process-tree',
                        'reason': 'command_cleanup_unconfirmed', 'command': inner, 'helper': outer}
    return outer


class _OutputFrames:
    '''Decode bounded helper output frames without mixing execution identities.'''
    def __init__(self, identity, sink):
        self.identity, self.sink = identity, sink
        self.pending = bytearray()
        self.result = None

    def feed(self, chunk):
        self.pending.extend(chunk)
        while b'\n' in self.pending:
            line, _, tail = self.pending.partition(b'\n')
            self.pending = bytearray(tail)
            value = strict_loads(bytes(line))
            if not isinstance(value, dict):
                raise ContractError('Helper output must be an object', kind='INDETERMINATE')
            if self.result is not None:
                raise ContractError('Helper emitted data after its result', kind='INDETERMINATE')
            if value.get('type') == 'output':
                if (set(value) != {'type', 'request_id', 'stream', 'data'}
                        or value['request_id'] != self.identity or value['stream'] not in {'stdout', 'stderr'}):
                    raise ContractError('Helper output binding differs', kind='INDETERMINATE')
                self.sink(value['stream'], base64.b64decode(value['data'], validate=True))
            else:
                self.result = bytes(line)

    def finish(self):
        if self.pending or self.result is None:
            raise ContractError('Helper output ended without a complete result', kind='INDETERMINATE')
        return self.result


class FileWorkerClient:
    def __init__(self, workspace, policy, *, native=None, local_control=None):
        if (native is None) == (local_control is None):
            raise ValueError('Choose a prepared native backend or trusted file helper')
        self.workspace = json.loads(json.dumps(workspace))
        self.policy = json.loads(json.dumps(policy))
        self.policy_hash = canonical_hash(self.policy)
        self.native = native
        self.local_control = Path(local_control) if local_control is not None else None
        self._requests = set()
        self._routes = {}
        self._retired = set()
        self._router = None
        self._router_error = None
        self._owners = set()
        self._services = {}
        self.service_handoff_dir = None
        self._transferred_services = []
        self._cleanup_reports = []
        self._closing = None

    def _require_open(self):
        if self._closing is not None:
            raise ContractError('File helper session is closed', kind='SANDBOX_UNAVAILABLE', code=-32010)

    async def request(self, operation, **values):
        self._require_open()
        admission = {'submitted': False}
        task = asyncio.create_task(self._request(operation, admission, **values))
        self._requests.add(task)
        try:
            return await task
        except asyncio.CancelledError as error:
            cleanup = admission.get('cleanup', getattr(error, 'cleanup', {'state': 'unknown'}))
            if self._closing is not None and not admission['submitted']:
                raise ContractError('File helper session closed before submission',
                                    kind='SANDBOX_UNAVAILABLE' if cleanup['state'] == 'clean' else 'INDETERMINATE',
                                    code=-32010, details={'cleanup': cleanup}) from error
            from forge_core.tool_types import ToolExecutionCancelled
            raise ToolExecutionCancelled(cleanup, details={
                **admission.get('diagnostics', getattr(error, 'details', {})),
                'submitted': admission['submitted']}) from error
        finally:
            self._requests.discard(task)

    async def _request(self, operation, admission, **values):
        self._require_open()
        request_id = 'exec-' + str(uuid4())
        on_output = values.pop('on_output', None)
        frames = _OutputFrames(request_id, on_output) if on_output is not None else None
        if frames is not None:
            values['stream_output'] = True
        request = {'schema_version': 'forge.file-worker.request.v1', 'request_id': request_id,
            'workspace': self.workspace, 'policy': self.policy, 'policy_hash': self.policy_hash,
            'operation': operation, **values}
        validate('file-worker.request', request)
        raw = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode()
        if len(raw) > 589824:
            raise ContractError('File helper request exceeds task stdin quota', kind='ARTIFACT_LIMIT', code=-32010)
        self._require_open()
        diagnostics = {}
        decoded = None
        if self.native is not None:
            admission['submitted'] = True
            output = await self._native_request(request_id, raw, on_chunk=frames.feed if frames else None,
                                                admission=admission)
        else:
            # Trusted file-policy operations or explicit full-access mode.
            # Never a native-failure fallback; makes no OS sandbox claim.
            from forge.sandbox.process_owner import LocalProcessOwner
            from forge.release.processes import foreign_environment
            from forge_core.tool_types import ToolExecutionCancelled
            # The helper already uses an absolute interpreter. Its runtime must
            # not replace the task's executable search path, home or temp dir.
            environment = foreign_environment()
            service = request.get('name') == 'run_command' and request['arguments'].get('lifetime') == 'session'
            output_path = input_path = None
            if service:
                if self.policy.get('execution_mode') != 'full-access':
                    raise ContractError('Session services require a supporting full-access provider', kind='CAPABILITY_UNSATISFIED')
                directory = self.local_control / 'services'
                directory.mkdir(parents=True, exist_ok=True)
                output_path = directory / (request_id + '.jsonl')
                if sys.platform.startswith('linux'):
                    input_path = directory / (request_id + '.request.json')
                    input_path.write_bytes(raw)
            seconds = self._seconds(request)
            loop = asyncio.get_running_loop()
            now = loop.time()
            deadline = now + seconds + 5 if seconds is not None else None
            finite_command = not service and request.get('name') in ('run_command', 'verify')
            separate_launch = finite_command and self.policy['limits']['wall_time_seconds'] is None
            ready_deadline = now + 30
            if not separate_launch and deadline is not None:
                ready_deadline = min(ready_deadline, deadline)
            admission['submitted'] = input_path is not None  # A file-backed service inherits its request at spawn.
            try:
                owner = await LocalProcessOwner.start(worker_argv(), cwd=str(WORKER_ROOT),
                    environment=environment, output=True, capture_stderr=input_path is None,
                    output_path=output_path, input_path=input_path,
                    ready_deadline=ready_deadline)
            except ToolExecutionCancelled as error:
                # Only an actual owner can supply a startup cleanup report.
                # Cancellation in the admission queue has no process to count.
                admission['cleanup'] = error.cleanup
                self._cleanup_reports.append(admission['cleanup'])
                raise
            except Exception as error:
                cleanup = getattr(error, 'cleanup', {'state': 'unknown'})
                self._cleanup_reports.append(cleanup)
                not_started = not admission['submitted'] and cleanup['state'] == 'clean'
                raise ContractError('Helper startup failed before command submission.' if not_started else
                    'Helper startup failed; execution or cleanup is unconfirmed.',
                    kind='HELPER_NOT_STARTED' if not_started else 'INDETERMINATE', code=-32010,
                    details={'stage': 'startup', 'submitted': admission['submitted'], 'cleanup': cleanup}) from error
            # A command's own timer starts inside the worker. Give it the full
            # response window after ownership is ready unless a policy caps it.
            if separate_launch and deadline is not None:
                deadline += loop.time() - now
            transport_timeout = asyncio.timeout_at(deadline)
            child = owner.process
            from forge.tools.shell import _read_bounded
            stderr_task = (asyncio.create_task(_read_bounded(child.stderr, 4096, None,
                stream_name='stderr', emit_output=False)) if getattr(child, 'stderr', None) is not None else None)
            self._owners.add(owner)
            if service:
                self._services[owner] = request_id
            failure = None
            stage = 'submission'
            chunks, size = [], 0
            try:
                if service:
                    self._service_receipt(owner, request_id, 'running')
                self._require_open()  # Close may have started while the owned process was launching.
                async with transport_timeout:
                    if child.stdin is not None:
                        admission['submitted'] = True
                        child.stdin.write(raw)
                        await child.stdin.drain()
                        child.stdin.close()
                    stage = 'response'
                    reader = output_path.open('rb') if service else None
                    try:
                        while True:
                            chunk = reader.read(65536) if reader is not None else await child.stdout.read(65536)
                            if not chunk:
                                if reader is not None and child.returncode is None:
                                    await asyncio.sleep(0.05)
                                    continue
                                chunk = reader.read(65536) if reader is not None else b''
                                if not chunk:
                                    break
                            size += len(chunk)
                            if size > MAX_FRAME_BYTES:
                                raise ContractError('Helper output exceeds quota', kind='ARTIFACT_LIMIT', code=-32010)
                            if frames is not None:
                                frames.feed(chunk)
                            else:
                                chunks.append(chunk)
                    finally:
                        if reader is not None:
                            reader.close()
                    output = b''.join(chunks)
                    stage = 'worker_exit'
                    await child.wait()
            except Exception as error:
                failure = error
            finally:
                # Cancellation can arrive while timeout cleanup is already in
                # progress. Settle the same bounded owner before publishing its
                # receipt; shielding alone would let the waiter exit too early.
                closing = asyncio.create_task(owner.close())
                interrupted = None
                while True:
                    try:
                        admission['cleanup'] = await asyncio.shield(closing)
                        break
                    except asyncio.CancelledError as error:
                        if closing.cancelled():
                            raise
                        interrupted = error
                # A complete result can arrive before cancellation or a timeout
                # waiting for helper exit. Keep both ownership boundaries then too.
                received = frames.result if frames is not None else b''.join(chunks)
                if received and operation == 'tool':
                    try:
                        candidate = strict_loads(received)
                    except ContractError:
                        candidate = None  # Normal validation below still rejects malformed frames.
                    if (isinstance(candidate, dict) and candidate.get('request_id') == request_id
                            and candidate.get('policy_hash') == self.policy_hash):
                        decoded = candidate
                        admission['cleanup'] = _combined_cleanup(admission['cleanup'], decoded)
                diagnostics = {'worker_exit_code': child.returncode, 'cleanup': admission['cleanup'],
                               'stage': stage, 'submitted': admission['submitted']}
                if stderr_task is not None:
                    from forge.sessions.trajectory import exception_diagnostics, redact_text
                    incomplete = not stderr_task.done()
                    if incomplete:
                        stderr_task.cancel()
                    draining = asyncio.gather(stderr_task, return_exceptions=True)
                    try:
                        stderr = (await asyncio.shield(draining))[0]
                    except asyncio.CancelledError as error:
                        from forge.release.cleanup_receipt import settle
                        interrupted = error
                        stderr = (await settle(draining))[0]
                    if isinstance(stderr, BaseException):
                        diagnostics['stderr_collection_error'] = exception_diagnostics(stderr)
                    else:
                        diagnostics.update(worker_stderr=redact_text(stderr[0].decode('utf-8', errors='replace')),
                                           stderr_truncated=stderr[2], stderr_incomplete=incomplete)
                if owner.transferred:
                    self._transferred_services.append({'request_id': request_id, 'pid': child.pid,
                                                       'receiver': 'evaluation-environment'})
                else:
                    self._cleanup_reports.append(admission['cleanup'])
                    if service:
                        self._service_receipt(owner, request_id, 'closed')
                self._services.pop(owner, None)
                self._owners.discard(owner)
                admission['diagnostics'] = diagnostics
                if interrupted is not None:
                    raise interrupted
            if admission['submitted'] and admission['cleanup']['state'] not in ('clean', 'transferred'):
                if failure is not None:
                    from forge.sessions.trajectory import exception_diagnostics
                    diagnostics['exception'] = exception_diagnostics(failure)
                if isinstance(decoded, dict):
                    body = decoded.get('result') if decoded.get('status') == 'ok' else decoded
                    if isinstance(body, dict):
                        diagnostics['command_error'] = body.get('error')
                        metadata = body.get('metadata')
                        if isinstance(metadata, dict):
                            for key in ('exit_code', 'timed_out', 'output_incomplete'):
                                if key in metadata:
                                    diagnostics[key] = metadata[key]
                raise ContractError('Helper or command cleanup could not be confirmed. Inspect before retrying.',
                                    kind='INDETERMINATE', code=-32010, details=diagnostics) from failure
            if failure is not None:
                if isinstance(failure, ContractError) and failure.kind != 'INVALID_PARAMS':
                    failure.details = {**diagnostics, **failure.details}
                    raise failure
                from forge.sessions.trajectory import exception_diagnostics
                diagnostics['exception'] = exception_diagnostics(failure)
                if (finite_command and isinstance(failure, TimeoutError)
                        and transport_timeout.expired() and admission['cleanup']['state'] == 'clean'):
                    raise ContractError('Command helper timed out before confirming the result. '
                        'The owned process tree has stopped. Partial effects may remain. Inspect before retrying.',
                        kind='helper_response_timeout', code=-32010, details=diagnostics) from failure
                raise ContractError('File helper transport failed: ' + type(failure).__name__,
                    kind='INDETERMINATE', code=-32010, details=diagnostics) from failure
            if child.returncode not in (0, 2):
                raise ContractError('File helper exited without an owned result', kind='INDETERMINATE', code=-32010,
                                    details=diagnostics)
        try:
            raw_result = frames.finish() if frames is not None else output
            result = decoded if decoded is not None else strict_loads(raw_result)
            validate('file-worker.response', result)
        except ContractError as error:
            raise ContractError(str(error), kind='INDETERMINATE', code=-32010, details=diagnostics) from error
        if result.get('schema_version') != 'forge.file-worker.response.v1' or result.get('request_id') != request_id or result.get('policy_hash') != self.policy_hash:
            raise ContractError('File helper response binding differs', kind='INDETERMINATE', code=-32010, details=diagnostics)
        if result.get('status') == 'error':
            details = {**diagnostics, **result['error'].get('details', {})}
            if result['error'].get('exception_type'):
                details.setdefault('exception', [{'type': result['error']['exception_type'], 'message': result['error']['message']}])
            raise ContractError(result['error']['message'], kind=result['error']['code'], code=-32010,
                                details=details)
        if result.get('status') != 'ok' or 'result' not in result or not isinstance(result.get('observations'), dict):
            raise ContractError('Invalid file helper response', kind='INDETERMINATE', code=-32010, details=diagnostics)
        return result

    def _seconds(self, request):
        seconds = 30
        if request.get('name') in ('run_command', 'verify'):
            from forge.tools.shell import default_command_timeout
            arguments = request['arguments']
            default = default_command_timeout(arguments) if request['name'] == 'run_command' else 120
            timeout = arguments.get('timeout_seconds', default)
            if timeout is None:
                if arguments.get('lifetime') != 'session' or self.native is not None:
                    raise ContractError('Only a managed host service may omit its lifetime limit', kind='CAPABILITY_UNSATISFIED')
                seconds = None
            else:
                seconds = timeout + 5
        limit = self.policy['limits']['wall_time_seconds']
        return min(seconds, limit) if limit is not None and seconds is not None else limit if limit is not None else seconds

    def _service_receipt(self, owner, identity, state):
        if self.service_handoff_dir is None:
            return
        from forge.sandbox.process_owner import linux_process_identity
        directory = self.service_handoff_dir
        directory.mkdir(parents=True, exist_ok=True)
        value = {'service_id': identity, 'pid': owner.process.pid, 'state': state,
                 'start_time': linux_process_identity(owner.process.pid), 'receiver': 'evaluation-environment'}
        target = directory / (identity + '.json')
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps(value), encoding='utf-8')
        temporary.replace(target)

    def transfer_services(self):
        if self.service_handoff_dir is None:
            return
        for owner, identity in tuple(self._services.items()):
            if owner.process.returncode is None:
                self._service_receipt(owner, identity, 'transferred')
                owner.transfer()

    async def _native_request(self, execution_id, raw, *, on_chunk=None, admission=None):
        native = self.native
        if native.policy_hash != self.policy_hash:
            raise ContractError('File helper requires its prepared native policy', kind='SANDBOX_UNAVAILABLE', code=-32010)
        seconds = self._seconds(strict_loads(raw))
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')
        command = {'mode': 'argv', 'argv': worker_argv(), 'cwd': self.workspace['canonical_path'],
            'environment': {}, 'deadline_utc': deadline, 'output_limit_bytes': min(MAX_FRAME_BYTES, self.policy['limits']['command_output_bytes']),
            'stdin_base64': base64.b64encode(raw).decode('ascii')}
        if self._router_error is not None:
            raise self._router_error
        queue = asyncio.Queue(maxsize=8)
        self._routes[execution_id] = queue
        if self._router is None:
            self._router = asyncio.create_task(self._route_outputs())
        chunks, finished, size, closed_streams = [], asyncio.Event(), 0, set()
        async def collect():
            nonlocal size
            while True:
                frame = await queue.get()
                if isinstance(frame, Exception):
                    raise frame
                if frame['stream'] == 'stdout':
                    chunk = base64.b64decode(frame['raw_base64'], validate=True)
                    size += len(chunk)
                    if size > MAX_FRAME_BYTES:
                        raise ContractError('File helper output exceeds quota', kind='ARTIFACT_LIMIT', code=-32010)
                    if on_chunk is not None:
                        on_chunk(chunk)
                    else:
                        chunks.append(chunk)
                if frame.get('final'):
                    closed_streams.add(frame['stream'])
                    if len(closed_streams) == 2:
                        finished.set()
                        return
        collector = asyncio.create_task(collect())
        try:
            await native.execute(execution_id, command)
            async with asyncio.timeout(seconds + 5):
                while True:
                    if collector.done():
                        collector.result()
                    status = await native.status(execution_id)
                    if status['state'] in ('finished', 'indeterminate'):
                        if status.get('runner_failed'):
                            detail = str(status.get('error') or 'Confinement runner failed')
                            if 'SetNamedSecurityInfoW' in detail and 'grantWrite' in detail:
                                detail += '\nDSH workspace grants require directory ownership and WRITE_OWNER.'
                            raise ContractError('DSH sandbox unavailable; command not started. ' + detail,
                                                kind='SANDBOX_UNAVAILABLE')
                        if status['state'] != 'finished' or status['discarded_bytes'] or status['exit_code'] not in (0, 2):
                            raise ContractError('File helper execution is unconfirmed; do not replay', kind='INDETERMINATE', code=-32010)
                        await asyncio.wait_for(finished.wait(), 1)
                        collector.result()
                        return b''.join(chunks)
                    await asyncio.sleep(0.02)
        except BaseException:
            cleanup_deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat().replace('+00:00', 'Z')
            try:
                report = await asyncio.wait_for(native.cancel(execution_id, 'Helper interrupted', cleanup_deadline), 3)
                cleanup = {'state': 'clean' if report.get('confirmed') is True and
                    report.get('cleanup', {}).get('state') == 'clean' else 'unknown', 'native_cancel': report}
            except Exception as error:
                cleanup = {'state': 'unknown', 'reason': type(error).__name__}
            self._cleanup_reports.append(cleanup)
            if admission is not None:
                admission['cleanup'] = cleanup
            raise
        finally:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            self._routes.pop(execution_id, None)
            self._retired.add(execution_id)
            while not queue.empty():
                queue.get_nowait()

    async def _route_outputs(self):
        try:
            while True:
                frame = await self.native.outputs.get()
                identity = frame.get('execution_id')
                queue = self._routes.get(identity)
                if queue is not None:
                    await queue.put(frame)
                elif identity not in self._retired:
                    raise ContractError('Sandbox output has an unregistered owner', kind='INDETERMINATE', code=-32010)
        except Exception as error:
            self._router_error = error
            for queue in tuple(self._routes.values()):
                await queue.put(error)


    async def scan(self):
        return (await self.request('scan'))['result']

    async def snapshot(self, paths, *, recursive=False, include_content=False):
        return (await self.request('snapshot', paths=list(paths), recursive=recursive,
                                   include_content=include_content))['result']

    async def close(self):
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        return json.loads(json.dumps(await asyncio.shield(self._closing)))

    async def _close(self):
        requests = tuple(self._requests)
        for task in requests:
            task.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
        for owner in list(self._owners):
            self._cleanup_reports.append(await owner.close())
            self._owners.discard(owner)
        if self.native is not None:
            try:
                self._cleanup_reports.append(await self.native.close())
            finally:
                await self.native.aclose()
        if self._router is not None:
            self._router.cancel()
            await asyncio.gather(self._router, return_exceptions=True)
        states = {report['state'] for report in self._cleanup_reports}
        return {'state': 'unknown' if 'unknown' in states else 'residual' if 'residual' in states else 'clean',
                'scope': 'native-session' if self.native else 'local-trusted-process-tree',
                'reports': list(self._cleanup_reports), 'transferred_services': list(self._transferred_services)}
