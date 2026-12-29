'''Architecture checks for the intentionally small model boundary.'''

import ast
from pathlib import Path


def test_anthropic_sdk_is_external_to_application() -> None:
    forge_root = Path(__file__).resolve().parents[2] / 'forge'
    unexpected_imports: list[str] = []

    for path in forge_root.rglob('*.py'):
        source = path.read_text(encoding='utf-8')
        for node in ast.walk(ast.parse(source)):
            names = ([item.name for item in node.names] if isinstance(node, ast.Import) else
                     [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            if any(name.partition('.')[0] in {'anthropic', 'openai'} for name in names):
                unexpected_imports.append(path.relative_to(forge_root).as_posix())

    assert unexpected_imports == []


def test_compatibility_clients_and_registry_share_core_transports():
    from forge.runtime.gemini import GeminiModelClient
    from forge.runtime.model_client import AnthropicModelClient
    from forge.runtime.model_registry import ProviderRegistry
    from forge.runtime.providers import NativeModelClient
    from forge.runtime.retry import retry_delay
    from forge.runtime.service_health import profile_health
    from forge_core.models import ProviderRegistry as Registry
    from forge_core.models.providers import anthropic, gemini, openai
    from forge_core.models import retry, health
    assert issubclass(ProviderRegistry, Registry)
    assert issubclass(AnthropicModelClient, anthropic.AnthropicModelClient)
    assert NativeModelClient is openai.NativeModelClient
    assert GeminiModelClient is gemini.GeminiModelClient
    assert retry_delay is retry.retry_delay and profile_health is health.profile_health


def test_app_registry_tracks_plugin_removal_and_keeps_host_errors():
    import pytest
    from forge.config import ConfigurationError, ForgeConfig
    from forge.runtime.model_registry import ProviderRegistry
    plugins = {'company': lambda config, **kw: config}
    registry = ProviderRegistry(plugins)
    config = ForgeConfig(api_key='unused', model_id='test', provider='company', base_url='https://test.invalid')
    assert registry.create(config) is config
    assert 'company' not in ProviderRegistry().names
    plugins.clear()
    with pytest.raises(ConfigurationError, match='not registered'):
        registry.create(config)
