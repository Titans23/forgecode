"""Explicit adapter capabilities; model capabilities remain unknown unless supplied."""
from dataclasses import dataclass


def effective_delivery_repairs(configured: int) -> int:
    return max(0, min(2, configured))


def delivery_repair_capability(configured: int = 0) -> dict:
    """Expose the public capability without constructing a coding completion policy."""
    return {'parameter': 'TaskPolicy.max_delivery_repairs',
            'configuration_key': 'max_delivery_repairs', 'default': 0, 'maximum': 2,
            'configured': configured, 'effective': effective_delivery_repairs(configured),
            'distinct_gap_sets_only': True, 'budget': 'shared_with_parent_attempt'}


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    image_transport: bool | None = None
    model_input_modalities: tuple[str, ...] | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None

    @property
    def accepts_images(self) -> bool:
        return self.image_transport is not False and (
            self.model_input_modalities is None or 'image' in self.model_input_modalities)


def capabilities_for(client) -> ModelCapabilities:
    declared = getattr(client, 'capabilities', None)
    if isinstance(declared, ModelCapabilities):
        return declared
    return ModelCapabilities(image_transport=False if getattr(client, 'provider', '') == 'deepseek' else None,
        context_window=getattr(client, 'context_window', None), max_output_tokens=getattr(client, 'max_tokens', None))
