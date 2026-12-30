from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.command import CommandCatalogStore
from astrbot.core.message.components import Mention, MentionAll, MFace, Plain, Reply
from astrbot.core.message.mention_render import render_mention_body
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.runtime_catalogs import RuntimeCatalogs

pytestmark = pytest.mark.platform


class _FakeEvent(dict):
    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _FakeCQHttp:
    def __init__(self, *args, **kwargs) -> None:
        self.request_handler = None
        self.notice_handler = None
        self.group_handler = None
        self.private_handler = None
        self.websocket_connection_handler = None

    def on_request(self):
        def decorator(func):
            self.request_handler = func
            return func

        return decorator

    def on_notice(self):
        def decorator(func):
            self.notice_handler = func
            return func

        return decorator

    def on_message(self, message_type):
        def decorator(func):
            if message_type == "group":
                self.group_handler = func
            elif message_type == "private":
                self.private_handler = func
            return func

        return decorator

    def on_websocket_connection(self, func):
        self.websocket_connection_handler = func
        return func


@pytest.mark.asyncio
async def test_aiocqhttp_group_at_conversion_skips_member_lookup(
    monkeypatch,
):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = AsyncMock()
    adapter.bot.call_action = AsyncMock()

    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "group_name": "test-group",
            "self_id": 123456,
            "message_id": 778,
            "message": [
                {"type": "at", "data": {"qq": "123456"}},
                {"type": "text", "data": {"text": " /sid "}},
                {"type": "at", "data": {"qq": "999999"}},
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    assert abm.message_str.strip() == "/sid @999999"
    assert [
        component.target for component in abm.message if hasattr(component, "target")
    ] == [
        "123456",
        "999999",
    ]
    adapter.bot.call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_aiocqhttp_group_bot_mention_preserves_text_separator(monkeypatch):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = AsyncMock()
    adapter.bot.call_action = AsyncMock()
    raw_event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 779,
            "message": [
                {"type": "at", "data": {"qq": "123456"}},
                {"type": "text", "data": {"text": " hello"}},
            ],
            "sender": {"user_id": 111222, "nickname": "tester"},
        }
    )

    abm = await adapter._convert_handle_message_event(raw_event)

    assert abm.message_str == "hello"
    assert abm.message == [Mention(target="123456", name=""), Plain(" hello")]
    event = AiocqhttpMessageEvent(
        abm.message_str,
        abm,
        PlatformMetadata(name="aiocqhttp", description="test", id="aiocqhttp-test"),
        abm.session_id,
        adapter.bot,
    )
    assert render_mention_body(event, []) == ("@123456 hello", "123456")


@pytest.mark.asyncio
async def test_aiocqhttp_group_whitespace_between_mentions_renders_separator(
    monkeypatch,
):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = AsyncMock()
    adapter.bot.call_action = AsyncMock()
    raw_event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 780,
            "message": [
                {"type": "at", "data": {"qq": "123456"}},
                {"type": "text", "data": {"text": " "}},
                {"type": "at", "data": {"qq": "777"}},
                {"type": "text", "data": {"text": " hello"}},
            ],
            "sender": {"user_id": 111222, "nickname": "tester"},
        }
    )

    abm = await adapter._convert_handle_message_event(raw_event)

    assert abm.message_str.strip() == "@777 hello"
    assert abm.message == [
        Mention(target="123456", name=""),
        Plain(" "),
        Mention(target="777", name=""),
        Plain(" hello"),
    ]
    event = AiocqhttpMessageEvent(
        abm.message_str,
        abm,
        PlatformMetadata(name="aiocqhttp", description="test", id="aiocqhttp-test"),
        abm.session_id,
        adapter.bot,
    )
    assert render_mention_body(event, []) == ("@123456 @777 hello", "123456")


@pytest.mark.asyncio
async def test_aiocqhttp_group_handler_background_dispatches_processing(monkeypatch):
    from astrbot.core.platform.sources.aiocqhttp import aiocqhttp_platform_adapter

    monkeypatch.setattr(aiocqhttp_platform_adapter, "_SafeCQHttp", _FakeCQHttp)
    AiocqhttpAdapter = aiocqhttp_platform_adapter.AiocqhttpAdapter

    adapter = AiocqhttpAdapter(
        {
            "id": "aiocqhttp-test",
            "ws_reverse_host": "127.0.0.1",
            "ws_reverse_port": 6199,
        },
        {},
        asyncio.Queue(),
    )

    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def _convert(_event):
        started.set()
        await release.wait()
        return _FakeEvent({"sender": {"user_id": "1"}})

    async def _handle(_abm):
        finished.set()

    adapter.convert_message = _convert  # type: ignore[method-assign]
    adapter.handle_msg = _handle  # type: ignore[method-assign]

    await adapter.bot.group_handler(_FakeEvent({"post_type": "message"}))

    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert finished.is_set() is False
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=1.0)
    if adapter._inbound_tasks:
        await asyncio.gather(*list(adapter._inbound_tasks), return_exceptions=True)


@pytest.mark.asyncio
async def test_aiocqhttp_file_conversion_defers_file_url_lookup(monkeypatch):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = AsyncMock()
    adapter.bot.call_action = AsyncMock(
        return_value={
            "url": "https://files.example.com/demo.zip",
            "file_name": "demo.zip",
        }
    )

    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 779,
            "message": [
                {"type": "file", "data": {"file_id": "file-1", "file": "demo.zip"}},
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    file_seg = abm.message[0]
    assert file_seg.name == "demo.zip"
    assert file_seg.url == ""
    adapter.bot.call_action.assert_not_awaited()

    resolved = await file_seg.get_file(allow_return_url=True)

    assert resolved == "https://files.example.com/demo.zip"
    assert file_seg.url == "https://files.example.com/demo.zip"
    adapter.bot.call_action.assert_awaited_once_with(
        "get_group_file_url",
        file_id="file-1",
        group_id=654321,
        self_id=123456,
    )


@pytest.mark.asyncio
async def test_aiocqhttp_reply_conversion_skips_eager_get_msg(monkeypatch):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = AsyncMock()
    adapter.bot.call_action = AsyncMock()

    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 778,
            "message": [
                {"type": "reply", "data": {"id": "9001"}},
                {"type": "text", "data": {"text": " hello"}},
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    assert isinstance(abm.message[0], Reply)
    assert abm.message[0].id == "9001"
    assert abm.message[0].sender_id == 0
    assert not abm.message[0].chain
    adapter.bot.call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_aiocqhttp_reply_only_wake_resolves_sender_lazily(monkeypatch):
    from astrbot.core.platform.sources.aiocqhttp import aiocqhttp_platform_adapter

    monkeypatch.setattr(aiocqhttp_platform_adapter, "_SafeCQHttp", _FakeCQHttp)
    AiocqhttpAdapter = aiocqhttp_platform_adapter.AiocqhttpAdapter

    adapter = AiocqhttpAdapter(
        {
            "id": "aiocqhttp-test",
            "ws_reverse_host": "127.0.0.1",
            "ws_reverse_port": 6199,
        },
        {},
        asyncio.Queue(),
    )
    adapter.bot.call_action = AsyncMock(
        return_value={
            "status": "ok",
            "retcode": 0,
            "data": {
                "sender": {"user_id": "123456"},
            },
        }
    )

    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "123456"
    message.group_id = "654321"
    message.session_id = "654321"
    message.message_id = "778"
    message.sender = MessageMember("111222", "tester")
    message.message = [Reply(id="9001"), Plain("hello")]
    message.message_str = "hello"
    event = adapter.create_event(message)

    stage = WakingCheckStage()
    catalogs = RuntimeCatalogs()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config={
                "platform_settings": {
                    "no_permission_reply": True,
                    "ignore_bot_self_message": False,
                    "ignore_at_all": False,
                    "unique_session": False,
                },
                "command_prefixes": ["/"],
                "llm_access": {
                    "prefixes": ["/"],
                    "private": "prefix",
                    "group": "prefix",
                    "reply_to_bot": True,
                },
                "plugin_set": ["*"],
            },
            astrbot_config_id="default",
            plugin_catalog=SimpleNamespace(
                get_command_catalog=lambda *_args: CommandCatalogStore(),
            ),
            preferences=SimpleNamespace(get_async=AsyncMock(return_value={})),
            handlers=catalogs.handlers,
            plugins=catalogs.plugins,
        )
    )

    await stage.process(event)

    assert event.is_wake is True
    assert event.get_extra("should_run_llm") is True
    assert event.get_messages()[0].sender_id == "123456"
    adapter.bot.call_action.assert_awaited_once_with("get_msg", message_id="9001")


def _aiocqhttp_create_adapter():
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.metadata = SimpleNamespace(id="aiocqhttp-test", name="aiocqhttp")
    adapter.bot = SimpleNamespace()
    adapter.forward_message_max_retries = 3
    adapter.forward_message_fallback_enabled = True
    return adapter


def _aiocqhttp_message(
    *,
    message_type: MessageType,
    post_type: str = "message",
    ob_message_type: str = "group",
    role: str | None = "admin",
) -> AstrBotMessage:
    message = AstrBotMessage()
    message.type = message_type
    message.self_id = "123456"
    message.group_id = "654321"
    message.session_id = (
        "654321" if message_type == MessageType.GROUP_MESSAGE else "111222"
    )
    message.message_id = "778"
    message.sender = MessageMember("111222", "tester")
    message.message = [Plain("hello")]
    message.message_str = "hello"
    sender = {"user_id": 111222, "nickname": "tester"}
    if role is not None:
        sender["role"] = role
    message.raw_message = _FakeEvent(
        {
            "post_type": post_type,
            "message_type": ob_message_type,
            "sender": sender,
        }
    )
    return message


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("owner", "owner"),
        ("admin", "admin"),
        ("member", "member"),
        ("guild_master", "unknown"),
    ],
)
def test_aiocqhttp_group_message_maps_sender_role(role, expected):
    event = _aiocqhttp_create_adapter().create_event(
        _aiocqhttp_message(message_type=MessageType.GROUP_MESSAGE, role=role)
    )
    assert event.platform_member_role == expected
    assert event.platform_role_source == "adapter"


def test_aiocqhttp_private_and_notice_do_not_promote_sender_role():
    adapter = _aiocqhttp_create_adapter()
    private = adapter.create_event(
        _aiocqhttp_message(
            message_type=MessageType.FRIEND_MESSAGE,
            ob_message_type="private",
            role="owner",
        )
    )
    notice = adapter.create_event(
        _aiocqhttp_message(
            message_type=MessageType.GROUP_MESSAGE,
            post_type="notice",
            role="admin",
        )
    )
    request = adapter.create_event(
        _aiocqhttp_message(
            message_type=MessageType.GROUP_MESSAGE,
            post_type="request",
            role="owner",
        )
    )
    assert private.platform_member_role == "member"
    assert private.platform_role_source == "none"
    assert notice.platform_member_role == "member"
    assert request.platform_member_role == "member"


@pytest.mark.asyncio
async def test_aiocqhttp_group_admin_role_stays_in_current_session(tmp_path):
    from astrbot.core.auth.service import AuthorizationService
    from astrbot.core.db.sqlite import SQLiteDatabase
    from tests.fixtures.auth import assert_platform_role_stays_in_session

    event = _aiocqhttp_create_adapter().create_event(
        _aiocqhttp_message(message_type=MessageType.GROUP_MESSAGE, role="admin")
    )
    db = SQLiteDatabase(str(tmp_path / "aiocqhttp-auth.db"))
    await db.initialize()
    service = AuthorizationService(db)
    await service.start()
    try:
        await assert_platform_role_stays_in_session(
            service,
            platform_instance="aiocqhttp",
            sender_id="111222",
            platform_role=event.platform_member_role,
            current_umo="aiocqhttp:GroupMessage:654321",
            other_umo="aiocqhttp:GroupMessage:999000",
        )
    finally:
        await service.close()
        await db.close()


@pytest.mark.asyncio
async def test_aiocqhttp_outbound_mention_target_all_is_plain_text():
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )

    everyone = await AiocqhttpMessageEvent._from_segment_to_dict(MentionAll())
    sentinel = await AiocqhttpMessageEvent._from_segment_to_dict(Mention(target="all"))
    user = await AiocqhttpMessageEvent._from_segment_to_dict(Mention(target="10001"))

    assert everyone == {"type": "at", "data": {"qq": "all"}}
    assert sentinel == {"type": "text", "data": {"text": "@all"}}
    assert user == {"type": "at", "data": {"qq": "10001"}}


@pytest.mark.asyncio
async def test_aiocqhttp_mface_conversion_keeps_market_face(monkeypatch):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 780,
            "message": [
                {
                    "type": "mface",
                    "data": {
                        "emoji_package_id": 1,
                        "emoji_id": "eid",
                        "key": "key",
                        "summary": "wow",
                    },
                }
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    assert len(abm.message) == 1
    face = abm.message[0]
    assert isinstance(face, MFace)
    assert face.emoji_package_id == 1
    assert face.emoji_id == "eid"
    assert face.key == "key"
    assert face.summary == "wow"


@pytest.mark.asyncio
async def test_aiocqhttp_mface_conversion_accepts_string_package_id(monkeypatch):
    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 781,
            "message": [
                {
                    "type": "mface",
                    "data": {
                        "emoji_package_id": "1",
                        "emoji_id": "eid",
                        "key": "key",
                        "summary": "wow",
                    },
                },
                {"type": "mface", "data": "bad"},
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    assert len(abm.message) == 1
    face = abm.message[0]
    assert isinstance(face, MFace)
    assert face.emoji_package_id == 1


@pytest.mark.asyncio
async def test_aiocqhttp_inline_keyboard_segments_are_ignored_with_debug_log(
    monkeypatch,
):
    from unittest.mock import MagicMock

    from tests.fixtures.mocks.aiocqhttp import create_mock_aiocqhttp_modules

    mock_aiocqhttp = create_mock_aiocqhttp_modules()
    mock_aiocqhttp.CQHttp = _FakeCQHttp
    monkeypatch.setitem(sys.modules, "aiocqhttp", mock_aiocqhttp)
    monkeypatch.setitem(sys.modules, "aiocqhttp.exceptions", mock_aiocqhttp.exceptions)

    from astrbot.core.platform.sources.aiocqhttp import (
        aiocqhttp_platform_adapter as adapter_module,
    )
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    logger = MagicMock()
    monkeypatch.setattr(adapter_module, "logger", logger)
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    event = _FakeEvent(
        {
            "post_type": "message",
            "message_type": "group",
            "group_id": 654321,
            "self_id": 123456,
            "message_id": 782,
            "message": [
                {"type": "text", "data": {"text": "hello"}},
                {"type": "inline_keyboard", "data": {"keyboard": []}},
                {"type": "inline_keyboard", "data": {"keyboard": [{"text": "Open"}]}},
                {"type": "text", "data": {"text": "world"}},
            ],
            "sender": {
                "user_id": 111222,
                "nickname": "tester",
                "card": "tester-card",
            },
        }
    )

    abm = await adapter._convert_handle_message_event(event)

    assert abm.message_str == "helloworld"
    assert [
        component.text for component in abm.message if isinstance(component, Plain)
    ] == [
        "hello",
        "world",
    ]
    logger.warning.assert_not_called()
    logger.debug.assert_called_once_with(
        "Ignoring unsupported aiocqhttp message segment type: inline_keyboard, count=2"
    )


@pytest.mark.asyncio
async def test_safe_cqhttp_rejects_http_event_callback(monkeypatch):
    from astrbot.core.platform.sources.aiocqhttp import (
        aiocqhttp_platform_adapter as adapter_mod,
    )

    response = await adapter_mod._SafeCQHttp._handle_http_event(SimpleNamespace())
    assert response.status_code == 405
    assert response.headers.get("Allow") == ""


@pytest.mark.asyncio
async def test_aiocqhttp_warns_for_empty_token_on_non_loopback_host(monkeypatch):
    from astrbot.core.platform.sources.aiocqhttp import (
        aiocqhttp_platform_adapter as adapter_mod,
    )
    from tests.fixtures.helpers import NoopAwaitable

    monkeypatch.setattr(adapter_mod, "_SafeCQHttp", _FakeCQHttp)
    logger = MagicMock()
    monkeypatch.setattr(adapter_mod, "logger", logger)

    exposed = adapter_mod.AiocqhttpAdapter(
        {
            "id": "aiocqhttp-test",
            "ws_reverse_host": "0.0.0.0",
            "ws_reverse_port": 6199,
        },
        {},
        asyncio.Queue(),
    )
    exposed.bot.run_task = MagicMock(return_value=NoopAwaitable())
    await exposed.run()
    logger.warning.assert_called_once()
    assert "ws_reverse_token is empty" in logger.warning.call_args.args[0]

    logger.reset_mock()
    loopback = adapter_mod.AiocqhttpAdapter(
        {
            "id": "aiocqhttp-loopback",
            "ws_reverse_host": "127.0.0.1",
            "ws_reverse_port": 6199,
        },
        {},
        asyncio.Queue(),
    )
    loopback.bot.run_task = MagicMock(return_value=NoopAwaitable())
    await loopback.run()
    logger.warning.assert_not_called()


def test_wsr_reconnect_old_disconnect_does_not_evict_new_api_client(monkeypatch):
    from astrbot.core.platform.sources.aiocqhttp import (
        aiocqhttp_platform_adapter as adapter_mod,
    )

    bot = adapter_mod.AiocqhttpAdapter(
        {"id": "t", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 6199},
        {},
        asyncio.Queue(),
    ).bot
    old_ws, new_ws = object(), object()
    bot._wsr_api_clients["123"] = new_ws
    for ws, expected in ((old_ws, new_ws), (new_ws, None)):
        monkeypatch.setattr(
            adapter_mod,
            "websocket",
            SimpleNamespace(
                _get_current_object=lambda w=ws: w, headers={"X-Self-ID": "123"}
            ),
        )
        bot._remove_wsr_api_client()
        assert bot._wsr_api_clients.get("123") is expected
