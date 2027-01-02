import asyncio
import json
import re
from collections.abc import AsyncGenerator, Mapping

from aiocqhttp import CQHttp, Event
from aiocqhttp.exceptions import ActionFailed

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    BaseMessageComponent,
    Button,
    File,
    Image,
    Mention,
    MentionAll,
    Node,
    Nodes,
    Plain,
    Record,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import Group, MessageMember
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import group_member_lookup_over_cap
from astrbot.core.platform.group_lookup import assemble_group
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.error_redaction import safe_error

from .forward_node_splitter import split_long_text_node

_EXCLUSIVE_OUTBOUND_SEGMENTS = (Node, Nodes, File, Video, Record)
_SPLIT_SEND_INTERVAL_SECONDS = 0.5


def _encode_json_cards(segment: dict) -> None:
    """OneBot expects JSON text in data.data, including inside forwarded nodes."""
    match segment:
        case {"type": "json", "data": {"data": dict() as card}}:
            segment["data"]["data"] = json.dumps(card, ensure_ascii=False)
        case {"type": "node", "data": {"content": list() as children}} | {
            "messages": list() as children
        }:
            for child in children:
                _encode_json_cards(child)


def _message_id_from_result(result: object) -> str | None:
    """Return the accepted OneBot message id, ignoring test doubles."""
    if isinstance(result, Mapping):
        message_id = result.get("message_id")
        if message_id is not None:
            return str(message_id)
    return None


class AiocqhttpMessageEvent(AstrMessageEvent):
    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        bot: CQHttp,
        forward_message_max_retries: int = 3,
        forward_message_fallback_enabled: bool = True,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._bot = bot
        self.forward_message_max_retries = forward_message_max_retries
        self.forward_message_fallback_enabled = forward_message_fallback_enabled

    @staticmethod
    async def _from_segment_to_dict(segment: BaseMessageComponent) -> dict:
        """修复部分字段"""
        if isinstance(segment, Image | Record):
            # For Image and Record segments, we convert them to base64
            bs64 = await segment.convert_to_base64()
            return {
                "type": segment.type.lower(),
                "data": {
                    "file": f"base64://{bs64}",
                },
            }
        if isinstance(segment, File):
            # For File segments, we need to handle the file differently
            d = await segment.to_dict()
            file_val = d.get("data", {}).get("file", "")
            if file_val:
                import pathlib

                try:
                    # 使用 pathlib 处理路径，能更好地处理 Windows/Linux 差异
                    path_obj = pathlib.Path(file_val)
                    # 如果是绝对路径且不包含协议头 (://)，则转换为标准的 file: URI
                    if path_obj.is_absolute() and "://" not in file_val:
                        d["data"]["file"] = path_obj.as_uri()
                except Exception:
                    # 如果不是合法路径（例如已经是特定的特殊字符串），则跳过转换
                    logger.debug(
                        "Skipped file URI conversion for aiocqhttp File segment",
                        exc_info=True,
                    )
            return d
        if isinstance(segment, Video):
            d = await segment.to_dict()
            return d
        if isinstance(segment, MentionAll):
            return {"type": "at", "data": {"qq": "all"}}
        if isinstance(segment, Mention):
            if segment.is_everyone_sentinel():
                return {"type": "text", "data": {"text": "@all"}}
            return {"type": "at", "data": {"qq": str(segment.target)}}
        data = await segment.to_dict()
        _encode_json_cards(data)
        return data

    @staticmethod
    async def _parse_onebot_json(message_chain: MessageChain):
        """解析成 OneBot json 格式"""
        ret = []
        for segment in message_chain.chain:
            if isinstance(segment, (Mention, MentionAll)):
                # Mention 组件后插入一个空格，避免与后续文本粘连
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
                ret.append({"type": "text", "data": {"text": " "}})
            elif isinstance(segment, Plain):
                if not segment.text.strip():
                    continue
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
            elif isinstance(segment, ActionRow | Button):
                # OneBot v11 has no portable button segment. Keep URL actions usable
                # as plain links and make callback degradation explicit.
                lines = []
                if isinstance(segment, ActionRow):
                    buttons = segment.buttons
                    if segment.fallback_text and segment.fallback_text.strip():
                        lines.append(segment.fallback_text.strip())
                else:
                    buttons = [segment]

                for button in buttons:
                    if isinstance(button.action, Button.UrlAction):
                        lines.append(f"{button.label}: {button.action.url}")
                    elif isinstance(button.action, Button.CallbackAction):
                        lines.append(f"[Button unavailable] {button.label}")

                if lines:
                    ret.append(
                        {
                            "type": "text",
                            "data": {"text": "\n".join(lines)},
                        }
                    )
            else:
                d = await AiocqhttpMessageEvent._from_segment_to_dict(segment)
                ret.append(d)
        return ret

    @classmethod
    async def _dispatch_send(
        cls,
        bot: CQHttp,
        event: Event | None,
        is_group: bool,
        session_id: str | None,
        messages: list[dict],
    ) -> str | None:
        # session_id 必须是纯数字字符串
        session_id_int = (
            int(session_id) if session_id and session_id.isdigit() else None
        )
        routing_params = {}
        if isinstance(event, Event) and event.get("self_id"):
            routing_params["self_id"] = event["self_id"]

        if is_group and isinstance(session_id_int, int):
            result = await bot.send_group_msg(
                group_id=session_id_int,
                message=messages,
                **routing_params,
            )
        elif not is_group and isinstance(session_id_int, int):
            result = await bot.send_private_msg(
                user_id=session_id_int,
                message=messages,
                **routing_params,
            )
        elif isinstance(event, Event):  # 最后兜底
            result = await bot.send(event=event, message=messages)
        else:
            raise ValueError(
                f"无法发送消息：缺少有效的数字 session_id({session_id}) 或 event({event})",
            )
        return _message_id_from_result(result)

    @classmethod
    def _is_forward_size_error(cls, exc: ActionFailed) -> bool:
        detail = str(exc).lower()
        return any(
            marker in detail
            for marker in ("resid", "message too long", "content too long", "too large")
        )

    @staticmethod
    def _forward_plain_text(messages: list[object]) -> str | None:
        parts: list[str] = []
        for message in messages:
            if not isinstance(message, dict):
                return None
            data = message.get("data")
            content = data.get("content") if isinstance(data, dict) else None
            if not isinstance(content, list):
                return None
            for segment in content:
                if not isinstance(segment, dict) or segment.get("type") != "text":
                    return None
                segment_data = segment.get("data")
                text = (
                    segment_data.get("text") if isinstance(segment_data, dict) else None
                )
                if not isinstance(text, str):
                    return None
                parts.append(text)
        return "".join(parts)

    @classmethod
    async def _send_forward_with_fallback(
        cls,
        bot: CQHttp,
        payload: dict,
        event: Event | None,
        is_group: bool,
        session_id: str | None,
        max_retries: int = 3,
    ) -> tuple[str, ...]:
        action = "send_group_forward_msg" if is_group else "send_private_forward_msg"
        id_field = "group_id" if is_group else "user_id"
        message_ids: list[str] = []

        async def send_chunk(messages: list[object]) -> str | None:
            chunk_payload = {id_field: session_id, "messages": messages}
            if isinstance(event, Event) and event.get("self_id"):
                chunk_payload["self_id"] = event["self_id"]
            return _message_id_from_result(
                await bot.call_action(action, **chunk_payload)
            )

        messages = payload.get("messages", [])
        if not isinstance(messages, list):
            raise ValueError("Forward message payload did not contain nodes")
        try:
            message_id = await send_chunk(messages)
            if message_id is not None:
                message_ids.append(message_id)
            return tuple(message_ids)
        except ActionFailed as exc:
            if not cls._is_forward_size_error(exc):
                raise

        pending = [messages]
        retries = 0
        while pending:
            chunk = pending.pop(0)
            try:
                message_id = await send_chunk(chunk)
                if message_id is not None:
                    message_ids.append(message_id)
                continue
            except ActionFailed as exc:
                if not cls._is_forward_size_error(exc):
                    raise
                retries += 1
                if len(chunk) > 1 and retries <= max_retries:
                    midpoint = len(chunk) // 2
                    pending[:0] = [chunk[:midpoint], chunk[midpoint:]]
                    continue
                text = cls._forward_plain_text(chunk)
                if text is None:
                    raise
                for segment in split_long_text_node(
                    text, 1500, r"[^。？！~…]+[。？！~…]+"
                ):
                    message_id = await cls._dispatch_send(
                        bot,
                        event,
                        is_group,
                        session_id,
                        [{"type": "text", "data": {"text": segment}}],
                    )
                    if message_id is not None:
                        message_ids.append(message_id)
        return tuple(message_ids)

    @classmethod
    async def _dispatch_standard_segments(
        cls,
        bot: CQHttp,
        event: Event | None,
        is_group: bool,
        session_id: str | None,
        segments: list[BaseMessageComponent],
        *,
        sent_any: bool,
    ) -> tuple[str, ...] | None:
        if not segments:
            return None
        messages = await cls._parse_onebot_json(MessageChain(segments))
        if not messages:
            return None
        if sent_any and _SPLIT_SEND_INTERVAL_SECONDS > 0:
            await asyncio.sleep(_SPLIT_SEND_INTERVAL_SECONDS)
        message_id = await cls._dispatch_send(
            bot, event, is_group, session_id, messages
        )
        return (message_id,) if message_id is not None else ()

    @classmethod
    async def _send_forward_segment(
        cls,
        bot: CQHttp,
        segment: Node | Nodes,
        event: Event | None,
        is_group: bool,
        session_id: str | None,
        forward_message_max_retries: int,
        forward_message_fallback_enabled: bool,
    ) -> tuple[str, ...]:
        nodes = segment if isinstance(segment, Nodes) else Nodes([segment])
        payload = await nodes.to_dict()
        _encode_json_cards(payload)
        if forward_message_fallback_enabled:
            return await cls._send_forward_with_fallback(
                bot,
                payload,
                event,
                is_group,
                session_id,
                forward_message_max_retries,
            )
        action = "send_group_forward_msg" if is_group else "send_private_forward_msg"
        payload["group_id" if is_group else "user_id"] = session_id
        message_id = _message_id_from_result(await bot.call_action(action, **payload))
        return (message_id,) if message_id is not None else ()

    @classmethod
    async def send_message(
        cls,
        bot: CQHttp,
        message_chain: MessageChain,
        event: Event | None = None,
        is_group: bool = False,
        session_id: str | None = None,
        forward_message_max_retries: int = 3,
        forward_message_fallback_enabled: bool = True,
    ) -> tuple[str, ...]:
        """发送消息至 QQ 协议端（aiocqhttp）。

        Args:
            bot (CQHttp): aiocqhttp 机器人实例
            message_chain (MessageChain): 要发送的消息链
            event (Event | None, optional): aiocqhttp 事件对象.
            is_group (bool, optional): 是否为群消息.
            session_id (str | None, optional): 会话 ID（群号或 QQ 号

        """
        # 转发、文件、语音、视频不能和普通消息混在同一条 OneBot 消息里发送。
        # 连续可混排段（文本、图片等）仍合并为一次发送。
        pending: list[BaseMessageComponent] = []
        sent_any = False
        message_ids: list[str] = []
        for seg in message_chain.chain:
            if isinstance(seg, _EXCLUSIVE_OUTBOUND_SEGMENTS):
                segment_ids = await cls._dispatch_standard_segments(
                    bot,
                    event,
                    is_group,
                    session_id,
                    pending,
                    sent_any=sent_any,
                )
                if segment_ids is not None:
                    sent_any = True
                    message_ids.extend(segment_ids)
                pending.clear()
                if isinstance(seg, Node | Nodes):
                    if sent_any and _SPLIT_SEND_INTERVAL_SECONDS > 0:
                        await asyncio.sleep(_SPLIT_SEND_INTERVAL_SECONDS)
                    message_ids.extend(
                        await cls._send_forward_segment(
                            bot,
                            seg,
                            event,
                            is_group,
                            session_id,
                            forward_message_max_retries,
                            forward_message_fallback_enabled,
                        )
                    )
                    sent_any = True
                else:
                    segment_ids = await cls._dispatch_standard_segments(
                        bot,
                        event,
                        is_group,
                        session_id,
                        [seg],
                        sent_any=sent_any,
                    )
                    if segment_ids is not None:
                        sent_any = True
                        message_ids.extend(segment_ids)
                continue
            pending.append(seg)
        segment_ids = await cls._dispatch_standard_segments(
            bot,
            event,
            is_group,
            session_id,
            pending,
            sent_any=sent_any,
        )
        if segment_ids is not None:
            message_ids.extend(segment_ids)
        return tuple(message_ids)

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        """发送消息"""
        event = getattr(self.message_obj, "raw_message", None)

        is_group = bool(self.get_group_id())
        session_id = self.get_group_id() if is_group else self.get_sender_id()

        await self.send_message(
            bot=self._bot,
            message_chain=message,
            event=event,  # 不强制要求一定是 Event
            is_group=is_group,
            session_id=session_id,
            forward_message_max_retries=self.forward_message_max_retries,
            forward_message_fallback_enabled=self.forward_message_fallback_enabled,
        )
        return await super().send(message)

    async def send_streaming(
        self,
        generator: AsyncGenerator,
        use_fallback: bool = False,
    ):
        return await self.send_non_streaming_response(
            generator,
            use_fallback=use_fallback,
            sentence_delimiter_pattern=re.compile(r"[。？！~…]+"),
        )

    async def get_group(self, group_id=None, **kwargs):
        """Get OneBot group details while preserving inbound data on failures.

        Args:
            group_id: Optional OneBot group identifier.
            **kwargs: Reserved compatibility arguments.

        Returns:
            Enriched group information, or a basic group when an API is unavailable.
        """
        return await assemble_group(
            self,
            group_id,
            fetch=self._fetch_group,
            failure_label="[aiocqhttp] Group lookup",
        )

    async def _fetch_group(self, group: Group, resolved_group_id: str) -> Group:
        api_group_id = (
            int(resolved_group_id) if resolved_group_id.isdigit() else resolved_group_id
        )
        routing_params: dict[str, object] = {}
        if getattr(self.message_obj, "self_id", None):
            routing_params["self_id"] = self.message_obj.self_id

        await self._apply_group_info(
            group,
            resolved_group_id,
            api_group_id,
            routing_params,
        )
        if group.member_count is not None and group_member_lookup_over_cap(
            pages=1,
            members=group.member_count,
        ):
            group.members = None
            return group

        try:
            members = await self._bot.call_action(
                "get_group_member_list",
                group_id=api_group_id,
                **routing_params,
            )
        except Exception as exc:
            logger.warning(
                "[aiocqhttp] Failed to get members for group %s: %s",
                resolved_group_id,
                safe_error("", exc),
            )
            return group
        if isinstance(members, list):
            self._apply_group_members(group, members)
        return group

    async def _apply_group_info(
        self,
        group: Group,
        resolved_group_id: str,
        api_group_id: int | str,
        routing_params: dict[str, object],
    ) -> None:
        try:
            info = await self._bot.call_action(
                "get_group_info",
                group_id=api_group_id,
                **routing_params,
            )
        except Exception as exc:
            logger.warning(
                "[aiocqhttp] Failed to get group information for %s: %s",
                resolved_group_id,
                safe_error("", exc),
            )
            return
        if not isinstance(info, dict):
            return
        group.group_name = info.get("group_name") or group.group_name
        member_count = info.get("member_count")
        if member_count is None:
            return
        try:
            group.member_count = int(member_count)
        except TypeError, ValueError:
            logger.warning(
                "[aiocqhttp] Invalid member_count for group %s",
                resolved_group_id,
            )

    def _apply_group_members(self, group: Group, members: list[dict]) -> None:
        owner_id = None
        admin_ids: list[str] = []
        valid_members: list[dict] = []
        for member in members:
            if not isinstance(member, dict) or member.get("user_id") is None:
                continue
            if member.get("role") == "owner":
                owner_id = str(member["user_id"])
            if member.get("role") == "admin":
                admin_ids.append(str(member["user_id"]))
            valid_members.append(member)

        group.group_admins = admin_ids
        group.group_owner = owner_id
        member_count = len(valid_members)
        if group_member_lookup_over_cap(pages=1, members=member_count):
            group.members = None
            if group.member_count is None:
                group.member_count = member_count
            return
        group.members = [
            MessageMember(
                user_id=str(member["user_id"]),
                nickname=member.get("nickname") or member.get("card"),
            )
            for member in valid_members
        ]
        if group.member_count is None:
            group.member_count = member_count
