"""Compatibility alias for forge.coding.check_contracts."""
import sys
from forge.coding import check_contracts as _module

sys.modules[__name__] = _module
