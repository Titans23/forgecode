"""Compatibility alias for forge.coding.workspace."""
import sys
from forge.coding import workspace as _module

sys.modules[__name__] = _module
