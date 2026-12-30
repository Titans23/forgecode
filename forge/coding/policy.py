"""Coding-specific turn resources, workspace evidence and delivery decisions."""
from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from time import monotonic

from forge_core.runtime.policy import NeutralPolicy
from forge_core.runtime.ports import CompletionDecision, ContextDelta
from forge.hooks import HookEvent
from forge_core.runtime.model_observation import ObservedModelClient
from forge_core.events.model import ToolCall
from forge_core.events.conversation import WorkspaceChanged, VerificationCompleted
from forge.coding.verification import verification_from_result
from forge_core.tool_types import ToolResult


class CodingPolicy(NeutralPolicy):
    """Session dependencies stay here. Each turn receives private policy state."""

    def __init__(self, conversation):
        super().__init__(conversation.completion_checks)
        self.conversation = conversation

    def for_turn(self, ctx):
        from forge.context.coding import CodingTurnContext
        policy = super().for_turn(ctx)
        policy.coding_context = CodingTurnContext(self.conversation, ctx.state)
        policy.owns_task = policy.read_only = False
        policy.mutation_attempted = policy.mutation_failed = False
        policy.request_repository_context = ''
        policy.checkpoint_id = None
        return policy

    @asynccontextmanager
    async def enter(self, ctx):
        from forge.sessions.workspace_lock import workspace_execution
        c = self.conversation
        with workspace_execution(c.context_root) if c.registry is not None else nullcontext():
            yield

    @property
    def tracker(self):
        return self.conversation.workspace_tracker

    @property
    def journal(self):
        return self.conversation.session_journal

    def begin(self, prompt):
        self.coding_context.begin(prompt)

    async def enrich(self, ctx):
        from forge_core.observability.events import current
        recorder = current()
        c = self.conversation
        prompt = ctx.state.goal
        if c.tool_executor is not None:
            c.tool_executor.checkpoint_store = c.checkpoint_store
        decision = None
        router = c.intent_router
        if c.task_relation is not None and c.task_manager is not None:
            from forge.coding.intent_router import TurnDecision
            continuing = c.task_relation == 'active' and c.active_task is not None
            decision = TurnDecision(
                intent='continue_task' if continuing else 'new_task',
                task_relation='active' if continuing else 'new',
                requires_workspace_change=False, confidence=1,
                reason='Explicit task contract supplied by the caller.',
            )
        elif router is not None:
            original_client = getattr(router, 'client', None)
            if original_client is not None:
                router.client = ObservedModelClient(original_client, self.state, 'routing')
            else:
                self.state.record_model_request(stage='routing')
            try:
                routed = await router.route(prompt, c.active_task, ctx.messages[:-1])
            finally:
                if original_client is not None:
                    router.client = original_client
            if original_client is None:
                self.state.record_usage(routed.usage)
            decision = routed.decision
            if self.journal is not None:
                self.journal.append('turn_routed', {
                    'decision': decision.model_dump(),
                    'raw_response': routed.raw_response[:4000],
                    'degraded_reason': routed.degraded_reason,
                })
        previous = c.active_task
        if decision is not None:
            self.read_only = decision.intent in {'read_only', 'conversation', 'task_query', 'ambiguous'}
            if not self.read_only:
                self.owns_task = True
                if decision.task_relation == 'active' and previous is not None:
                    c.task_manager.continue_active(prompt, requires_change=previous.requires_change)
                    self.state.goal = previous.goal
                else:
                    c.task_manager.start(prompt, requires_change=False)
        task_id = c.active_task.id if c.active_task else ''
        # A new turn is a new observation epoch. Old run IDs remain addressable
        # for checker inheritance, but numerical revision=0 never refreshes them.
        c.verification_history[:] = [replace(item, freshness='unknown')
                                     for item in c.verification_history]
        if recorder:
            for item in c.verification_history:
                recorder.invalidate_verification(item)
        self.state.evidence.verification.extend(
            item for item in c.verification_history if item.task_id == task_id)
        if c.mcp_manager is not None:
            await c.mcp_manager.ensure_connected()
        if c.checkpoint_store is not None and c.completion_gate is not None:
            self.checkpoint_id = c.checkpoint_store.begin()
            if self.journal is not None:
                self.journal.record_checkpoint_created(self.checkpoint_id, c.messages, c.active_task)
        if self.journal is not None and c.task_manager is not None:
            self.journal.record_task_state(c.active_task)
        if self.tracker is not None:
            # Strict acceptance and actual extensions retain turn-start evidence.
            # Historical checks/paths and an empty HookManager do not require a
            # full tree scan before the model can answer an ordinary continuation.
            eager_baseline = c.completion_gate is not None and bool(
                c.completion_gate and c.completion_gate.policy.has_contract
                or c.task_relation is not None or c.completion_checks
                or c.hook_manager is not None and (
                    not hasattr(c.hook_manager, 'settings')
                    or any(spec.enabled for specs in c.hook_manager.settings.hooks.values() for spec in specs)
                )
            )
            await self.tracker.begin_turn(deferred=not eager_baseline)
            if previous is not None and decision is not None and decision.intent == 'continue_task':
                self.tracker.carry_existing_changes(previous.workspace_paths)
        self.coding_context.refresh(prompt)
        return ContextDelta(self.checkpoint_id)

    def filter_tools(self, definitions):
        c = self.conversation
        read_only = self.read_only and c.permission_manager.execution_mode is None and c.registry is not None
        if definitions:
            definitions = self.coding_context.filter_tools(definitions, read_only=read_only)
        if read_only and definitions:
            definitions = [
                item for item in definitions
                if c.registry.effect(item['name']) == 'read_only'
                and c.registry.result_kind(item['name']) != 'submission'
            ]
        self.request_repository_context = c._last_repository_context
        return definitions

    def system(self, default):
        return self.coding_context.system()

    def request_parts(self, common, names, deadline):
        return self.coding_context.request_parts(common, names, deadline)

    @property
    def deadline_note(self):
        return self.coding_context.deadline_note

    def steer(self, directive):
        self.coding_context.steer(directive)
        c = self.conversation
        if c.active_task is not None:
            c.task_manager.continue_active(directive)

    def batch_error(self, ordered):
        c = self.conversation
        submission = next((call.name for call in ordered
                           if c.registry.result_kind(call.name) == 'submission'), None)
        return f'{submission} must be submitted alone.' if submission and len(ordered) > 1 else None

    async def prepare(self, executor, call, checkpoint_id):
        c = self.conversation
        kind = c.registry.result_kind(call.name)
        if kind == 'verification':
            try:
                tool = c.registry.implementation(call.name)
                call = replace(call, arguments=tool.resolve_arguments(call.arguments, self.state.evidence.verification))
            except ValueError as error:
                return executor.record_result(call, ToolResult.fail('check_contract_conflict', str(error)), status='rejected')
        return await executor.prepare(call, checkpoint_id=checkpoint_id,
            scope_checker=self._scope_error,
            result_transformer=(self._finish_declaration if kind == 'submission'
                                else self._review_delivery if kind == 'review' else None))

    async def observe(self, effective, outcome):
        call = effective
        c = self.conversation
        events = []
        if outcome.workspace_change is not None:
            change = outcome.workspace_change
            if c.task_manager is not None:
                c.task_manager.observe_mutation_paths(change.paths)
            if c.working_state is not None:
                c.working_state.advance_revision(change.revision, change.paths)
            events.append(WorkspaceChanged(change.revision, change.paths))
        if c.registry.effect(call.name) == 'workspace_write':
            self.mutation_attempted = True
            self.mutation_failed = self.mutation_failed or not outcome.result.success
            if c.task_manager is not None and c.active_task is None:
                c.task_manager.start(self.state.goal, requires_change=True)
                self.owns_task = True
        if c.working_state is not None and c.registry.effect(call.name) != 'read_only':
            c.working_state.invalidate_process_caches()
        evidence = (verification_from_result(outcome.result)
                    if c.registry.result_kind(call.name) == 'verification' else None)
        if evidence is not None and outcome.record.status == 'executed':
            task = c.active_task
            evidence = replace(evidence, task_id=task.id if task else '',
                               turn_id=self.journal.turn_id if self.journal else '')
            c.verification_history.append(evidence)
            if self.journal is not None:
                self.journal.append('verification_recorded', {'evidence': asdict(evidence)})
            from forge_core.observability.events import current
            recorder=current()
            if recorder:
                await recorder.verification(evidence,call.id)
        if evidence is not None and outcome.record.status == 'executed':
            self.state.evidence.add(evidence)
            events.append(VerificationCompleted(evidence))
            hook = await c._emit_hook(HookEvent(
                name='AfterVerification', session_id=c._session_id(),
                tool_name=effective.name, tool_call_id=effective.id,
                arguments=effective.arguments,
                payload={
                    'command': evidence.command, 'cwd': evidence.cwd,
                    'exit_code': evidence.exit_code,
                    'timed_out': evidence.timed_out,
                    'workspace_revision': evidence.workspace_revision,
                    'environment_epoch': evidence.environment_epoch,
                    'success': evidence.success,
                },
            ))
            c._queue_hook_context(hook)
        # WorkingState is evidence for context only, never a preflight gate.
        if c.working_state is not None:
            c.working_state.observe(effective, outcome.result, outcome.record.workspace_revision)
        return events

    async def cancel(self, *, retain=False):
        jobs = self.conversation.command_jobs
        if jobs is not None:
            if retain:
                jobs.retain_services(self.state)
            await jobs.cancel_owner(self.state)

    def _scope_error(self, call: ToolCall) -> ToolResult | None:
        from forge.tools.paths import mutation_target_paths
        c = self.conversation
        paths = mutation_target_paths(call, maximum=None)
        observed = paths
        if isinstance(call.arguments.get('cwd'), str):
            observed = (*observed, call.arguments['cwd'])
        if c.context.repository is not None:
            c.context.repository.observe_paths(observed)
        try:
            updated_context = c._repository_context(self.state.goal)
        except (OSError, ValueError) as error:
            return ToolResult.fail('repository_instructions_unavailable', str(error))
        c._last_repository_context = updated_context
        # Reads may discover rules earlier in this batch; only the next model
        # request can see them. Do not let a later write bypass that boundary.
        if updated_context != self.request_repository_context and c.registry.effect(call.name) in {'workspace_write', 'process'}:
            return ToolResult.fail('scoped_instructions_required',
                'New or changed repository instructions apply to this target. '
                'Read the updated repository instructions in the next request before retrying.')
        if (self.read_only and c.permission_manager.execution_mode is None
                and c.registry.effect(call.name) != 'read_only'):
            return ToolResult.fail('read_only_intent', 'The current user turn only authorizes inspection.')
        if c.registry.effect(call.name) != 'workspace_write':
            return None
        if c.task_manager is not None and c.task_manager.outside_scope(paths):
            return ToolResult.fail('outside_task_scope', 'The operation targets paths outside the explicit user scope.')
        if c.completion_gate is not None:
            reasons = c.completion_gate._path_violations(paths)
            if reasons:
                return ToolResult.fail('outside_task_scope', '\n'.join(reasons))
        return None

    def project_streams(self, call):
        from forge.tools.shell import RunCommandTool
        from forge.tools.verify import VerifyTool
        registry = self.conversation.registry
        return registry is not None and isinstance(registry.implementation(call.name), (RunCommandTool, VerifyTool))

    def pending_operation(self):
        return self._pending_command_reason()

    async def completion_requirements(self):
        return await self._workspace_completion_reasons()

    def offer_repair(self, reasons):
        return self._offer_delivery_repair(reasons)

    def _pending_command_reason(self):
        jobs = self.conversation.command_jobs
        return jobs.completion_blocker() if jobs is not None else None

    async def _workspace_completion_reasons(self) -> tuple[str, ...]:
        c = self.conversation
        if self.tracker is None or c.completion_gate is None or c.permission_manager.mode == 'plan':
            if c.completion_gate is not None and self.mutation_attempted and self.mutation_failed:
                return ('A workspace mutation failed and no final workspace evidence proves the requested change.',)
            return ()
        started = monotonic()
        await self.tracker.refresh()
        self.state.add_time('workspace', monotonic() - started)
        self.state.observe_workspace(
            self.tracker.revision, getattr(self.tracker, 'environment_epoch', 0),
        )
        evidence = tuple(self.state.evidence.verification)
        task = c.active_task
        retired = {item['id'] for item in task.acceptance_history} if task is not None else set()
        evidence = tuple(item for item in evidence if not item.requirement_ids
                         or not set(item.requirement_ids).issubset(retired))
        decision = await c.completion_gate.evaluate(
            self.tracker, evidence[-1] if evidence else None,
            verification_history=evidence, mutation_attempted=False,
            acceptance_criteria=(c.active_task.acceptance_criteria if c.active_task is not None else ()),
        )
        return decision.reasons

    async def _review_delivery(self, result: ToolResult) -> ToolResult:
        c = self.conversation
        if not result.success or not result.metadata.get('review_delivery'):
            return result
        from forge.coding.delivery import completion_report, requirement_observation
        import json
        reasons = await self._completion_reasons()
        report = completion_report(
            status='completed', evidence=tuple(self.state.evidence.verification),
            workspace_revision=self.tracker.revision if self.tracker else 0,
            environment_epoch=getattr(self.tracker, 'environment_epoch', 0),
            reasons=reasons, has_contract=bool(c.completion_gate and c.completion_gate.policy.has_contract),
            usage_complete=self.state.unknown_usage_requests == 0,
            workspace_tracking_complete=(getattr(self.tracker, 'available', None)
                if getattr(self.tracker, 'full_inventory', True)
                and not getattr(self.tracker, 'baseline_pending', False) else None),
        )
        content = report.summary()
        if reasons:
            content += '\nCurrent gaps:\n' + '\n'.join('- ' + reason[:700] for reason in reasons[:12])
        task = self.conversation.active_task
        observations = [requirement_observation(criterion, self.state.evidence.verification,
            self.tracker.revision if self.tracker else 0, getattr(self.tracker, 'environment_epoch', 0))
            for criterion in (task.acceptance_criteria if task else ())]
        # Bound diagnostic context; IDs allow retrieving full stored checks with task_get.
        selected, remaining = [], 24000
        for item in sorted(observations, key=lambda item: item['state'] == 'recorded_assertion_passed'):
            size = len(json.dumps(item, ensure_ascii=False))
            if size <= remaining and len(selected) < 12:
                selected.append(item)
                remaining -= size
        omitted = len(observations) - len(selected)
        if selected:
            content += '\nSee metadata.requirement_observations for linked checks, failure diagnostics and next actions.'
        if omitted:
            content += f'\n{omitted} requirement details omitted for context budget; task_get retains the full ledger.'
        content += '\nThis review did not run tests or establish independent correctness. Repair concrete gaps, or submit partial with limitations.'
        report_payload = asdict(report)
        report_payload['unmet_requirements'] = tuple(reason[:700] for reason in reasons[:12])
        for key in ('passed_checks', 'failed_checks', 'historical_checks'):
            report_payload[key] = report_payload[key][:20]
        return ToolResult.ok(report.summary(), content=content, metadata={
            'review_delivery': True, 'completion_report': report_payload,
            'requirement_observations': selected, 'observations_omitted': omitted,
            'detail_limits': 'Up to 12 requirements, 3 runs and 8 assertions per run; strings are excerpts. Use task_get for complete stored definitions.',
            'gap_count': len(reasons),
        })

    async def _finish_declaration(self, result: ToolResult) -> ToolResult:
        if not result.success or not result.metadata.get('finish_task'):
            return result
        metadata = result.metadata
        status = metadata['status']
        pending = self._pending_command_reason() if status == 'completed' else None
        if pending:
            return ToolResult.fail('background_jobs_running', pending)
        self.declared_status = status
        observations: list[str] = []
        task_kind = metadata.get('task_kind')
        gate = self.conversation.completion_gate
        if (
            status == 'completed'
            and task_kind == 'inspection'
            and self.conversation.completion_gate is not None
            and not self.conversation.working_state.evidence_paths
        ):
            reasons = ('An inspection completion requires repository evidence from a read or search tool.',)
            observations.extend(reasons)
        if status == 'completed':
            task = self.conversation.active_task
            if (gate and gate.policy.require_acceptance_reconciliation
                    and metadata.get('acceptance_criteria') and task is not None and not task.acceptance_criteria):
                try:
                    task = self.conversation.task_manager.register_acceptance(metadata['acceptance_criteria'])
                    metadata = {**metadata, 'acceptance_criteria': task.acceptance_criteria}
                except ValueError as error:
                    observations.append(str(error))
            # Completion is read-only once a contract exists. Explicit planning
            # may add clauses, but repeated finish declarations cannot do so.
            metadata = {**metadata, 'acceptance_criteria': task.acceptance_criteria if task is not None else ()}
            reasons = await self._completion_reasons()
            observations.extend(reasons)
        elif (status == 'blocked' and self.conversation.completion_gate is not None
              and not self.conversation.working_state.has_external_blocker):
            reasons = ('blocked requires observed external evidence such as permission, credentials, network, or an unavailable dependency. If the attempted task is unsuccessful, use finish_task status=failed; it does not require successful verification.',)
            observations.extend(reasons)
        if (status in {'partial', 'failed'} and task_kind == 'change'
                and gate and gate.policy.require_task_verification
                and not self.delivery_repair_reasons
                and not self.conversation.working_state.has_external_blocker):
            reasons = ('Before stopping an incomplete task, check for an actionable next step: '
                       'compile supplied source, install a missing task dependency, or use the '
                       'current execution profile to generate required files. Continue only '
                       'within existing permissions. If no useful step '
                       'is available, submit partial or failed again with the observed reason.',)
            if self._offer_delivery_repair(reasons):
                return ToolResult.fail('delivery_repair_required', reasons[0],
                                       metadata={'acceptance_reasons': reasons})
        if observations and status == 'completed' and self._offer_delivery_repair(observations):
            return ToolResult.fail('delivery_repair_required',
                                   'Completion checks failed. Repair the observed gaps or submit an honest partial/failed result.',
                                   metadata={'acceptance_reasons': tuple(observations)})
        if observations:
            status = 'partial'
        metadata = {**metadata, 'agent_assessment': self.declared_status,
                    'status': status, 'acceptance_reasons': tuple(observations)}
        self.ctx.terminal = (
            status, 'acceptance_unmet' if observations else status, str(metadata['summary']),
            tuple(dict.fromkeys((*observations, *metadata.get('blocked_reasons', ())))),
        )
        return replace(result, summary=f'Submitted {task_kind} task {status}.', metadata=metadata)

    def _offer_delivery_repair(self, reasons) -> bool:
        gate = self.conversation.completion_gate
        limit = gate.policy.effective_delivery_repairs if gate else 0
        signature = tuple(sorted(set(reasons)))
        if (len(self.delivery_repair_reasons) >= limit
                or signature in self.delivery_repair_reasons):
            return False
        self.delivery_repair_reasons.add(signature)
        from forge_core.observability.events import current
        recorder=current()
        if recorder:
            attributes={'reason':'\n'.join(signature)[:1024],'workspace_revision':self.state.workspace_revision,
                'evidence_revision':self.state.evidence.verification[-1].workspace_revision if self.state.evidence.verification else self.state.workspace_revision,
                'repairs_remaining':max(0,limit-len(self.delivery_repair_reasons))}
            recorder.emit('completion.rejected',attributes)
            recorder.emit('completion.repair_started',attributes)
        self.ctx.feedback('Completion was not accepted. Fix the implementation or supply missing evidence; '
                       'do not weaken acceptance checks. '
                       'If the gaps cannot be repaired, finish with partial or failed.\n'
                       + '\n'.join(reason[:1000] for reason in signature[:8]))
        return True

    @property
    def changed_paths(self):
        return self.tracker.changed_paths if self.tracker is not None else ()

    @property
    def repairs_remaining(self):
        gate = self.conversation.completion_gate
        return max(0, (gate.policy.effective_delivery_repairs if gate else 0) - len(self.delivery_repair_reasons))

    async def complete(self, ctx, status, reason, reasons):
        from forge.coding.delivery import completion_report
        c = self.conversation
        if c.command_jobs is not None and status == 'completed':
            c.command_jobs.retain_services(self.state)
        elif c.command_jobs is not None and reason == 'tool_execution_indeterminate':
            await c.command_jobs.cancel_owner(self.state)
        if self.owns_task:
            if status == 'completed':
                c.task_manager.complete()
            elif status == 'partial':
                c.task_manager.partial(reasons)
            elif status == 'blocked':
                c.task_manager.block(reasons)
            else:
                c.task_manager.fail(reasons)
        evidence = tuple(self.state.evidence.verification)
        policy = c.completion_gate.policy if c.completion_gate is not None else None
        has_contract = bool(policy and policy.has_contract)
        report = completion_report(status=status, evidence=evidence,
            workspace_revision=self.state.workspace_revision,
            environment_epoch=self.state.environment_epoch, reasons=reasons,
            has_contract=has_contract, agent_assessment=self.declared_status,
            usage_complete=self.state.unknown_usage_requests == 0,
            workspace_tracking_complete=(getattr(self.tracker, 'available', None)
                if getattr(self.tracker, 'full_inventory', True)
                and not getattr(self.tracker, 'baseline_pending', False) else None))
        return CompletionDecision(status, reason, reasons, report=report)
