"""Compatibility surface for the previous model configuration and selection API."""
from forge.config import (
    ConfigurationError as ConfigurationError,
    ModelSelection as ModelSelection,
    config_for_alias as config_for_alias,
    model_catalog as model_catalog,
    restored_profile as restored_profile,
)

_FACTORY = ('ProviderRegistry', 'config_for_role', 'initial_config', 'initial_model')
_CONTROLS = ('portable_history', 'select_model')
__all__ = ('ConfigurationError', 'ModelSelection', 'config_for_alias', 'model_catalog',
           'restored_profile', *_FACTORY, *_CONTROLS)


def __getattr__(name):
    # Inspecting a saved profile must not initialize the conversation stack.
    if name in _FACTORY:
        from forge.runtime import factory
        return getattr(factory, name)
    if name in _CONTROLS:
        from forge.sessions import controls
        return getattr(controls, name)
    raise AttributeError(name)
