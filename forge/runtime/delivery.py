"""Compatibility alias for forge.coding.delivery."""
import sys
from forge.coding import delivery as _module

sys.modules[__name__] = _module
