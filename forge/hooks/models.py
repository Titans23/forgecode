'''Typed configuration and runtime values for lifecycle hooks.'''

from __future__ import annotations


from pydantic import BaseModel, ConfigDict, Field, field_validator


from forge_core.hooks import (
    HookEventName as HookEventName,
    HookEvent as HookEvent,
    HookExecution as HookExecution,
    HookOutcome as HookOutcome,
)


class HookMatcher(BaseModel):
    '''Optional glob filters for one hook.'''

    model_config = ConfigDict(extra='forbid')

    tools: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    @field_validator('tools', 'paths')
    @classmethod
    def reject_empty_patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError('matcher patterns must not be empty')
        return value


class HookSpec(BaseModel):
    '''One configured external command hook.'''

    model_config = ConfigDict(extra='forbid')

    id: str = Field(min_length=1, max_length=100)
    command: tuple[str, ...] = Field(min_length=1)
    matcher: HookMatcher = Field(default_factory=HookMatcher)
    timeout_seconds: float = Field(default=10.0, ge=0.1, le=300.0)
    enabled: bool = True

    @field_validator('command')
    @classmethod
    def reject_empty_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not part for part in value):
            raise ValueError('command arguments must not be empty')
        return value


class HookSettings(BaseModel):
    '''Validated lifecycle hook configuration.'''

    model_config = ConfigDict(extra='forbid')

    hooks: dict[HookEventName, tuple[HookSpec, ...]] = Field(
        default_factory=dict
    )
