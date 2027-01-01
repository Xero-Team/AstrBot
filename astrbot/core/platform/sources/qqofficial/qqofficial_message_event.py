import asyncio
import base64
import copy
import os
import re
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from qqbot import (
    APIError,
    C2CMessage,
    ChannelMessage,
    Client,
    DirectMessage,
    GroupMessage,
    Interaction,
)
from qqbot.types import Markdown, MessageReceipt, UploadedFile

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    Button,
    File,
    Image,
    Mention,
    MentionAll,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import AstrBotMessage, Group, PlatformMetadata
from astrbot.core.platform.astr_message_event import (
    STREAMING_DELIVERY_ATTEMPTS_EXTRA,
    AstrMessageEvent,
)
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.send_result import DeliveryAttempt, PlatformSendResult
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import MediaResolver, file_uri_to_path, is_file_uri

from .qqofficial_group_info import get_qq_group

_INLINE_LIMIT = 5 * 1024**2
_SENTENCE_DELIMITER_PATTERN = re.compile(r"[。？！~…]+")


class QQOfficialMediaSender:
    """Share QQ chat uploads between event replies and session sends."""

    IMAGE_FILE_TYPE = 1
    VIDEO_FILE_TYPE = 2
    VOICE_FILE_TYPE = 3
    FILE_FILE_TYPE = 4

    def __init__(self, bot: Client) -> None:
        self.bot = bot
        self._bot = bot

    async def upload_group_and_c2c_image(
        self,
        image_base64: str,
        file_type: int,
        *,
        openid: str | None = None,
        group_openid: str | None = None,
    ) -> UploadedFile:
        """Send inline images and use chunked upload above the QQ inline limit."""
        if bool(group_openid) == bool(openid):
            raise ValueError("Specify one user or group")
        upload = (
            self.bot.files.upload_group if group_openid else self.bot.files.upload_c2c
        )
        target = group_openid or openid
        assert target is not None
        data = await asyncio.to_thread(base64.b64decode, image_base64, validate=True)
        ext = (
            "png"
            if data.startswith(b"\x89PNG")
            else "gif"
            if data.startswith(b"GIF8")
            else "webp"
            if data[8:12] == b"WEBP"
            else "jpg"
        )
        name = f"image.{ext}"
        if len(data) <= _INLINE_LIMIT:
            return await upload(
                target, file_type, file_data=image_base64, file_name=name
            )
        with TemporaryDirectory(dir=get_astrbot_temp_path()) as directory:
            path = Path(directory) / name
            await asyncio.to_thread(path.write_bytes, data)
            return await upload(target, file_type, path=path)

    async def upload_group_and_c2c_media(
        self,
        file_source: str,
        file_type: int,
        srv_send_msg: bool = False,
        file_name: str | None = None,
        *,
        openid: str | None = None,
        group_openid: str | None = None,
    ) -> UploadedFile:
        """Let the SDK upload a local file or a publicly reachable URL."""
        if bool(group_openid) == bool(openid):
            raise ValueError("Specify one user or group")
        upload = (
            self.bot.files.upload_group if group_openid else self.bot.files.upload_c2c
        )
        target = group_openid or openid
        assert target is not None
        if file_source.startswith(("https://", "http://")):
            return await upload(
                target,
                file_type,
                url=file_source,
                file_name=file_name,
                srv_send_msg=srv_send_msg,
            )
        path = Path(file_source)
        size = (await asyncio.to_thread(path.stat)).st_size
        if size <= _INLINE_LIMIT:
            return await upload(
                target,
                file_type,
                file_data=await asyncio.to_thread(path.read_bytes),
                file_name=file_name or path.name,
                srv_send_msg=srv_send_msg,
            )
        return await upload(
            target,
            file_type,
            path=path,
            file_name=file_name or path.name,
            srv_send_msg=srv_send_msg,
        )

    async def attach_media(
        self,
        payload: dict[str, Any],
        text: str,
        *,
        image: str | None,
        voice: str | None,
        video: str | None,
        file: str | None,
        filename: str | None,
        openid: str | None = None,
        group_openid: str | None = None,
    ) -> None:
        """Upload the one attachment in a split chat message and keep its caption."""
        if image:
            media = await self.upload_group_and_c2c_image(
                image,
                self.IMAGE_FILE_TYPE,
                openid=openid,
                group_openid=group_openid,
            )
        elif voice:
            media = await self.upload_group_and_c2c_media(
                voice,
                self.VOICE_FILE_TYPE,
                openid=openid,
                group_openid=group_openid,
            )
        elif video:
            media = await self.upload_group_and_c2c_media(
                video,
                self.VIDEO_FILE_TYPE,
                openid=openid,
                group_openid=group_openid,
            )
        elif file:
            media = await self.upload_group_and_c2c_media(
                file,
                self.FILE_FILE_TYPE,
                file_name=filename,
                openid=openid,
                group_openid=group_openid,
            )
        else:
            return
        payload.pop("markdown", None)
        payload.update(media=media, msg_type=7, content=text or None)


class QQOfficialMessageEvent(AstrMessageEvent, QQOfficialMediaSender):
    MARKDOWN_NOT_ALLOWED_ERROR = 40034012
    STREAM_MARKDOWN_NEWLINE_ERROR = 40034017
    KEYBOARD_MAX_ROWS = 5
    KEYBOARD_MAX_BUTTONS_PER_ROW = 5
    KEYBOARD_LABEL_MAX_CHARS = 10
    KEYBOARD_ACTION_DATA_MAX_BYTES = 1024

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        bot: Client,
    ) -> None:
        # Streaming support depends on the message source, not just the adapter.
        is_c2c = isinstance(message_obj.raw_message, C2CMessage)
        platform_meta = copy.copy(platform_meta)
        platform_meta.support_streaming_message = is_c2c
        super().__init__(message_str, message_obj, platform_meta, session_id)
        # Flush pending C2C text before a potentially long tool call.
        self.requires_stream_break_on_tool_start = is_c2c
        QQOfficialMediaSender.__init__(self, bot)
        self._reply_numbers = count(1)
        self.send_buffer = None
        source = getattr(message_obj, "raw_message", None)
        if isinstance(source, (C2CMessage, GroupMessage)):
            if source.author.union_openid:
                self.set_extra("union_openid", source.author.union_openid)
            if source.message_scene:
                self.set_extra("message_scene", source.message_scene)
            avatar = getattr(source.author, "avatar", None)
            if isinstance(avatar, str) and avatar.strip():
                self.set_extra("sender_avatar", avatar)
        if isinstance(source, GroupMessage):
            nickname = getattr(source.author, "member_nickname", None)
            if isinstance(nickname, str) and nickname.strip():
                self._sender_group_nickname = nickname

    def get_sender_group_nickname(self) -> str | None:
        """Get the sender's nickname in the current QQ group.

        Returns:
            The nickname supplied by the group event, or None if unavailable.
        """
        source = getattr(self.message_obj, "raw_message", None)
        if isinstance(source, GroupMessage):
            nickname = getattr(source.author, "member_nickname", None)
            if isinstance(nickname, str) and nickname.strip():
                return nickname
        return None

    async def get_user_info(self, user_openid: str) -> dict[str, Any] | None:
        """Fetch the basic profile of a QQ user on demand.

        Args:
            user_openid: The user's QQ OpenID in a C2C conversation.

        Returns:
            The profile payload, or None if the profile is unavailable.
        """
        if not user_openid.strip():
            return None

        try:
            response = await asyncio.wait_for(
                self.bot.users.get(user_openid),
                timeout=3,
            )
        except Exception as exc:
            logger.debug(
                "[QQOfficial] User info request failed: %s", type(exc).__name__
            )
            return None

        if isinstance(response, dict) and any(
            field in response
            for field in ("username", "avatar", "allow_proactive_msg", "union_openid")
        ):
            return dict(response)
        return None

    async def get_group(self, group_id: str | None = None, **kwargs) -> Group | None:
        """Get QQ group or guild-channel information for this event.

        QQ group lookups share the inbound adapter's per-client cache. Metadata
        is restricted to allowlisted bots. When the API is
        unavailable, the basic group object attached to the incoming message is
        returned so callers can still rely on the group identifier.

        Args:
            group_id: Optional QQ group OpenID or guild channel ID. Defaults to
                the current message group identifier.
            **kwargs: Reserved for compatibility with the base event API.

        Returns:
            Available group information, or ``None`` for a private event without
            an explicit group identifier.
        """
        del kwargs
        target_id = group_id or self.message_obj.group_id
        if not target_id:
            return None

        group = self.message_obj.group
        if group is None or group.group_id != target_id:
            group = Group(group_id=target_id)
        source = self.message_obj.raw_message

        if isinstance(source, GroupMessage):
            return await get_qq_group(self.bot, group)

        if isinstance(source, ChannelMessage):
            try:
                channel = await self.bot.channels.get(target_id)
                if not isinstance(channel, dict):
                    logger.warning(
                        "[QQOfficial] Channel API returned an invalid response for %s",
                        target_id,
                    )
                    return group

                group.group_name = channel.get("name") or group.group_name
                guild_id = channel.get("guild_id") or getattr(source, "guild_id", None)
                if guild_id:
                    guild = await self.bot.guilds.get(str(guild_id))
                    if isinstance(guild, dict):
                        group.group_avatar = guild.get("icon") or group.group_avatar
                        group.group_owner = guild.get("owner_id") or group.group_owner
                        member_count = guild.get("member_count")
                        if member_count is not None:
                            try:
                                group.member_count = int(member_count)
                            except TypeError, ValueError:
                                logger.warning(
                                    "[QQOfficial] Guild API returned an invalid member_count for %s",
                                    guild_id,
                                )
            except Exception as exc:
                logger.warning(
                    "[QQOfficial] Failed to get channel info for %s: %s",
                    target_id,
                    safe_error("", exc),
                )
            return group

        return group

    def _send_platform_id(self) -> str:
        platform_meta = getattr(self, "platform_meta", None)
        return str(getattr(platform_meta, "id", "") or "")

    def _send_target_id(self) -> str:
        route_identity = getattr(self, "route_identity", None)
        return str(getattr(route_identity, "target_id", "") or "")

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        self.send_buffer = message
        return await self._post_send()

    async def _close_stream_segment(self, stream_payload: dict):
        """以 state=10 收尾当前流式段；流已开但 buffer 恰好为空时补最小收尾帧。

        QQ C2C 流式协议缺 state=10 会在超时后把整段回滚到首包（#10066）：
        中间分片已把全文发完、结尾没有剩余内容时也必须补一个 "\\n" 收尾帧，
        否则客户端等不到结束帧，最终只显示首包几个字。
        """
        stream_payload["state"] = 10
        has_content = self.send_buffer is not None and any(
            (isinstance(c, Plain) and c.text) or not isinstance(c, Plain)
            for c in self.send_buffer.chain
        )
        if not has_content:
            # 只有空 Plain 的 buffer 也算空：_post_send_one 会拒掉空文本，
            # 收尾帧照样缺席（#10069 review）
            if stream_payload.get("id") is None:
                # 从未发出任何分片，无流可收
                return None
            self.send_buffer = MessageChain(chain=[Plain(text="\n")])
        return await self._post_send(stream=stream_payload)

    @staticmethod
    def _extract_self_ref_idx(message: object) -> str:
        """取本条消息自身的引用 ID（REFIDX_...），用于出站引用回复。

        QQ 官方文档：message_reference.message_id 对「非机器人发的消息」需从
        消息事件的 message_scene.ext 数组的 msg_idx 字段获取；它与 message.id
        （ROBOT1.0_...）不是同一个值，格式也不同。
        """
        try:
            raw = getattr(message, "raw_data", None)
            if not isinstance(raw, dict):
                return ""
            scene = raw.get("message_scene")
            if not isinstance(scene, dict):
                return ""
            for item in scene.get("ext") or []:
                text = str(item)
                if text.startswith("msg_idx="):
                    value = text[len("msg_idx=") :].strip()
                    if value:
                        return value
        except Exception:
            return ""
        return ""

    async def send_streaming(self, generator, use_fallback: bool = False):
        """Stream C2C replies or deliver ordinary messages for other sources.

        Args:
            generator: Message chains produced by the running agent.
            use_fallback: Whether non-C2C replies are sent at sentence boundaries.

        Raises:
            ValueError: If the event lacks a routable QQ message source or target.
            Exception: Propagates delivery or generator errors after clearing
                the accumulated buffer.
        """
        source = self.message_obj.raw_message
        if not isinstance(source, C2CMessage):
            return await self.send_non_streaming_response(
                generator,
                use_fallback=use_fallback,
                sentence_delimiter_pattern=_SENTENCE_DELIMITER_PATTERN,
            )

        # QQ C2C 流式协议：开始/中间分片使用 state=1，结束分片使用 state=10
        stream_payload = {"state": 1, "id": None, "index": 0, "reset": False}
        last_edit_time = 0  # 上次发送分片的时间
        throttle_interval = 1  # 分片间最短间隔 (秒)
        attempts: list[DeliveryAttempt] = []

        def _record_segment(ret) -> None:
            if ret is None:
                return
            if isinstance(ret, PlatformSendResult):
                attempts.extend(ret.to_delivery_attempts())
                return
            message_id = self._extract_response_message_id(ret)
            attempts.append(
                DeliveryAttempt(
                    status="accepted",
                    message_count=1,
                    message_ids=(message_id,) if message_id is not None else (),
                )
            )

        try:
            async for chain in generator:
                # ---- C2C 流式场景 ----

                # tool_call break 信号：工具开始执行，先把已有 buffer 以 state=10 结束当前流式段
                if chain.type == "break":
                    if (self.send_buffer and self.send_buffer.chain) or (
                        stream_payload.get("id") is not None
                    ):
                        segment_ret = await self._close_stream_segment(stream_payload)
                        _record_segment(segment_ret)
                        ret_id = self._extract_response_message_id(segment_ret)
                        if ret_id is not None:
                            stream_payload["id"] = ret_id
                    # 重置 stream_payload，为下一段流式做准备
                    stream_payload = {
                        "state": 1,
                        "id": None,
                        "index": 0,
                        "reset": False,
                    }
                    last_edit_time = 0
                    continue

                # Buttons and rich media go to the ordinary endpoint. Never use
                # its message ID to continue a stream (including after a tool).
                is_text = all(isinstance(component, Plain) for component in chain.chain)
                if not is_text:
                    if (self.send_buffer and self.send_buffer.chain) or (
                        stream_payload.get("id") is not None
                    ):
                        segment_ret = await self._close_stream_segment(stream_payload)
                        _record_segment(segment_ret)
                    stream_payload = {
                        "state": 1,
                        "id": None,
                        "index": 0,
                        "reset": False,
                    }
                    last_edit_time = 0
                    ordinary_ret = await self.send(chain)
                    _record_segment(ordinary_ret)
                    continue

                # Keep an owned copy: a reused stream delta must not mutate
                # previously buffered text.
                self._append_stream_delta(chain)

                # 节流：按时间间隔发送中间分片
                current_time = asyncio.get_running_loop().time()
                if current_time - last_edit_time >= throttle_interval:
                    intermediate_ret = await self._post_send(stream=stream_payload)
                    _record_segment(intermediate_ret)
                    stream_payload["index"] += 1
                    ret_id = self._extract_response_message_id(intermediate_ret)
                    if ret_id is not None:
                        stream_payload["id"] = ret_id
                    last_edit_time = asyncio.get_running_loop().time()
                    self.send_buffer = None  # 清空已发送的分片，避免下次重复发送旧内容

            # 结束流式对话，发送 buffer 中剩余内容（空尾也要补收尾帧）
            final_ret = await self._close_stream_segment(stream_payload)
            _record_segment(final_ret)

        except asyncio.CancelledError:
            await self._publish_streaming_attempts(attempts)
            raise
        except Exception as e:
            logger.error(f"Error sending streaming message: {e}", exc_info=True)
            await self._publish_streaming_attempts(attempts)
            raise
        finally:
            # Clear accumulated buffer to prevent replaying an already-posted prefix
            self.send_buffer = None

        result = (
            PlatformSendResult.from_delivery_attempts(
                attempts,
                platform_id=self._send_platform_id(),
                target=self._send_target_id(),
            )
            if attempts
            else self._streaming_send_result()
        )
        return await self._record_streaming_send(result)

    async def _publish_streaming_attempts(
        self,
        attempts: list[DeliveryAttempt],
    ) -> None:
        """Publish already submitted stream segments when streaming aborts."""
        if not attempts:
            return
        self.set_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA, tuple(attempts))
        result = PlatformSendResult.from_delivery_attempts(
            attempts,
            platform_id=self._send_platform_id(),
            target=self._send_target_id(),
        )
        await self._record_streaming_send(result)

    def _streaming_send_result(self) -> PlatformSendResult:
        """Build a receipt when no final QQ response object is available."""
        platform_meta = getattr(self, "platform_meta", None)
        route_identity = getattr(self, "route_identity", None)
        return PlatformSendResult(
            platform_id=getattr(platform_meta, "id", ""),
            success=False,
            target=getattr(route_identity, "target_id", ""),
            status="skipped",
        )

    def _append_stream_delta(self, chain: MessageChain) -> None:
        """Append a stream delta without retaining caller-owned components.

        Some stream generators mutate and yield the same ``MessageChain`` more
        than once. Holding that chain by reference corrupts the accumulated
        response (most visibly by losing its leading text).
        """
        if not self.send_buffer:
            self.send_buffer = MessageChain(
                use_t2i_=chain.use_t2i_,
                use_markdown_=chain.use_markdown_,
                type=chain.type,
            )
        for component in chain.chain:
            if isinstance(component, Plain):
                self.send_buffer.chain.append(Plain(text=component.text))
            else:
                self.send_buffer.chain.append(copy.deepcopy(component))

    @staticmethod
    def _extract_response_message_id(ret) -> str | None:
        """兼容 SDK 返回 dict、对象或 PlatformSendResult 等形态。"""
        if ret is None:
            return None
        if isinstance(ret, PlatformSendResult):
            return ret.message_id
        if isinstance(ret, dict):
            ret_id = ret.get("id") or ret.get("message_id")
        else:
            ret_id = getattr(ret, "message_id", None)
            if ret_id is None:
                ret_id = getattr(ret, "id", None)
        return str(ret_id) if ret_id is not None else None

    @staticmethod
    def _split_message_chain_by_media(message: MessageChain) -> list[MessageChain]:
        chunks: list[MessageChain] = []
        current_chain = []
        current_has_media = False

        for component in message.chain:
            is_media = isinstance(component, Image | Record | Video | File)
            if is_media and current_has_media:
                chunks.append(message.derive(current_chain))
                current_chain = []
                current_has_media = False

            current_chain.append(component)
            current_has_media = current_has_media or is_media

        if current_chain or not message.chain:
            chunks.append(message.derive(current_chain))

        return chunks

    async def _post_send(self, stream: dict | None = None):
        buffer = self.send_buffer
        if not buffer:
            return None

        message_chains = self._split_message_chain_by_media(buffer)
        stream_for_chain = stream if len(message_chains) == 1 else None

        ret = None
        try:
            for message_chain in message_chains:
                ret = await self._post_send_one(message_chain, stream_for_chain)
        finally:
            if self.send_buffer is buffer:
                self.send_buffer = None

        return ret

    def _build_base_payload(
        self,
        plain_text: str,
        source: object,
        message_to_send: MessageChain,
    ) -> dict:
        """Build the common QQ payload before route-specific media handling."""
        if getattr(message_to_send, "use_markdown_", None) is False:
            payload: dict = {
                "content": plain_text,
                "msg_type": 0,
            }
        else:
            payload = {
                "markdown": Markdown(content=plain_text) if plain_text else None,
                "msg_type": 2,
            }
        if isinstance(source, Interaction):
            if source.event_id:
                payload["event_id"] = source.event_id
        elif message_id := getattr(self.message_obj, "message_id", None):
            payload["msg_id"] = message_id
        if not isinstance(source, ChannelMessage | DirectMessage) and not (
            isinstance(source, Interaction) and source.scene == "guild"
        ):
            payload["msg_seq"] = next(self._reply_numbers)
        return payload

    @staticmethod
    def _media_upload_target(source: object) -> dict[str, str]:
        """Select the v2 upload target for group and C2C messages."""
        if isinstance(source, GroupMessage):
            if not source.group_openid:
                raise ValueError("[QQOfficial] Group reply has no group_openid.")
            return {"group_openid": source.group_openid}
        if isinstance(source, Interaction):
            if source.scene == "group":
                if not source.group_openid:
                    raise ValueError("[QQOfficial] Group reply has no group_openid.")
                return {"group_openid": source.group_openid}
            if not source.user_openid:
                raise ValueError("[QQOfficial] C2C reply has no user_openid.")
            return {"openid": source.user_openid}
        if isinstance(source, C2CMessage):
            openid = source.author.user_openid or source.sender_id
            if not openid:
                raise ValueError("[QQOfficial] C2C reply has no user_openid.")
            return {"openid": openid}
        raise ValueError(
            f"[QQOfficial] Unsupported message source type: {type(source).__name__}"
        )

    @staticmethod
    def _write_media_payload(
        payload: dict, media: UploadedFile | dict | Any, plain_text: str
    ) -> None:
        """Make an uploaded v2 media item the message payload body."""
        payload["media"] = media
        payload["msg_type"] = 7
        payload.pop("markdown", None)
        payload["content"] = plain_text or None

    async def _apply_group_or_c2c_media(
        self,
        payload: dict,
        plain_text: str,
        media_values: tuple[Any, ...],
        upload_target: dict[str, str],
    ) -> None:
        """Upload rich media in the established image-to-file priority order."""
        (
            image_base64,
            _image_path,
            record_file_path,
            video_file_source,
            file_source,
            file_name,
        ) = media_values
        if image_base64:
            if group_openid := upload_target.get("group_openid"):
                uploaded = await self.upload_group_and_c2c_image(
                    image_base64,
                    self.IMAGE_FILE_TYPE,
                    group_openid=group_openid,
                )
            else:
                uploaded = await self.upload_group_and_c2c_image(
                    image_base64,
                    self.IMAGE_FILE_TYPE,
                    openid=upload_target["openid"],
                )
            self._write_media_payload(payload, uploaded, plain_text)

        for source, file_type, file_name_value in (
            (record_file_path, self.VOICE_FILE_TYPE, None),
            (video_file_source, self.VIDEO_FILE_TYPE, None),
            (file_source, self.FILE_FILE_TYPE, file_name),
        ):
            if not source:
                continue
            if group_openid := upload_target.get("group_openid"):
                uploaded = await self.upload_group_and_c2c_media(
                    source,
                    file_type,
                    file_name=file_name_value,
                    group_openid=group_openid,
                )
            else:
                uploaded = await self.upload_group_and_c2c_media(
                    source,
                    file_type,
                    file_name=file_name_value,
                    openid=upload_target["openid"],
                )
            if uploaded:
                self._write_media_payload(payload, uploaded, plain_text)

    async def _send_c2c_payload(
        self,
        openid: str,
        payload: dict,
        plain_text: str,
        stream: dict | None,
    ):
        """Send a C2C payload, passing stream data only to the v2 stream API."""
        if stream:

            async def send_func(retry_payload: dict):
                return await self.post_c2c_message(
                    openid=openid,
                    **retry_payload,
                    stream=stream,
                )
        else:

            async def send_func(retry_payload: dict):
                return await self.post_c2c_message(
                    openid=openid,
                    **retry_payload,
                )

        return await self._send_with_markdown_fallback(
            send_func=send_func,
            payload=payload,
            plain_text=plain_text,
            stream=stream,
        )

    async def _post_send_one(
        self,
        message_to_send: MessageChain,
        stream: dict | None = None,
    ):
        if not message_to_send or not message_to_send.chain:
            return None

        source = self.message_obj.raw_message
        if not isinstance(
            source,
            ChannelMessage | GroupMessage | DirectMessage | C2CMessage | Interaction,
        ):
            raise ValueError(
                f"[QQOfficial] Cannot send reply: unsupported raw_message type {type(source).__name__}"
            )

        plain_text, *media_values = await QQOfficialMessageEvent._parse_to_qqofficial(
            message_to_send,
            allow_at_everyone=isinstance(source, GroupMessage | ChannelMessage)
            or (isinstance(source, Interaction) and source.scene in ("group", "guild")),
        )
        keyboard = None
        if any(isinstance(part, ActionRow) for part in message_to_send.chain):
            keyboard = await asyncio.to_thread(
                QQOfficialMessageEvent._parse_keyboard, message_to_send
            )
        if keyboard and not plain_text:
            plain_text = next(
                (
                    row.fallback_text
                    for row in message_to_send.chain
                    if isinstance(row, ActionRow) and row.fallback_text
                ),
                "",
            ) or " / ".join(
                button.label
                for row in message_to_send.chain
                if isinstance(row, ActionRow)
                for button in row.buttons
            )
        record_file_path = media_values[2]
        if record_file_path:
            self.track_temporary_local_file(record_file_path)
        if (
            not plain_text
            and not media_values[1]
            and not _has_group_or_c2c_media(media_values)
            and not keyboard
        ):
            return None

        if stream and _has_group_or_c2c_media(media_values):
            logger.debug("[QQOfficial] 检测到富媒体，降级为非流式发送。")
            stream = None
        if (
            stream
            and stream.get("state") == 10
            and plain_text
            and not plain_text.endswith("\n")
        ):
            plain_text += "\n"

        payload = self._build_base_payload(plain_text, source, message_to_send)
        if keyboard:
            payload["keyboard"] = keyboard

        # 出站引用回复：消息链里存在 Reply 组件时填 message_reference。
        _reply_id = next(
            (
                str(_component.id).strip()
                for _component in (getattr(message_to_send, "chain", None) or [])
                if isinstance(_component, Reply) and str(_component.id or "").strip()
            ),
            "",
        )
        if _reply_id:
            # 调用方已经给出 REFIDX_... 时直接使用（插件可借此引用任意消息）；
            # 否则回退到本条消息自身的 msg_idx。注意 message.id（ROBOT1.0_...）
            # 不可直接用作 message_reference.message_id。
            if isinstance(source, GroupMessage | C2CMessage):
                _ref_idx = (
                    _reply_id
                    if _reply_id.startswith("REFIDX_")
                    else QQOfficialMessageEvent._extract_self_ref_idx(
                        self.message_obj.raw_message
                    )
                )
            else:
                _ref_idx = _reply_id
            if _ref_idx:
                payload["message_reference"] = {"message_id": _ref_idx}

        if isinstance(source, GroupMessage | C2CMessage) or (
            isinstance(source, Interaction) and source.scene in ("group", "c2c")
        ):
            upload_target = self._media_upload_target(source)
            await self._apply_group_or_c2c_media(
                payload,
                plain_text,
                tuple(media_values),
                upload_target,
            )
            if "group_openid" in upload_target:
                group_openid = upload_target["group_openid"]
                ret = await self._send_with_markdown_fallback(
                    send_func=lambda retry_payload: self.bot.messages.send_group(
                        group_openid=group_openid,
                        **retry_payload,
                    ),
                    payload=payload,
                    plain_text=plain_text,
                    stream=stream,
                )
            else:
                openid = upload_target["openid"]
                ret = await self._send_c2c_payload(
                    openid,
                    payload,
                    plain_text,
                    stream,
                )
                logger.debug(f"Message sent to C2C: {ret}")
        elif isinstance(source, ChannelMessage) or (
            isinstance(source, Interaction) and source.scene == "guild"
        ):
            if not source.channel_id:
                raise ValueError("[QQOfficial] Channel reply has no channel_id.")
            if media_values[1]:
                payload["file_image"] = media_values[1]
            elif media_values[0]:
                payload["file_image"] = base64.b64decode(media_values[0])
            payload.pop("msg_type", None)
            payload.pop("msg_seq", None)
            ret = await self._send_with_markdown_fallback(
                send_func=lambda retry_payload: self.bot.messages.send_channel(
                    channel_id=source.channel_id,
                    **retry_payload,
                ),
                payload=payload,
                plain_text=plain_text,
                stream=stream,
            )
        else:
            if not getattr(source, "guild_id", None):
                raise ValueError("[QQOfficial] Direct message reply has no guild_id.")
            if media_values[1]:
                payload["file_image"] = media_values[1]
            elif media_values[0]:
                payload["file_image"] = base64.b64decode(media_values[0])
            payload.pop("msg_type", None)
            payload.pop("msg_seq", None)
            ret = await self._send_with_markdown_fallback(
                send_func=lambda retry_payload: self.bot.messages.send_dm(
                    guild_id=source.guild_id,
                    **retry_payload,
                ),
                payload=payload,
                plain_text=plain_text,
                stream=stream,
            )

        message_id = self._extract_response_message_id(ret)
        result = PlatformSendResult(
            platform_id=self._send_platform_id(),
            success=True,
            target=self._send_target_id(),
            message_count=1,
            message_id=message_id,
            message_ids=(message_id,) if message_id is not None else (),
            status="accepted",
        )
        if stream is not None:
            # Streaming segments are aggregated by send_streaming() into one
            # receipt; an intermediate state=1 chunk is not delivered output.
            return result
        send_result = await self._record_send(message_to_send, outcome=result)
        if not isinstance(send_result, PlatformSendResult):
            return send_result
        return send_result

    @staticmethod
    async def _send_with_markdown_fallback(
        send_func,
        payload: dict,
        plain_text: str,
        stream: dict | None = None,
    ):
        try:
            return await send_func(payload)
        except APIError as err:
            # Change the request only on explicit reference errors. Quota,
            # rejection, timeouts and permission failures must propagate.
            if (payload.get("msg_id") or payload.get("event_id")) and err.code in {
                304026,
                304027,
                40034005,
                40034025,
                40034026,
                40034036,
            }:
                proactive = payload.copy()
                proactive.pop("msg_id", None)
                proactive.pop("event_id", None)
                try:
                    return await send_func(proactive)
                except APIError as followup:
                    # Further Markdown fallback must use the accepted reply mode.
                    err = followup
                    payload = proactive

            if (
                stream
                and err.code == QQOfficialMessageEvent.STREAM_MARKDOWN_NEWLINE_ERROR
            ):
                retry_payload = payload.copy()

                markdown_payload = retry_payload.get("markdown")
                if isinstance(markdown_payload, dict):
                    md_content = cast(str, markdown_payload.get("content", "") or "")
                    if md_content and not md_content.endswith("\n"):
                        retry_payload["markdown"] = {"content": md_content + "\n"}

                content = cast(str | None, retry_payload.get("content"))
                if content and not content.endswith("\n"):
                    retry_payload["content"] = content + "\n"

                logger.warning(
                    "[QQOfficial] 流式 markdown 分片换行校验失败，已修正后重试一次。"
                )
                return await send_func(retry_payload)

            if (
                err.code
                not in {50056, QQOfficialMessageEvent.MARKDOWN_NOT_ALLOWED_ERROR}
                or not payload.get("markdown")
                or not plain_text
            ):
                raise

            logger.warning(
                "[QQOfficial] markdown 发送被拒绝，回退到 content 模式重试。"
            )
            fallback_payload = payload.copy()
            fallback_payload.pop("markdown", None)
            fallback_payload["content"] = plain_text
            if fallback_payload.get("msg_type") == 2:
                fallback_payload["msg_type"] = 0
            if stream:
                fallback_content = cast(str, fallback_payload.get("content") or "")
                if fallback_content and not fallback_content.endswith("\n"):
                    fallback_payload["content"] = fallback_content + "\n"
            return await send_func(fallback_payload)

    async def post_c2c_message(
        self,
        openid: str,
        *,
        stream: dict | None = None,
        **payload: Any,
    ) -> MessageReceipt:
        """Route ordinary messages and incremental text to their respective APIs."""
        if stream is None:
            return await self.bot.messages.send_c2c(openid, **payload)
        markdown = payload.get("markdown")
        content_raw = (
            markdown.get("content", "")
            if isinstance(markdown, dict)
            else markdown
            if isinstance(markdown, str)
            else payload.get("content") or ""
        )
        content_type = "markdown" if markdown else "text"
        receipt = await self.bot.messages.send_stream(
            openid,
            cast(str, content_raw),
            index=stream["index"],
            input_state=stream["state"],
            stream_msg_id=stream.get("id"),
            content_type=cast(Any, stream.get("content_type", content_type)),
            msg_id=payload.get("msg_id"),
            event_id=payload.get("event_id"),
            msg_seq=payload.get("msg_seq"),
        )
        stream.setdefault("content_type", content_type)
        return receipt

    @staticmethod
    def _parse_keyboard(message_chain: MessageChain) -> dict | None:
        """Convert portable action rows into a QQ inline keyboard.

        Args:
            message_chain: Portable message chain containing action rows.

        Returns:
            QQ keyboard payload, or None when no action rows are present.

        Raises:
            ValueError: The keyboard exceeds QQ limits or contains invalid data.
        """
        action_rows = [
            component
            for component in message_chain.chain
            if isinstance(component, ActionRow) and component.buttons
        ]
        if not action_rows:
            return None
        if len(action_rows) > QQOfficialMessageEvent.KEYBOARD_MAX_ROWS:
            raise ValueError("QQ inline keyboards support at most 5 rows.")

        rows = []
        button_ids: set[str] = set()
        style_map = {
            Button.Style.DEFAULT: 0,
            Button.Style.PRIMARY: 3,
            Button.Style.SUCCESS: 1,
            Button.Style.DANGER: 0,
        }
        for row in action_rows:
            if len(row.buttons) > QQOfficialMessageEvent.KEYBOARD_MAX_BUTTONS_PER_ROW:
                raise ValueError("QQ inline keyboard rows support at most 5 buttons.")
            buttons = []
            for button in row.buttons:
                if not button.id or button.id in button_ids:
                    raise ValueError(
                        "QQ inline keyboard button IDs must be non-empty and unique."
                    )
                if not button.label:
                    raise ValueError(
                        "QQ inline keyboard button labels cannot be empty."
                    )
                button_ids.add(button.id)

                if isinstance(button.action, Button.CallbackAction):
                    action_type = 1
                    action_data = encode_button_callback(
                        button.id, button.action.data, expires_at=row.action_expires_at
                    )
                elif isinstance(button.action, Button.UrlAction):
                    action_type = 0
                    action_data = button.action.url
                else:
                    raise ValueError("Unsupported QQ inline keyboard button action.")
                if (
                    len(action_data.encode("utf-8"))
                    > QQOfficialMessageEvent.KEYBOARD_ACTION_DATA_MAX_BYTES
                ):
                    raise ValueError(
                        "QQ inline keyboard button action data exceeds 1024 bytes."
                    )

                buttons.append(
                    {
                        "id": button.id,
                        "render_data": {
                            "label": button.label[
                                : QQOfficialMessageEvent.KEYBOARD_LABEL_MAX_CHARS
                            ],
                            "visited_label": button.label[
                                : QQOfficialMessageEvent.KEYBOARD_LABEL_MAX_CHARS
                            ],
                            "style": style_map[button.style],
                        },
                        "action": {
                            "type": action_type,
                            "permission": {"type": 2},
                            "data": action_data,
                        },
                    }
                )
            rows.append({"buttons": buttons})
        return {"content": {"rows": rows}}

    @staticmethod
    async def _parse_to_qqofficial(
        message: MessageChain,
        allow_at_everyone: bool = False,
    ):
        plain_text = ""
        image_base64 = None  # only one img supported
        image_file_path = None
        record_file_path = None
        video_file_source = None
        file_source = None
        file_name = None
        for i in message.chain:
            if isinstance(i, Plain):
                plain_text += i.text
            elif isinstance(i, Image) and not image_base64:
                if not i.file:
                    raise ValueError("Unsupported image file format")
                image_is_local = is_file_uri(i.file)
                if not image_is_local:
                    try:
                        image_is_local = os.path.exists(i.file)
                    except OSError:
                        image_is_local = False
                resolver = MediaResolver(i.file, media_type="image")
                if image_is_local:
                    async with resolver.as_path() as resolved:
                        image_file_path = str(resolved.path.resolve())
                        image_base64 = resolved.to_base64()
                else:
                    image_base64 = await resolver.to_base64()
            elif isinstance(i, Record):
                record_ref = i.url or i.file
                if record_ref:
                    try:
                        record_file_path = await MediaResolver(
                            record_ref,
                            media_type="audio",
                            default_suffix=".wav",
                        ).to_path(
                            target_format="tencent_silk",
                        )
                    except Exception as e:
                        logger.error(f"处理语音时出错: {e}")
                        record_file_path = None
            elif isinstance(i, Video) and not video_file_source:
                if is_file_uri(i.file):
                    video_file_source = file_uri_to_path(i.file)
                else:
                    video_file_source = i.file
            elif isinstance(i, File) and not file_source:
                file_name = i.name
                if i.file_:
                    file_path = i.file_
                    if is_file_uri(file_path):
                        file_path = file_uri_to_path(file_path)
                    file_source = file_path
                elif i.url:
                    file_source = i.url
            elif isinstance(i, MentionAll):
                if allow_at_everyone:
                    plain_text += "<qqbot-at-everyone />"
                else:
                    logger.debug("qq_official 忽略 MentionAll")
            elif isinstance(i, Mention):
                target_id = str(i.target) if i.target else ""
                if target_id and target_id != "all":
                    plain_text += f'<qqbot-at-user id="{target_id}" />'
            else:
                logger.debug(f"qq_official 忽略 {i.type}")
        return (
            plain_text,
            image_base64,
            image_file_path,
            record_file_path,
            video_file_source,
            file_source,
            file_name,
        )


def _has_group_or_c2c_media(media_values: list[Any] | tuple[Any, ...]) -> bool:
    """Return whether parsed media requires the v2 upload API."""
    image_base64, _image_path, record_file_path, video_file_source, file_source, _ = (
        media_values
    )
    return bool(image_base64 or record_file_path or video_file_source or file_source)
