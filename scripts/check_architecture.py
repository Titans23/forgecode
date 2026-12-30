"""Enforce the dependency boundaries introduced by the Harness refactor."""
import ast
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Shared by the source checks and the fresh-interpreter SDK probes.
CORE_FILES = {
    '__init__.py', 'agents.py', 'api.py', 'compatibility_cli.py', 'plugins.py', 'context/manager.py',
    'coding/agent.py', 'sessions/controls.py', 'runtime/agent_loop.py', 'runtime/capabilities.py', 'runtime/executor.py',
    'runtime/factory.py', 'runtime/runner.py', 'runtime/__init__.py',
    'sessions/store.py', 'tools/__init__.py', 'tools/base.py',
}
OPTIONAL_DOMAINS = (
    'forge.application', 'forge.engine', 'forge.cli', 'forge.terminal',
    'forge.tools.file_backend', 'forge.tools.file_client', 'forge.tasks', 'forge.skills', 'forge.mcp', 'forge.channels', 'forge.subagents',
    'forge.context.repository', 'forge.context.working', 'forge.context.coding', 'forge.file_mutations',
    'forge.runtime.jobs', 'forge.runtime.completion', 'forge.runtime.workspace',
    'forge.coding.completion', 'forge.coding.workspace',
    'forge.sessions.checkpoint', 'forge.sessions.workspace_lock',
)


# These are implementation owners, not a list of directories to create.
OWNERS = {
    'Conversation': 'coding/agent.py', 'CodingComposition': 'coding/composition.py',
    'CodingModelStrategy': 'coding/model_strategy.py', 'IntentRouter': 'coding/intent_router.py',
    'CodingPolicy': 'coding/policy.py', 'CodingEffects': 'coding/effects.py',
    'CodingCodec': 'coding/codec.py', 'CodingChildren': 'coding/children.py',
    'CompletionGate': 'coding/completion.py', 'WorkspaceTracker': 'coding/workspace.py',
    'completion_report': 'coding/delivery.py', 'verification_from_result': 'coding/verification.py',
    'resolve_stored_check': 'coding/check_contracts.py', 'resource_facts': 'coding/environment.py',
    'SessionControls': 'sessions/controls.py', 'ModelSelection': 'config.py',
}
CORE_ONLY = {'TurnRunner', 'ModelGateway', 'ModelPlan', 'ModelTarget', 'ModelCapabilities',
             'ModelClient', 'TokenUsage', 'ToolCall', 'TurnCompleted', 'ModelTextDelta'}
LEGACY = {
    'agent_loop', 'model_registry', 'runner', 'state', 'model_client', 'providers', 'gemini',
    'completion', 'verification', 'workspace', 'delivery', 'check_contracts', 'router', 'environment',
    'chat_stream', 'deadline', 'model_observation', 'provider_errors', 'request_snapshot',
    'retry', 'service_health', 'startup', 'tool_batch', 'turn_state',
}
COMPAT_FILES = {f'runtime/{name}.py' for name in LEGACY}
LEGACY_IMPORTS = {f'forge.runtime.{name}' for name in LEGACY} | {
    'forge_core.runtime.state', 'forge_core.runtime.chat_stream', 'forge_core.runtime.capabilities',
    'forge.identifiers', 'forge.messages', 'forge.storage_paths', 'forge.tool_types',
    'forge.permissions.context', 'forge.sessions.inbox', 'forge.sessions.locking',
    'forge.observability.events', 'forge.observability.context_snapshots',
}


# History may read archived state without assembling an online service.
HISTORY_FILES = {
    'application/__init__.py', 'engine/__init__.py', 'application/legacy_import.py',
    'engine/journal_projection.py', 'engine/persistence.py',
}
HISTORY_MODULES = {'forge.' + name[:-3].replace('/', '.') for name in HISTORY_FILES}


def misplaced_import(path, module):
    if path in COMPAT_FILES:
        return False
    if module in LEGACY_IMPORTS:
        return True
    return (module == 'forge_core.models.providers' or module.startswith('forge_core.models.providers.')) and (
        path != 'runtime/__init__.py' or module != 'forge_core.models.providers.chat_stream')


def type_only(node):
    return isinstance(node, ast.If) and (
        isinstance(node.test, ast.Name) and node.test.id == 'TYPE_CHECKING'
        or isinstance(node.test, ast.Attribute) and node.test.attr == 'TYPE_CHECKING'
        and isinstance(node.test.value, ast.Name) and node.test.value.id == 'typing')


def runtime_nodes(node):
    """Exclude type-only imports while retaining imports in executable branches."""
    if type_only(node):
        for child in node.orelse:
            yield from runtime_nodes(child)
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from runtime_nodes(child)


def eager_nodes(node):
    """Domain implementations may be selected inside factories, never on core import."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    if type_only(node):
        for child in node.orelse:
            yield from eager_nodes(child)
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from eager_nodes(child)


def import_targets(node, package):
    if isinstance(node, ast.Call) and node.args:
        function = getattr(node.func, 'attr', None) or getattr(node.func, 'id', None)
        target = node.args[0]
        if function in {'import_module', '__import__'} and isinstance(target, ast.Constant) and isinstance(target.value, str):
            return [resolve_name(target.value, package)]
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    module = resolve_name('.' * node.level + (node.module or ''), package)
    if module in {'forge', 'forge.application', 'forge.engine', 'forge.tools', 'forge.runtime', 'forge.coding', 'forge.sessions', 'forge.context',
                   'forge.permissions', 'forge.observability', 'forge_core.runtime', 'forge_core.models',
                   'forge_core.models.providers'}:
        return [f'{module}.{alias.name}' for alias in node.names]
    return [module]


def optional_domain(module):
    if module.startswith('forge.tools.'):
        # The package re-exports concrete classes lazily. Importing one resolves it.
        return module.split('.')[2] not in {'base', 'paths', 'ToolRegistry', 'create_default_registry'}
    return any(module == prefix or module.startswith(prefix + '.') for prefix in OPTIONAL_DOMAINS)


def violations(root=ROOT, *, check_layout=True):
    failures = []
    missing = dict(OWNERS)
    independent = {'messages.py', 'tool_types.py', 'protocol.py'}
    paths = list((root / 'forge').rglob('*.py'))
    paths.extend((root / 'evals').rglob('*.py'))
    for directory in ('', 'adapters', 'core', 'harbor', 'comparison'):
        paths.extend((root / 'benchmark' / directory).glob('*.py'))
    for path in paths:
        relative = path.relative_to(root / 'forge') if path.is_relative_to(root / 'forge') else path.relative_to(root)
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        name = relative.as_posix()
        if check_layout and path.is_relative_to(root / 'forge'):
            for item in tree.body:
                if not isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if item.name in CORE_ONLY:
                    failures.append(f'{name}:{item.lineno}: {item.name} belongs to ForgeCore')
                if item.name in OWNERS:
                    if name == OWNERS[item.name]:
                        missing.pop(item.name, None)
                    else:
                        failures.append(f'{name}:{item.lineno}: {item.name} belongs in {OWNERS[item.name]}')
        executable = set(runtime_nodes(tree)) if relative.as_posix() == 'runtime/runner.py' else set()
        package = '.'.join(path.relative_to(root).parts[:-1])
        eager = set(eager_nodes(tree)) if name in CORE_FILES or name in HISTORY_FILES else set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or '').startswith('forge_core.'):
                for symbol in node.names:
                    if not symbol.name.startswith('_'):
                        continue
                    # Historical runner exports only. Remove when the legacy import path retires.
                    if (name == 'runtime/runner.py' and node.module == 'forge_core.runtime.runner'
                            and symbol.name in {'_place_request_context', '_CallerDeadlineExceeded'}):
                        continue
                    failures.append(f'{relative}:{node.lineno}: forbidden dependency {node.module}.{symbol.name}')
            for module in import_targets(node, package):
                if (misplaced_import(name, module)
                        or module == 'forge.engine.persistence' and isinstance(node, ast.ImportFrom)
                        and any(entry.name in {'encoded', 'new_id', 'utc_now'} for entry in node.names)
                        or module.partition('.')[0] in {'anthropic', 'openai'} and relative.parts[0] != 'benchmark'):
                    failures.append(f'{relative}:{node.lineno}: forbidden dependency {module}')
                    continue
                if not module.startswith('forge.'):
                    continue
                forbidden = (relative.as_posix() in independent or
                    name in HISTORY_FILES and module.split('.')[1] in {'engine', 'application'}
                    and (module not in HISTORY_MODULES or node in eager) or
                    relative.parts[0] not in {'engine', 'application'}
                    and module.split('.')[1] in {'engine', 'application'}
                    and not (name == 'compatibility_cli.py' and node not in eager
                             and module == 'forge.application.legacy_import') or
                    node in eager and optional_domain(module) or
                    relative.parts[0] in {'runtime', 'coding', 'context', 'tools', 'sessions'}
                    and module.startswith(('forge.cli', 'forge.application.models')) or
                    name in {'tools/file_backend.py','tools/file_client.py','tools/file_worker.py'} and module in {'forge.coding.agent', 'forge.runtime.agent_loop'} or
                    relative.as_posix() == 'runtime/runner.py' and node in executable
                    and module in {'forge.coding.agent', 'forge.runtime.agent_loop'} or
                    relative.as_posix() == 'application/evaluations.py'
                    and module == 'forge.application.evaluation_client' or
                    relative.as_posix() == 'application/sessions.py'
                    and module == 'forge.engine.event_stream' or
                    relative.as_posix() == 'runtime/state.py'
                    and module in {'forge.runtime.delivery', 'forge.runtime.completion',
                                   'forge.coding.delivery', 'forge.coding.completion',
                                   'forge.runtime.model_client', 'forge.runtime.providers'} or
                    relative.as_posix() in {'runtime/service_health.py', 'runtime/router.py', 'coding/intent_router.py'}
                    and module == 'forge.runtime.model_client' or
                    relative.as_posix() == 'observability/projection.py'
                    and module == 'forge.engine.persistence' or
                    module.startswith(('forge.sandbox.', 'forge.office.')) or module in {'forge.sandbox', 'forge.office', 'forge.channels.feishu'} or
                    relative.as_posix() in {'runtime/check_contracts.py', 'runtime/delivery.py',
                                                'coding/check_contracts.py', 'coding/delivery.py'}
                    and module in {'forge.runtime.completion', 'forge.coding.completion'})
                if forbidden:
                    failures.append(f'{relative}:{node.lineno}: forbidden dependency {module}')
    if check_layout:
        failures.extend(f'{path}: missing definition {symbol}' for symbol, path in missing.items())
    return failures


if __name__ == '__main__':
    errors = violations()
    print('\n'.join(errors) if errors else 'Architecture boundaries passed')
    raise SystemExit(bool(errors))
