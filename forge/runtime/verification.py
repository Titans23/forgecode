"""Compatibility alias for forge.coding.verification."""
import sys
from forge.coding import verification as _module

sys.modules[__name__] = _module
