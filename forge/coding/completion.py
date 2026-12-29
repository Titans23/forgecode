'''Deterministic completion checks for code-changing tasks.'''

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from hashlib import sha256
import re

from forge.runtime.capabilities import delivery_repair_capability, effective_delivery_repairs
from forge_core.events.conversation import VerificationEvidence
from forge.coding.check_contracts import (
    assertion_contract,
    verification_command_key as verification_command_key,
    verification_obligation_key as verification_obligation_key,
    unresolved_verification_failures as unresolved_verification_failures,
    checker_revision_covers as checker_revision_covers,
)
from forge.coding.delivery import requirement_observation, requirement_reason
from forge.coding.verification import (
    completion_summary_has_unresolved_claims,
    is_positive_verification_command,
    is_task_verification_command,
    verification_kind,
    verification_quality,
)
from forge.coding.workspace import WorkspaceTracker
from forge.tools.shell import run_process


@dataclass(frozen=True, slots=True)
class TaskPolicy:
    '''Explicit requirements supplied by a caller or evaluation case.'''

    require_changes: bool = False
    require_verification: bool = False
    require_task_verification: bool = False
    require_positive_verification: bool = False
    require_verification_coverage: bool = False
    require_acceptance_reconciliation: bool = False
    require_diff_check: bool = False
    max_delivery_repairs: int = 0
    allowed_paths: tuple[str, ...] = ()
    required_paths: tuple[str, ...] = ()
    required_verification_commands: tuple[str, ...] = ()
    required_file_hashes: tuple[tuple[str, str], ...] = ()
    required_coverage: tuple[str, ...] = ()
    forbidden_verification_output_patterns: tuple[str, ...] = ()
    forbidden_paths: tuple[str, ...] = (
        'tests/hidden/**',
        '**/tests/hidden/**',
    )

    @property
    def has_contract(self) -> bool:
        from dataclasses import fields
        return any(bool(getattr(self, item.name)) for item in fields(self)
                   if item.name not in {'forbidden_paths', 'max_delivery_repairs'}) or (
                       self.forbidden_paths != TaskPolicy().forbidden_paths)

    @property
    def effective_delivery_repairs(self) -> int:
        return effective_delivery_repairs(self.max_delivery_repairs)

    @property
    def delivery_repair_capability(self) -> dict:
        return delivery_repair_capability(self.max_delivery_repairs)


@dataclass(frozen=True, slots=True)
class CompletionDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()


class CompletionGate:
    '''Reject final answers that violate the active task policy.'''

    def __init__(
        self,
        root: Path,
        policy: TaskPolicy | None = None,
    ) -> None:
        self.root = root.resolve()
        self.policy = policy or TaskPolicy()

    async def evaluate(
        self,
        tracker: WorkspaceTracker,
        verification: VerificationEvidence | None,
        *,
        verification_history: tuple[VerificationEvidence, ...] = (),
        mutation_attempted: bool,
        require_verification: bool = False,
        acceptance_criteria: tuple[dict[str, str], ...] = (),
    ) -> CompletionDecision:
        changed_paths = tracker.changed_paths
        verification_required = (
            self.policy.require_verification
            or self.policy.require_task_verification
            or self.policy.require_verification_coverage
            or bool(self.policy.required_verification_commands)
            or bool(self.policy.required_coverage)
            or require_verification
            or self.policy.require_acceptance_reconciliation
        )
        code_task = (
            mutation_attempted
            or self.policy.require_changes
            or verification_required
            or bool(changed_paths)
            or verification is not None
            or bool(verification_history)
            or bool(self.policy.required_paths)
            or bool(self.policy.required_file_hashes)
        )
        if not code_task:
            return CompletionDecision(allowed=True)

        reasons: list[str] = []
        # Ordinary delivery may rely on confirmed per-target observations.
        # Explicit acceptance and an unobserved claimed change still need the
        # complete inventory; do not turn a partial scan into complete evidence.
        if not tracker.available and (self.policy.has_contract or verification_required or not changed_paths):
            reasons.append(
                'Workspace change tracking is unavailable for this task.'
            )
        if tracker.available and self.policy.require_changes and not changed_paths:
            reasons.append(
                'The task requires a code change, but the final Diff is empty.'
            )

        reasons.extend(self._path_violations(changed_paths))
        reasons.extend(self._required_path_reasons())
        for raw_path, expected in self.policy.required_file_hashes:
            candidate = (self.root / raw_path).resolve(strict=False)
            if not candidate.is_relative_to(self.root):
                reasons.append(f'Contract input is outside workspace: {raw_path}.')
            elif not candidate.is_file() or sha256(candidate.read_bytes()).hexdigest() != expected:
                reasons.append(f'Caller-required input content was changed or removed: {raw_path}.')

        evidence_history = list(verification_history)
        if verification is not None and (
            not evidence_history or evidence_history[-1] != verification
        ):
            evidence_history.append(verification)
        current_evidence = tuple(
            item
            for item in evidence_history
            if (
                item.freshness == 'current'
                and item.workspace_revision == tracker.revision
                and item.environment_epoch == getattr(
                    tracker,
                    'environment_epoch',
                    0,
                )
            )
        )
        successful_evidence = tuple(
            item for item in current_evidence if item.success
        )
        unresolved_failures = unresolved_verification_failures(
            current_evidence
        )
        # An expired result is not current proof, but an explicitly linked
        # acceptance failure remains an obligation. Exploratory failures are
        # not promoted to permanent requirements.
        current_keys = {verification_obligation_key(item) for item in successful_evidence}
        stale_obligations = tuple(item for item in unresolved_verification_failures(tuple(evidence_history))
            if item.requirement_ids and item not in current_evidence
            and verification_obligation_key(item) not in current_keys)
        for item in stale_obligations:
            from forge.coding.check_contracts import checker_repair_guidance
            reasons.append('Acceptance check is stale and must be revalidated: ' + ', '.join(item.requirement_ids)
                           + f'. Verification ID: {item.verification_id or "legacy"}. '
                           + checker_repair_guidance(item))
        if self.policy.require_acceptance_reconciliation:
            if not acceptance_criteria:
                reasons.append('The caller requires acceptance reconciliation, but no source-anchored criteria were registered. '
                               'Provide finish_task.acceptance_criteria quoting the original requirements (a plan is optional), '
                               'then bind executed output assertions to the returned req IDs. Use failed for an unsuccessful attempt.')
            for criterion in acceptance_criteria:
                observation = requirement_observation(criterion, evidence_history, tracker.revision,
                    getattr(tracker, 'environment_epoch', 0))
                reason = requirement_reason(observation)
                if reason:
                    reasons.append(reason)

        if verification_required:
            declared = {coverage for item in successful_evidence for coverage in item.coverage
                        if verification_quality(item.command) != 'unknown'}
            for requirement in self.policy.required_coverage:
                if requirement not in declared:
                    reasons.append(f'Caller-required coverage has no current successful evidence: {requirement}.')
            if not successful_evidence:
                reasons.append(
                    'The current code has not been verified with the verify tool.'
                )
            elif all(
                verification_quality(item.command) == 'unknown'
                for item in successful_evidence
            ):
                reasons.append(
                    'A successful verification command uses a shell chain whose '
                    'failure coverage is unknown; do not treat its final exit '
                    'code as sufficient evidence. Run the substantive check '
                    'directly or explain and validate each branch explicitly.'
                )
            elif (
                self.policy.require_task_verification
                and not any(
                    is_task_verification_command(item.command)
                    for item in successful_evidence
                )
            ):
                reasons.append(
                    'The latest verification is only a structural or no-op '
                    'check; run a task-level test or other command that exercises the requested '
                    'behavior.'
                )
            if (
                self.policy.require_positive_verification
                and not any(
                    is_positive_verification_command(item.command)
                    for item in successful_evidence
                )
            ):
                reasons.append(
                    'The successful verification does not establish positive task behavior; run a positive '
                    'end-to-end verification that exits 0 when the requested '
                    'behavior actually works.'
                )
            if self.policy.require_verification_coverage and not any(
                item.coverage and is_positive_verification_command(item.command)
                for item in successful_evidence
            ):
                reasons.append(
                    'Successful execution has no declared requirement coverage. '
                    'Use verify.covers to state the concrete user requirements '
                    'exercised, and verify.limitations for what remains untested. '
                    'Coverage is a model explanation, not an independent proof.'
                )
            for evidence in successful_evidence:
                for pattern in self.policy.forbidden_verification_output_patterns:
                    try:
                        matched = re.search(
                            pattern,
                            evidence.diagnostic,
                            flags=re.IGNORECASE,
                        )
                    except re.error as error:
                        reasons.append(
                            'The completion policy contains an invalid '
                            f'verification output pattern {pattern!r}: {error}.'
                        )
                        continue
                    if matched is not None:
                        reasons.append(
                            'Verification exited 0 but its output contains '
                            f'the unresolved failure marker {pattern!r}; '
                            'resolve that marker and verify the final revision '
                            'again.'
                        )
            for pattern in self.policy.required_verification_commands:
                if not any(
                    fnmatchcase(
                        item.command.strip(),
                        pattern,
                    )
                    and verification_quality(item.command) != 'unknown'
                    for item in successful_evidence
                ):
                    reasons.append(
                        'A task-required verification command has not passed '
                        f'on the current state: {pattern!r}.'
                    )
            if (
                evidence_history
                and not current_evidence
            ):
                reasons.append(
                    'The code changed after verification; run verify again for '
                    f'workspace revision {tracker.revision}.'
                )
        if unresolved_failures:
            from forge.coding.check_contracts import checker_repair_guidance
            rendered = ', '.join(
                f'{item.command[:160]!r} (verification ID {item.verification_id or "legacy"}; exit {item.exit_code}; '
                f'{("; ".join(item.evidence_issues) or "process failed")[:500]})'
                for item in unresolved_failures
            )
            reasons.append(
                'The latest verification failed and remains unresolved on the '
                f'current workspace revision: {rendered}. '
                + ' '.join(dict.fromkeys(checker_repair_guidance(item) for item in unresolved_failures))
            )

        for new in successful_evidence:
            for old in evidence_history:
                if old.verification_id and old.verification_id in new.supersedes and not checker_revision_covers(old, new):
                    missing = [check['key'] for check in old.output_checks
                               if assertion_contract(check) not in {assertion_contract(c) for c in new.output_checks}]
                    # Actionable diagnostics, not an additional acceptance obligation.
                    if any(old.verification_id in reason for reason in reasons):
                        reasons.append(f'checker_contract_mismatch: {old.verification_id}; '
                                       f'missing or changed assertions={missing}; cwd_matches={old.cwd == new.cwd}; '
                                       f'requirement_bindings_preserved={set(old.requirement_ids).issubset(new.asserted_requirement_ids)}. '
                                       'Use inherit_checks_from to retain the recorded contract; do not change thresholds or requirement bindings.')

        if self.policy.require_diff_check and changed_paths and tracker.git_available:
            reasons.extend(
                await self._diff_check_reasons(changed_paths)
            )

        return CompletionDecision(
            allowed=not reasons,
            reasons=tuple(dict.fromkeys(reasons)),
        )

    def _required_path_reasons(self) -> list[str]:
        reasons: list[str] = []
        for raw_path in self.policy.required_paths:
            candidate = (self.root / raw_path).resolve(strict=False)
            try:
                candidate.relative_to(self.root)
            except ValueError:
                reasons.append(
                    f'Required task artifact is outside the workspace: {raw_path}.'
                )
                continue
            if not candidate.exists():
                reasons.append(
                    f'Required task artifact does not exist: {raw_path}.'
                )
        return reasons

    async def _diff_check_reasons(
        self,
        changed_paths: tuple[str, ...],
    ) -> list[str]:
        tracked: list[str] = []
        untracked: list[str] = []
        for path in changed_paths:
            listed = await run_process(
                ['git', 'ls-files', '--error-unmatch', '--', path],
                cwd=self.root,
                timeout_seconds=30,
            )
            if listed.cleanup_unconfirmed:
                return ['Git process cleanup could not be confirmed. Inspect the workspace before continuing.']
            if listed.exit_code == 0:
                tracked.append(path)
            elif (self.root / path).is_file():
                untracked.append(path)

        reasons: list[str] = []
        if tracked:
            diff_check = await run_process(
                [
                    'git',
                    'diff',
                    'HEAD',
                    '--check',
                    '--',
                    *tracked,
                ],
                cwd=self.root,
                timeout_seconds=30,
            )
            if diff_check.cleanup_unconfirmed:
                return ['Git process cleanup could not be confirmed. Inspect the workspace before continuing.']
            if diff_check.exit_code != 0:
                detail = (
                    diff_check.stdout.strip()
                    or diff_check.stderr.strip()
                )[:2_000]
                reasons.append(
                    'git diff --check found a deterministic Patch error.'
                    + (f'\n{detail}' if detail else '')
                )

        for path in untracked:
            diff_check = await run_process(
                [
                    'git',
                    'diff',
                    '--no-index',
                    '--check',
                    '--',
                    '/dev/null',
                    path,
                ],
                cwd=self.root,
                timeout_seconds=30,
            )
            if diff_check.cleanup_unconfirmed:
                return ['Git process cleanup could not be confirmed. Inspect the workspace before continuing.']
            if (
                diff_check.exit_code not in {0, 1}
                or diff_check.stdout.strip()
            ):
                detail = (
                    diff_check.stdout.strip()
                    or diff_check.stderr.strip()
                )[:2_000]
                reasons.append(
                    'Git whitespace checking found a deterministic Patch '
                    f'error in untracked file: {path}.'
                    + (f'\n{detail}' if detail else '')
                )
        return reasons

    def _path_violations(self, paths: tuple[str, ...]) -> list[str]:
        reasons: list[str] = []
        forbidden = tuple(
            path
            for path in paths
            if matches_any(path, self.policy.forbidden_paths)
        )
        if forbidden:
            reasons.append(
                'Forbidden paths were modified: ' + ', '.join(forbidden)
            )

        if self.policy.allowed_paths:
            outside = tuple(
                path
                for path in paths
                if not matches_any(path, self.policy.allowed_paths)
            )
            if outside:
                reasons.append(
                    'Paths outside the allowed scope were modified: '
                    + ', '.join(outside)
                )
        return reasons

def matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    candidate = path.replace('\\', '/')
    return any(fnmatchcase(candidate, pattern) for pattern in patterns)
