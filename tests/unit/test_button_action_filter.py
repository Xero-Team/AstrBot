from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.api.event import filter
from astrbot.core.command import CommandCatalogStore
from astrbot.core.message.components import ButtonInteraction
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform import button_interaction
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.filter.button_action import ButtonActionFilter


class CollectingEvent(AstrMessageEvent):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


def make_button_event(interaction: ButtonInteraction) -> CollectingEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.group_id = ""
    message.session_id = "user-1"
    message.message_id = "message-1"
    message.self_id = "bot"
    message.sender = MessageMember(user_id="user-1", nickname="User")
    message.message = [interaction]
    message.message_str = interaction.action_id
    return CollectingEvent(
        message_str=interaction.action_id,
        message_obj=message,
        platform_meta=PlatformMetadata(
            name="telegram", description="test", id="telegram"
        ),
        session_id="user-1",
    )


async def make_stage(handlers=()) -> WakingCheckStage:
    config = {
        "command_prefixes": ["/"],
        "plugin_set": ["*"],
        "platform_settings": {
            "no_permission_reply": True,
            "ignore_bot_self_message": False,
            "ignore_at_all": False,
            "unique_session": False,
        },
        "llm_access": {
            "prefixes": ["/"],
            "private": "prefix",
            "group": "prefix",
            "reply_to_bot": False,
        },
    }
    stage = WakingCheckStage()
    catalogs = RuntimeCatalogs()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=config,
            astrbot_config_id="default",
            plugin_catalog=SimpleNamespace(
                get_command_catalog=lambda *_args: CommandCatalogStore(),
            ),
            preferences=SimpleNamespace(
                get_async=AsyncMock(return_value={"session_enabled": True})
            ),
            handlers=SimpleNamespace(
                get_handlers_by_event_type=lambda *_args, **_kwargs: list(handlers),
            ),
            plugins=catalogs.plugins,
        )
    )
    stage.session_plugins.filter_handlers_by_session = AsyncMock(
        side_effect=lambda _, value: value
    )
    return stage


def test_button_action_filter_matches_action():
    interaction = ButtonInteraction(
        action_id="approve",
        interaction_id="interaction-1",
    )

    class Event:
        def get_button_interaction(self):
            return interaction

    event = Event()
    assert ButtonActionFilter().filter(event, {})
    assert ButtonActionFilter("approve").filter(event, {})
    assert not ButtonActionFilter("reject").filter(event, {})


def test_public_button_action_decorator_registers_filter():
    assert callable(filter.button_action("approve"))


@pytest.mark.asyncio
async def test_expired_button_notifies_before_any_plugin_filter(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(button_interaction.time, "time", lambda: clock[0])
    registry = button_interaction._ButtonCallbackRegistry()
    monkeypatch.setattr(button_interaction, "_button_callback_registry", registry)
    token = button_interaction.encode_button_callback("approve", expires_at=160)
    interaction = ButtonInteraction(
        action_id="approve", interaction_id="click-1", callback_data=token
    )
    stage = WakingCheckStage()
    stage.ignore_bot_self_message = False
    handlers = MagicMock()
    stage.ctx = SimpleNamespace(
        astrbot_config_id="default",
        astrbot_config={"platform_settings": {}},
        handlers=handlers,
        execution_context=None,
    )
    clock[0] = 160.0

    for _ in range(2):
        event = make_button_event(interaction)
        await stage.process(event)
        assert event.is_stopped()
        assert event.sent[0].chain[0].text == (
            "按钮已过期，请重新发起操作。 / This button has expired. Please start again."
        )
    handlers.get_handlers_by_event_type.assert_not_called()


@pytest.mark.asyncio
async def test_button_click_only_activates_button_handlers(monkeypatch):
    registry = button_interaction._ButtonCallbackRegistry()
    monkeypatch.setattr(button_interaction, "_button_callback_registry", registry)
    token = button_interaction.encode_button_callback("approve")
    ordinary_filter = MagicMock()
    ordinary_filter.filter.return_value = True
    ordinary_handler = SimpleNamespace(
        event_filters=[ordinary_filter],
        handler_module_path="test.ordinary",
        handler_full_name="test.ordinary.handler",
        handler_name="ordinary",
        handler=MagicMock(),
    )
    button_handler = SimpleNamespace(
        event_filters=[ButtonActionFilter("approve")],
        handler_module_path="test.button",
        handler_full_name="test.button.handler",
        handler_name="button",
        handler=MagicMock(),
    )
    stage = await make_stage([ordinary_handler, button_handler])
    interaction = ButtonInteraction(
        action_id="approve",
        interaction_id="interaction-1",
        callback_data=token,
    )
    event = make_button_event(interaction)

    await stage.process(event)

    ordinary_filter.filter.assert_not_called()
    assert event.get_extra("activated_handlers") == [button_handler]
    assert event.get_extra("should_run_llm") is False
    assert event.get_extra("route_kind") == "passthrough"
    assert event.is_wake is True
    assert "button_action" in event.get_extra("wake_reasons")


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_data", [None, "approve", "astrbot:" + "0" * 32])
async def test_button_interaction_without_valid_callback_token_is_rejected(
    monkeypatch, callback_data
):
    button_handler = SimpleNamespace(
        event_filters=[ButtonActionFilter("approve")],
        handler_module_path="test.button",
        handler_full_name="test.button.handler",
        handler_name="button",
        handler=MagicMock(),
    )
    stage = await make_stage([button_handler])
    interaction = ButtonInteraction(
        action_id="approve",
        interaction_id="interaction-1",
        callback_data=callback_data,
    )
    event = make_button_event(interaction)

    await stage.process(event)

    assert event.is_stopped()
    assert event.get_extra("activated_handlers") is None
    assert event.is_wake is False
