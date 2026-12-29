"""Compatibility alias for forge.coding.environment."""
import sys
from forge.coding import environment as _module

sys.modules[__name__] = _module
