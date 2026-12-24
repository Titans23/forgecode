"""Session exceptions shared with the runtime without importing storage backends."""


class CheckpointError(RuntimeError):
    """Base error for file checkpoint operations."""
