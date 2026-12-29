"""Compatibility constructor. Only the application resolves a missing profile."""
import asyncio as asyncio
from functools import cache
import sys
from json import JSONDecodeError

from forge.config import DEFAULT_MODEL_CONTEXT_WINDOW, DEFAULT_MODEL_MAX_TOKENS, ForgeConfig
from forge_core.models.client import ModelClient as ModelClient
from forge_core.models.errors import (
    ModelCallError as ModelCallError,
    ModelProtocolError as ModelProtocolError,
    ModelOutputTruncatedError as ModelOutputTruncatedError,
)
from forge_core.events.model import (
    ModelStreamCompleted as ModelStreamCompleted,
    ModelStreamEvent as ModelStreamEvent,
    ModelTextDelta as ModelTextDelta,
    ModelReasoningDelta as ModelReasoningDelta,
    ModelProviderState as ModelProviderState,
    ModelToolCallArgumentsDelta as ModelToolCallArgumentsDelta,
    ModelToolCallCompleted as ModelToolCallCompleted,
    ModelToolCallStarted as ModelToolCallStarted,
    ModelRetryScheduled as ModelRetryScheduled,
    ModelResponseCompleted as ModelResponseCompleted,
    ModelUsageUpdate as ModelUsageUpdate,
    TokenUsage as TokenUsage,
    ToolCall as ToolCall,
)
from forge_core.models.retry import retry_delay as retry_delay


@cache
def _legacy_client():
    from forge_core.models.providers.anthropic import AnthropicModelClient as _Anthropic

    class AnthropicModelClient(_Anthropic):
        def _failure(self, error, emitted):
            # Keep the historical parser hint without logging the generated arguments.
            if isinstance(error, ModelProtocolError) and error.reason == 'invalid_tool_arguments':
                cause = getattr(error.__cause__, '__cause__', None)
                if isinstance(cause, JSONDecodeError):
                    raise ModelProtocolError(f'{str(error).rstrip(".")}: {cause.msg}.',
                                             reason=error.reason, tool_name=error.tool_name) from error
            return super()._failure(error, emitted)

        @staticmethod
        def _sdk(**options):
            return getattr(sys.modules[__name__], 'AsyncAnthropic')(**options)

        @classmethod
        def from_config(cls, config=None, max_tokens=None, max_retries=2, client=None):
            return super().from_config(config or ForgeConfig.from_env(), max_tokens, max_retries, client)

        def __init__(self, model, max_tokens=DEFAULT_MODEL_MAX_TOKENS, max_retries=2,
                     context_window=DEFAULT_MODEL_CONTEXT_WINDOW, request_timeout_seconds=120., config=None, client=None):
            if config is None and client is None:
                config = ForgeConfig.from_env()
            super().__init__(model, max_tokens, max_retries, context_window, request_timeout_seconds, config, client)

    AnthropicModelClient.__qualname__ = 'AnthropicModelClient'
    return AnthropicModelClient


def __getattr__(name):
    if name == 'AnthropicModelClient':
        return _legacy_client()
    if name in {'AsyncAnthropic', 'APIConnectionError', 'APIStatusError', 'APITimeoutError',
                'InternalServerError', 'RateLimitError', 'DEFAULT_MODEL_PROVIDER', 'classify_provider_error',
                'model_error_message', 'merge_usage', 'final_content_events', 'parse_tool_arguments'}:
        from forge_core.models.providers import anthropic as adapter
        return getattr(adapter, name)
    raise AttributeError(name)
