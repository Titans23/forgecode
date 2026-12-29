"""Host runtime services and old names for shared, SDK-free Core modules."""
import sys

from forge_core.models import errors as provider_errors, health as service_health, retry
from forge_core.models.providers import chat_stream
from forge_core.runtime import deadline, model_observation, request_snapshot, startup, tool_batch, turn_state

# Keep both import forms and patches on the same module. Optional SDKs and
# coding domains keep separate lazy entry points so import does not load them.
for _name in (
    'chat_stream', 'deadline', 'model_observation', 'provider_errors', 'request_snapshot',
    'retry', 'service_health', 'startup', 'tool_batch', 'turn_state',
):
    sys.modules[f'{__name__}.{_name}'] = globals()[_name]
