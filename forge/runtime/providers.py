"""Compatibility entry points for the Core OpenAI and DeepSeek adapters."""
from forge_core.models.providers.openai import (
    NativeModelClient as NativeModelClient,
    chat_messages as chat_messages,
    responses_input as responses_input,
)

from forge.config import ForgeConfig as ForgeConfig


def create_model_client(config=None, *, max_tokens=None, max_retries=2):
    from forge.runtime.factory import create_model_client as create
    return create(config, max_tokens=max_tokens, max_retries=max_retries)
