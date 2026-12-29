"""Compatibility entry points for the Core OpenAI and DeepSeek adapters."""
from forge_core.models.providers.chat_stream import chat_messages as chat_messages

from forge.config import ForgeConfig as ForgeConfig


def __getattr__(name):
    if name in {'NativeModelClient', 'responses_input'}:
        from forge_core.models.providers import openai as adapter
        return getattr(adapter, name)
    raise AttributeError(name)


def create_model_client(config=None, *, max_tokens=None, max_retries=2):
    from forge.runtime.factory import create_model_client as create
    return create(config, max_tokens=max_tokens, max_retries=max_retries)
