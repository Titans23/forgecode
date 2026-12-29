"""Bounded, content-addressed collection and independent reward normalization."""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from forge.protocol import ContractError, canonical_hash, strict_loads


NORMALIZATION_VERSION = 'forge.harbor.normalization.v1'
MODEL_FAILURE_REASONS = {
    'server_error', 'stream_interrupted', 'empty_model_response', 'incomplete_tool_call',
    'stream_termination_missing', 'connection_error', 'timeout', 'rate_limit',
    'authentication_error', 'invalid_model_protocol', 'conflicting_model_content',
    'provider_protocol_error', 'model_protocol_error', 'overloaded', 'provider_error',
    'http_401', 'http_403', 'http_429',
    'request_rejected', 'context_overflow', 'context_length_exceeded', 'invalid_response_json',
    'response_failed', 'output_continuation_exhausted',
}
CATEGORIES = ('passed', 'acceptance_failed', 'model_failure', 'harness_failure',
              'environment_failure', 'grader_failure', 'budget_exhausted',
              'cancelled_or_incomplete', 'unknown')
MAX_FILES = 20000
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024


def file_bytes(path, *, limit=MAX_FILE_BYTES):
    path = Path(path)
    info = path.lstat()
    if path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400 or info.st_nlink > 1:
        raise ContractError('Collection refuses links and reparse points', kind='POLICY_DENIED', code=-32010)
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ContractError('Collected artifact exceeds its bound', kind='ARTIFACT_LIMIT', code=-32010)
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_size != info.st_size or opened.st_nlink > 1:
            raise ContractError('Artifact changed before collection', kind='STALE_REVISION', code=-32010)
        # Keep a growth sentinel without reserving the entire 100 MiB cap for tiny files.
        value = stream.read(info.st_size + 1)
    after = path.lstat()
    if (not os.path.samestat(info, after) or after.st_nlink > 1
            or len(value) != info.st_size or after.st_size != info.st_size
            or after.st_mtime_ns != info.st_mtime_ns):
        raise ContractError('Artifact changed during collection', kind='STALE_REVISION', code=-32010)
    return value


def capture_tree(root):
    """Freeze bytes before interpreting them; never execute imported result files."""
    root = Path(root)
    if root.is_symlink() or getattr(root.lstat(), 'st_file_attributes', 0) & 0x400:
        raise ContractError('Collection root must be a real directory', kind='POLICY_DENIED', code=-32010)
    captured, total = {}, 0
    for path in sorted(root.rglob('*')):
        info = path.lstat()
        if path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ContractError('Collection refuses directory links', kind='POLICY_DENIED', code=-32010)
        if path.is_dir():
            continue
        if len(captured) >= MAX_FILES:
            raise ContractError('Collection exceeds file count', kind='ARTIFACT_LIMIT', code=-32010)
        value = file_bytes(path)
        total += len(value)
        if total > MAX_TOTAL_BYTES:
            raise ContractError('Collection exceeds total bytes', kind='ARTIFACT_LIMIT', code=-32010)
        captured[path.relative_to(root).as_posix()] = value
    # Concurrent writes cannot silently change the frozen input.
    for name, value in captured.items():
        if file_bytes(root / name) != value:
            raise ContractError('Collection changed during capture', kind='STALE_REVISION', code=-32010)
    return captured


def content_hash(captured):
    return canonical_hash({name:sha256(value).hexdigest() for name,value in captured.items()})


def grader_cache_key(*, grader_hash, environment_hash, task_revision, artifact_hash):
    return canonical_hash({'normalization':NORMALIZATION_VERSION,'grader':grader_hash,
        'environment':environment_hash,'task_revision':task_revision,'artifact':artifact_hash})


def reward_result(value):
    if isinstance(value, bool) or value is None:
        return None, 'unknown'
    try:
        reward = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None, 'unknown'
    if not reward.is_finite() or reward < 0 or reward > 1:
        return None, 'unknown'
    text = format(reward, 'f')
    text = text.rstrip('0').rstrip('.') if '.' in text else text
    return text or '0', 'pass' if reward == 1 else 'fail'


def supervisor_status(read):
    """Read the process owner's observations, falling back to the older shell receipt."""
    for name in ('agent/forge-services/supervisor-result.json', 'agent/forgecode-status.json'):
        try:
            raw = read(name)
            if raw:
                value = json.loads(raw)
                if isinstance(value, dict) and (type(value.get('timed_out')) is bool or type(value.get('exit_code')) is int):
                    return value
        except (OSError, ValueError):
            continue
    return {}


def classify_result(result, agent_status=None, *, verifier_fault=None, cancelled=False, phase_failures=(), grader_health=None, supervisor=None):
    """Classify terminal evidence; recovered errors never replace the final outcome."""
    result, agent_status = result or {}, agent_status or {}
    verifier_fault = verifier_fault or (grader_health or {}).get('failure')
    exception = result.get('exception_info') or {}
    error = exception.get('exception_type', '')
    reason = agent_status.get('stop_reason') or ''
    status = agent_status.get('status', 'indeterminate')
    declared_partial = status == 'partial' and reason == 'partial'
    failure_stage = next((item['phase'] for item in phase_failures if item.get('exception_type') == error), None)
    if failure_stage is None and error == 'NonZeroAgentExitCodeError':
        if result.get('agent_execution') or declared_partial:
            failure_stage = 'agent_execution'
        elif result.get('agent_setup'):
            failure_stage = 'agent_setup'
    elif failure_stage is None:
        failure_stage = ('agent_execution' if error == 'AgentTimeoutError' else
            'agent_setup' if error.startswith('AgentSetup') else 'environment_setup' if error.startswith('Environment') else
            'verifier' if error.startswith(('Verifier', 'RewardFile')) else
            next((phase for phase in ('verifier', 'agent_execution', 'agent_setup', 'environment_setup')
                  if error and result.get(phase)), None))
    rewards = (result.get('verifier_result') or {}).get('rewards') or {}
    reward, grade = reward_result(rewards.get('reward'))
    grader_failure = bool(verifier_fault or error.startswith(('Verifier', 'RewardFile'))
                          or error in {'GraderError', 'InvalidRewardError'} or failure_stage == 'verifier'
                          or any(item.get('phase') == 'verifier' for item in phase_failures))
    grading = 'grader_error' if grader_failure else 'graded' if reward is not None else 'unscored'
    # Raw reward remains evidence even when the grader itself failed.
    verdict = grade if grading == 'graded' else 'unknown'
    supervisor = supervisor or {}
    process_stop = ('agent_deadline' if supervisor.get('timed_out') is True else
                    'cancelled' if supervisor.get('cancelled') is True else None)
    terminal_faults = list(dict.fromkeys(value for value in
        (reason, error, verifier_fault, process_stop, *(item.get('exception_type') for item in phase_failures)) if value))
    declared_deadline = reason == 'caller_deadline_exceeded' or reason.endswith('_budget_exhausted')
    if (declared_deadline or 'AgentTimeoutError' in terminal_faults or process_stop == 'agent_deadline'
            or status in {'timed_out', 'budget_exhausted'}):
        termination = reason if declared_deadline else 'agent_deadline'
        category, execution = 'budget_exhausted', 'finished'
    elif cancelled or process_stop == 'cancelled' or status == 'cancelled' or reason == 'cancelled':
        category, execution, termination = 'cancelled_or_incomplete', 'cancelled', 'cancelled'
    elif grader_failure:
        category, execution, termination = 'grader_failure', 'finished', verifier_fault or error
    elif reason in MODEL_FAILURE_REASONS or reason.startswith('http_') or error.startswith(('Api', 'API', 'Anthropic', 'Provider', 'ModelCall', 'ModelProtocol', 'RateLimit', 'Authentication')):
        category, execution, termination = 'model_failure', 'error', reason or error
    elif (error.startswith(('Environment', 'AgentSetup', 'Docker', 'ImageBuild')) and failure_stage != 'cleanup') or failure_stage in {'environment_setup', 'agent_setup'}:
        category, execution, termination = 'environment_failure', 'error', error
    elif (declared_partial and error in {'', 'NonZeroAgentExitCodeError'}
          and all(item.get('phase') == 'cleanup' or item.get('exception_type') == 'NonZeroAgentExitCodeError'
                  for item in phase_failures)):
        # A deliberate incomplete submission is not a crashed Harness. Keep
        # its declaration independent of the authoritative verifier outcome.
        category = ('passed' if grade == 'pass' else 'acceptance_failed') if reward is not None else 'cancelled_or_incomplete'
        execution, termination = 'finished', 'partial'
    elif (error == 'NonZeroAgentExitCodeError' and not reason and status in {'unknown', 'indeterminate'}
          and all(item.get('phase') == 'cleanup' or item.get('exception_type') == error for item in phase_failures)):
        category, execution, termination = 'unknown', 'error', error
    elif error in {'ToolExecutionError', 'HarnessError', 'AgentExecutionError'} or reason in {'tool_execution_failed', 'tool_execution_indeterminate', 'harness_error'} or failure_stage == 'agent_execution':
        category, execution, termination = 'harness_failure', 'error', reason or error
    elif error and failure_stage != 'cleanup':
        category, execution, termination = 'unknown', 'error', error
    elif reward is not None:
        category, execution, termination = ('passed' if grade == 'pass' else 'acceptance_failed'), 'finished', reason or 'completed'
    elif not result.get('finished_at') and status == 'indeterminate':
        category, execution, termination = 'cancelled_or_incomplete', 'unfinished', 'incomplete'
    else:
        category, execution, termination = 'unknown', 'finished', reason or 'missing_or_invalid_reward'
    return {'category': category, 'execution_state': execution, 'grading_state': grading,
            'grade_result': verdict, 'termination_reason': termination, 'agent_outcome': status,
            'raw_reward_decimal': reward, 'official_rewards': rewards, 'observed_faults': terminal_faults,
            'failure_stage': failure_stage, 'phase_failures': list(phase_failures),
            'grader_health': grader_health or {'state':'unknown'}}


def normalize(*, runner_exit, result, agent_status=None, cleanup='unknown', provenance='official-runner', phase_failures=(), grader_health=None, supervisor=None):
    """Shell exit, internal completion and authoritative verifier reward are separate."""
    classified = classify_result(result, agent_status, phase_failures=phase_failures, grader_health=grader_health,
                                 supervisor=supervisor)
    exception = (result or {}).get('exception_info') or {}
    error_type = exception.get('exception_type', '')
    rewards = classified['official_rewards']
    grade_state, grade_result = classified['grading_state'], classified['grade_result']
    reward = classified['raw_reward_decimal'] if grade_state == 'graded' else None
    origin = None
    if classified['category'] == 'environment_failure':
        origin = 'environment_setup'
    elif grade_state == 'grader_error':
        origin = 'grader_infrastructure'
    elif runner_exit != 0:
        origin = 'runner_crash'
    agent_outcome = (agent_status or {}).get('status', 'indeterminate')
    if agent_outcome == 'partial':
        # The legacy normalized contract has no partial enum; retain the
        # precise declaration in termination_reason and the source payload.
        agent_outcome = 'failed'
    if classified['category'] == 'budget_exhausted':
        agent_outcome = 'budget_exhausted'
    elif (supervisor or {}).get('cancelled') is True:
        agent_outcome = 'cancelled'
    if agent_outcome not in {'completed','failed','cancelled','timed_out','indeterminate', 'budget_exhausted'}:
        agent_outcome = 'indeterminate'
    return {'normalization_version':NORMALIZATION_VERSION,'execution_state':'error' if origin else 'finished',
        'grading_state':grade_state,'grade_result':grade_result,'raw_reward_decimal':reward,
        'agent_outcome':agent_outcome,'cleanup_state':cleanup,'error_origin':origin,
        'runner_exit_code':runner_exit,'exception_type':error_type or None,
        'reason':'missing_or_invalid_reward' if grade_state=='unscored' else error_type or None,
        'execution_label':'official-environment','provenance':provenance,
        'official_rewards':rewards, 'category': classified['category'],
        'termination_reason': classified['termination_reason'], 'observed_faults': classified['observed_faults'],
        'phase_failures': classified['phase_failures'], 'grader_health':classified['grader_health']}


def verifier_health(files):
    '''Observed verifier execution, separate from its numeric reward.

    A completed CTRF report takes precedence over recovered bootstrap messages.
    Other graders need not emit CTRF; absence alone is never an environment failure.
    '''
    try:
        report = json.loads(files.get('ctrf.json', '{}'))
        tests = report['results']['summary']['tests']
        if type(tests) is int and tests > 0:
            return {'state':'executed', 'evidence':'verifier/ctrf.json', 'tests':tests}
    except (ValueError, KeyError, TypeError):
        pass
    text = '\n'.join(value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value
        for name,value in files.items() if name in {'test-stdout.txt','test-stderr.txt','verifier.log'}).casefold()
    failure = None
    if ('failed to download `' in text and 'failed to download distribution due to network timeout' in text
            and 'short test summary info' not in text):
        failure = 'dependency_download_timeout'
    for marker, kind in (
        ('/root/.local/bin/env: no such file or directory', 'uv_bootstrap'),
        ('uvx: command not found', 'uv_bootstrap'), ('command not found: uvx', 'uv_bootstrap'),
        ('curl: (35) openssl ssl_connect', 'network_bootstrap'),
        ('temporary failure resolving', 'network_bootstrap'), ('network is unreachable', 'network_bootstrap'),
    ):
        if failure is None and marker in text:
            failure = kind
    return ({'state':'failed', 'failure':'VerifierEnvironment:' + failure, 'evidence':'verifier logs'}
            if failure else {'state':'unknown', 'reason':'No structured test execution evidence'})


def phase_failures_from_jsonl(raw):
    records = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get('phase'), str) and isinstance(record.get('exception_type'), str):
            records.append(record)
    return tuple(records)


def collect_harbor(root, *, task_name, task_checksum, runner_exit):
    captured = capture_tree(root)
    # A job has one attempt by construction. Ambiguous/mismatched results are refused.
    candidates = [name for name in captured if name.count('/')==1 and name.endswith('/result.json')]
    if len(candidates) > 1:
        raise ContractError('Multiple Harbor trials for a single attempt', kind='EVENT_CONFLICT', code=-32010)
    result, agent_status, phase_failures, health = None, None, (), {'state':'unknown'}
    supervisor = {}
    if candidates:
        name = candidates[0]
        from harbor.models.trial.result import TrialResult
        raw = strict_loads(captured[name])
        TrialResult.model_validate(raw)
        if raw['task_name'] != task_name or raw['task_checksum'] != task_checksum:
            raise ContractError('Official result task identity changed', kind='EVENT_CONFLICT', code=-32010)
        result = raw
        trial_prefix = name.rsplit('/',1)[0] + '/'
        supervisor = supervisor_status(lambda filename: captured.get(trial_prefix + filename))
        status_file = name.rsplit('/',1)[0] + '/agent/forgecode-result.json'
        if status_file in captured:
            agent_status = strict_loads(captured[status_file])
        phase_failures = phase_failures_from_jsonl(captured.get(
            name.rsplit('/',1)[0] + '/forgecode-phase-failures.jsonl', b''))
        prefix = name.rsplit('/',1)[0] + '/verifier/'
        health = verifier_health({key[len(prefix):]:value for key,value in captured.items() if key.startswith(prefix)})
    artifact_bytes = {k.split('/',1)[1]:v for k,v in captured.items() if '/artifacts/' in k or k.endswith('/agent/forgecode-pregrade.patch')}
    return {'files':captured,'result':result,'agent_status':agent_status,'runner_exit':runner_exit, 'phase_failures':phase_failures,
        'collection_hash':content_hash(captured),'artifact_hash':content_hash(artifact_bytes),
        'artifact_present':bool(artifact_bytes), 'grader_health':health, 'supervisor':supervisor}
