'''Built-in ForgeCode tools.'''

from __future__ import annotations
from pathlib import Path
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from forge.runtime.profile import ExecutionProfile
    from forge.tools.base import ToolRegistry

_EXPORT_MODULES = {
    'ToolRegistry': 'forge.tools.base',
    **dict.fromkeys(('CreateDirectoryTool', 'ListDirectoryTool', 'ReadFileTool', 'RemoveDirectoryTool',
                    'ReplaceTextTool', 'WriteFileChunkTool', 'WriteFileTool'), 'forge.tools.filesystem'),
    **dict.fromkeys(('FinishTaskTool', 'ReviewDeliveryTool'), 'forge.tools.finish'),
    **dict.fromkeys(('GitDiffTool', 'GitLogTool', 'GitStatusTool'), 'forge.tools.git'),
    **dict.fromkeys(('FindFilesTool', 'GrepTool'), 'forge.tools.search'),
    **dict.fromkeys(('LoadSkillTool', 'ReadSkillResourceTool', 'SkillManager'), 'forge.skills'),
    'ApplyPatchTool': 'forge.tools.patch', 'RunCommandTool': 'forge.tools.shell',
    'VerifyTool': 'forge.tools.verify', 'WorkspaceTracker': 'forge.coding.workspace',
    'ExecutionProfile': 'forge.runtime.profile',
}


def __getattr__(name):
    if name not in _EXPORT_MODULES:
        raise AttributeError(name)
    value = getattr(import_module(_EXPORT_MODULES[name]), name)
    globals()[name] = value
    return value


def create_default_registry(
    root: Path,
    *,
    execution_profile: ExecutionProfile | None = None,
    allow_container_writes: bool = False,
    model_client_factory=None,
    tool_backend=None,
    event_recorder=None,
    selected_tools: tuple[str, ...] | None = None,
    skills_enabled: bool = True,
    strict_verification: bool = True,
) -> ToolRegistry:
    '''Create built-in tools sharing one task-local workspace tracker.'''
    from forge.coding.workspace import WorkspaceTracker

    tracker = WorkspaceTracker(root, observer=getattr(tool_backend, 'observer', None))
    selected = None if selected_tools is None else frozenset(selected_tools)

    def wants(*names):
        return selected is None or not selected.isdisjoint(names)

    from forge.tools.base import ToolRegistry
    registry = ToolRegistry(
        workspace_tracker=tracker,
        # Chunked writes remain an internal compatibility primitive.
        hidden_tools={'write_file_chunk'},
        include_artifact_reader=wants('read_context_artifact'),
    )

    # Check selection before importing each family. Keep model-visible order stable.
    if wants('list_directory'):
        from forge.tools.filesystem import ListDirectoryTool
        registry.register(ListDirectoryTool(root))
    if wants('find_files'):
        from forge.tools.search import FindFilesTool
        registry.register(FindFilesTool(root))
    if wants('read_file'):
        from forge.tools.filesystem import ReadFileTool
        registry.register(ReadFileTool(root))
    if wants('view_image'):
        from forge.tools.image import ViewImageTool
        registry.register(ViewImageTool(root))
    if wants('grep'):
        from forge.tools.search import GrepTool
        registry.register(GrepTool(root))
    if skills_enabled and wants('load_skill', 'read_skill_resource'):
        from forge.skills import LoadSkillTool, ReadSkillResourceTool, SkillManager
        manager = SkillManager(root)
        for kind in (LoadSkillTool, ReadSkillResourceTool):
            if wants(kind.name):
                registry.register(kind(root, manager))
    if wants('create_directory', 'remove_directory', 'write_file', 'write_file_chunk', 'replace_text'):
        from forge.tools.filesystem import (CreateDirectoryTool, RemoveDirectoryTool,
                                            ReplaceTextTool, WriteFileChunkTool, WriteFileTool)
        for kind in (CreateDirectoryTool, RemoveDirectoryTool, WriteFileTool, WriteFileChunkTool, ReplaceTextTool):
            if wants(kind.name):
                registry.register(kind(root))
    if wants('apply_patch'):
        from forge.tools.patch import ApplyPatchTool
        registry.register(ApplyPatchTool(root))
    if wants('run_command'):
        from forge.tools.shell import RunCommandTool
        command = RunCommandTool(root, execution_profile=execution_profile,
                                 allow_container_writes=allow_container_writes)
        if getattr(getattr(tool_backend, 'observer', None), 'policy', {}).get('execution_mode') is not None:
            command.description = RunCommandTool.description
        registry.register(command)
    if wants('verify'):
        from forge.tools.verify import VerifyTool
        registry.register(VerifyTool(root, tracker, strict=strict_verification))
    if wants('git_status', 'git_diff'):
        from forge.tools.git import GitDiffTool, GitStatusTool
        for kind in (GitStatusTool, GitDiffTool):
            if wants(kind.name):
                registry.register(kind(root))
    if wants('explore_repository'):
        from forge.subagents.explore import ExploreRepositoryTool
        registry.register(ExploreRepositoryTool(root, client_factory=model_client_factory,
                                                tool_backend=tool_backend, event_recorder=event_recorder))
    if wants('finish_task', 'review_delivery'):
        from forge.tools.finish import FinishTaskTool, ReviewDeliveryTool
        if wants('finish_task'):
            registry.register(FinishTaskTool(root, ordinary=not strict_verification))
        if wants('review_delivery'):
            registry.register(ReviewDeliveryTool(root))
    return registry


__all__ = [
    'ApplyPatchTool',
    'CreateDirectoryTool',
    'FindFilesTool',
    'FinishTaskTool',
    'GitDiffTool',
    'GitLogTool',
    'GitStatusTool',
    'GrepTool',
    'ListDirectoryTool',
    'LoadSkillTool',
    'ReadFileTool',
    'ReadSkillResourceTool',
    'RemoveDirectoryTool',
    'ReplaceTextTool',
    'RunCommandTool',
    'VerifyTool',
    'WriteFileChunkTool',
    'WriteFileTool',
    'ToolRegistry',
    'create_default_registry',
]
