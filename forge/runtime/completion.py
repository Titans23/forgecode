"""Compatibility alias for forge.coding.completion."""
import sys
from forge.coding import completion as _module

sys.modules[__name__] = _module
