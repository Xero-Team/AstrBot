"""Expiry semantics for portable button rows across native platform renderers."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.api.message_components import ActionRow, Button
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)
from astrbot.core.platform import button_interaction
from astrbot.core.platform.sources.dingtalk import dingtalk_adapter
from astrbot.core.platform.sources.discord.components import action_rows_to_discord_view
from astrbot.core.platform.sources.kook.kook_event import KookEvent
from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent
from astrbot.core.platform.sources.line.line_event import LineMessageEvent
from astrbot.core.platform.sources.mattermost.client import MattermostClient
from astrbot.core.platform.sources.satori.satori_event import SatoriPlatformEvent
from astrbot.core.platform.sources.slack.slack_event import SlackMessageEvent
from astrbot.core.platform.sources.telegram.tg_event import TelegramPlatformEvent
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.platform.sources.wecom.wecom_event import WecomPlatformEvent
from astrbot.core.platform.sources.wecom.wecom_kf_message import WeChatKFMessage
from astrbot.core.platform.sources.wecom_ai_bot.wecomai_buttons import (
    build_wecom_button_card,
)
from astrbot.core.webchat.emitter import emit_webchat_response
from astrbot.core.webchat.message_parts import message_chain_to_storage_message_parts
from astrbot.core.webchat.queue_manager import WebChatQueueManager

PLATFORMS = [
    "telegram",
    "discord",
    "lark",
    "line",
    "slack",
    "mattermost",
    "kook",
    "satori",
    "satori_static",
    "wecom",
    "wecom_kf",
    "wecom_ai",
    "dingtalk",
    "webchat",
    "webchat_storage",
]


def _wecom_event(kf: bool) -> WecomPlatformEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "100001"
    message.session_id = "alice"
    message.message_id = "message-1"
    message.sender = MessageMember("alice", "Alice")
    message.message = []
    message.raw_message = {}
    client = (
        SimpleNamespace(kf_message=MagicMock(spec=WeChatKFMessage))
        if kf
        else SimpleNamespace(message=MagicMock())
    )
    return WecomPlatformEvent(
        "", message, PlatformMetadata("wecom", "WeCom", "test"), "alice", client
    )


async def _render_token(
    platform: str,
    row: ActionRow,
    chain: MessageChain,
    monkeypatch,
    tmp_path,
) -> str:
    if platform == "telegram":
        return (
            TelegramPlatformEvent._build_inline_keyboard([row])
            .inline_keyboard[0][0]
            .callback_data
        )
    if platform == "discord":
        return action_rows_to_discord_view([row]).children[0].custom_id
    if platform == "lark":
        card = LarkMessageEvent._build_button_card([row])
        return card["body"]["elements"][0]["columns"][0]["elements"][0]["behaviors"][0][
            "value"
        ]["astrbot_callback"]
    if platform == "line":
        message = await LineMessageEvent._component_to_message_object(row)
        return message["template"]["actions"][0]["data"]
    if platform == "slack":
        block = await SlackMessageEvent._from_segment_to_slack_block(row, AsyncMock())
        return block["elements"][0]["value"]
    if platform == "mattermost":
        client = MattermostClient(
            "https://chat.example.com",
            "token",
            action_callback_url="https://bot.example.com/callback",
        )
        attachment = client._build_action_row_attachment(row, 0, "channel-1")
        return attachment["actions"][0]["integration"]["context"]["astrbot_callback"]
    if platform == "kook":
        event = object.__new__(KookEvent)
        result = await event._wrap_message(0, row)
        return json.loads(result.text)[0]["modules"][0]["elements"][0]["value"]
    if platform in {"satori", "satori_static"}:
        if platform == "satori":
            event = object.__new__(SatoriPlatformEvent)
            markup = await event._convert_component_to_satori(row)
        else:
            markup = await SatoriPlatformEvent._convert_component_to_satori_static(row)
        return markup.split('id="', 1)[1].split('"', 1)[0]
    if platform in {"wecom", "wecom_kf"}:
        event = _wecom_event(kf=platform == "wecom_kf")
        await event.send(chain)
        client = event._client
        if platform == "wecom":
            msg = client.message.send.call_args.kwargs["msg"]
            return msg["template_card"]["button_list"][0]["key"]
        menu = client.kf_message.send_msgmenu.call_args.args[3]
        return menu[0]["click"]["id"]
    if platform == "wecom_ai":
        return build_wecom_button_card([row])["button_list"][0]["key"]
    if platform == "dingtalk":
        session = MagicMock()
        session.__aenter__.return_value = session
        session.post.return_value.__aenter__.return_value = SimpleNamespace(status=200)
        monkeypatch.setattr(
            dingtalk_adapter.aiohttp, "ClientSession", lambda **_kwargs: session
        )
        adapter = object.__new__(dingtalk_adapter.DingtalkPlatformAdapter)
        adapter.get_access_token = AsyncMock(return_value="token")
        assert await adapter._send_button_card(
            "group", "conversation", "robot", "Choose", [row]
        )
        card = session.post.call_args.kwargs["json"]["cardData"]["cardParamMap"]
        return json.loads(card["sys_full_json_obj"])["msgButtons"][0]["id"]
    if platform == "webchat":
        queue_manager = WebChatQueueManager()
        queue = queue_manager.get_or_create_back_queue("message-1")
        await emit_webchat_response(
            queue_manager, "message-1", chain, attachments_dir=tmp_path
        )
        payload = await queue.get()
        return payload["data"]["buttons"][0]["action"]["callback_data"]
    if platform == "webchat_storage":
        parts = await message_chain_to_storage_message_parts(
            chain,
            insert_attachment=AsyncMock(),
            attachments_dir=tmp_path,
        )
        return parts[0]["buttons"][0]["action"]["callback_data"]
    if platform == "webchat_event":
        queue_manager = WebChatQueueManager()
        queue = queue_manager.get_or_create_back_queue("message-event")
        message = AstrBotMessage()
        message.type = MessageType.FRIEND_MESSAGE
        message.self_id = "webchat"
        message.session_id = "session-1"
        message.message_id = "message-event"
        message.sender = MessageMember("alice", "Alice")
        message.message = []
        message.message_str = "choose"
        event = WebChatMessageEvent(
            "choose",
            message,
            PlatformMetadata(name="webchat", description="webchat", id="webchat"),
            "webchat!alice!session-1",
            queue_manager,
            tmp_path,
        )
        await event.send(chain)
        payload = await queue.get()
        return payload["data"]["buttons"][0]["action"]["callback_data"]
    raise AssertionError(f"Unknown platform under test: {platform}")


@pytest.mark.asyncio
@pytest.mark.parametrize("action_timeout", [None, 60])
@pytest.mark.parametrize("platform", PLATFORMS)
async def test_platform_callback_honors_row_deadline(
    platform, action_timeout, monkeypatch, tmp_path
):
    clock = [100.0]
    monkeypatch.setattr(button_interaction.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        button_interaction,
        "_button_callback_registry",
        button_interaction._ButtonCallbackRegistry(),
    )
    row = ActionRow(
        buttons=[
            Button(
                id="approve",
                label="Approve",
                action=Button.CallbackAction(data={"item": 42}),
            )
        ],
        action_timeout=action_timeout,
    )
    chain = MessageChain([row])

    token = await _render_token(platform, row, chain, monkeypatch, tmp_path)

    assert button_interaction.decode_button_callback(token) == ("approve", {"item": 42})
    clock[0] = 160.0
    if action_timeout is None:
        assert button_interaction.decode_button_callback(token) == (
            "approve",
            {"item": 42},
        )
    else:
        with pytest.raises(button_interaction.ButtonActionExpiredError):
            button_interaction.decode_button_callback(token)
