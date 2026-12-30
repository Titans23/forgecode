"""Explicit adapter capabilities; model capabilities remain unknown unless supplied."""
from forge_core.models import (
    capabilities_for as capabilities_for,
    ModelCapabilities as ModelCapabilities,
)


def effective_delivery_repairs(configured: int) -> int:
    return max(0, min(2, configured))


def delivery_repair_capability(configured: int = 0) -> dict:
    """Expose the public capability without constructing a coding completion policy."""
    return {'parameter': 'TaskPolicy.max_delivery_repairs',
            'configuration_key': 'max_delivery_repairs', 'default': 0, 'maximum': 2,
            'configured': configured, 'effective': effective_delivery_repairs(configured),
            'distinct_gap_sets_only': True, 'budget': 'shared_with_parent_attempt'}
