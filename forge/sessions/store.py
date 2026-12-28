"""ForgeCode's session defaults and compatibility exports for the shared Journal."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forge import __version__
from forge.coding.codec import (
    CodingCodec,
    migrate_replayed_task_scope as migrate_replayed_task_scope,
    sanitize_task_workspace_paths as sanitize_task_workspace_paths,
)
from forge_core.sessions.store import SessionStore as _SessionStore, event_summary as _event_summary
from forge_core.sessions.store import (
    SESSION_ID_PATTERN as SESSION_ID_PATTERN,
    SCHEMA_VERSION as SCHEMA_VERSION,
    DEFAULT_INLINE_PAYLOAD_BYTES as DEFAULT_INLINE_PAYLOAD_BYTES,
    SessionError as SessionError,
    SessionWriteUncertainError as SessionWriteUncertainError,
    SessionNotFoundError as SessionNotFoundError,
    SessionCorruptError as SessionCorruptError,
    UnsupportedDomainError as UnsupportedDomainError,
    SessionInfo as SessionInfo,
    SessionState as SessionState,
    SessionJournal as SessionJournal,
    project_storage_key as project_storage_key,
    clean_session_name as clean_session_name,
    optional_string as optional_string,
    now_iso as now_iso,
    message_from as message_from,
    assistant_has_tools as assistant_has_tools,
    message_title as message_title,
    first_message_title as first_message_title,
    tool_pair_matches as tool_pair_matches,
)

if TYPE_CHECKING:
    from forge.tasks.state import ActiveTask


_decode_task = CodingCodec().decode


def event_summary(event_type: str, payload: dict[str, Any]) -> str:
    return _event_summary(event_type, payload, codec=CodingCodec())


class SessionStore(_SessionStore['ActiveTask']):
    """Preserve existing scope keys, data locations and ForgeCode writer identity."""

    def __init__(
        self,
        project_root: Path,
        *,
        data_root: Path | None = None,
        codec: CodingCodec | None = None,
    ) -> None:
        if data_root is None:
            configured = os.environ.get('FORGE_DATA_DIR')
            data_root = Path(configured).expanduser() if configured else Path.home() / '.forge'
        super().__init__(project_root, data_root=data_root, writer_version=__version__,
                         codec=codec if codec is not None else CodingCodec())

    def _check_location(self) -> None:
        # Legacy storage clients may use a common parent for the logical scope and
        # private data. The runtime checks actual workspace separation in open_runtime.
        if not self.directory.resolve().is_relative_to(self.data_root):
            raise ValueError('Session directory escapes the private data root')
