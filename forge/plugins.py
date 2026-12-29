"""ForgeCode adapters for trusted plugin capabilities and explicit execution providers."""
import re

from forge.execution import SandboxProvider
from forge_core.plugins import PluginHost as CoreHost, PluginTool as CoreTool
from forge_core.plugins import (
    PluginContext as PluginContext,
    PluginError as PluginError,
    describe_plugin as describe_plugin,
)


def _capability(owner, effect):
    return 'repository.read' if effect == 'read_only' else f'plugin.{owner}.write'


class PluginTool(CoreTool):
    def __init__(self, *args, capability_mapper=None, **kwargs):
        super().__init__(*args, capability_mapper=capability_mapper or _capability, **kwargs)


class PluginHost(CoreHost):
    tool_type = PluginTool

    def register_sandbox_provider(self, context, name: str, factory: SandboxProvider):
        if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}', name):
            raise PluginError('Invalid sandbox provider name')
        if name in {'file-policy', 'native', 'auto'} or name in self.sandbox_providers:
            raise PluginError(f'Duplicate or reserved sandbox provider: {name}')
        if self.conversation is not None or not callable(factory):
            raise PluginError('Sandbox providers require callable factories during activation')
        self.sandbox_providers[name] = factory
        context.effect(lambda: self.sandbox_providers.pop(name, None))
