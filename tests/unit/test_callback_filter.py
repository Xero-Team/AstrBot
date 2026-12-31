from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import astrbot.core.pipeline.waking_check.stage as waking
from astrbot.core.command import CommandCatalogStore
from astrbot.core.config import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.filter.callback import CallbackFilter
from astrbot.core.star.filter.telegram_callback import TelegramCallbackFilter
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata


class _CallbackEvent(AstrMessageEvent):
    def __init__(self, *, data: str, platform: str = "discord") -> None:
        message = AstrBotMessage()
        message.type = MessageType.FRIEND_MESSAGE
        message.session_id = "session"
        message.message_id = "msg"
        message.self_id = "bot"
        message.sender = MessageMember(user_id="user", nickname="User")
        message.message = []
        message.message_str = ""
        super().__init__(
            message_str="",
            message_obj=message,
            platform_meta=PlatformMetadata(name=platform, description="test", id="p"),
            session_id="session",
        )
        self._callback_data = data

    async def send(self, message):
        _ = message

    def is_callback_event(self) -> bool:
        return True

    def get_callback_data(self) -> str | None:
        return self._callback_data


class _PlainEvent(AstrMessageEvent):
    async def send(self, message):
        _ = message


def _plain_event() -> _PlainEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "session"
    message.message_id = "msg"
    message.self_id = "bot"
    message.sender = MessageMember(user_id="user", nickname="User")
    message.message = []
    message.message_str = "hello"
    return _PlainEvent(
        message_str="hello",
        message_obj=message,
        platform_meta=PlatformMetadata(name="discord", description="test", id="p"),
        session_id="session",
    )


def test_base_event_has_no_callback_identity():
    event = _plain_event()
    assert event.is_callback_event() is False
    assert event.get_callback_data() is None


def test_callback_filter_matches_any_or_exact_payload():
    cfg = AstrBotConfig()
    event = _CallbackEvent(data="confirm")
    assert CallbackFilter().filter(event, cfg) is True
    assert CallbackFilter("confirm").filter(event, cfg) is True
    assert CallbackFilter("cancel").filter(event, cfg) is False
    assert CallbackFilter().filter(_plain_event(), cfg) is False
    assert TelegramCallbackFilter().filter(event, cfg) is False


@pytest.mark.asyncio
async def test_waking_check_generalizes_callback_wake():
    stage = waking.WakingCheckStage()
    catalogs = RuntimeCatalogs()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config={
                "command_prefixes": ["/"],
                "plugin_set": ["*"],
                "llm_access": {
                    "prefixes": ["/"],
                    "private": "prefix",
                    "group": "prefix",
                    "reply_to_bot": False,
                },
                "platform_settings": {"no_permission_reply": True},
            },
            astrbot_config_id="default",
            plugin_catalog=SimpleNamespace(
                get_command_catalog=lambda *_args: CommandCatalogStore(),
            ),
            preferences=SimpleNamespace(
                get_async=AsyncMock(return_value={"session_enabled": True})
            ),
            handlers=catalogs.handlers,
            plugins=catalogs.plugins,
        )
    )
    stage._attach_authorization = AsyncMock()
    stage._resolve_reply_senders = AsyncMock()
    handler = StarHandlerMetadata(
        EventType.AdapterMessageEvent,
        "test.plugin_callback",
        "on_callback",
        "test.plugin",
        lambda *_args: None,
        [CallbackFilter("confirm")],
    )
    stage._collect_activated_handlers = AsyncMock(return_value=([handler], {}, False))
    stage.session_plugins.filter_handlers_by_session = AsyncMock(
        side_effect=lambda _, handlers: handlers
    )
    event = _CallbackEvent(data="confirm")

    await stage.process(event)

    _, kwargs = stage._collect_activated_handlers.await_args
    assert kwargs["required_filter_type"] is CallbackFilter
    assert event.get_extra("should_run_command") is False
    assert event.get_extra("should_run_llm") is False
    assert event.get_extra("route_kind") == "passthrough"
    assert event.get_extra("wake_reasons") == {"callback", "plugin_handler"}
    assert event.is_wake is True
