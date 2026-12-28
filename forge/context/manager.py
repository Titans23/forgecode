"""Repository features and legacy in-place context commits for ForgeCode."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any, TYPE_CHECKING

from forge_core.context.manager import ContextManager as _ContextManager
from forge_core.context.manager import (
    ContextStats as ContextStats,
    CompactionReport as CompactionReport,
    context_stats as context_stats,
    measure_messages as measure_messages,
    estimate_tokens as estimate_tokens,
    request_output_tokens as request_output_tokens,
    original_user_instructions as original_user_instructions,
)

from forge.context.compactor import (
    CODING_SUMMARY, CompactionConfig, persist_large_tool_results, select_file_evidence_units,
)

if TYPE_CHECKING:
    from forge.context.repository import MemoryRecord


class ContextManager(_ContextManager):
    # Manual compaction in the CLI can summarize even a one-message conversation.
    allow_forced_expansion = True

    def __init__(
        self,
        messages: list[dict[str, Any]],
        root: Path | None = None,
        config: CompactionConfig | None = None,
        *,
        repository_enabled: bool = True,
    ) -> None:
        self.root = (root or Path.cwd()).resolve()
        repository = None
        if repository_enabled:
            from forge.context.repository import RepositoryContext
            repository = RepositoryContext(self.root)
        super().__init__(
            messages, config, artifact_dir=self.root / '.forge' / 'context',
            repository=repository, template=CODING_SUMMARY, evidence_selector=select_file_evidence_units,
        )

    def _commit_summary(self, original, compacted):
        original[:] = compacted

    def persist_tool_result_message(
        self,
        message: dict[str, Any],
    ) -> tuple[str, ...]:
        '''Bound large tool output before it enters durable conversation history.'''
        artifact_dir = self._directory('tool-results')
        return tuple(
            persist_large_tool_results(
                [message],
                artifact_dir,
                self.config,
            )
        )

    @property
    def memory(self):
        if self.repository is None:
            raise ValueError('The repository feature is not enabled')
        return self.repository.memory

    def remember(
        self,
        name: str,
        content: str,
        *,
        description: str = '',
        memory_type: str = 'project',
    ) -> MemoryRecord:
        return self.memory.remember(
            name,
            content,
            description=description,
            memory_type=memory_type,
        )

    def capture_explicit_memory(self, prompt: str) -> MemoryRecord | None:
        '''Persist only user-authored explicit remember directives.'''
        match = re.search(
            r'(?:记住|remember)\s*[:：]\s*(.+)',
            prompt,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match is None or self.repository is None:
            return None
        content = match.group(1).strip()
        digest = hashlib.sha256(content.encode('utf-8')).hexdigest()[:10]
        try:
            return self.remember(
                f'user-{digest}',
                content,
                description='Explicit user memory',
                memory_type='user',
            )
        except ValueError:
            return None
