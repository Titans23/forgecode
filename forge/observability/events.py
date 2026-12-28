"""Compatibility exports for the shared ForgeCore observability/events module."""

from forge_core.observability.events import (
    SEMANTIC_MAPPING_VERSION as SEMANTIC_MAPPING_VERSION,
    SEMANTIC_SOURCE_REVISION as SEMANTIC_SOURCE_REVISION,
    identifier as identifier,
    digest as digest,
    Scope as Scope,
    Active as Active,
    active as active,
    bind as bind,
    current as current,
    clock_text as clock_text,
    span_attributes as span_attributes,
)
