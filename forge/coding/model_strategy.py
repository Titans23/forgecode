"""Credential-free coding policy. Transport, retries and admission belong to Core."""
from collections.abc import Mapping
from dataclasses import dataclass, field

from forge_core.models import ModelPlan, ModelRequest, ModelTarget, ProviderError
from forge_core.models.api import gateway_for_plan as _bind_plan

from forge.config import ConfigurationError


@dataclass(frozen=True, slots=True)
class CodingModelStrategy:
    """Choose a role alias or inherit the active session. No implicit failover."""
    roles: Mapping[str, str]
    targets: Mapping[str, ModelTarget]
    fallbacks: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    fallback_on: frozenset[str] = frozenset()
    max_retries: int = 2
    timeout_seconds: float | None = None

    def __call__(self, request: ModelRequest) -> ModelPlan:
        alias = self.roles.get(request.role) or request.selected
        alternates = self.fallbacks.get(request.role, ()) if self.fallback_on else ()
        candidates = []
        for name in (alias, *alternates):
            target = self.targets.get(name)
            if target is None:
                raise ConfigurationError(f'Unknown model alias: {name}')
            if request.forbidden.intersection((name, target.provider, target.model, target.credential_ref)):
                if not candidates:
                    raise ConfigurationError('Selected model is prohibited by the caller')
                continue
            candidates.append(target)
        return ModelPlan(tuple(candidates), request.requirements, self.fallback_on,
                         self.max_retries, self.timeout_seconds)


def role_plan(agent, role, aliases, default, *, active=None, strategy=None):
    """Read only public routing fields. Inactive aliases need no credentials."""
    targets = {name: ModelTarget(row['provider'], row['model'], name)
               for name, row in aliases.items() if isinstance(row, dict)
               and isinstance(row.get('provider'), str) and row['provider'].strip()
               and isinstance(row.get('model'), str) and row['model'].strip()
               and isinstance(name, str) and name.strip()}
    if default is not None:
        targets['default'] = ModelTarget(default.provider, default.model_id, 'default')
    selected = 'default'
    if active is not None and not agent.role_models.get(role):
        # Restored selections may no longer be present in the current settings.
        selected = active[0]
        targets[selected] = ModelTarget(active[1].provider, active[1].model_id, selected)
    request = ModelRequest(role, agent.role_models.get(role) or selected)
    plan = (strategy or CodingModelStrategy(agent.role_models, targets))(request)
    if not isinstance(plan, ModelPlan) or not plan.candidates:
        raise ConfigurationError('Model strategy returned no candidates')
    if len(plan.candidates) > 1 and not plan.fallback_on:
        raise ConfigurationError('Multiple candidates require explicit fallback reasons')
    for target in plan.candidates:
        if targets.get(target.credential_ref) != target:
            raise ConfigurationError('Model strategy selected a target outside the authorized profiles')
    return plan


def gateway_for_plan(plan: ModelPlan, profiles, *, registry=None, limiter=None):
    """Bind only host-approved profiles. The strategy cannot supply endpoints or keys."""
    try:
        return _bind_plan(plan, profiles, registry=registry, limiter=limiter)
    except ProviderError as error:
        if error.reason != 'model_not_authorized':
            raise
        raise ConfigurationError(str(error)) from error
