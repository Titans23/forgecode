"""Compatibility alias for forge.coding.intent_router."""
import sys
from forge.coding import intent_router as _module

sys.modules[__name__] = _module
