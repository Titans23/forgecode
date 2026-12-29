"""Compatibility surface for the previous model configuration and selection API."""
from forge.config import (
    ConfigurationError as ConfigurationError,
    ModelSelection as ModelSelection,
    config_for_alias as config_for_alias,
    model_catalog as model_catalog,
    restored_profile as restored_profile,
)
from forge.runtime.factory import (
    ProviderRegistry as ProviderRegistry,
    config_for_role as config_for_role,
    initial_config as initial_config,
    initial_model as initial_model,
)
from forge.sessions.controls import portable_history as portable_history, select_model as select_model
