import asyncio
import base64
import inspect
import json
import re
import time
from functools import cached_property
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import lark_oapi as lark
from lark_oapi.api.contact.v3 import GetUserRequest
from lark_oapi.api.im.v1 import (
    GetMessageRequest,
    GetMessageResourceRequest,
)
from lark_oapi.api.im.v1.processor import (
    P2ImChatAccessEventBotP2pChatEnteredV1Processor,
    P2ImChatDisbandedV1Processor,
    P2ImChatMemberBotAddedV1Processor,
    P2ImChatMemberBotDeletedV1Processor,
    P2ImChatMemberUserAddedV1Processor,
    P2ImChatMemberUserDeletedV1Processor,
    P2ImChatMemberUserWithdrawnV1Processor,
    P2ImChatUpdatedV1Processor,
    P2ImMessageMessageReadV1Processor,
    P2ImMessageReactionCreatedV1Processor,
    P2ImMessageReactionDeletedV1Processor,
    P2ImMessageRecalledV1Processor,
    P2ImMessageReceiveV1Processor,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTriggerResponse,
)
from lark_oapi.event.callback.processor import P2CardActionTriggerProcessor

import astrbot.core.message.components as Comp
from astrbot import logger
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import MessageSession
from astrbot.core.platform.button_interaction import decode_button_callback
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import MediaResolver
from astrbot.core.utils.session_lock import SessionLockManager
from astrbot.core.utils.task_utils import create_tracked_task
from astrbot.core.utils.webhook_utils import log_webhook_info

from ...register import register_platform_adapter
from .bot_info import request_lark_bot_info
from .lark_event import LarkMessageEvent
from .lark_group_info import (
    get_lark_chat_data,
    get_lark_group,
    invalidate_lark_group_cache,
)
from .provisioning import provision_lark_registration
from .server import LarkWebhookServer

LARK_REPLY_FETCH_TIMEOUT_SECONDS = 0.35
LARK_SLOW_REPLY_FETCH_LOG_THRESHOLD_SECONDS = 0.2
USER_NAME_CACHE_TTL_SECONDS = 1800
USER_NAME_FAILURE_CACHE_TTL_SECONDS = 60
USER_NAME_CACHE_MAX_SIZE = 1000
USER_NAME_LOOKUP_TIMEOUT_SECONDS = 5
LARK_EVENT_CHAT_LOOKUP_TIMEOUT_SECONDS = 3

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MAX_TEMP_STEM_LENGTH = 80
_MAX_TEMP_SUFFIX_LENGTH = 16

_UNSUPPORTED_MESSAGE_PLACEHOLDERS: dict[str, str] = {
    "sticker": "[sticker]",
    "interactive": "[interactive card]",
    "share_chat": "[shared chat]",
    "share_user": "[shared user]",
    "system": "[system message]",
    "merge_forward": "[merged forward]",
}

_P2P_CHAT_ENTERED_EVENT_TYPE = "im.chat.access_event.bot_p2p_chat_entered_v1"

_GROUP_CACHE_INVALIDATING_EVENT_TYPES = frozenset(
    {
        "im.chat.member.user.added_v1",
        "im.chat.member.user.deleted_v1",
        "im.chat.member.user.withdrawn_v1",
        "im.chat.member.bot.added_v1",
        "im.chat.member.bot.deleted_v1",
        "im.chat.updated_v1",
        "im.chat.disbanded_v1",
    }
)

_WEBHOOK_EVENT_PROCESSORS: dict[str, tuple[type[Any], str]] = {
    "im.message.recalled_v1": (
        P2ImMessageRecalledV1Processor,
        "handle_recalled_event",
    ),
    "im.message.reaction.created_v1": (
        P2ImMessageReactionCreatedV1Processor,
        "handle_reaction_created_event",
    ),
    "im.message.reaction.deleted_v1": (
        P2ImMessageReactionDeletedV1Processor,
        "handle_reaction_deleted_event",
    ),
    "im.message.message_read_v1": (
        P2ImMessageMessageReadV1Processor,
        "handle_message_read_event",
    ),
    "im.chat.member.user.added_v1": (
        P2ImChatMemberUserAddedV1Processor,
        "handle_chat_member_user_added_event",
    ),
    "im.chat.member.user.deleted_v1": (
        P2ImChatMemberUserDeletedV1Processor,
        "handle_chat_member_user_deleted_event",
    ),
    "im.chat.member.user.withdrawn_v1": (
        P2ImChatMemberUserWithdrawnV1Processor,
        "handle_chat_member_user_withdrawn_event",
    ),
    "im.chat.member.bot.added_v1": (
        P2ImChatMemberBotAddedV1Processor,
        "handle_chat_member_bot_added_event",
    ),
    "im.chat.member.bot.deleted_v1": (
        P2ImChatMemberBotDeletedV1Processor,
        "handle_chat_member_bot_deleted_event",
    ),
    "im.chat.updated_v1": (
        P2ImChatUpdatedV1Processor,
        "handle_chat_updated_event",
    ),
    "im.chat.disbanded_v1": (
        P2ImChatDisbandedV1Processor,
        "handle_chat_disbanded_event",
    ),
    "im.chat.access_event.bot_p2p_chat_entered_v1": (
        P2ImChatAccessEventBotP2pChatEnteredV1Processor,
        "handle_p2p_chat_entered_event",
    ),
    "card.action.trigger": (
        P2CardActionTriggerProcessor,
        "handle_card_action_event",
    ),
}


def _build_temp_file_name(
    message_type: str,
    file_name: str,
    default_suffix: str,
) -> str:
    """Build a bounded, path-component-safe temporary file name."""

    safe_name = _CONTROL_CHARS.sub("", Path(file_name).name) if file_name else ""
    stem = Path(safe_name).stem[:_MAX_TEMP_STEM_LENGTH]
    suffix = (Path(safe_name).suffix or default_suffix)[:_MAX_TEMP_SUFFIX_LENGTH]
    parts = [part for part in (f"lark_{message_type}", stem, uuid4().hex) if part]
    return "_".join(parts) + suffix


@register_platform_adapter(
    "lark",
    "飞书机器人官方 API 适配器",
    support_streaming_message=True,
    provisioner=provision_lark_registration,
)
class LarkPlatformAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)

        self.appid = platform_config["app_id"]
        self.appsecret = platform_config["app_secret"]
        self.domain = platform_config.get("domain", lark.FEISHU_DOMAIN)
        self.bot_name = "astrbot"
        self.bot_open_id = ""

        # socket or webhook
        self.connection_mode = platform_config.get("lark_connection_mode", "socket")
        # The unified webhook server keeps the platform reachable after ``run``
        # has finished its setup, so wait here until the platform is terminated.
        self._shutdown_event = asyncio.Event()

        # 初始化 WebSocket 长连接相关配置
        async def on_msg_event_recv(event: lark.im.v1.P2ImMessageReceiveV1) -> None:
            await self.convert_msg(event)

        def do_v2_msg_event(event: lark.im.v1.P2ImMessageReceiveV1) -> None:
            create_tracked_task(
                self._background_tasks,
                on_msg_event_recv(event),
                name="lark:message-event",
            )

        self.do_v2_msg_event = do_v2_msg_event
        self.event_handler = self._build_event_handler(do_v2_msg_event)

        self.client = lark.ws.Client(
            app_id=self.appid,
            app_secret=self.appsecret,
            log_level=lark.LogLevel.ERROR,
            domain=self.domain,
            event_handler=self.event_handler,
        )

        self.lark_api = (
            lark.Client.builder()
            .app_id(self.appid)
            .app_secret(self.appsecret)
            .log_level(lark.LogLevel.ERROR)
            .domain(self.domain)
            .build()
        )

        self.webhook_server = None
        if self.connection_mode == "webhook":
            if not (
                platform_config.get("lark_encrypt_key")
                or platform_config.get("lark_verification_token")
            ):
                raise ValueError(
                    "Lark webhook mode requires lark_encrypt_key or "
                    "lark_verification_token"
                )
            self.webhook_server = LarkWebhookServer(platform_config, event_queue)
            self.webhook_server.set_callback(self.handle_webhook_event)

        self.event_id_timestamps: dict[str, float] = {}
        self._user_name_cache: dict[str, tuple[str, float]] = {}

    def _build_event_handler(self, do_v2_msg_event) -> lark.EventDispatcherHandler:
        """Build the socket-mode handler with every supported event subscription."""
        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(do_v2_msg_event)
            .register_p2_im_message_recalled_v1(
                self._schedule_extended_handler(self.handle_recalled_event)
            )
            .register_p2_im_message_reaction_created_v1(
                self._schedule_extended_handler(self.handle_reaction_created_event)
            )
            .register_p2_im_message_reaction_deleted_v1(
                self._schedule_extended_handler(self.handle_reaction_deleted_event)
            )
            .register_p2_im_message_message_read_v1(
                self._schedule_extended_handler(self.handle_message_read_event)
            )
            .register_p2_im_chat_member_user_added_v1(
                self._schedule_extended_handler(
                    self.handle_chat_member_user_added_event
                )
            )
            .register_p2_im_chat_member_user_deleted_v1(
                self._schedule_extended_handler(
                    self.handle_chat_member_user_deleted_event
                )
            )
            .register_p2_im_chat_member_user_withdrawn_v1(
                self._schedule_extended_handler(
                    self.handle_chat_member_user_withdrawn_event
                )
            )
            .register_p2_im_chat_member_bot_added_v1(
                self._schedule_extended_handler(self.handle_chat_member_bot_added_event)
            )
            .register_p2_im_chat_member_bot_deleted_v1(
                self._schedule_extended_handler(
                    self.handle_chat_member_bot_deleted_event
                )
            )
            .register_p2_im_chat_updated_v1(
                self._schedule_extended_handler(self.handle_chat_updated_event)
            )
            .register_p2_im_chat_disbanded_v1(
                self._schedule_extended_handler(self.handle_chat_disbanded_event)
            )
            .register_p2_im_chat_access_event_bot_p2p_chat_entered_v1(
                self._schedule_extended_handler(self.handle_p2p_chat_entered_event)
            )
            .register_p2_card_action_trigger(self.handle_card_action_event)
        )
        return builder.build()

    def _schedule_extended_handler(self, handler):
        """Adapt an async extended-event handler to the SDK's sync callback."""

        def _callback(event: object) -> None:
            create_tracked_task(
                self._background_tasks,
                handler(event),
                name=f"lark:{handler.__name__}",
            )

        return _callback

    @staticmethod
    def _open_id_of(user_id: object | None) -> str:
        if user_id is None:
            return ""
        return str(
            getattr(user_id, "open_id", "") or getattr(user_id, "user_id", "") or ""
        )

    @staticmethod
    def _event_chat_id(data: object) -> str:
        return str(
            getattr(data, "chat_id", "")
            or getattr(getattr(data, "context", None), "open_chat_id", "")
            or ""
        )

    async def _lookup_message_context(self, message_id: str) -> tuple[str, str]:
        """Resolve a message's chat ID and open-id sender for an event payload."""
        if not message_id or self.lark_api.im is None:
            return "", ""
        try:
            request = (
                GetMessageRequest.builder()
                .message_id(message_id)
                .user_id_type("open_id")
                .build()
            )
            response = await asyncio.wait_for(
                self.lark_api.im.v1.message.aget(request),
                timeout=LARK_EVENT_CHAT_LOOKUP_TIMEOUT_SECONDS,
            )
            if response.success() and response.data and response.data.items:
                message = response.data.items[0]
                sender = getattr(message, "sender", None)
                sender_open_id = ""
                if str(getattr(sender, "id_type", "") or "") == "open_id":
                    sender_open_id = str(getattr(sender, "id", "") or "")
                return str(message.chat_id or ""), sender_open_id
            logger.warning(
                "[Lark] Failed to resolve message chat id=%s (%s): %s",
                message_id,
                getattr(response, "code", None),
                getattr(response, "msg", None),
            )
        except Exception as exc:
            logger.warning(
                "[Lark] Failed to resolve message chat id=%s: %s",
                message_id,
                safe_error("", exc),
            )
        return "", ""

    async def _lookup_message_chat_id(self, message_id: str) -> str:
        """Resolve the chat ID for a message referenced by an event payload."""
        chat_id, _ = await self._lookup_message_context(message_id)
        return chat_id

    async def _resolve_extended_chat(
        self,
        event_type: str,
        *,
        chat_id: str = "",
        message_id: str = "",
    ) -> tuple[str, MessageType | None]:
        """Resolve the real chat mode and ID for a non-message event."""
        resolved_chat_id = chat_id
        if not resolved_chat_id and message_id:
            resolved_chat_id = await self._lookup_message_chat_id(message_id)
        if not resolved_chat_id:
            logger.warning(
                "[Lark] 无法解析事件会话，跳过入队 type=%s message=%s",
                event_type,
                message_id,
            )
            return "", None
        if event_type == _P2P_CHAT_ENTERED_EVENT_TYPE:
            return resolved_chat_id, MessageType.FRIEND_MESSAGE
        chat_data = await get_lark_chat_data(self.lark_api, resolved_chat_id)
        chat_mode = str(getattr(chat_data, "chat_mode", "") or "")
        if not chat_mode:
            chat_type = str(getattr(chat_data, "chat_type", "") or "")
            if chat_type in {"private", "public"}:
                chat_mode = "group"
        if chat_mode == "p2p":
            return resolved_chat_id, MessageType.FRIEND_MESSAGE
        # Unknown chat modes are treated as groups rather than misrouting
        # group events into the operator's direct chat.
        return resolved_chat_id, MessageType.GROUP_MESSAGE

    async def _commit_platform_event(
        self,
        event_type: str,
        *,
        chat_id: str = "",
        message_id: str = "",
        operator_id: str = "",
        message_str: str,
        raw_event: object = None,
        extras: dict[str, Any] | None = None,
        message_type: MessageType = MessageType.GROUP_MESSAGE,
    ) -> None:
        abm = AstrBotMessage()
        abm.timestamp = int(time.time())
        abm.self_id = self.bot_open_id or self.bot_name
        # Keep the synthetic event identity separate from any native Lark
        # message ID, which is only metadata for a notification event.
        abm.message_id = uuid4().hex
        abm.raw_message = raw_event
        abm.sender = MessageMember(user_id=operator_id, nickname=operator_id or None)
        abm.message = []
        abm.message_str = message_str
        if message_type == MessageType.GROUP_MESSAGE and chat_id:
            abm.type = MessageType.GROUP_MESSAGE
            abm.group_id = chat_id
            abm.group = Group(group_id=chat_id)
            abm.session_id = chat_id
        else:
            abm.type = MessageType.FRIEND_MESSAGE
            abm.session_id = operator_id or chat_id
            if operator_id and chat_id:
                await self._remember_private_chat_route(operator_id, chat_id)

        event = self.create_event(abm)
        # Non-message subscriptions are delivered through the normal event
        # pipeline, but must stay passthrough notifications: they wake plugin
        # handlers without ever starting a command or LLM turn.
        event.set_extra("platform_notice_event", True)
        event.set_extra("lark_event_type", event_type)
        event.set_extra("lark_proactive_reply", True)
        if chat_id:
            event.set_extra("lark_chat_id", chat_id)
        if message_id:
            event.set_extra("lark_message_id", message_id)
        if operator_id:
            event.set_extra("lark_operator_id", operator_id)
        for key, value in (extras or {}).items():
            event.set_extra(key, value)
        self.commit_event(event)

    @staticmethod
    def _event_payload(event: object) -> object:
        return getattr(event, "event", None)

    def _invalidate_chat_cache(self, event_type: str, chat_id: str) -> None:
        if event_type in _GROUP_CACHE_INVALIDATING_EVENT_TYPES and chat_id:
            invalidate_lark_group_cache(self.lark_api, chat_id)

    async def handle_recalled_event(self, event: object) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        chat_id = self._event_chat_id(data)
        message_id = str(getattr(data, "message_id", "") or "")
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            "im.message.recalled_v1",
            chat_id=chat_id,
            message_id=message_id,
        )
        if message_type is None:
            return
        operator_id = ""
        if message_type == MessageType.FRIEND_MESSAGE:
            _, operator_id = await self._lookup_message_context(message_id)
        logger.info(
            "[Lark] 消息撤回 id=%s chat=%s",
            message_id,
            resolved_chat_id,
        )
        await self._commit_platform_event(
            "im.message.recalled_v1",
            chat_id=resolved_chat_id,
            message_id=message_id,
            operator_id=operator_id,
            message_str="[recalled]",
            raw_event=event,
            message_type=message_type,
            extras={
                "lark_recalled_message_id": message_id,
                "lark_recall_time": getattr(data, "recall_time", None),
                "lark_recall_type": getattr(data, "recall_type", None),
            },
        )

    async def _handle_reaction_event(
        self, event_type: str, event: object, verb: str
    ) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        reaction = getattr(data, "reaction_type", None)
        emoji_type = str(getattr(reaction, "emoji_type", "") or "")
        operator_id = self._open_id_of(getattr(data, "user_id", None))
        message_id = str(getattr(data, "message_id", "") or "")
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            event_type,
            chat_id=self._event_chat_id(data),
            message_id=message_id,
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            event_type,
            chat_id=resolved_chat_id,
            message_id=message_id,
            operator_id=operator_id,
            message_str=f"[reaction {verb}] {emoji_type}".strip(),
            raw_event=event,
            message_type=message_type,
            extras={
                "lark_reaction_type": emoji_type,
                "lark_reaction_operator_type": getattr(data, "operator_type", None),
                "lark_reaction_message_id": message_id,
            },
        )

    async def handle_reaction_created_event(self, event: object) -> None:
        await self._handle_reaction_event(
            "im.message.reaction.created_v1", event, "created"
        )

    async def handle_reaction_deleted_event(self, event: object) -> None:
        await self._handle_reaction_event(
            "im.message.reaction.deleted_v1", event, "deleted"
        )

    async def handle_message_read_event(self, event: object) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        reader = getattr(data, "reader", None)
        operator_id = self._open_id_of(getattr(reader, "reader_id", None)) or str(
            getattr(reader, "user_id", "") or ""
        )
        message_id_list = list(getattr(data, "message_id_list", None) or [])
        message_id = message_id_list[0] if message_id_list else ""
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            "im.message.message_read_v1",
            chat_id=self._event_chat_id(data),
            message_id=message_id,
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            "im.message.message_read_v1",
            chat_id=resolved_chat_id,
            message_id=message_id,
            operator_id=operator_id,
            message_str="[message read]",
            raw_event=event,
            message_type=message_type,
            extras={"lark_read_message_ids": message_id_list},
        )

    async def _handle_chat_member_event(
        self, event_type: str, event: object, label: str
    ) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        chat_id = self._event_chat_id(data)
        operator_id = self._open_id_of(getattr(data, "operator_id", None))
        self._invalidate_chat_cache(event_type, chat_id)
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            event_type,
            chat_id=chat_id,
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            event_type,
            chat_id=resolved_chat_id,
            operator_id=operator_id,
            message_str=f"[{label}]",
            raw_event=event,
            message_type=message_type,
        )

    async def handle_chat_member_user_added_event(self, event: object) -> None:
        await self._handle_chat_member_event(
            "im.chat.member.user.added_v1", event, "chat member added"
        )

    async def handle_chat_member_user_deleted_event(self, event: object) -> None:
        await self._handle_chat_member_event(
            "im.chat.member.user.deleted_v1", event, "chat member deleted"
        )

    async def handle_chat_member_user_withdrawn_event(self, event: object) -> None:
        await self._handle_chat_member_event(
            "im.chat.member.user.withdrawn_v1", event, "chat member withdrawn"
        )

    async def handle_chat_member_bot_added_event(self, event: object) -> None:
        await self._handle_chat_member_event(
            "im.chat.member.bot.added_v1", event, "chat bot added"
        )

    async def handle_chat_member_bot_deleted_event(self, event: object) -> None:
        await self._handle_chat_member_event(
            "im.chat.member.bot.deleted_v1", event, "chat bot deleted"
        )

    async def handle_chat_updated_event(self, event: object) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        chat_id = self._event_chat_id(data)
        operator_id = self._open_id_of(getattr(data, "operator_id", None))
        self._invalidate_chat_cache("im.chat.updated_v1", chat_id)
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            "im.chat.updated_v1",
            chat_id=chat_id,
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            "im.chat.updated_v1",
            chat_id=resolved_chat_id,
            operator_id=operator_id,
            message_str="[chat updated]",
            raw_event=event,
            message_type=message_type,
        )

    async def handle_chat_disbanded_event(self, event: object) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        chat_id = self._event_chat_id(data)
        operator_id = self._open_id_of(getattr(data, "operator_id", None))
        self._invalidate_chat_cache("im.chat.disbanded_v1", chat_id)
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            "im.chat.disbanded_v1",
            chat_id=chat_id,
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            "im.chat.disbanded_v1",
            chat_id=resolved_chat_id,
            operator_id=operator_id,
            message_str="[chat disbanded]",
            raw_event=event,
            message_type=message_type,
        )

    async def handle_p2p_chat_entered_event(self, event: object) -> None:
        data = self._event_payload(event)
        if data is None:
            return
        chat_id = self._event_chat_id(data)
        operator_id = self._open_id_of(getattr(data, "operator_id", None))
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            _P2P_CHAT_ENTERED_EVENT_TYPE,
            chat_id=chat_id,
            message_id=str(getattr(data, "last_message_id", "") or ""),
        )
        if message_type is None:
            return
        await self._commit_platform_event(
            _P2P_CHAT_ENTERED_EVENT_TYPE,
            chat_id=resolved_chat_id,
            message_id=str(getattr(data, "last_message_id", "") or ""),
            operator_id=operator_id,
            message_str="[p2p chat entered]",
            raw_event=event,
            message_type=message_type,
        )

    async def _commit_card_action_event(self, event: object, data: object) -> None:
        action = getattr(data, "action", None)
        operator = getattr(data, "operator", None)
        context = getattr(data, "context", None)
        value = getattr(action, "value", None)
        if (
            isinstance(value, dict)
            and isinstance(value.get("astrbot_callback"), str)
            and await self._commit_portable_button_action(event, data, value)
        ):
            return
        operator_id = str(getattr(operator, "open_id", "") or "")
        chat_id = str(getattr(context, "open_chat_id", "") or "")
        message_id = str(getattr(context, "open_message_id", "") or "")
        resolved_chat_id, message_type = await self._resolve_extended_chat(
            "card.action.trigger",
            chat_id=chat_id,
            message_id=message_id,
        )
        if message_type is None:
            return
        action_payload = {
            "value": getattr(action, "value", None),
            "tag": getattr(action, "tag", None),
            "name": getattr(action, "name", None),
            "option": getattr(action, "option", None),
            "form_value": getattr(action, "form_value", None),
            "input_value": getattr(action, "input_value", None),
            "options": getattr(action, "options", None),
            "checked": getattr(action, "checked", None),
        }
        await self._commit_platform_event(
            "card.action.trigger",
            chat_id=resolved_chat_id,
            message_id=message_id,
            operator_id=operator_id,
            message_str="[card action]",
            raw_event=event,
            message_type=message_type,
            extras={
                "lark_card_action": action_payload,
                "lark_card_action_token": getattr(data, "token", None),
                "lark_card_action_host": getattr(data, "host", None),
                "lark_card_action_delivery_type": getattr(data, "delivery_type", None),
            },
        )

    async def _commit_portable_button_action(
        self,
        event: object,
        data: object,
        value: dict,
    ) -> bool:
        """Commit an AstrBot portable button callback as a button interaction.

        Args:
            event: Raw Lark card action event carrying the header metadata.
            data: Parsed card action callback payload.
            value: Decoded card action ``value`` object containing the token.

        Returns:
            Whether the callback was recognized as an AstrBot button action.
        """
        header = getattr(event, "header", None)
        event_id = str(getattr(header, "event_id", "") or "")
        if event_id and self._is_duplicate_event(event_id):
            logger.debug(f"[Lark] Ignored duplicate card callback: {event_id}")
            return True

        payload = value.get("astrbot_callback")
        if not isinstance(payload, str):
            logger.debug("[Lark] Ignored an invalid AstrBot card callback payload.")
            return True
        try:
            action_id, callback_data = decode_button_callback(
                payload, allow_expired=True
            )
        except ValueError:
            logger.debug("[Lark] Ignored an invalid AstrBot card callback payload.")
            return True

        operator = getattr(data, "operator", None)
        context = getattr(data, "context", None)
        sender_id = str(getattr(operator, "open_id", "") or "")
        source_message_id = str(getattr(context, "open_message_id", "") or "")
        chat_id = str(getattr(context, "open_chat_id", "") or "")
        if not sender_id:
            logger.debug("[Lark] Ignored a card callback without an operator open_id.")
            return True

        message_type_value = value.get("astrbot_message_type")
        try:
            message_type = MessageType(message_type_value)
        except TypeError, ValueError:
            message_type = (
                MessageType.GROUP_MESSAGE if chat_id else MessageType.FRIEND_MESSAGE
            )

        abm = AstrBotMessage()
        create_time = str(getattr(header, "create_time", "") or "")
        if create_time:
            try:
                raw_timestamp = int(create_time)
                while raw_timestamp > 10_000_000_000:
                    raw_timestamp //= 1000
                abm.timestamp = raw_timestamp
            except ValueError:
                abm.timestamp = int(time.time())
        else:
            abm.timestamp = int(time.time())
        abm.type = message_type
        abm.self_id = self.bot_open_id or self.bot_name
        abm.message_id = source_message_id or event_id or uuid4().hex
        abm.message_str = action_id
        abm.raw_message = data
        abm.sender = MessageMember(user_id=sender_id, nickname=sender_id[:8])
        if message_type == MessageType.GROUP_MESSAGE and chat_id:
            abm.group_id = chat_id
            abm.group = Group(group_id=chat_id)
            abm.session_id = chat_id
        else:
            abm.session_id = sender_id
            if chat_id:
                await self._remember_private_chat_route(sender_id, chat_id)
        abm.message = [
            Comp.ButtonInteraction(
                action_id=action_id,
                data=callback_data,
                interaction_id=event_id,
                source_message_id=source_message_id or None,
                callback_data=payload,
            )
        ]
        await self.handle_msg(abm)
        return True

    def handle_card_action_event(self, event: object) -> P2CardActionTriggerResponse:
        data = self._event_payload(event)
        if data is None:
            return P2CardActionTriggerResponse()
        create_tracked_task(
            self._background_tasks,
            self._commit_card_action_event(event, data),
            name="lark:card-action",
        )
        return P2CardActionTriggerResponse()

    async def _download_message_resource(
        self,
        *,
        message_id: str,
        file_key: str,
        resource_type: str,
    ) -> bytes | None:
        if self.lark_api.im is None:
            logger.error("[Lark] API Client im 模块未初始化")
            return None

        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type(resource_type)
            .build()
        )
        response = await self.lark_api.im.v1.message_resource.aget(request)
        if not response.success():
            logger.error(
                f"[Lark] 下载消息资源失败 type={resource_type}, key={file_key}, "
                f"code={response.code}, msg={response.msg}",
            )
            return None

        if response.file is None:
            logger.error(f"[Lark] 消息资源响应中不包含文件流: {file_key}")
            return None

        return response.file.read()

    @staticmethod
    def _build_message_str_from_components(
        components: list[Comp.BaseMessageComponent],
        *,
        bot_self_id: str | None = None,
        bot_name: str | None = None,
        preserve_whitespace: bool = False,
    ) -> str:
        """Build the text projection for parsed Lark message components.

        A leading bot-self mention (after any whitespace) is omitted when
        identity information is provided; the original component list is not
        modified.

        Args:
            components: Parsed Lark message components.
            bot_self_id: Bot identifier used to recognize a leading self mention.
            bot_name: Bot display name used when the mention has no identifier.
            preserve_whitespace: Preserve post text and explicit paragraph separators.

        Returns:
            Message text, preserving post formatting when requested.
        """
        normalized_self_id = str(bot_self_id or "").strip()
        normalized_bot_name = str(bot_name or "").strip()
        parts: list[str] = []
        is_leading = True
        for comp in components:
            if is_leading and isinstance(comp, Comp.Mention):
                is_leading = False
                mention_id = str(comp.target or "").strip()
                mention_name = str(comp.name or "").strip()
                is_self_mention = bool(
                    normalized_self_id
                    and mention_id
                    and mention_id == normalized_self_id
                )
                if not mention_id and normalized_bot_name:
                    is_self_mention = mention_name == normalized_bot_name
                if is_self_mention:
                    continue

            if not isinstance(comp, Comp.Plain) or comp.text.strip():
                is_leading = False

            if isinstance(comp, Comp.Plain):
                text = comp.text if preserve_whitespace else comp.text.strip()
                if text:
                    parts.append(text)
            elif isinstance(comp, Comp.MentionAll):
                parts.append("@all")
            elif isinstance(comp, Comp.Mention):
                name = str(comp.name or comp.target or "").strip()
                if name:
                    parts.append(f"@{name}")
            elif isinstance(comp, Comp.Image):
                parts.append("[image]")
            elif isinstance(comp, Comp.File):
                parts.append(str(comp.name or "[file]"))
            elif isinstance(comp, Comp.Record):
                parts.append("[audio]")
            elif isinstance(comp, Comp.Video):
                parts.append("[video]")

        return "".join(parts) if preserve_whitespace else " ".join(parts).strip()

    @staticmethod
    def _parse_post_content(content: dict[str, Any]) -> list[dict[str, Any]]:
        """Flatten a post while retaining its title and paragraph boundaries.

        The title is part of the full text used for prefix and command matching.

        Args:
            content: Decoded Lark post content.

        Returns:
            Post elements with text elements for the title and line breaks.
        """
        result: list[dict[str, Any]] = []
        title = content.get("title", "")
        if title:
            result.append({"tag": "text", "text": title})
        paragraphs = content.get("content_v2")
        if not isinstance(paragraphs, list) or not paragraphs:
            paragraphs = content.get("content", [])
        for index, item in enumerate(paragraphs):
            # Empty paragraphs still contribute a line break.
            if index > 0 or title:
                result.append({"tag": "text", "text": "\n"})
            if isinstance(item, list):
                for comp in item:
                    if isinstance(comp, dict):
                        result.append(comp)
            elif isinstance(item, dict):
                result.append(item)
        return result

    @staticmethod
    def _build_at_map(
        mentions: list[Any] | None,
    ) -> dict[str, Comp.BaseMessageComponent]:
        at_map: dict[str, Comp.BaseMessageComponent] = {}
        if not mentions:
            return at_map

        for mention in mentions:
            key = getattr(mention, "key", None)
            if not key:
                continue

            mention_id = getattr(mention, "id", None)
            open_id = ""
            if mention_id is not None:
                if hasattr(mention_id, "open_id"):
                    open_id = getattr(mention_id, "open_id", "") or ""
                else:
                    open_id = str(mention_id)

            mention_name = str(getattr(mention, "name", "") or "")
            if key == "@_all":
                at_map[key] = Comp.MentionAll()
                continue
            at_map[key] = Comp.Mention(target=open_id, name=mention_name)

        return at_map

    @staticmethod
    def _parse_text_message_components(
        content: dict[str, Any],
        at_map: dict[str, Comp.BaseMessageComponent],
    ) -> list[Comp.BaseMessageComponent]:
        components: list[Comp.BaseMessageComponent] = []
        parts = re.split(
            r"(@_user_\d+|@_all(?![A-Za-z0-9_]))", str(content.get("text", ""))
        )
        for part in parts:
            segment = part.strip()
            if not segment:
                continue
            if segment == "@_all":
                components.append(Comp.MentionAll())
                continue
            components.append(at_map.get(segment, Comp.Plain(segment)))
        return components

    async def _parse_post_or_image_message_components(
        self,
        *,
        message_id: str | None,
        message_type: str,
        content: dict[str, Any],
        at_map: dict[str, Comp.BaseMessageComponent],
        tracked_paths: list[str],
    ) -> list[Comp.BaseMessageComponent]:
        components: list[Comp.BaseMessageComponent] = []
        if message_type == "image":
            comp_list = [{"tag": "img", "image_key": content.get("image_key")}]
        else:
            comp_list = self._parse_post_content(content)

        for comp in comp_list:
            tag = comp.get("tag")
            if tag == "at":
                user_key = str(comp.get("user_id", ""))
                if user_key in ("@_all", "all"):
                    components.append(Comp.MentionAll())
                elif mention := at_map.get(user_key):
                    components.append(mention)
                continue
            if tag == "text":
                if text := str(comp.get("text", "")):
                    components.append(Comp.Plain(text))
                continue
            if tag == "a":
                text = str(comp.get("text", ""))
                href = str(comp.get("href", "")).strip()
                if text:
                    components.append(Comp.Plain(f"{text}({href})" if href else text))
                continue
            if tag == "code_block":
                code_text = str(comp.get("text", ""))
                if code_text:
                    language = str(comp.get("language", "")).strip()
                    components.append(Comp.Plain(f"```{language}\n{code_text}\n```"))
                continue
            if tag == "emotion":
                emoji_type = str(comp.get("emoji_type", "")).strip()
                components.append(
                    Comp.Plain(f"[{emoji_type}]" if emoji_type else "[emotion]")
                )
                continue
            if tag == "hr":
                components.append(Comp.Plain("---"))
                continue
            if tag == "md":
                markdown_text = str(comp.get("text", ""))
                if markdown_text:
                    components.append(Comp.Plain(markdown_text))
                continue
            if tag == "img":
                image_key = str(comp.get("image_key", "")).strip()
                if not image_key:
                    continue
                if not message_id:
                    logger.error("[Lark] 图片消息缺少 message_id")
                    continue
                image = Comp.Image(file="")

                async def resolve_image_source(
                    *,
                    message_id: str = message_id,
                    image_key: str = image_key,
                ) -> str | None:
                    image_bytes = await self._download_message_resource(
                        message_id=message_id,
                        file_key=image_key,
                        resource_type="image",
                    )
                    if image_bytes is None:
                        return None
                    image_base64 = base64.b64encode(image_bytes).decode()
                    return f"base64://{image_base64}"

                image.set_source_resolver(resolve_image_source)
                components.append(image)
                continue
            if tag != "media":
                continue

            file_key = str(comp.get("file_key", "")).strip()
            file_name = str(comp.get("file_name", "")).strip() or "lark_media.mp4"
            if not file_key:
                continue
            if not message_id:
                logger.error("[Lark] 富文本视频消息缺少 message_id")
                continue
            video = Comp.Video(file="")

            async def resolve_post_media_source(
                *,
                message_id: str = message_id,
                file_key: str = file_key,
                file_name: str = file_name,
            ) -> str | None:
                file_path = await self._download_file_resource_to_temp(
                    message_id=message_id,
                    file_key=file_key,
                    message_type="post_media",
                    file_name=file_name,
                    default_suffix=".mp4",
                )
                if file_path:
                    tracked_paths.append(file_path)
                return file_path

            video.set_source_resolver(resolve_post_media_source)
            components.append(video)

        return components

    async def _parse_file_message_components(
        self,
        *,
        message_id: str | None,
        content: dict[str, Any],
        tracked_paths: list[str],
    ) -> list[Comp.BaseMessageComponent]:
        file_key = str(content.get("file_key", "")).strip()
        file_name = str(content.get("file_name", "")).strip() or "lark_file"
        if not message_id:
            logger.error("[Lark] 文件消息缺少 message_id")
            return []
        if not file_key:
            logger.error("[Lark] 文件消息缺少 file_key")
            return []
        file_component = Comp.File(name=file_name)

        async def resolve_file_path() -> str | None:
            file_path = await self._download_file_resource_to_temp(
                message_id=message_id,
                file_key=file_key,
                message_type="file",
                file_name=file_name,
            )
            if file_path:
                tracked_paths.append(file_path)
            return file_path

        file_component.set_file_resolver(resolve_file_path)
        return [file_component]

    async def _parse_audio_message_components(
        self,
        *,
        message_id: str | None,
        content: dict[str, Any],
        tracked_paths: list[str],
    ) -> list[Comp.BaseMessageComponent]:
        file_key = str(content.get("file_key", "")).strip()
        if not message_id:
            logger.error("[Lark] 音频消息缺少 message_id")
            return []
        if not file_key:
            logger.error("[Lark] 音频消息缺少 file_key")
            return []
        record = Comp.Record(file="")

        async def resolve_audio_source() -> str | None:
            file_path = await self._download_file_resource_to_temp(
                message_id=message_id,
                file_key=file_key,
                message_type="audio",
                default_suffix=".opus",
            )
            if not file_path:
                return None
            tracked_paths.append(file_path)
            path_wav = await MediaResolver(
                file_path,
                media_type="audio",
                default_suffix=".wav",
            ).to_path(target_format="wav")
            tracked_paths.append(path_wav)
            return path_wav

        record.set_source_resolver(resolve_audio_source)
        return [record]

    async def _parse_media_message_components(
        self,
        *,
        message_id: str | None,
        content: dict[str, Any],
        tracked_paths: list[str],
    ) -> list[Comp.BaseMessageComponent]:
        file_key = str(content.get("file_key", "")).strip()
        file_name = str(content.get("file_name", "")).strip() or "lark_media.mp4"
        if not message_id:
            logger.error("[Lark] 视频消息缺少 message_id")
            return []
        if not file_key:
            logger.error("[Lark] 视频消息缺少 file_key")
            return []
        video = Comp.Video(file="")

        async def resolve_media_source() -> str | None:
            file_path = await self._download_file_resource_to_temp(
                message_id=message_id,
                file_key=file_key,
                message_type="media",
                file_name=file_name,
                default_suffix=".mp4",
            )
            if file_path:
                tracked_paths.append(file_path)
            return file_path

        video.set_source_resolver(resolve_media_source)
        return [video]

    async def _parse_message_components(
        self,
        *,
        message_id: str | None,
        message_type: str,
        content: dict[str, Any],
        at_map: dict[str, Comp.BaseMessageComponent],
        temporary_file_paths: list[str] | None = None,
    ) -> list[Comp.BaseMessageComponent]:
        tracked_paths = temporary_file_paths if temporary_file_paths is not None else []

        if message_type == "text":
            return self._parse_text_message_components(content, at_map)

        if message_type in ("post", "image"):
            return await self._parse_post_or_image_message_components(
                message_id=message_id,
                message_type=message_type,
                content=content,
                at_map=at_map,
                tracked_paths=tracked_paths,
            )

        if message_type == "file":
            return await self._parse_file_message_components(
                message_id=message_id,
                content=content,
                tracked_paths=tracked_paths,
            )

        if message_type == "audio":
            return await self._parse_audio_message_components(
                message_id=message_id,
                content=content,
                tracked_paths=tracked_paths,
            )

        if message_type == "media":
            return await self._parse_media_message_components(
                message_id=message_id,
                content=content,
                tracked_paths=tracked_paths,
            )

        placeholder = _UNSUPPORTED_MESSAGE_PLACEHOLDERS.get(message_type)
        if placeholder:
            logger.warning(
                "[Lark] 消息类型 %s 暂不支持完整解析，降级为占位 id=%s",
                message_type,
                message_id,
            )
            return [Comp.Plain(placeholder)]

        logger.warning(
            "[Lark] 未知消息类型，已跳过 id=%s type=%s",
            message_id,
            message_type,
        )
        return []

    async def _build_reply_from_parent_id(
        self,
        parent_message_id: str,
        temporary_file_paths: list[str] | None = None,
    ) -> tuple[Comp.Reply, str] | None:
        """Fetch a reply component and its original Lark message type.

        Args:
            parent_message_id: ID of the quoted message.
            temporary_file_paths: Paths tracked for cleanup after the turn.

        Returns:
            Reply and source message type, or a lightweight reply when the
            message is unavailable.
        """
        if self.lark_api.im is None:
            logger.error("[Lark] API Client im 模块未初始化")
            return None

        def _lightweight_reply() -> Comp.Reply:
            return Comp.Reply(id=parent_message_id)

        request = GetMessageRequest.builder().message_id(parent_message_id).build()
        started_at = time.monotonic()
        try:
            response = await asyncio.wait_for(
                self.lark_api.im.v1.message.aget(request),
                timeout=LARK_REPLY_FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.info(
                "[Lark] 获取引用消息超时 id=%s timeout=%.2fs，降级为轻量 Reply。",
                parent_message_id,
                LARK_REPLY_FETCH_TIMEOUT_SECONDS,
            )
            return _lightweight_reply(), ""
        except Exception as e:
            logger.warning(
                "[Lark] 获取引用消息异常 id=%s error=%s，降级为轻量 Reply。",
                parent_message_id,
                safe_error("", e),
            )
            return _lightweight_reply(), ""

        elapsed = time.monotonic() - started_at
        if elapsed >= LARK_SLOW_REPLY_FETCH_LOG_THRESHOLD_SECONDS:
            logger.info(
                "[Lark] 获取引用消息耗时 %.2fs id=%s",
                elapsed,
                parent_message_id,
            )
        if not response.success():
            logger.error(
                f"[Lark] 获取引用消息失败 id={parent_message_id}, "
                f"code={response.code}, msg={response.msg}",
            )
            return _lightweight_reply(), ""

        if response.data is None or not response.data.items:
            logger.error(
                f"[Lark] 引用消息响应为空 id={parent_message_id}",
            )
            return _lightweight_reply(), ""

        parent_message = response.data.items[0]
        quoted_message_id = parent_message.message_id or parent_message_id
        quoted_sender_id = (
            parent_message.sender.id
            if parent_message.sender and parent_message.sender.id
            else "unknown"
        )
        quoted_time_raw = parent_message.create_time or 0
        quoted_time = (
            quoted_time_raw // 1000
            if isinstance(quoted_time_raw, int) and quoted_time_raw > 10**11
            else quoted_time_raw
        )
        quoted_content = (
            parent_message.body.content if parent_message.body else ""
        ) or ""
        quoted_type = parent_message.msg_type or ""
        quoted_content_json: dict[str, Any] = {}
        if quoted_content:
            try:
                parsed = json.loads(quoted_content)
                if isinstance(parsed, dict):
                    quoted_content_json = parsed
            except json.JSONDecodeError:
                logger.warning(
                    f"[Lark] 解析引用消息内容失败 id={quoted_message_id}",
                )

        quoted_at_map = self._build_at_map(parent_message.mentions)
        quoted_chain = await self._parse_message_components(
            message_id=quoted_message_id,
            message_type=quoted_type,
            content=quoted_content_json,
            at_map=quoted_at_map,
            temporary_file_paths=temporary_file_paths,
        )
        quoted_text = self._build_message_str_from_components(
            quoted_chain, preserve_whitespace=quoted_type == "post"
        )
        sender_nickname = (
            quoted_sender_id[:8] if quoted_sender_id != "unknown" else "unknown"
        )

        reply = Comp.Reply(
            id=quoted_message_id,
            chain=quoted_chain,
            sender_id=quoted_sender_id,
            sender_nickname=sender_nickname,
            time=quoted_time,
            message_str=quoted_text,
            text=quoted_text,
        )
        return reply, quoted_type

    async def _download_file_resource_to_temp(
        self,
        *,
        message_id: str,
        file_key: str,
        message_type: str,
        file_name: str = "",
        default_suffix: str = ".bin",
    ) -> str | None:
        file_bytes = await self._download_message_resource(
            message_id=message_id,
            file_key=file_key,
            resource_type="file",
        )
        if file_bytes is None:
            return None

        temp_dir = Path(get_astrbot_temp_path())
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_path = temp_dir / _build_temp_file_name(
            message_type,
            file_name,
            default_suffix,
        )
        temp_path.write_bytes(file_bytes)
        return str(temp_path.resolve())

    def _clean_expired_events(self) -> None:
        """清理超过 30 分钟的事件记录"""
        current_time = time.time()
        expired_keys = [
            event_id
            for event_id, timestamp in self.event_id_timestamps.items()
            if current_time - timestamp > 1800
        ]
        for event_id in expired_keys:
            del self.event_id_timestamps[event_id]

    def _is_duplicate_event(self, event_id: str) -> bool:
        """检查事件是否重复

        Args:
            event_id: 事件ID

        Returns:
            True 表示重复事件，False 表示新事件
        """
        self._clean_expired_events()
        if event_id in self.event_id_timestamps:
            return True
        self.event_id_timestamps[event_id] = time.time()
        return False

    @cached_property
    def _send_locks(self) -> SessionLockManager:
        return SessionLockManager()

    async def send_by_session(
        self,
        session: MessageSession,
        message_chain: MessageChain,
    ) -> PlatformSendResult | None:
        receive_id = session.session_id
        if session.message_type == MessageType.GROUP_MESSAGE:
            id_type = "chat_id"
            if "%" in receive_id:
                receive_id = receive_id.split("%")[1]
        else:
            # P2P notification sessions can fall back to a chat ID when the
            # original sender cannot be resolved; route those by chat ID.
            id_type = "chat_id" if receive_id.startswith("oc_") else "open_id"

        async with self._send_locks.acquire_lock(f"{id_type}:{receive_id}"):
            fallback_chat_id = None
            if id_type == "open_id":
                try:
                    if self.preferences is not None:
                        fallback_chat_id = await self.preferences.get_async(
                            "lark",
                            f"{self.meta().id}:{self.appid}",
                            f"private_chat:{receive_id}",
                            None,
                        )
                except Exception as exc:
                    logger.warning("[Lark] Failed to load private chat route: %s", exc)

            # 复用 LarkMessageEvent 中的通用发送逻辑
            await LarkMessageEvent.send_message_chain(
                message_chain,
                self.lark_api,
                receive_id=receive_id,
                receive_id_type=id_type,
                message_type=session.message_type.value,
                fallback_chat_id=fallback_chat_id,
            )

        return await super().send_by_session(session, message_chain)

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            name="lark",
            description="飞书机器人官方 API 适配器",
            id=cast(str, self.config.get("id")),
            support_streaming_message=True,
        )

    async def convert_msg(self, event: lark.im.v1.P2ImMessageReceiveV1) -> None:
        if event.event is None:
            logger.debug("[Lark] 收到空事件(event.event is None)")
            return
        message = event.event.message
        if message is None:
            logger.debug("[Lark] 事件中没有消息体(message is None)")
            return

        abm = AstrBotMessage()
        setattr(abm, "temporary_file_paths", [])

        if message.create_time:
            abm.timestamp = int(message.create_time) // 1000
        else:
            abm.timestamp = int(time.time())
        abm.message = []
        abm.type = (
            MessageType.GROUP_MESSAGE
            if message.chat_type == "group"
            else MessageType.FRIEND_MESSAGE
        )
        if message.chat_type == "group":
            abm.group_id = message.chat_id
        abm.self_id = self.bot_open_id or self.bot_name
        abm.message_str = ""

        at_list = {}
        quoted_post_id = None
        thread_id = getattr(message, "thread_id", None) or None
        root_id = getattr(message, "root_id", None) or None
        parent_id = getattr(message, "parent_id", None) or None
        if message.parent_id:
            quoted_reply = await self._build_reply_from_parent_id(
                message.parent_id,
                getattr(abm, "temporary_file_paths", []),
            )
            if quoted_reply:
                reply_seg, quoted_type = quoted_reply
                abm.message.append(reply_seg)
                if quoted_type == "post":
                    quoted_post_id = str(reply_seg.id)

        if message.mentions:
            for m in message.mentions:
                if m.key == "@_all":
                    at_list[m.key] = Comp.MentionAll()
                    continue
                if m.id is None:
                    continue
                # 飞书 open_id 可能是 None，这里做个防护
                open_id = m.id.open_id if m.id.open_id else ""
                at_list[m.key] = Comp.Mention(target=open_id, name=m.name)

                if (self.bot_open_id and open_id == self.bot_open_id) or (
                    m.name == self.bot_name
                ):
                    abm.self_id = open_id or self.bot_open_id or self.bot_name

        if message.content is None:
            logger.warning("[Lark] 消息内容为空")
            return

        try:
            content_json_b = json.loads(message.content)
        except json.JSONDecodeError:
            logger.error(
                "[Lark] 解析消息内容失败 id=%s type=%s",
                message.message_id,
                message.message_type,
            )
            return

        if not isinstance(content_json_b, dict):
            logger.error(
                "[Lark] 消息内容不是 JSON Object id=%s type=%s",
                message.message_id,
                message.message_type,
            )
            return

        logger.debug(
            "[Lark] 解析消息内容 id=%s type=%s fields=%s",
            message.message_id,
            message.message_type,
            sorted(content_json_b),
        )
        parsed_components = await self._parse_message_components(
            message_id=message.message_id,
            message_type=message.message_type or "unknown",
            content=content_json_b,
            at_map=at_list,
            temporary_file_paths=getattr(abm, "temporary_file_paths", []),
        )
        abm.message.extend(parsed_components)
        abm.message_str = self._build_message_str_from_components(
            parsed_components,
            bot_self_id=self.bot_open_id,
            bot_name=self.bot_name,
            preserve_whitespace=message.message_type == "post",
        )

        if message.message_id is None:
            logger.error("[Lark] 消息缺少 message_id")
            return

        if not parsed_components:
            logger.warning(
                "[Lark] 消息内容为空或无法解析，跳过入队 id=%s type=%s",
                message.message_id,
                message.message_type,
            )
            return

        if (
            event.event.sender is None
            or event.event.sender.sender_id is None
            or event.event.sender.sender_id.open_id is None
        ):
            logger.error("[Lark] 消息发送者信息不完整")
            return

        sender_open_id = event.event.sender.sender_id.open_id
        sender_type = getattr(event.event.sender, "sender_type", "user") or "user"
        if sender_type != "user":
            logger.warning(
                "[Lark] 跳过非用户发送者消息 id=%s sender_type=%s sender=%s",
                message.message_id,
                sender_type,
                sender_open_id,
            )
            return
        if self.bot_open_id and sender_open_id == self.bot_open_id:
            logger.warning(
                "[Lark] 跳过机器人自身发送的消息 id=%s sender=%s",
                message.message_id,
                sender_open_id,
            )
            return

        abm.message_id = message.message_id
        abm.raw_message = message
        sender_name = await self._resolve_sender_name(
            event.event.sender, sender_open_id
        )

        abm.sender = MessageMember(user_id=sender_open_id, nickname=sender_name)
        if abm.type == MessageType.GROUP_MESSAGE:
            abm.session_id = abm.group_id
        else:
            abm.session_id = abm.sender.user_id
            if message.chat_type == "p2p" and message.chat_id:
                await self._remember_private_chat_route(sender_open_id, message.chat_id)

        setattr(abm, "lark_thread_id", thread_id)
        setattr(abm, "lark_root_id", root_id)
        setattr(abm, "lark_parent_id", parent_id)
        await self.handle_msg(abm, quoted_post_id=quoted_post_id)

    async def _resolve_sender_name(self, sender: object, sender_open_id: str) -> str:
        """Resolve a sender display name with a bounded cache and fallback."""
        sender_name = sender_open_id[:8]
        if not hasattr(self, "_user_name_cache"):
            self._user_name_cache = {}
        if getattr(sender, "sender_type", "user") != "user":
            return sender_name

        cached_name = getattr(self, "_user_name_cache", {}).get(sender_open_id)
        if cached_name and time.time() <= cached_name[1]:
            return cached_name[0]
        self._user_name_cache.pop(sender_open_id, None)
        sender_name = ""
        name_cache_ttl = USER_NAME_FAILURE_CACHE_TTL_SECONDS
        try:
            if self.lark_api.contact is None:
                raise RuntimeError("Lark contact API is unavailable")
            request = (
                GetUserRequest.builder()
                .user_id(sender_open_id)
                .user_id_type("open_id")
                .build()
            )
            response = await asyncio.wait_for(
                self.lark_api.contact.v3.user.aget(request),
                timeout=USER_NAME_LOOKUP_TIMEOUT_SECONDS,
            )
            if response.success() and response.data and response.data.user:
                sender_name = str(response.data.user.name or "").strip()
                if sender_name:
                    name_cache_ttl = USER_NAME_CACHE_TTL_SECONDS
            else:
                logger.debug(
                    "[Lark] Sender name lookup failed for %s: code=%s, msg=%s",
                    sender_open_id,
                    getattr(response, "code", None),
                    getattr(response, "msg", None),
                )
        except Exception as exc:
            logger.debug(
                "[Lark] Sender name lookup failed for %s: %s",
                sender_open_id,
                safe_error("", exc),
            )
        sender_name = sender_name or sender_open_id[:8]
        self._user_name_cache[sender_open_id] = (
            sender_name,
            time.time() + name_cache_ttl,
        )
        if len(self._user_name_cache) > USER_NAME_CACHE_MAX_SIZE:
            self._user_name_cache.pop(next(iter(self._user_name_cache)))
        return sender_name

    async def _remember_private_chat_route(
        self, sender_open_id: str, chat_id: str
    ) -> None:
        """Persist the private chat route so later replies reach the sender."""
        try:
            if self.preferences is not None:
                await self.preferences.put_async(
                    "lark",
                    f"{self.meta().id}:{self.appid}",
                    f"private_chat:{sender_open_id}",
                    chat_id,
                )
        except Exception as exc:
            logger.warning("[Lark] Failed to save private chat route: %s", exc)

    def create_event(self, message: AstrBotMessage) -> LarkMessageEvent:
        """Creates a Lark message event.

        Args:
            message: AstrBot message object to wrap.

        Returns:
            Created Lark message event.
        """
        return LarkMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            bot=self.lark_api,
            send_locks=self._send_locks,
        )

    async def handle_msg(
        self, abm: AstrBotMessage, *, quoted_post_id: str | None = None
    ) -> None:
        """Queue a Lark event with metadata for preserving quoted post whitespace.

        Args:
            abm: Parsed message, including its reply component.
            quoted_post_id: Quoted message ID, only when its source type is post.
        """
        if abm.type == MessageType.GROUP_MESSAGE and abm.group:
            await get_lark_group(self.lark_api, abm.group)
        event = self.create_event(abm)
        if quoted_post_id is not None:
            event.set_extra("lark_quoted_post_id", quoted_post_id)
        thread_id = getattr(abm, "lark_thread_id", None)
        root_id = getattr(abm, "lark_root_id", None)
        parent_id = getattr(abm, "lark_parent_id", None)
        if thread_id:
            event.set_extra("lark_thread_id", thread_id)
            event.set_extra("lark_is_topic_reply", True)
        if root_id:
            event.set_extra("lark_root_id", root_id)
        if parent_id:
            event.set_extra("lark_parent_id", parent_id)
        self.commit_event(event)

    async def handle_webhook_event(self, event_data: dict) -> None:
        """处理 Webhook 事件

        Args:
            event_data: Webhook 事件数据
        """
        try:
            header = event_data.get("header", {})
            event_id = header.get("event_id", "")
            if event_id and self._is_duplicate_event(event_id):
                logger.debug(f"[Lark Webhook] 跳过重复事件: {event_id}")
                return
            event_type = header.get("event_type", "")
            if event_type == "im.message.receive_v1":
                processor = P2ImMessageReceiveV1Processor(self.do_v2_msg_event)
                data = (processor.type())(event_data)
                processor.do(data)
                return
            webhook_processor = _WEBHOOK_EVENT_PROCESSORS.get(event_type)
            if webhook_processor is None:
                logger.debug(f"[Lark Webhook] 未处理的事件类型: {event_type}")
                return
            processor_cls, handler_name = webhook_processor
            handler = getattr(self, handler_name)
            processor = processor_cls(None)
            data = (processor.type())(event_data)
            result = handler(data)
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.error(f"[Lark Webhook] 处理事件失败: {e}", exc_info=True)

    async def run(self) -> None:
        try:
            await self._refresh_bot_info()
        except Exception as e:
            logger.error(f"[Lark] 启动时获取机器人信息失败: {e}", exc_info=True)

        if self.connection_mode == "webhook":
            # Webhook 模式
            if self.webhook_server is None:
                logger.error("[Lark] Webhook 模式已启用，但 webhook_server 未初始化")
                return

            webhook_uuid = self.config.get("webhook_uuid")
            if webhook_uuid:
                log_webhook_info(f"{self.meta().id}(飞书 Webhook)", webhook_uuid)
                await self._shutdown_event.wait()
            else:
                logger.warning("[Lark] Webhook 模式已启用，但未配置 webhook_uuid")
        else:
            # 长连接模式。lark-oapi 1.10.0 的公开入口只有阻塞式 start()，
            # 它内部通过模块级事件循环调用 _connect()/_disconnect()，无法与
            # AstrBot 的事件循环和可取消关闭流程共存；这里直接调用私有方法
            # 并用 tests/unit/platform/test_lark_adapter.py 的契约测试锁定。
            await self.client._connect()
            # _connect() 只建立连接并把收包循环放进后台任务，立即返回；
            # start() 还会启动心跳并阻塞在 _select() 上。这里补上同一份心跳，
            # 并等待 terminate() 的关闭信号，否则 run() 提前返回会被
            # PlatformManager 记为 STOPPED，而连接仍在收发消息。
            if getattr(self.client, "_conn", None) is None:
                logger.error("[Lark] 长连接建立失败，适配器未进入运行状态")
                return
            ping_task = create_tracked_task(
                self._background_tasks,
                self.client._ping_loop(),
                name="lark:socket-ping",
            )
            try:
                await self._shutdown_event.wait()
            finally:
                ping_task.cancel()

    async def webhook_callback(self, request: Any) -> Any:
        """统一 Webhook 回调入口"""
        if not self.webhook_server:
            return {"error": "Webhook server not initialized"}, 500

        return await self.webhook_server.handle_callback(request)

    async def _refresh_bot_info(self) -> None:
        bot_info = await request_lark_bot_info(
            domain=self.domain,
            app_id=self.appid,
            app_secret=self.appsecret,
        )
        if bot_info.app_name:
            self.bot_name = bot_info.app_name
        if bot_info.open_id:
            self.bot_open_id = bot_info.open_id

    async def terminate(self) -> None:
        shutdown_event = getattr(self, "_shutdown_event", None)
        if shutdown_event is not None:
            shutdown_event.set()
        if self.connection_mode == "socket":
            # 私有生命周期接口的约束与原因见 run() 中长连接分支的注释。
            await self.client._disconnect()
        elif self.webhook_server is not None:
            callback_tasks = list(self.webhook_server._callback_tasks)
            if callback_tasks:
                await asyncio.gather(*callback_tasks, return_exceptions=True)
        logger.info("飞书(Lark) 适配器已关闭")

    def unified_webhook(self) -> bool:
        return bool(
            self.config.get("lark_connection_mode", "") == "webhook"
            and self.config.get("webhook_uuid")
        )
