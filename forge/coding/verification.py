'''Verification evidence construction and shared command-quality classification.'''

from __future__ import annotations

import re
import shlex
from typing import Literal

from forge_core.events.conversation import VerificationEvidence
from forge_core.tool_types import ToolResult


def verification_from_result(
    result: ToolResult,
    *,
    workspace_revision: int | None = None,
    environment_epoch: int | None = None,
) -> VerificationEvidence | None:
    '''Build evidence bound to the workspace state after verification ends.'''
    metadata = result.metadata
    if metadata.get('verification') is not True:
        return None
    try:
        return VerificationEvidence(
            command=str(metadata['command']),
            cwd=str(metadata['cwd']),
            exit_code=int(metadata['exit_code']),
            duration_seconds=float(metadata['duration_seconds']),
            timed_out=bool(metadata['timed_out']),
            workspace_revision=(
                workspace_revision
                if workspace_revision is not None
                else int(metadata['workspace_revision'])
            ),
            diagnostic=str(result.content)[-8_000:],
            environment_epoch=(
                environment_epoch
                if environment_epoch is not None
                else int(metadata.get('environment_epoch', 0))
            ),
            coverage=tuple(
                str(item) for item in metadata.get('covers', ())
                if str(item).strip()
            ),
            limitations=tuple(
                str(item) for item in metadata.get('limitations', ())
                if str(item).strip()
            ),
            stdin_sha256=str(metadata.get('stdin_sha256', '')),
            evidence_valid=bool(metadata.get('evidence_valid', True)),
            evidence_issues=tuple(str(item) for item in metadata.get('evidence_issues', ())),
            check_signature=str(metadata.get('check_signature', '')),
            requirement_ids=tuple(str(item) for item in metadata.get('requirement_ids', ())),
            asserted_requirement_ids=tuple(str(item) for item in metadata.get('asserted_requirement_ids', ())),
            verification_id=str(metadata.get('verification_id', '')),
            output_checks=tuple(metadata.get('output_checks', ())),
            supersedes=tuple(str(item) for item in metadata.get('supersedes', ())),
            revision_reason=str(metadata.get('revision_reason', '')),
            check_id=str(metadata.get('check_id', '')),
            check_spec=dict(metadata.get('check_spec', {})),
        )
    except (KeyError, TypeError, ValueError):
        return None


_NON_TASK_VERIFICATION = re.compile(
    r'^(?:git\s+(?:status|diff(?:\s+--check)?|log)\b|'
    r'python(?:\d+(?:\.\d+)?)?\s+-m\s+(?:py_compile|compileall)\b|'
    r'(?:node(?:\.exe)?\s+(?:--check|-c)|'
    r'(?:bash|sh|zsh)(?:\.exe)?\s+-n|'
    r'ruby(?:\.exe)?\s+-c|'
    r'perl(?:\.exe)?\s+-c|'
    r'php(?:\.exe)?\s+-l)\b|'
    r'(?:test\s+-(?:e|f|d)|find|ls|dir|cat|type|head|tail|wc|stat)\b|'
    r'(?:echo|printf|pwd|true|:)\b)',
    re.IGNORECASE,
)

_NEGATIVE_VERIFICATION = re.compile(
    r'(?:\bset\s*\+e\b|'
    r'\b(?:status|rc|code|exit_code)\s*=\s*\$\?\b|'
    r'\btest\s+[^;&|\n]*\s+(?:-ne|!=|not\s+equal)\s+0\b|'
    r'\bassert\s+[^;&|\n]*(?:!=|is\s+not)\s+0\b|'
    r'(?:^|[;&|])\s*true\s*$)',
    re.IGNORECASE,
)

VerificationKind = Literal['structural', 'behavior']
VerificationQuality = Literal[
    'structural',
    'behavior',
    'negative',
    'unknown',
]

def verification_kind(command: str) -> VerificationKind:
    '''Classify whether a command exercises behavior or only structure.'''
    segments = re.split(r'\s*(?:&&|\|\||[;|])\s*', command.strip())
    return (
        'behavior'
        if any(
            segment and not _NON_TASK_VERIFICATION.match(_command_basename(segment.strip()))
            for segment in segments
        )
        else 'structural'
    )


def _command_basename(command: str) -> str:
    # Pinned interpreters use quoted absolute paths (including Windows paths).
    # Their evidence strength is the same as the corresponding PATH command.
    match = re.match(r'''^(?:"([^"]+)"|'([^']+)'|(\S+))(.*)$''', command, re.DOTALL)
    if match is None:
        return command
    executable = next(value for value in match.groups()[:3] if value is not None)
    name = executable.replace('\\', '/').rsplit('/', 1)[-1]
    if name.lower().endswith('.exe'):
        name = name[:-4]
    return name + match[4]


def verification_quality(command: str) -> VerificationQuality:
    '''Classify evidence strength without trusting shell-chain exit masking.'''
    # A quoted Python heredoc is one program; its source is not shell syntax.
    # Restrict recognition to literal delimiters and a final closing line.
    lines = command.strip().splitlines()
    if len(lines) >= 3:
        header = re.fullmatch(r"(python(?:3(?:\.\d+)?)? -)\s*<<\s*(['\"])([A-Za-z_][A-Za-z_0-9]*)\2", lines[0])
        if header and lines[-1] == header[3] and header[3] not in lines[1:-1]:
            return 'behavior'
    if _NEGATIVE_VERIFICATION.search(command):
        return 'negative'
    # A compound shell command has a provider- and shell-dependent exit-status
    # contract.  In particular, ``failing-test; echo OK`` exits zero while the
    # substantive command failed.  Keep such evidence visible, but do not let
    # the final exit code claim positive task coverage automatically.
    if has_unsafe_shell_chain(command):
        return 'unknown'
    return verification_kind(command)


def has_unsafe_shell_chain(command: str) -> bool:
    '''Detect exit-masking operators outside quoted program source.'''
    # Quoting hides program punctuation, but not the semantics of a shell
    # interpreter's command argument: sh -c 'false; true' still masks failure.
    try:
        words = shlex.split(command)
    except ValueError:
        return True
    if words:
        executable = words[0].replace('\\', '/').rsplit('/', 1)[-1].lower()
        if executable in {'sh', 'bash', 'zsh', 'dash', 'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe'}:
            for index, word in enumerate(words[1:], start=1):
                if word.lower() in {'-c', '/c', '-command'} and index + 1 < len(words):
                    if has_unsafe_shell_chain(' '.join(words[index + 1:])):
                        return True
                    break
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == '\\' and quote != "'":
            escaped = True
            index += 1
            continue
        if quote is not None:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {'\"', "'"}:
            quote = char
            index += 1
            continue
        pair = command[index:index + 2]
        if char in {';', '\n', '\r', '|'} or (char == '&' and pair != '&&'):
            return True
        index += 2 if pair == '&&' else 1
    return False


def is_task_verification_command(command: str) -> bool:
    '''Return whether a command exercises the requested task.'''
    return verification_quality(command) == 'behavior'


def is_positive_verification_command(command: str) -> bool:
    '''Return whether a command can positively establish task correctness.'''
    return verification_quality(command) == 'behavior'


def completion_summary_has_unresolved_claims(summary: str) -> bool:
    '''Deprecated compatibility helper: prose is never a completion gate.'''
    return False


def verification_missing_dependency(result: ToolResult) -> bool:
    '''Detect verification failures caused by an unavailable dependency.'''
    rendered = ' '.join(
        part
        for part in (
            result.summary,
            str(result.content or ''),
            result.error.message if result.error is not None else '',
        )
        if part
    ).casefold()
    if 'is not recognized as an internal or external command' in rendered:
        return True
    if re.search(
        r'(?:command\s+not\s+found|not\s+found|no\s+such\s+file\s+or\s+directory|'
        r'executable\s+file\s+not\s+found)\b',
        rendered,
    ):
        return True
    if re.search(
        r'\b(?:modulenotfounderror|importerror):?\s*(?:no\s+module\s+named|'
        r'cannot\s+import)\b',
        rendered,
    ):
        return True
    if re.search(
        r'\b(?:cannot\s+open\s+shared\s+object\s+file|'
        r'could\s+not\s+find\s+\S+\s*\(missing:|'
        r'no\s+such\s+package)',
        rendered,
    ):
        return True
    return False


def is_tool_protocol_failure(result: ToolResult) -> bool:
    '''Return whether every failure came from the tool-call protocol.'''
    return (
        not result.success
        and result.error is not None
        and result.error.code in {
            'invalid_arguments',
            'unknown_tool',
            'tool_not_available_in_phase',
            'plan_already_created_this_turn',
            'protected_task_input_delete',
            'not_executed_after_workspace_write_failure',
            'finish_must_be_alone',
            'unsupported_shell_syntax',
            'file_already_exists',
            'placeholder_write_denied',
            'whole_file_correction_too_small',
            'directory_intent_mismatch',
            'invalid_json_content',
            'parent_is_file',
            'invalid_pattern',
            'patch_contains_read_line_numbers',
            'patch_empty_hunk',
            'patch_missing_hunk',
            'patch_no_changes',
            'verification_read_budget_exhausted',
            'text_no_change',
            'git_diff_path_is_directory',
        }
    )
