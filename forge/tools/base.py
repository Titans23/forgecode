'''Shared tool contracts, validation and registry; path exports retained for compatibility.'''

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from forge.permissions.policy import PermissionRequest
from forge.tools.paths import (
    file_access_guard as file_access_guard,
    resolve_repository_path as resolve_repository_path,
    display_path as display_path,
    is_repository_path_protected as is_repository_path_protected,
    CONTROL_PLANE_DIRECTORIES as CONTROL_PLANE_DIRECTORIES,
    PUBLIC_ENV_FILES as PUBLIC_ENV_FILES,
)


class ToolInput(BaseModel):
    '''Strict base model for model-provided tool arguments.'''

    model_config = ConfigDict(extra='forbid')


class SandboxInput(ToolInput):
    sandbox_permissions: Literal['workspace-write', 'danger-full-access'] | None = Field(
        default=None, description='Request a wider sandbox mode for this operation only, with justification. '
        'After an actual sandbox denial or initialization failure, request the narrowest wider mode needed '
        'for the same operation. Explicit one-shot approval is required; the session default stays unchanged. '
        'Do not retry an indeterminate operation or resubmit a rejected/unavailable approval.')
    justification: str | None = Field(default=None, min_length=1, max_length=2000,
        description='Required with sandbox_permissions: explain why this exact operation needs wider access.')

    @model_validator(mode='after')
    def require_sandbox_justification(self):
        if (self.sandbox_permissions is None) != (self.justification is None):
            raise ValueError('sandbox_permissions and justification must be provided together')
        if self.justification is not None and not self.justification.strip():
            raise ValueError('justification must not be blank')
        return self


from forge.tool_types import ToolError, ToolResult, ToolExecutionError, ToolContract

InputT = TypeVar('InputT', bound=ToolInput)


def _validation_location(error: dict[str, Any]) -> str:
    '''Render one Pydantic error location for a model-facing diagnostic.'''
    location = error.get('loc', ())
    return '.'.join(str(part) for part in location) or 'arguments'


def _argument_at_location(
    arguments: Mapping[str, Any],
    location: tuple[Any, ...],
) -> Any:
    '''Return the original value named by a Pydantic error location.'''
    value: Any = arguments
    for part in location:
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        elif (
            isinstance(value, (list, tuple))
            and isinstance(part, int)
            and 0 <= part < len(value)
        ):
            value = value[part]
        else:
            return None
    return value


def _validation_problem(
    error: dict[str, Any],
    arguments: Mapping[str, Any],
) -> str:
    '''Turn one Pydantic error into a concise actionable explanation.'''
    location = _validation_location(error)
    error_type = error.get('type')
    context = error.get('ctx') or {}
    value = _argument_at_location(
        arguments,
        tuple(error.get('loc', ())),
    )
    if error_type == 'missing':
        return f'`{location}` is required but missing'
    if error_type == 'extra_forbidden':
        return f'`{location}` is not an allowed argument'
    if error_type == 'string_too_long':
        maximum = context.get('max_length', 'the configured limit')
        actual = len(value) if isinstance(value, str) else 'unknown'
        return (
            f'`{location}` has {actual} characters; maximum is {maximum}'
        )
    if error_type == 'string_too_short':
        minimum = context.get('min_length', 'the configured minimum')
        actual = len(value) if isinstance(value, str) else 'unknown'
        return (
            f'`{location}` has {actual} characters; minimum is {minimum}'
        )
    message = error.get('msg', 'invalid value')
    return f'`{location}`: {message}'


def _validation_recovery_hint(
    tool_name: str,
    errors: list[dict[str, Any]],
) -> str:
    '''Give the model a concrete next action for common schema failures.'''
    error_types = {str(error.get('type')) for error in errors}
    if 'string_too_long' in error_types:
        return 'Split the value across multiple supported tool calls.'
    if 'extra_forbidden' in error_types:
        return 'Remove arguments that are not in the allowed field list.'
    if 'missing' in error_types:
        return 'Add every required argument before retrying.'
    return 'Correct the listed values before retrying.'


def _invalid_arguments_result(
    tool_name: str,
    input_model: type[ToolInput],
    arguments: Mapping[str, Any],
    error: ValidationError,
) -> ToolResult:
    '''Build one detailed schema diagnostic for both validation boundaries.'''
    schema = input_model.model_json_schema()
    properties = schema.get('properties', {})
    allowed = sorted(properties)
    required = sorted(schema.get('required', []))
    unknown = sorted(set(arguments) - set(properties))
    validation_errors = error.errors(
        include_url=False,
        include_input=False,
    )
    problems = '; '.join(
        _validation_problem(item, arguments)
        for item in validation_errors[:5]
    )
    if len(validation_errors) > 5:
        problems += f'; and {len(validation_errors) - 5} more problem(s)'
    recovery_hint = _validation_recovery_hint(
        tool_name,
        validation_errors,
    )
    separator = ', '
    empty = 'none'
    return ToolResult.fail(
        'invalid_arguments',
        (
            f'Invalid arguments for tool {tool_name}. '
            f'Allowed arguments: {separator.join(allowed) or empty}. '
            f'Required arguments: {separator.join(required) or empty}. '
            f'Problems: {problems}. Recovery: {recovery_hint}'
        ),
        details={
            'allowed_arguments': allowed,
            'required_arguments': required,
            'unknown_arguments': unknown,
            'validation_errors': validation_errors,
            'recovery_hint': recovery_hint,
        },
    )


def _compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    '''Remove redundant titles from schema nodes, preserving instance data.'''
    schema.pop('title', None)
    for keyword in ('properties', '$defs', 'definitions', 'patternProperties', 'dependentSchemas'):
        for child in schema.get(keyword, {}).values():
            if isinstance(child, dict):
                _compact_schema(child)
    for keyword in ('items', 'additionalProperties', 'contains', 'not', 'if', 'then', 'else', 'propertyNames', 'unevaluatedProperties', 'unevaluatedItems'):
        child = schema.get(keyword)
        if isinstance(child, dict):
            _compact_schema(child)
    for keyword in ('anyOf', 'allOf', 'oneOf', 'prefixItems'):
        for child in schema.get(keyword, []):
            if isinstance(child, dict):
                _compact_schema(child)
    return schema


class Tool(ABC, Generic[InputT]):
    '''Validate model input and convert all failures to ToolResult.'''

    name: ClassVar[str]
    description: ClassVar[str]
    input_model: ClassVar[type[ToolInput]]
    effect: ClassVar[ToolEffect] = 'read_only'
    concurrency_safe: ClassVar[bool] = False
    file_mutation: ClassVar[bool] = False
    # These are runtime traits of an implementation, never model-supplied schema fields.
    result_kind: ClassVar[Literal['ordinary', 'submission', 'review', 'verification']] = 'ordinary'
    requires_images: ClassVar[bool] = False
    recursive_snapshot: ClassVar[bool] = False
    cache_file_content: ClassVar[bool] = False
    supports_background: ClassVar[bool] = False

    def is_concurrency_safe(self, arguments: Mapping[str, Any]) -> bool:
        '''Opt in to overlapping tool bodies; this never grants permission.'''
        return self.concurrency_safe

    def __init__(self, root: Path) -> None:
        resolved_root = root.resolve()
        if not resolved_root.is_dir():
            raise ValueError(f'Tool root is not a directory: {root}')
        self.root = resolved_root

    @property
    def provenance(self) -> dict[str, Any]:
        return {'source': 'builtin'}

    @property
    def definition(self) -> dict[str, Any]:
        '''Return a plain tool schema understood by the model adapter.'''
        return {
            'name': self.name,
            'description': self.description,
            'input_schema': _compact_schema(self.input_model.model_json_schema()),
        }

    def permission_request(
        self,
        arguments: Mapping[str, Any],
    ) -> PermissionRequest | None:
        '''Optionally provide a conservative tool-specific permission request.'''
        del arguments
        return None

    def audit_arguments(
        self,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        '''Return arguments safe to persist in execution audit events.'''
        return dict(arguments)

    def validate(self, arguments: Mapping[str, Any]) -> ToolResult | None:
        '''Validate without effects using this tool's actual input contract.'''
        try:
            self.input_model.model_validate(dict(arguments))
        except ValidationError as error:
            return _invalid_arguments_result(self.name, self.input_model, arguments, error)
        return None

    async def run(self, arguments: Mapping[str, Any]) -> ToolResult:
        '''Validate arguments and execute without leaking exceptions.'''
        try:
            validated = self.input_model.model_validate(dict(arguments))
        except ValidationError as error:
            return _invalid_arguments_result(
                self.name,
                self.input_model,
                arguments,
                error,
            )

        try:
            return await self.execute(validated)
        except ToolExecutionError as error:
            return ToolResult.fail(
                error.code,
                str(error),
                details=error.details,
            )
        except Exception as error:
            from forge.sessions.trajectory import exception_diagnostics
            diagnostic = exception_diagnostics(error)
            return ToolResult.fail(
                'tool_execution_failed',
                f'{self.name} failed: {diagnostic[0]["type"]}: {diagnostic[0]["message"]}',
                details={'exception_type': type(error).__name__, 'exception': diagnostic},
            )

    @abstractmethod
    async def execute(self, arguments: InputT) -> ToolResult:
        '''Execute already validated arguments.'''


class ToolRegistry:
    '''Resolve tool names and expose schemas in deterministic order.'''

    def __init__(
        self,
        tools: Iterable[ToolContract] = (),
        *,
        workspace_tracker: Any | None = None,
        hidden_tools: Iterable[str] = (),
        include_artifact_reader: bool = False,
    ) -> None:
        self._tools: dict[str, ToolContract] = {}
        self._hidden_tools = frozenset(hidden_tools)
        self.include_artifact_reader = include_artifact_reader
        self.workspace_tracker = workspace_tracker
        for tool in tools:
            self.register(tool)

    @cached_property
    def file_mutations(self):
        from forge.file_mutations import FileMutationLocks
        return FileMutationLocks()

    def register(self, tool: ToolContract) -> None:
        if tool.name in self._tools:
            raise ValueError(f'Duplicate tool name: {tool.name}')
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        '''Remove a dynamically registered tool if it exists.'''
        self._tools.pop(name, None)

    @property
    def definitions(self) -> list[dict[str, Any]]:
        return [
            tool.definition
            for name, tool in self._tools.items()
            if name not in self._hidden_tools
        ]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    def definition(self, name: str) -> dict[str, Any] | None:
        '''Return one registered schema, including a phase-hidden fallback.'''
        tool = self._tools.get(name)
        return None if tool is None else tool.definition

    def effect(self, name: str) -> ToolEffect | None:
        tool = self._tools.get(name)
        return None if tool is None else tool.effect

    def is_concurrency_safe(self, name: str, arguments: Mapping[str, Any]) -> bool:
        tool = self._tools.get(name)
        classifier = getattr(tool, 'is_concurrency_safe', None)
        if name in self._hidden_tools or not callable(classifier):
            return False
        try:
            return self.validate(name, arguments) is None and classifier(arguments) is True
        except Exception:
            return False

    def implementation(self, name: str) -> ToolContract | None:
        '''Return one internal tool implementation without exposing new schema.'''
        return self._tools.get(name)

    def result_kind(self, name: str) -> str:
        tool = self._tools.get(name)
        return tool.result_kind if isinstance(tool, Tool) else 'ordinary'

    @property
    def has_submission(self) -> bool:
        return any(self.result_kind(name) == 'submission' for name in self._tools)

    @property
    def has_background_tools(self) -> bool:
        return any(getattr(tool, 'supports_background', False) for tool in self._tools.values())

    def request_definitions(self, *, accepts_images: bool, jobs) -> list[dict]:
        """Project capabilities without mutating the registered schemas."""
        background = jobs is not None and jobs.has_controls(self)
        definitions = []
        for definition in self.definitions:
            tool = self._tools[definition['name']]
            if not accepts_images and getattr(tool, 'requires_images', False):
                continue
            if not background and getattr(tool, 'supports_background', False):
                foreground = getattr(tool, 'foreground_definition', None)
                if foreground is not None:
                    definition = foreground(definition)
            definitions.append(definition)
        return definitions

    def mutation_paths(self, call) -> tuple[Path, ...]:
        tool = self._tools.get(call.name)
        if tool is None or getattr(tool, 'file_mutation', False) is not True or tool.effect != 'workspace_write':
            return ()
        from forge.tools.paths import mutation_target_paths
        return tuple(getattr(tool, 'root') / path for path in mutation_target_paths(call, maximum=None))

    def provenance(self, name: str) -> dict[str, Any]:
        tool = self._tools.get(name)
        return {} if tool is None else tool.provenance

    def permission_request(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> PermissionRequest | None:
        tool = self._tools.get(name)
        if tool is None:
            return None
        return tool.permission_request(arguments)

    def audit_arguments(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tool = self._tools.get(name)
        return dict(arguments) if tool is None else tool.audit_arguments(arguments)

    async def execute(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult.fail(
                'unknown_tool',
                f'Unknown tool: {name}',
                details={'available_tools': list(self._tools)},
            )
        return await tool.run(arguments)

    def validate(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> ToolResult | None:
        '''Validate a request without executing it.

        The runtime uses this before hooks and authorization so a hook cannot
        turn an invalid request into an opaque permission side effect.  The
        concrete tool still validates again at its execution boundary.
        '''
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult.fail(
                'unknown_tool',
                f'Unknown tool: {name}',
                details={'available_tools': list(self._tools)},
            )
        return tool.validate(arguments)


ToolEffect = Literal['read_only', 'workspace_write', 'process']
