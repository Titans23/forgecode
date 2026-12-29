'''External benchmark integrations for ForgeCode.'''


def require_harbor():
    """Check the runner only for CLI operations that need official task types."""
    from importlib.metadata import PackageNotFoundError, version
    from importlib.util import find_spec
    try:
        if version('harbor') == '0.18.0' and find_spec('harbor') is not None:
            return
    except PackageNotFoundError:
        pass
    raise SystemExit(
        'This operation requires Harbor 0.18.0. Install forge-code[evaluation] '
        'or run uv sync --locked --extra evaluation in the source checkout.'
    )
