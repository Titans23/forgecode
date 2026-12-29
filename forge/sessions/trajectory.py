"""Keep the application storage layout, exporter version and Harbor validation."""
from __future__ import annotations

from pathlib import Path

from forge import __version__
from forge_core.sessions import trajectory as _shared
from forge_core.sessions.trajectory import (
    elapsed_seconds as elapsed_seconds,
    journal_events as journal_events,
    journal_completeness as journal_completeness,
    journal_to_openai as journal_to_openai,
)
from forge_core.observability.sanitize import (
    sanitize as sanitize,
    redact_text as redact_text,
    exception_diagnostics as exception_diagnostics,
)


class TrajectoryRecorder(_shared.TrajectoryRecorder):
    @classmethod
    def create(cls, root: Path) -> TrajectoryRecorder:
        return super().create(root / '.forge' / 'trajectories', session_metadata={'cwd': str(root.resolve())})


def journal_to_atif(path: Path, *, secrets=()) -> dict:
    try:
        from harbor.models.trajectories.trajectory import Trajectory
    except ModuleNotFoundError as exc:
        if exc.name != 'harbor':
            raise
        raise ValueError('ATIF validation requires Harbor. Install forge-code[evaluation] '
                         'or export with --format openai.') from exc
    shared = _shared.journal_to_atif(path, secrets=secrets, exporter_version=__version__)
    return Trajectory.model_validate(shared).to_json_dict()
