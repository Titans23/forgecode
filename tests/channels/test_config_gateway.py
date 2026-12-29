'''Channel configuration, routing, deduplication, and approval tests.'''

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from forge.channels.base import ChannelAdapter
from forge.channels.config import ChannelConfig, load_channel_settings
from forge.channels.gateway import (
    ApprovalBroker,
    ChannelGateway,
    DurableEventDeduplicator,
)
from forge.channels.models import ApprovalAction, InboundMessage, OutboundMessage
from forge.permissions.policy import PermissionRequest
from forge.runtime.state import (
    ModelCallCompleted,
    ModelCallStarted,
    ModelTextDelta,
    TokenUsage,
    ToolCall,
    ToolExecutionCompleted,
    ToolExecutionStarted,
    TurnCompleted,
    TurnResult,
)
from forge.tools.base import ToolResult


class FakeAdapter(ChannelAdapter):
    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []
        self.approvals: list[dict[str, object]] = []

    async def start(self, on_message, on_approval) -> None:
        self.on_message = on_message
        self.on_approval = on_approval

    async def stop(self) -> None:
        return None

    async def send(self, message: OutboundMessage) -> None:
        self.sent.append(message)

    async def request_approval(self, **kwargs) -> None:
        self.approvals.append(kwargs)


class FakePermissionManager:
    approval_handler = None


class FakeRuntime:
    def __init__(self) -> None:
        self.permission_manager = FakePermissionManager()
        self.prompts: list[str] = []
        self.events: list[object] = []

    async def session_start(self, *, source: str) -> None:
        self.source = source

    async def stream(self, prompt: str):
        self.prompts.append(prompt)
        tool_call = ToolCall(
            0,
            'call-1',
            'read_file',
            {'path': 'README.md', 'api_key': 'secret-value'},
        )
        yield ModelCallStarted(iteration=1)
        yield ToolExecutionStarted(tool_call)
        yield ToolExecutionCompleted(
            tool_call,
            ToolResult.ok('read', content='README contents'),
        )
        yield ModelCallCompleted(iteration=1)
        yield ModelTextDelta(text='ok')
        yield TurnCompleted(
            result=TurnResult(
                text='done',
                usage=TokenUsage(input_tokens=1, output_tokens=1),
            )
        )

    def record_session_event(self, event) -> None:
        self.events.append(event)

    async def runtime_close(self, *, reason: str) -> None:
        self.closed = reason


def message(*, message_id: str = 'm1', mentioned: bool = True) -> InboundMessage:
    return InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id=message_id,
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='group',
        text='hello',
        mentioned_bot=mentioned,
    )


def test_topics_are_isolated_in_private_and_group_chats() -> None:
    private_root = InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id='m1',
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='p2p',
        text='root',
    )
    private_topic = InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id='m2',
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='p2p',
        thread_id='topic-1',
        text='topic',
    )
    private_topic_reply = InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id='m3',
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='p2p',
        thread_id='topic-1',
        text='follow-up',
    )
    private_other_topic = InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id='m4',
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='p2p',
        thread_id='topic-2',
        text='other topic',
    )
    group_topic = InboundMessage(
        platform='wecom',
        tenant_id='tenant',
        message_id='m5',
        sender_id='user-1',
        chat_id='chat-1',
        chat_type='group',
        thread_id='topic-1',
        text='group topic',
    )

    assert private_root.session_key != private_topic.session_key
    assert private_topic.session_key == private_topic_reply.session_key
    assert private_topic.session_key != private_other_topic.session_key
    assert private_topic.session_key != group_topic.session_key


def test_channel_configuration_merges_and_uses_environment_names(
    tmp_path: Path,
    monkeypatch,
) -> None:
    user = tmp_path / 'user.json'
    project_dir = tmp_path / '.forge'
    project_dir.mkdir()
    user.write_text(
        json.dumps({'channels': {'main': {'platform': 'qq'}}}),
        encoding='utf-8',
    )
    (project_dir / 'channels.json').write_text(
        json.dumps(
            {
                'channels': {
                    'main': {
                        'platform': 'wecom',
                        'tenantId': 'tenant',
                        'appIdEnv': 'TEST_CHANNEL_ID',
                        'appSecretEnv': 'TEST_CHANNEL_SECRET',
                        'allowedUsers': ['user-1'],
                    }
                }
            }
        ),
        encoding='utf-8',
    )
    monkeypatch.setenv('TEST_CHANNEL_ID', 'id')
    monkeypatch.setenv('TEST_CHANNEL_SECRET', 'secret')

    config = load_channel_settings(tmp_path, user_path=user).channels['main']

    assert config.platform == 'wecom'
    assert config.credential_status() == (True, ())


def test_channel_credentials_load_from_project_dotenv(tmp_path: Path) -> None:
    dotenv_path = tmp_path / '.env'
    dotenv_path.write_text(
        'TEST_CHANNEL_DOTENV_ID=dotenv-app\n'
        'TEST_CHANNEL_DOTENV_SECRET=dotenv-secret\n',
        encoding='utf-8',
    )
    previous = {
        name: os.environ.get(name)
        for name in ('TEST_CHANNEL_DOTENV_ID', 'TEST_CHANNEL_DOTENV_SECRET')
    }
    os.environ.pop('TEST_CHANNEL_DOTENV_ID', None)
    os.environ.pop('TEST_CHANNEL_DOTENV_SECRET', None)
    try:
        config_path = tmp_path / '.forge'
        config_path.mkdir()
        (config_path / 'channels.json').write_text(
            json.dumps(
                {
                    'channels': {
                        'dotenv': {
                            'platform': 'wecom',
                            'appIdEnv': 'TEST_CHANNEL_DOTENV_ID',
                            'appSecretEnv': 'TEST_CHANNEL_DOTENV_SECRET',
                            'allowedUsers': ['user-1'],
                        }
                    }
                }
            ),
            encoding='utf-8',
        )

        config = load_channel_settings(tmp_path).channels['dotenv']

        assert config.credential_status() == (True, ())
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_allowlist_and_group_mention_are_enforced() -> None:
    config = ChannelConfig(
        platform='wecom',
        tenantId='tenant',
        allowedUsers=('user-1',),
        allowedChats=('chat-1',),
    )

    assert config.accepts(message())
    assert not config.accepts(message(mentioned=False))


def test_enabled_channel_rejects_an_empty_allowlist() -> None:
    with pytest.raises(ValueError, match='allowedUsers or allowedChats'):
        ChannelConfig(platform='wecom', tenantId='tenant')


def test_gateway_deduplicates_and_reuses_one_runtime(tmp_path: Path) -> None:
    async def run() -> None:
        adapter = FakeAdapter()
        runtime = FakeRuntime()
        progress: list[str] = []
        calls = 0

        def factory(identifier):
            nonlocal calls
            calls += 1
            return runtime, SimpleNamespace(session_id='session-1'), None

        gateway = ChannelGateway(
            adapter=adapter,
            config=ChannelConfig(
                platform='wecom',
                tenantId='tenant',
                allowedUsers=('user-1',),
            ),
            runtime_factory=factory,
            state_directory=tmp_path,
            progress=progress.append,
        )
        await gateway.handle_message(message(message_id='same'))
        await gateway.handle_message(message(message_id='same'))
        await gateway.handle_message(message(message_id='new'))

        assert calls == 1
        assert runtime.prompts == ['hello', 'hello']
        assert [item.text for item in adapter.sent] == ['done', 'done']
        assert any(line.startswith('[Channel] received') for line in progress)
        assert any(line.startswith('[Session] created') for line in progress)
        assert '[Model] call started iteration=1' in progress
        logs = '\n'.join(progress)
        assert 'text=hello' in logs
        assert '[Tool] started name=read_file id=call-1' in logs
        assert 'arguments={"path": "README.md", "api_key": "***"}' in logs
        assert 'summary=read content=README contents' in logs
        assert '[Model] call completed iteration=1' in logs
        assert '[Turn] completed status=completed model_calls=1 tokens=2' in logs
        assert 'secret-value' not in logs
        assert any('ignored duplicate' in line for line in progress)
        assert any('text=done' in line for line in progress)
        await gateway.close()
        assert progress[-1] == '[Gateway] stopped'

    asyncio.run(run())


def test_gateway_deduplication_survives_restart(tmp_path: Path) -> None:
    async def run() -> None:
        adapter = FakeAdapter()
        runtimes: list[FakeRuntime] = []

        def factory(identifier):
            runtime = FakeRuntime()
            runtimes.append(runtime)
            return runtime, SimpleNamespace(session_id='session-1'), None

        config = ChannelConfig(
            platform='wecom',
            tenantId='tenant',
            allowedUsers=('user-1',),
        )
        first = ChannelGateway(
            adapter=adapter,
            config=config,
            runtime_factory=factory,
            state_directory=tmp_path,
        )
        await first.handle_message(message(message_id='persistent'))
        await first.close()
        second = ChannelGateway(
            adapter=adapter,
            config=config,
            runtime_factory=factory,
            state_directory=tmp_path,
        )
        await second.handle_message(message(message_id='persistent'))

        assert len(runtimes) == 1

    asyncio.run(run())


def test_dedup_compaction_retains_the_most_recent_events(tmp_path: Path) -> None:
    path = tmp_path / 'events.log'
    dedup = DurableEventDeduplicator(path, maximum_entries=2)

    assert dedup.reserve(message(message_id='old'))
    assert dedup.reserve(message(message_id='recent-1'))
    assert dedup.reserve(message(message_id='recent-2'))
    restarted = DurableEventDeduplicator(path, maximum_entries=2)

    assert not restarted.reserve(message(message_id='recent-1'))
    assert not restarted.reserve(message(message_id='recent-2'))
    assert restarted.reserve(message(message_id='old'))


def test_approval_is_single_user_exact_hash_and_single_use() -> None:
    async def run() -> None:
        broker = ApprovalBroker()
        adapter = FakeAdapter()
        request = PermissionRequest(
            'send',
            'mcp.write',
            'high',
            ('chat-1',),
            preview='hello',
            arguments_hash='a' * 64,
        )
        task = asyncio.create_task(
            broker.request(adapter, message(), request, timeout_seconds=1)
        )
        await asyncio.sleep(0)
        approval = adapter.approvals[0]
        approval_id = str(approval['approval_id'])

        assert not await broker.resolve(
            ApprovalAction(approval_id, 'other-user', 'approve', 'a' * 64)
        )
        assert not await broker.resolve(
            ApprovalAction(approval_id, 'user-1', 'approve', 'b' * 64)
        )
        assert await broker.resolve(
            ApprovalAction(approval_id, 'user-1', 'approve', 'a' * 64)
        )
        assert (await task).choice == 'allow_once'
        assert not await broker.resolve(
            ApprovalAction(approval_id, 'user-1', 'approve', 'a' * 64)
        )

    asyncio.run(run())


def test_approval_times_out_without_execution() -> None:
    async def run() -> None:
        broker = ApprovalBroker()
        response = await broker.request(
            FakeAdapter(),
            message(),
            PermissionRequest(
                'send',
                'mcp.write',
                'high',
                arguments_hash='a' * 64,
            ),
            timeout_seconds=0.01,
        )

        assert response.choice == 'deny'
        assert response.reason == 'Chat approval timed out.'

    asyncio.run(run())
