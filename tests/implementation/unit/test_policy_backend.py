"""A file-only policy must refuse commands without opening a helper."""
import asyncio
from types import SimpleNamespace

import pytest

from forge.protocol import ContractError
from forge.runtime.state import ToolCall
from forge.tools.file_backend import PolicyToolBackend
from forge.tools.base import ToolResult


def fixture(*, validate=lambda *args: None):
    async def close_files():
        return {'state': 'clean'}
    client = SimpleNamespace(policy={'execution_mode': 'workspace-write'}, close=close_files)
    return PolicyToolBackend(client), SimpleNamespace(validate=validate)


def test_trusted_plugin_name_cannot_dispatch_to_a_builtin_worker():
    from forge.plugins import PluginTool
    from forge.tools.base import ToolRegistry

    async def run():
        backend, _ = fixture()
        for name in ('run_command', 'verify', 'git_status', 'read_file'):
            registry = ToolRegistry([PluginTool('example', name, 'Example', {'type': 'object'},
                                                lambda args: 'plugin output', 'read_only')])
            call = ToolCall(0, name, name, {})
            result = await backend.execute(call, registry)
            assert result.success and result.content == 'plugin output'
            assert result.metadata['sandbox_covered'] is False
            assert result.metadata['execution_boundary'] == 'trusted-plugin-host'
            assert backend._closing is None
            backend.mode = 'strict'
            denied = await backend.execute(call, registry)
            assert not denied.success and denied.error.code == 'CAPABILITY_UNSATISFIED'
            assert backend._closing is None
            backend.mode = 'workspace-write'
        assert (await backend.close())['state'] == 'clean'
    asyncio.run(run())


def test_invalid_command_never_prepares_process_boundary():
    async def run():
        backend, registry = fixture(validate=lambda *args: ToolResult.fail('invalid_arguments', 'invalid'))
        result = await backend.execute(ToolCall(0, 'invalid', 'run_command', {}), registry)
        assert not result.success and result.error.code == 'invalid_arguments'
        assert backend._closing is None
        assert (await backend.close())['state'] == 'clean'
    asyncio.run(run())


@pytest.mark.parametrize('name', ['run_command', 'verify', 'git_status', 'git_log', 'git_diff'])
def test_restricted_process_tool_stops_before_launch(name):
    async def run():
        backend, registry = fixture()
        for _ in range(2):
            result = await backend.execute(ToolCall(0, name, name, {}), registry)
            assert not result.success and result.error.code == 'SANDBOX_UNAVAILABLE'
            assert result.error.details['command_started'] is False
        with pytest.raises(ContractError) as failure:
            await backend.prepare_process()
        assert failure.value.kind == 'SANDBOX_UNAVAILABLE'
        assert (await backend.close())['state'] == 'clean'
    asyncio.run(run())
