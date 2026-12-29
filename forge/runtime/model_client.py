"""Compatibility constructor. Only the application resolves a missing profile."""
import asyncio as asyncio
from json import JSONDecodeError

from forge.config import DEFAULT_MODEL_CONTEXT_WINDOW, DEFAULT_MODEL_MAX_TOKENS, ForgeConfig
from forge_core.models.providers.anthropic import AnthropicModelClient as _Anthropic
from forge_core.models.providers.anthropic import (
    DEFAULT_MODEL_PROVIDER as DEFAULT_MODEL_PROVIDER,
    AsyncAnthropic as AsyncAnthropic,
    APIConnectionError as APIConnectionError,
    APIStatusError as APIStatusError,
    APITimeoutError as APITimeoutError,
    InternalServerError as InternalServerError,
    RateLimitError as RateLimitError,
    classify_provider_error as classify_provider_error,
    model_error_message as model_error_message,
    merge_usage as merge_usage,
    final_content_events as final_content_events,
    parse_tool_arguments as parse_tool_arguments,
)
from forge_core.runtime.state import (
    ModelClient as ModelClient,
    ModelCallError as ModelCallError,
    ModelProtocolError as ModelProtocolError,
    ModelOutputTruncatedError as ModelOutputTruncatedError,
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
        return AsyncAnthropic(**options)

    @classmethod
    def from_config(cls, config=None, max_tokens=None, max_retries=2, client=None):
        return super().from_config(config or ForgeConfig.from_env(), max_tokens, max_retries, client)

    def __init__(self, model, max_tokens=DEFAULT_MODEL_MAX_TOKENS, max_retries=2,
                 context_window=DEFAULT_MODEL_CONTEXT_WINDOW, request_timeout_seconds=120., config=None, client=None):
        if config is None and client is None:
            config = ForgeConfig.from_env()
        super().__init__(model, max_tokens, max_retries, context_window, request_timeout_seconds, config, client)
