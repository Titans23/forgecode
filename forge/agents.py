"""Declarative agent compositions; importing them starts no runtime."""
from dataclasses import dataclass
from typing import Literal
import re

from forge_core.agents import (
    AgentConfig,
    PluginSpec as PluginSpec,
    CORE_SYSTEM_PROMPT as CORE_SYSTEM_PROMPT,
)

CODING_FEATURES = frozenset({'tasks', 'repository', 'skills', 'hooks', 'mcp', 'checkpoints'})

# Built-in tools for ordinary work. Skills contribute their readers when enabled;
# plugins and MCP still register their own tools into the session.
CODING_TOOLS = (
    'list_directory', 'find_files', 'read_file', 'view_image', 'grep',
    'write_file', 'replace_text', 'apply_patch', 'run_command', 'verify',
    'finish_task', 'job_output', 'job_kill', 'read_context_artifact',
    'load_skill', 'read_skill_resource',
)


@dataclass(frozen=True, slots=True)
class AgentDefinition(AgentConfig):
    name: str = 'coding'
    base: Literal['coding', 'core'] = 'coding'
    sandbox_provider: str | None = 'auto'

    def __post_init__(self):
        AgentConfig.__post_init__(self)
        if self.features is not None:
            if not isinstance(self.features, tuple) or not all(isinstance(item, str) for item in self.features):
                raise ValueError('Features must be a tuple of names')
            unknown = set(self.features) - CODING_FEATURES
            if unknown or self.base == 'core' and self.features:
                raise ValueError('Coding features require the coding base and known feature names')
            if self.completion == 'strict' and not {'tasks', 'repository'}.issubset(self.features):
                raise ValueError('Strict completion requires tasks and repository features')
        if self.base not in {'coding', 'core'}:
            raise ValueError('Agent base must be coding or core')
        if self.sandbox_provider == 'auto':
            object.__setattr__(self, 'sandbox_provider', 'file-policy' if self.base == 'coding' else None)
        if self.sandbox_provider is not None and (not isinstance(self.sandbox_provider, str)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}', self.sandbox_provider)):
            raise ValueError('Sandbox provider must be a registered name or None')
        if self.base == 'core' and self.sandbox_provider is not None:
            raise ValueError('Core agents do not use a sandbox provider')
        if self.completion not in {'normal', 'strict'}:
            raise ValueError('Completion policy must be normal or strict')
        if self.base == 'core' and self.completion == 'strict':
            raise ValueError('Code verification requires a coding composition')

    @property
    def enabled_features(self) -> frozenset[str]:
        return frozenset(self.features) if self.features is not None else CODING_FEATURES if self.base == 'coding' else frozenset()
