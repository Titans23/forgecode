'''Dependency-free per-execution process output binding, also used by helpers.'''
from contextvars import ContextVar
from collections.abc import Callable

process_output: ContextVar[Callable[[str, bytes], None] | None] = ContextVar('forge_process_output', default=None)


def bounded_local_sink(callback):
    """Opt in only receivers that bound their own memory and do not forward frames."""
    callback.bounded_local_sink = True
    return callback
