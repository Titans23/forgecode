"""Prevent runtime and service implementation dependencies from pointing upward."""
import pytest

from scripts.check_architecture import violations


@pytest.mark.parametrize(('path', 'source', 'forbidden'), [
    ('coding/agent.py', 'from ..runtime import state', True),
    ('cli.py', 'from forge.runtime.agent_loop import Conversation', True),
    ('coding/policy.py', 'from forge_core.runtime import state', True),
    ('coding/agent.py', 'from forge_core.models.providers.openai import NativeModelClient', True),
    ('coding/model_strategy.py', 'from forge_core.models import providers', True),
    ('coding/model_strategy.py', 'from forge_core.models.api import ModelPlan', False),
    ('runtime/factory.py', 'from .model_registry import initial_model', True),
    ('sessions/controls.py', 'from forge.runtime import retry', True),
    ('tools/file_backend.py', 'from forge.coding.agent import Conversation', True),
    ('runtime/runner.py', 'from forge.coding.agent import Conversation', True),
    ('coding/agent.py', 'import forge.coding.workspace', True),
    ('sessions/controls.py', 'import forge.runtime.jobs', True),
    ('runtime/runner.py', 'from forge.runtime.agent_loop import helper', True),
    ('runtime/runner.py', 'def run():\n    import forge.runtime.agent_loop', True),
    ('runtime/runner.py', 'from typing import TYPE_CHECKING\n'
     'if TYPE_CHECKING:\n    from forge.runtime.agent_loop import Conversation', False),
    ('runtime/runner.py', 'from typing import TYPE_CHECKING\n'
     'if TYPE_CHECKING:\n    pass\nelse:\n    import forge.runtime.agent_loop', True),
    ('runtime/runner.py', 'from forge.runtime.state import build_assistant_message\n'
     'from forge.runtime.verification import verification_from_result', False),
    ('application/evaluations.py', 'from forge.application.evaluation_client import configuration_issues', True),
    ('application/evaluation_client.py', 'from forge.application.evaluations import EvaluationService', False),
    ('application/sessions.py', 'from forge.engine.event_stream import accepted_view', True),
    ('engine/event_stream.py', 'from forge.application.sessions import accepted_view', False),
    ('runtime/state.py', 'from forge.runtime.delivery import completion_report', True),
    ('runtime/state.py', 'from forge.runtime.completion import CompletionGate', True),
    ('runtime/model_client.py', 'from anthropic import AsyncAnthropic', True),
    ('runtime/providers.py', 'def load():\n    import openai', True),
    ('runtime/providers.py', 'from forge_core.models.providers.openai import NativeModelClient', False),
    ('runtime/state.py', 'from forge.runtime.model_client import ModelCallError', True),
    ('runtime/service_health.py', 'from forge.runtime.model_client import ModelCallError', True),
    ('runtime/router.py', 'from forge.runtime.model_client import ModelClient', True),
    ('runtime/service_health.py', 'from forge.runtime.state import ModelCallError', False),
    ('observability/projection.py', 'from forge.engine.persistence import new_id', True),
    ('release/toolchains.py', 'from forge.sandbox.launcher import unavailable', True),
    ('runtime/delivery.py', 'from forge.runtime.completion import unresolved_verification_failures', True),
    ('runtime/check_contracts.py', 'from forge.runtime.completion import checker_revision_covers', True),
    ('coding/check_contracts.py', 'from forge.coding.completion import CompletionGate', True),
    ('coding/delivery.py', 'from .completion import TaskPolicy', True),
    ('coding/delivery.py', 'from .verification import verification_kind', False),
    ('runtime/factory.py', 'from forge.coding.workspace import WorkspaceTracker', True),
    ('runtime/factory.py', 'from forge_core.protocol import _check_tree', True),
    ('runtime/factory.py', 'from forge_core.protocol import check_tree', False),
    ('coding/intent_router.py', 'from forge.runtime.model_client import ModelClient', True),
    ('coding/verification.py', 'from forge.engine.service import Service', True),
    ('runtime/delivery.py', 'from forge.runtime.state import CompletionReport\n'
     'from forge.runtime.check_contracts import unresolved_verification_failures', False),
    ('runtime/completion.py', 'from forge.runtime.delivery import requirement_observation', False),
    ('messages.py', 'from forge.runtime.state import ToolCall', True),
    ('tools/file_backend.py', 'from forge.runtime.agent_loop import Conversation', True),
    ('runtime/agent_loop.py', 'from forge.tasks.manager import TaskManager', True),
    ('runtime/agent_loop.py', 'def coding():\n    from forge.tasks.manager import TaskManager', False),
    ('runtime/agent_loop.py', 'from forge.tools import shell', True),
    ('runtime/factory.py', 'from forge.tools import RunCommandTool', True),
    ('runtime/executor.py', 'from .workspace import WorkspaceTracker', True),
    ('runtime/executor.py', 'from ..sessions import checkpoint', True),
    ('runtime/runner.py', 'from forge.runtime import jobs', True),
    ('runtime/runner.py', 'from forge.runtime import state', False),
    ('api.py', 'class API:\n    import forge.tools.git', True),
    ('plugins.py', 'import typing\nif typing.TYPE_CHECKING:\n    import forge.tools.shell', False),
    ('plugins.py', 'if TYPE_CHECKING:\n    pass\nelse:\n    import forge.tools.file_backend', True),
    ('tools/base.py', 'from forge import file_mutations', True),
    ('tools/base.py', 'from forge.tools.paths import display_path', False),
    ('tools/__init__.py', 'def create():\n    from .shell import RunCommandTool', False),
    ('tools/__init__.py', 'from . import shell', True),
    ('context/manager.py', 'from forge.context.working import WorkingState', True),
    ('sessions/store.py', 'from forge.sessions.checkpoint import CheckpointStore', True),
    ('runtime/capabilities.py', 'from forge.runtime.completion import TaskPolicy', True),
    ('runtime/runner.py', 'from forge.context.repository import RepositoryContext', True),
    ('tools/file_backend.py', 'from forge.application.harness_adapter import LocalTrustedBackend', True),
    ('cli.py', 'from forge.engine import bootstrap', True),
    ('engine/lifecycle.py', 'from .persistence import utc_now', True),
    ('engine/lifecycle.py', 'from forge_core.identifiers import utc_now', False),
    ('coding/policy.py', 'from forge.observability import events', True),
    ('application/approvals.py', 'from forge.permissions.context import tool_approval_context', True),
    ('application/artifacts.py', 'from forge.engine.persistence import sync_directory', False),
    ('application/legacy_import.py', 'from forge.engine.persistence import Store', True),
    ('application/legacy_import.py', 'def commit():\n    from forge.engine.persistence import Store', False),
    ('engine/persistence.py', 'from forge.engine import rpc', True),
    ('engine/journal_projection.py', 'def project():\n    import forge.application.services', True),
    ('application/__init__.py', 'importlib.import_module("forge.engine.scheduler")', True),
    ('channels/gateway.py', 'from ..application import services', True),
    ('permissions/risk.py', 'importlib.import_module("forge.engine.methods")', True),
    ('compatibility_cli.py', 'from forge.application.legacy_import import LegacyImporter', True),
    ('compatibility_cli.py', 'def load():\n    from forge.application.legacy_import import LegacyImporter', False),
    ('compatibility_cli.py', 'def load():\n    from forge.engine.rpc import Engine', True),
    ('workers.py', 'from forge.engine.bootstrap import create_application', True),
    ('api.py', 'from forge.channels import load_channel_settings', True),
    ('runtime/factory.py', 'from forge.mcp.manager import MCPClientManager', True),
    ('coding/agent.py', 'def optional():\n    from forge.mcp.manager import MCPClientManager', False),
])
def test_dependency_direction(tmp_path, path, source, forbidden):
    target = tmp_path / 'forge' / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source + '\n', encoding='utf-8')
    errors = violations(tmp_path, check_layout=False)
    assert bool(errors) is forbidden
    if forbidden:
        assert len(errors) == 1
        assert 'forbidden dependency' in errors[0]


def test_repository_dependencies_respect_boundaries():
    assert violations() == []


def test_layout_rejects_missing_or_duplicate_owners(tmp_path):
    runtime = tmp_path / 'forge/runtime'
    runtime.mkdir(parents=True)
    (runtime / 'agent_loop.py').write_text('class Conversation: pass\nclass ModelGateway: pass\n')
    failures = violations(tmp_path)
    assert 'coding/agent.py: missing definition Conversation' in failures
    assert any('Conversation belongs in coding/agent.py' in err for err in failures)
    assert any('ModelGateway belongs to ForgeCore' in err for err in failures)
