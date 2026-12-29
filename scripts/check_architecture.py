"""Enforce the dependency boundaries introduced by the Harness refactor."""
import ast
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Shared by the source checks and the fresh-interpreter SDK probes.
CORE_FILES = {
    '__init__.py', 'agents.py', 'api.py', 'plugins.py', 'context/manager.py',
    'coding/agent.py', 'sessions/controls.py', 'runtime/agent_loop.py', 'runtime/capabilities.py', 'runtime/executor.py',
    'runtime/factory.py', 'runtime/runner.py', 'runtime/__init__.py',
    'sessions/store.py', 'tools/__init__.py', 'tools/base.py',
}
OPTIONAL_DOMAINS = (
    'forge.application', 'forge.engine', 'forge.cli', 'forge.terminal',
    'forge.sandbox', 'forge.tasks', 'forge.skills', 'forge.mcp', 'forge.subagents',
    'forge.context.repository', 'forge.context.working', 'forge.context.coding', 'forge.file_mutations',
    'forge.runtime.jobs', 'forge.runtime.completion', 'forge.runtime.workspace',
    'forge.coding.completion', 'forge.coding.workspace',
    'forge.sessions.checkpoint', 'forge.sessions.workspace_lock',
)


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
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    module = resolve_name('.' * node.level + (node.module or ''), package)
    if module in {'forge', 'forge.tools', 'forge.runtime', 'forge.coding', 'forge.sessions', 'forge.context'}:
        return [f'{module}.{alias.name}' for alias in node.names]
    return [module]


def optional_domain(module):
    if module.startswith('forge.tools.'):
        # The package re-exports concrete classes lazily. Importing one resolves it.
        return module.split('.')[2] not in {'base', 'paths', 'ToolRegistry', 'create_default_registry'}
    return any(module == prefix or module.startswith(prefix + '.') for prefix in OPTIONAL_DOMAINS)


def violations(root=ROOT):
    failures = []
    independent = {'messages.py', 'tool_types.py', 'protocol.py'}
    paths = list((root / 'forge').rglob('*.py'))
    for directory in ('', 'adapters', 'core', 'harbor', 'comparison'):
        paths.extend((root / 'benchmark' / directory).glob('*.py'))
    for path in paths:
        relative = path.relative_to(root / 'forge') if path.is_relative_to(root / 'forge') else path.relative_to(root)
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        executable = set(runtime_nodes(tree)) if relative.as_posix() == 'runtime/runner.py' else set()
        package = '.'.join(path.relative_to(root).parts[:-1])
        eager = set(eager_nodes(tree)) if relative.as_posix() in CORE_FILES else set()
        for node in ast.walk(tree):
            for module in import_targets(node, package):
                if module.partition('.')[0] in {'anthropic', 'openai'} and relative.parts[0] != 'benchmark':
                    failures.append(f'{relative}:{node.lineno}: forbidden dependency {module}')
                if not module.startswith('forge.'):
                    continue
                forbidden = (relative.as_posix() in independent or
                    (relative.parts[0] in {'runtime', 'coding', 'context', 'tools', 'sandbox', 'sessions', 'observability', 'release', 'benchmark'}
                     or relative.as_posix() in {'api.py', 'workers.py', 'identifiers.py'})
                    and module.startswith(('forge.engine', 'forge.application')) or
                    node in eager and optional_domain(module) or
                    relative.parts[0] in {'runtime', 'coding', 'context', 'tools', 'sandbox', 'sessions'}
                    and module.startswith(('forge.cli', 'forge.application.models')) or
                    relative.parts[0] == 'sandbox' and module in {'forge.coding.agent', 'forge.runtime.agent_loop'} or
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
                    relative.as_posix() == 'release/toolchains.py'
                    and module == 'forge.sandbox.launcher' or
                    relative.as_posix() in {'runtime/check_contracts.py', 'runtime/delivery.py',
                                                'coding/check_contracts.py', 'coding/delivery.py'}
                    and module in {'forge.runtime.completion', 'forge.coding.completion'})
                if forbidden:
                    failures.append(f'{relative}:{node.lineno}: forbidden dependency {module}')
    return failures


if __name__ == '__main__':
    errors = violations()
    print('\n'.join(errors) if errors else 'Architecture boundaries passed')
    raise SystemExit(bool(errors))
