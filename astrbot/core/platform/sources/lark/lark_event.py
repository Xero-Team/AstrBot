import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext

import httpx
import lark_oapi as lark
from lark_oapi.api.cardkit.v1 import (
    ContentCardElementRequest,
    ContentCardElementRequestBody,
    CreateCardRequest,
    CreateCardRequestBody,
    SettingsCardRequest,
    SettingsCardRequestBody,
)
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageReactionRequest,
    CreateMessageReactionRequestBody,
    Emoji,
    GetChatMembersRequest,
    GetMessageRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    Button,
    File,
    Json,
    Mention,
    MentionAll,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.components import Image as AstrBotImage
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import Group, MessageMember, MessageType
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import group_member_lookup_over_cap
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import (
    MediaResolver,
    convert_audio_to_opus,
    convert_video_format,
    get_media_duration,
)
from astrbot.core.utils.session_lock import SessionLockManager

from .lark_group_info import get_lark_group

LARK_IMAGE_MAX_BYTES = 10 * 1024 * 1024
LARK_FILE_MAX_BYTES = 30 * 1024 * 1024
_LARK_IMAGE_MAX_LABEL = "10 MB"
_LARK_FILE_MAX_LABEL = "30 MB"
_STREAMING_CLOSE_MAX_ATTEMPTS = 3
_STREAMING_CLOSE_RETRY_DELAY_SECONDS = 0.25
_REPLY_TARGET_LOOKUP_TIMEOUT_SECONDS = 3.0


async def _send_with_retry[RequestT, ResponseT](
    send: Callable[[RequestT], Awaitable[ResponseT]], request: RequestT
) -> ResponseT:
    """Retry only connection failures, preserving the prepared message and UUID."""
    for delay in (0.5, 1.5):
        try:
            return await send(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning(
                "[Lark] Message connection failed (%s), retrying in %.1fs",
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)
    return await send(request)


class LarkMessageEvent(AstrMessageEvent):
    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        bot: lark.Client,
        send_locks: SessionLockManager | None = None,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._bot = bot
        self._send_locks = send_locks

    def _reply_send_lock(self) -> AbstractAsyncContextManager[None]:
        if self._send_locks is None:
            return nullcontext()
        if self.message_obj.type == MessageType.GROUP_MESSAGE:
            receive_id = self.get_group_id() or self.session_id
            return self._send_locks.acquire_lock(f"chat_id:{receive_id}")
        receive_id = self.get_sender_id() or self.session_id
        # Match LarkPlatformAdapter.send_by_session, which routes chat IDs as
        # chat_id and open IDs as open_id.
        id_type = "chat_id" if receive_id.startswith("oc_") else "open_id"
        return self._send_locks.acquire_lock(f"{id_type}:{receive_id}")

    async def get_group(
        self,
        group_id: str | None = None,
        **kwargs,
    ) -> Group | None:
        """Get cached Lark chat details and fetch its current members.

        Args:
            group_id: Chat ID to query. Defaults to the current chat ID.
            **kwargs: Reserved for platform-compatible query options.

        Returns:
            Enriched group details, a basic group when the API is unavailable, or
            ``None`` when no chat ID can be resolved.
        """
        resolved_group_id = str(group_id or self.get_group_id())
        if not resolved_group_id:
            return None

        basic_group = Group.from_inbound(self.message_obj.group, resolved_group_id)

        group = await get_lark_group(self._bot, basic_group)
        if group is None:
            return basic_group

        if self._bot.im is None:
            logger.warning("[Lark] IM API is unavailable while getting members")
            return group

        group.members = None
        members: list[MessageMember] = []
        members_complete = False
        page_token: str | None = None
        page_count = 0
        try:
            while True:
                if group_member_lookup_over_cap(
                    pages=page_count + 1,
                    members=len(members),
                ):
                    members_complete = False
                    members = []
                    break
                request_builder = (
                    GetChatMembersRequest.builder()
                    .chat_id(resolved_group_id)
                    .member_id_type("open_id")
                    .page_size(100)
                )
                if page_token:
                    request_builder.page_token(page_token)
                members_response = await self._bot.im.v1.chat_members.aget(
                    request_builder.build(),
                )
                if not members_response.success() or members_response.data is None:
                    logger.warning(
                        "[Lark] Failed to get members for chat %s (%s): %s",
                        resolved_group_id,
                        members_response.code,
                        members_response.msg,
                    )
                    break

                members_data = members_response.data
                page_count += 1
                page_items = [
                    MessageMember(
                        user_id=member.member_id,
                        nickname=member.name,
                    )
                    for member in members_data.items or []
                    if member.member_id
                ]
                if group_member_lookup_over_cap(
                    pages=page_count,
                    members=len(members) + len(page_items),
                ):
                    members_complete = False
                    members = []
                    if (
                        group.member_count is None
                        and members_data.member_total is not None
                    ):
                        group.member_count = members_data.member_total
                    break
                members.extend(page_items)
                if group.member_count is None and members_data.member_total is not None:
                    group.member_count = members_data.member_total

                if getattr(members_data, "trigger_security_conf_limit", False):
                    logger.warning(
                        "[Lark] Member list for chat %s was truncated by its security policy",
                        resolved_group_id,
                    )
                    members_complete = False
                    members = []
                    break

                page_token = members_data.page_token
                if not members_data.has_more or not page_token:
                    members_complete = True
                    break
        except Exception as exc:
            logger.warning(
                "[Lark] Failed to get members for chat %s: %s",
                resolved_group_id,
                safe_error("", exc),
            )

        group.members = members if members_complete else None
        return group

    @staticmethod
    async def _send_im_message(
        lark_client: lark.Client,
        *,
        content: str,
        msg_type: str,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> bool:
        """Send one IM message with connection retries and private chat fallback.

        Args:
            lark_client: Lark API client.
            content: JSON-encoded message content.
            msg_type: Lark message type.
            reply_message_id: Message to reply to, when sending a reply.
            receive_id: Recipient for proactive messages.
            receive_id_type: Recipient ID type for proactive messages.
            fallback_chat_id: Known private chat to use if open ID is rejected.
            reply_in_thread: Whether a reply should be posted in the Lark thread.
            raise_on_reply_failure: Raise when a reply send fails instead of
                returning False.

        Returns:
            Whether the message was delivered.

        Raises:
            RuntimeError: A proactive send fails, including its fallback attempt,
                or a quoted send fails when failures must be raised.
            ValueError: A proactive send has no recipient or recipient ID type.
        """
        if lark_client.im is None:
            if not reply_message_id or raise_on_reply_failure:
                raise RuntimeError("[Lark] IM API client is not initialized")
            logger.error("[Lark] API Client im 模块未初始化")
            return False

        if reply_message_id:
            request = (
                ReplyMessageRequest.builder()
                .message_id(reply_message_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .content(content)
                    .msg_type(msg_type)
                    .uuid(str(uuid.uuid4()))
                    .reply_in_thread(reply_in_thread)
                    .build()
                )
                .build()
            )
            response = await _send_with_retry(lark_client.im.v1.message.areply, request)
        else:
            from lark_oapi.api.im.v1 import (
                CreateMessageRequest,
                CreateMessageRequestBody,
            )

            if receive_id_type is None or receive_id is None:
                raise ValueError(
                    "[Lark] Proactive messages require receive_id and receive_id_type"
                )

            message_uuid = str(uuid.uuid4())
            request = (
                CreateMessageRequest.builder()
                .receive_id_type(receive_id_type)
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(receive_id)
                    .content(content)
                    .msg_type(msg_type)
                    .uuid(message_uuid)
                    .build()
                )
                .build()
            )
            response = await _send_with_retry(
                lark_client.im.v1.message.acreate, request
            )
            if (
                not response.success()
                and receive_id_type == "open_id"
                and fallback_chat_id
            ):
                logger.warning(
                    "[Lark] Open ID send failed (%s): %s; retrying with private chat ID",
                    response.code,
                    response.msg,
                )
                # Retry only this rejected message, preserving its deduplication UUID.
                fallback_request = (
                    CreateMessageRequest.builder()
                    .receive_id_type("chat_id")
                    .request_body(
                        CreateMessageRequestBody.builder()
                        .receive_id(fallback_chat_id)
                        .content(content)
                        .msg_type(msg_type)
                        .uuid(message_uuid)
                        .build()
                    )
                    .build()
                )
                response = await _send_with_retry(
                    lark_client.im.v1.message.acreate, fallback_request
                )

        if not response.success():
            if not reply_message_id:
                raise RuntimeError(
                    f"[Lark] Message send failed ({response.code}): {response.msg}"
                )
            if raise_on_reply_failure:
                raise RuntimeError(
                    f"[Lark] Message reply failed ({response.code}): {response.msg}"
                )
            logger.error(f"[Lark] 发送飞书消息失败({response.code}): {response.msg}")
            return False

        return True

    @staticmethod
    async def _upload_lark_file(
        lark_client: lark.Client,
        *,
        path: str,
        file_type: str,
        duration: int | None = None,
    ) -> str | None:
        """上传文件到飞书的通用辅助函数

        Args:
            lark_client: 飞书客户端
            path: 文件路径
            file_type: 文件类型（stream/opus/mp4等）
            duration: 媒体时长（毫秒），可选

        Returns:
            成功返回file_key，失败返回None
        """
        if not path or not os.path.exists(path):
            logger.error(f"[Lark] 文件不存在: {path}")
            return None

        max_bytes = (
            LARK_IMAGE_MAX_BYTES if file_type == "image" else LARK_FILE_MAX_BYTES
        )
        try:
            file_size = os.path.getsize(path)
        except OSError as e:
            logger.error(f"[Lark] 无法读取文件大小: {path}: {e}")
            return None
        if file_size > max_bytes:
            logger.warning(
                "[Lark] 文件超出飞书上传大小限制，跳过上传: type=%s size=%d max=%d path=%s",
                file_type,
                file_size,
                max_bytes,
                path,
            )
            return None

        if lark_client.im is None:
            logger.error("[Lark] API Client im 模块未初始化，无法上传文件")
            return None

        try:
            with open(path, "rb") as file_obj:
                body_builder = (
                    CreateFileRequestBody.builder()
                    .file_type(file_type)
                    .file_name(os.path.basename(path))
                    .file(file_obj)
                )
                if duration is not None:
                    body_builder.duration(duration)

                request = (
                    CreateFileRequest.builder()
                    .request_body(body_builder.build())
                    .build()
                )
                response = await lark_client.im.v1.file.acreate(request)

                if not response.success():
                    logger.error(
                        f"[Lark] 无法上传文件({response.code}): {response.msg}"
                    )
                    return None

                if response.data is None:
                    logger.error("[Lark] 上传文件成功但未返回数据(data is None)")
                    return None

                file_key = response.data.file_key
                logger.debug(f"[Lark] 文件上传成功: {file_key}")
                return file_key

        except Exception as e:
            logger.error(f"[Lark] 无法打开或上传文件: {e}")
            return None

    @staticmethod
    async def _convert_to_lark(message: MessageChain, lark_client: lark.Client) -> list:
        ret = []
        _stage = []
        for comp in message.chain:
            if isinstance(comp, Plain):
                _stage.append({"tag": "md", "text": comp.text})
            elif isinstance(comp, MentionAll):
                _stage.append({"tag": "at", "user_id": "all", "style": []})
            elif isinstance(comp, Mention):
                if comp.is_everyone_sentinel():
                    _stage.append({"tag": "md", "text": "@all"})
                else:
                    _stage.append({"tag": "at", "user_id": comp.target, "style": []})
            elif isinstance(comp, Reply):
                # 引用由回复接口的 message_id 完成，链内 Reply 只是引用目标标记。
                continue
            elif isinstance(comp, AstrBotImage):
                if not comp.file:
                    logger.error("[Lark] 图片路径为空，无法上传")
                    _stage.append({"tag": "md", "text": "[image unavailable]"})
                    continue

                try:
                    async with MediaResolver(
                        comp.file,
                        media_type="image",
                    ).as_path() as image:
                        try:
                            image_size = image.path.stat().st_size
                        except OSError as e:
                            logger.error(f"[Lark] 无法读取图片大小: {e}")
                            _stage.append({"tag": "md", "text": "[image unavailable]"})
                            continue
                        if image_size > LARK_IMAGE_MAX_BYTES:
                            logger.warning(
                                "[Lark] 图片超出飞书上传大小限制: size=%d max=%d",
                                image_size,
                                LARK_IMAGE_MAX_BYTES,
                            )
                            _stage.append(
                                {
                                    "tag": "md",
                                    "text": f"[image too large (max {_LARK_IMAGE_MAX_LABEL})]",
                                }
                            )
                            continue
                        with image.open("rb") as image_file:
                            request = (
                                CreateImageRequest.builder()
                                .request_body(
                                    CreateImageRequestBody.builder()
                                    .image_type("message")
                                    .image(image_file)
                                    .build(),
                                )
                                .build()
                            )

                            if lark_client.im is None:
                                logger.error(
                                    "[Lark] API Client im 模块未初始化，无法上传图片"
                                )
                                _stage.append(
                                    {"tag": "md", "text": "[image upload failed]"}
                                )
                                continue

                            response = await lark_client.im.v1.image.acreate(request)
                except Exception as e:
                    logger.error(f"[Lark] 无法打开或上传图片文件: {e}")
                    _stage.append({"tag": "md", "text": "[image upload failed]"})
                    continue

                if not response.success():
                    logger.error(f"无法上传飞书图片({response.code}): {response.msg}")
                    _stage.append({"tag": "md", "text": "[image upload failed]"})
                    continue

                if response.data is None:
                    logger.error("[Lark] 上传图片成功但未返回数据(data is None)")
                    _stage.append({"tag": "md", "text": "[image upload failed]"})
                    continue

                image_key = response.data.image_key
                logger.debug(image_key)
                if _stage:
                    ret.append(_stage.copy())
                    _stage.clear()
                ret.append([{"tag": "img", "image_key": image_key}])
            elif isinstance(comp, Json):
                if isinstance(comp.data, dict):
                    if comp.data:
                        _stage.append(
                            {
                                "tag": "md",
                                "text": json.dumps(comp.data, ensure_ascii=False),
                            }
                        )
                    continue
                logger.warning(f"飞书 暂时不支持消息段: {comp.type}")
                continue
            elif isinstance(comp, File):
                # 文件将通过 _send_file_message 方法单独发送，这里跳过
                logger.debug("[Lark] 检测到文件组件，将单独发送")
                continue
            elif isinstance(comp, Record):
                # 音频将通过 _send_audio_message 方法单独发送，这里跳过
                logger.debug("[Lark] 检测到音频组件，将单独发送")
                continue
            elif isinstance(comp, Video):
                # 视频将通过 _send_media_message 方法单独发送，这里跳过
                logger.debug("[Lark] 检测到视频组件，将单独发送")
                continue
            else:
                logger.warning(f"飞书 暂时不支持消息段: {comp.type}")

        if _stage:
            ret.append(_stage)
        return ret

    @staticmethod
    def _build_collapsible_panel_element(
        reasoning_content: str,
        title: str,
        expanded: bool = False,
    ) -> dict:
        return {
            "tag": "collapsible_panel",
            "expanded": expanded,
            "background_color": "grey",
            "padding": "8px 8px 8px 8px",
            "margin": "4px 0px 4px 0px",
            "border": {
                "color": "grey",
                "corner_radius": "6px",
            },
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": title,
                },
                "background_color": "grey",
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": reasoning_content,
                }
            ],
        }

    @staticmethod
    def _build_reasoning_collapsible_panel(reasoning_content: str, title: str) -> dict:
        return {
            "schema": "2.0",
            "body": {
                "elements": [
                    LarkMessageEvent._build_collapsible_panel_element(
                        reasoning_content=reasoning_content,
                        title=title,
                        expanded=False,
                    )
                ]
            },
        }

    @staticmethod
    def _build_reasoning_card(message_chain: MessageChain) -> dict | None:
        elements: list[dict] = []
        for comp in message_chain.chain:
            if isinstance(comp, Json) and isinstance(comp.data, dict):
                if comp.data.get("type") != "lark_collapsible_panel_reasoning":
                    return None
                reasoning_content = str(comp.data.get("content", "")).strip()
                if not reasoning_content:
                    continue
                elements.append(
                    LarkMessageEvent._build_collapsible_panel_element(
                        reasoning_content=reasoning_content,
                        title=str(comp.data.get("title", "💭 Thinking")),
                        expanded=bool(comp.data.get("expanded", False)),
                    )
                )
            elif isinstance(comp, Plain):
                if comp.text:
                    elements.append({"tag": "markdown", "content": comp.text})
            else:
                return None

        return (
            {
                "schema": "2.0",
                "body": {
                    "elements": elements,
                },
            }
            if elements
            else None
        )

    @staticmethod
    def _build_button_card(
        components: list[Plain | ActionRow],
        message_type: str | None = None,
    ) -> dict:
        """Build a Card JSON 2.0 payload for portable buttons.

        Args:
            components: Plain text and button rows to render in order.
            message_type: AstrBot message type used to restore click context.

        Returns:
            A Lark Card JSON 2.0 object.
        """
        style_map = {
            Button.Style.DEFAULT: "default",
            Button.Style.PRIMARY: "primary",
            Button.Style.SUCCESS: "primary",
            Button.Style.DANGER: "danger",
        }
        elements: list[dict] = []
        for component in components:
            if isinstance(component, Plain):
                if component.text:
                    elements.append({"tag": "markdown", "content": component.text})
                continue

            columns: list[dict] = []
            for button in component.buttons:
                lark_button = {
                    "tag": "button",
                    "type": style_map[button.style],
                    "text": {
                        "tag": "plain_text",
                        "content": button.label,
                    },
                }
                if isinstance(button.action, Button.CallbackAction):
                    callback = encode_button_callback(
                        button.id,
                        button.action.data,
                        expires_at=component.action_expires_at,
                    )
                    callback_value = {"astrbot_callback": callback}
                    if message_type:
                        callback_value["astrbot_message_type"] = message_type
                    lark_button["behaviors"] = [
                        {
                            "type": "callback",
                            "value": callback_value,
                        }
                    ]
                elif isinstance(button.action, Button.UrlAction):
                    lark_button["behaviors"] = [
                        {
                            "type": "open_url",
                            "default_url": button.action.url,
                        }
                    ]

                columns.append(
                    {
                        "tag": "column",
                        "width": "auto",
                        "vertical_align": "top",
                        "elements": [lark_button],
                    }
                )

            if columns:
                elements.append(
                    {
                        "tag": "column_set",
                        "flex_mode": "flow",
                        "horizontal_spacing": "8px",
                        "columns": columns,
                    }
                )

        return {
            "schema": "2.0",
            "body": {
                "elements": elements,
            },
        }

    @staticmethod
    async def _send_interactive_card(
        card_json: dict,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> bool:
        if lark_client.cardkit is None:
            logger.error("[Lark] API Client cardkit 模块未初始化，无法发送卡片")
            return False

        try:
            response = await lark_client.cardkit.v1.card.acreate(
                CreateCardRequest.builder()
                .request_body(
                    CreateCardRequestBody.builder()
                    .type("card_json")
                    .data(json.dumps(card_json, ensure_ascii=False))
                    .build()
                )
                .build()
            )
        except Exception as e:
            logger.error(f"[Lark] 创建卡片失败: {e}")
            return False

        if not response.success():
            logger.error(f"[Lark] 创建卡片失败({response.code}): {response.msg}")
            return False
        if response.data is None or not response.data.card_id:
            logger.error("[Lark] 创建卡片成功但未返回 card_id")
            return False

        card_content = json.dumps(
            {"type": "card", "data": {"card_id": response.data.card_id}},
            ensure_ascii=False,
        )
        try:
            return await LarkMessageEvent._send_im_message(
                lark_client,
                content=card_content,
                msg_type="interactive",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
        except RuntimeError as exc:
            logger.warning(
                "[Lark] 发送卡片失败: %s",
                safe_error("", exc),
            )
            return False

    @staticmethod
    async def _send_collapsible_reasoning_panel(
        reasoning_content: str,
        title: str,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> bool:
        if not reasoning_content:
            return True
        card_json = LarkMessageEvent._build_reasoning_collapsible_panel(
            reasoning_content=reasoning_content,
            title=title,
        )
        return await LarkMessageEvent._send_interactive_card(
            card_json,
            lark_client=lark_client,
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            fallback_chat_id=fallback_chat_id,
            reply_in_thread=reply_in_thread,
            raise_on_reply_failure=raise_on_reply_failure,
        )

    @staticmethod
    async def _reply_target_matches_proactive_recipient(
        lark_client: lark.Client,
        reply_message_id: str,
        *,
        receive_id: str,
        receive_id_type: str,
        fallback_chat_id: str | None,
    ) -> bool:
        """Return whether a quoted message belongs to the proactive target chat."""
        if receive_id_type == "chat_id":
            target_chat_id = receive_id
        elif receive_id_type == "open_id":
            target_chat_id = fallback_chat_id or ""
        else:
            return False
        if not target_chat_id or lark_client.im is None:
            return False
        try:
            request = (
                GetMessageRequest.builder()
                .message_id(reply_message_id)
                .user_id_type("open_id")
                .build()
            )
            response = await asyncio.wait_for(
                lark_client.im.v1.message.aget(request),
                timeout=_REPLY_TARGET_LOOKUP_TIMEOUT_SECONDS,
            )
            if not response.success() or not response.data or not response.data.items:
                return False
            return str(response.data.items[0].chat_id or "") == target_chat_id
        except TimeoutError:
            logger.warning(
                "[Lark] Resolving quoted message chat timed out id=%s",
                reply_message_id,
            )
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[Lark] Failed to resolve quoted message chat id=%s: %s",
                reply_message_id,
                safe_error("", exc),
            )
            return False

    @staticmethod
    async def _reply_component_target(
        message_chain: MessageChain,
        lark_client: lark.Client,
        *,
        receive_id: str | None,
        receive_id_type: str | None,
        fallback_chat_id: str | None,
    ) -> str | None:
        """Resolve a Reply component into a reply target for this send."""
        for comp in message_chain.chain:
            if not (isinstance(comp, Reply) and comp.id):
                continue
            candidate_id = str(comp.id)
            if receive_id is None:
                return candidate_id
            if (
                receive_id_type is not None
                and await LarkMessageEvent._reply_target_matches_proactive_recipient(
                    lark_client,
                    candidate_id,
                    receive_id=receive_id,
                    receive_id_type=receive_id_type,
                    fallback_chat_id=fallback_chat_id,
                )
            ):
                return candidate_id
            logger.warning(
                "[Lark] 引用消息 %s 不属于目标会话 %s，忽略 Reply 并按目标会话发送",
                candidate_id,
                receive_id,
            )
            return None
        return None

    @staticmethod
    async def send_message_chain(
        message_chain: MessageChain,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        message_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
    ) -> None:
        """Send each message component with an optional private chat fallback.

        Args:
            message_chain: Message components to send.
            lark_client: Lark API client.
            reply_message_id: Message to reply to, when sending a reply.
            receive_id: Recipient for proactive messages.
            receive_id_type: Recipient ID type for proactive messages.
            message_type: AstrBot message type embedded in callback context.
            fallback_chat_id: Known private chat to use if open ID is rejected.
            reply_in_thread: Whether a reply should be posted in the Lark thread.

        Raises:
            RuntimeError: A proactive message cannot be delivered.
        """
        raise_on_reply_failure = receive_id is not None
        if reply_message_id is None:
            reply_message_id = await LarkMessageEvent._reply_component_target(
                message_chain,
                lark_client,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
            )

        if lark_client.im is None:
            if not reply_message_id or raise_on_reply_failure:
                raise RuntimeError("[Lark] IM API client is not initialized")
            logger.error("[Lark] API Client im 模块未初始化")
            return

        # 分离文件、音频、视频组件和其他组件
        file_components: list[File] = []
        audio_components: list[Record] = []
        media_components: list[Video] = []
        other_components = []

        for comp in message_chain.chain:
            if isinstance(comp, File):
                file_components.append(comp)
            elif isinstance(comp, Record):
                audio_components.append(comp)
            elif isinstance(comp, Video):
                media_components.append(comp)
            else:
                other_components.append(comp)

        has_reasoning_marker = any(
            isinstance(comp, Json)
            and isinstance(comp.data, dict)
            and comp.data.get("type") == "lark_collapsible_panel_reasoning"
            for comp in other_components
        )
        if (
            has_reasoning_marker
            and not file_components
            and not audio_components
            and not media_components
        ):
            card_json = LarkMessageEvent._build_reasoning_card(message_chain)
            if card_json and await LarkMessageEvent._send_interactive_card(
                card_json,
                lark_client=lark_client,
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            ):
                return

        button_components = [
            comp for comp in other_components if isinstance(comp, Plain | ActionRow)
        ]
        action_rows = [
            comp for comp in button_components if isinstance(comp, ActionRow)
        ]
        if action_rows:
            other_components = [
                comp
                for comp in other_components
                if not isinstance(comp, Plain | ActionRow)
            ]
            card_json = LarkMessageEvent._build_button_card(
                button_components,
                message_type,
            )
            if not await LarkMessageEvent._send_interactive_card(
                card_json,
                lark_client=lark_client,
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            ):
                for component in button_components:
                    if isinstance(component, Plain):
                        other_components.append(component)
                        continue
                    fallback = component.fallback_text or " / ".join(
                        button.label for button in component.buttons
                    )
                    if fallback:
                        other_components.append(Plain(fallback))

        # 先发送非文件内容（如果有）
        if other_components:
            buffered_components: list = []

            async def _flush_buffer() -> None:
                nonlocal buffered_components
                if not buffered_components:
                    return

                pending_chain = MessageChain()
                pending_chain.chain = buffered_components
                buffered_components = []

                res = await LarkMessageEvent._convert_to_lark(
                    pending_chain,
                    lark_client,
                )
                if res:  # 只在有内容时发送
                    wrapped = {
                        "zh_cn": {
                            "title": "",
                            "content": res,
                        },
                    }
                    await LarkMessageEvent._send_im_message(
                        lark_client,
                        content=json.dumps(wrapped),
                        msg_type="post",
                        reply_message_id=reply_message_id,
                        receive_id=receive_id,
                        receive_id_type=receive_id_type,
                        fallback_chat_id=fallback_chat_id,
                        reply_in_thread=reply_in_thread,
                        raise_on_reply_failure=raise_on_reply_failure,
                    )

            # 维持组件顺序：遇到折叠面板标记先 flush 当前普通内容并发送卡片
            for comp in other_components:
                if isinstance(comp, Json) and isinstance(comp.data, dict):
                    comp_type = comp.data.get("type")
                    if comp_type == "lark_collapsible_panel_reasoning":
                        await _flush_buffer()
                        if reason_text := str(comp.data.get("content", "")).strip():
                            panel_title = str(
                                comp.data.get("title", "💭 Thinking"),
                            )
                            success = await LarkMessageEvent._send_collapsible_reasoning_panel(
                                reasoning_content=reason_text,
                                title=panel_title,
                                lark_client=lark_client,
                                reply_message_id=reply_message_id,
                                receive_id=receive_id,
                                receive_id_type=receive_id_type,
                                fallback_chat_id=fallback_chat_id,
                                reply_in_thread=reply_in_thread,
                                raise_on_reply_failure=raise_on_reply_failure,
                            )
                            if not success:
                                buffered_components.append(
                                    Plain(
                                        f"🤔 {panel_title}: {reason_text}",
                                    ),
                                )
                        continue
                    if comp.data:
                        await _flush_buffer()
                        sent = await LarkMessageEvent._send_interactive_card(
                            comp.data,
                            lark_client=lark_client,
                            reply_message_id=reply_message_id,
                            receive_id=receive_id,
                            receive_id_type=receive_id_type,
                            fallback_chat_id=fallback_chat_id,
                            reply_in_thread=reply_in_thread,
                            raise_on_reply_failure=raise_on_reply_failure,
                        )
                        if sent:
                            continue
                        logger.warning("[Lark] 发送 JSON 卡片失败，降级为文本消息")
                        buffered_components.append(
                            Plain(json.dumps(comp.data, ensure_ascii=False))
                        )
                        continue
                    continue
                buffered_components.append(comp)

            await _flush_buffer()

        # 发送附件
        for file_comp in file_components:
            await LarkMessageEvent._send_file_message(
                file_comp,
                lark_client,
                reply_message_id,
                receive_id,
                receive_id_type,
                fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )

        for audio_comp in audio_components:
            await LarkMessageEvent._send_audio_message(
                audio_comp,
                lark_client,
                reply_message_id,
                receive_id,
                receive_id_type,
                fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )

        for media_comp in media_components:
            await LarkMessageEvent._send_media_message(
                media_comp,
                lark_client,
                reply_message_id,
                receive_id,
                receive_id_type,
                fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )

    def _event_extra(self, key: str, default=None):
        extras = getattr(self, "_extras", None)
        if not isinstance(extras, dict):
            return default
        return self.get_extra(key, default)

    def _resolve_reply_target(self) -> tuple[str | None, bool]:
        if self._event_extra("lark_proactive_reply"):
            return None, False
        message_id = getattr(self.message_obj, "message_id", None)
        thread_id = self._event_extra("lark_thread_id")
        if thread_id:
            root_id = self._event_extra("lark_root_id")
            return str(root_id or message_id), True
        return message_id, False

    def _resolve_proactive_target(self) -> tuple[str | None, str | None]:
        """Return the proactive recipient for non-message notification events."""
        if not self._event_extra("lark_proactive_reply"):
            return None, None
        chat_id = str(self._event_extra("lark_chat_id") or "").strip()
        if chat_id:
            return chat_id, "chat_id"
        operator_id = str(
            self._event_extra("lark_operator_id") or self.get_sender_id() or ""
        ).strip()
        if operator_id:
            return operator_id, "open_id"
        return None, None

    async def _send_reply(self, message: MessageChain) -> None:
        reply_message_id, reply_in_thread = self._resolve_reply_target()
        receive_id, receive_id_type = self._resolve_proactive_target()
        if reply_message_id is None and receive_id is None:
            if not any(isinstance(comp, Reply) and comp.id for comp in message.chain):
                logger.warning("[Lark] 事件缺少可用的回复目标，跳过发送")
                return
        async with self._reply_send_lock():
            await LarkMessageEvent.send_message_chain(
                message,
                self._bot,
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                message_type=self.message_obj.type.value,
                reply_in_thread=reply_in_thread,
            )

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        """发送消息链到飞书，然后交给父类做框架级发送/记录"""
        await self._send_reply(message)
        return await super().send(message)

    @staticmethod
    def _media_size_exceeds(path: str, max_bytes: int) -> bool:
        try:
            return os.path.getsize(path) > max_bytes
        except OSError:
            return False

    @staticmethod
    async def _send_media_notice(
        lark_client: lark.Client,
        text: str,
        *,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> None:
        await LarkMessageEvent._send_im_message(
            lark_client,
            content=json.dumps({"text": text}, ensure_ascii=False),
            msg_type="text",
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            fallback_chat_id=fallback_chat_id,
            reply_in_thread=reply_in_thread,
            raise_on_reply_failure=raise_on_reply_failure,
        )

    @staticmethod
    async def _send_file_message(
        file_comp: File,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> None:
        """Upload and send a file.

        Args:
            file_comp: File component to upload.
            lark_client: Lark API client.
            reply_message_id: Message to reply to, when sending a reply.
            receive_id: Recipient for proactive messages.
            receive_id_type: Recipient ID type for proactive messages.
            fallback_chat_id: Known private chat to use if open ID is rejected.
            reply_in_thread: Whether a reply should be posted in the Lark thread.
            raise_on_reply_failure: Raise when a reply send fails.

        Raises:
            RuntimeError: A proactive message cannot be delivered.
        """
        try:
            file_path = await file_comp.get_file()
        except Exception as exc:
            logger.warning(
                "[Lark] Failed to resolve file source: %s", safe_error("", exc)
            )
            file_path = ""
        if not file_path:
            file_path = file_comp.file_ or ""
        if not file_path:
            logger.warning("[Lark] File source could not be resolved; skipping upload")
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[file unavailable]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return
        if LarkMessageEvent._media_size_exceeds(file_path, LARK_FILE_MAX_BYTES):
            logger.warning(
                "[Lark] 文件超出飞书上传大小限制，跳过上传: path=%s max=%s",
                file_path,
                _LARK_FILE_MAX_LABEL,
            )
            await LarkMessageEvent._send_media_notice(
                lark_client,
                f"[file too large (max {_LARK_FILE_MAX_LABEL})]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return
        file_key = await LarkMessageEvent._upload_lark_file(
            lark_client, path=file_path, file_type="stream"
        )
        if not file_key:
            logger.warning("[Lark] 文件上传失败: path=%s", file_path)
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[file upload failed]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        content = json.dumps({"file_key": file_key})
        await LarkMessageEvent._send_im_message(
            lark_client,
            content=content,
            msg_type="file",
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            fallback_chat_id=fallback_chat_id,
            reply_in_thread=reply_in_thread,
            raise_on_reply_failure=raise_on_reply_failure,
        )

    @staticmethod
    async def _send_audio_message(
        audio_comp: Record,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> None:
        """Upload and send an audio message.

        Args:
            audio_comp: Audio component to upload.
            lark_client: Lark API client.
            reply_message_id: Message to reply to, when sending a reply.
            receive_id: Recipient for proactive messages.
            receive_id_type: Recipient ID type for proactive messages.
            fallback_chat_id: Known private chat to use if open ID is rejected.
            reply_in_thread: Whether a reply should be posted in the Lark thread.
            raise_on_reply_failure: Raise when a reply send fails.

        Raises:
            RuntimeError: A proactive message cannot be delivered.
        """
        # 获取音频文件路径
        try:
            original_audio_path = await audio_comp.convert_to_file_path()
        except Exception as e:
            logger.error(f"[Lark] 无法获取音频文件路径: {e}")
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[audio unavailable]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        if not original_audio_path or not os.path.exists(original_audio_path):
            logger.error(f"[Lark] 音频文件不存在: {original_audio_path}")
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[audio unavailable]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        # 转换为opus格式
        converted_audio_path = None
        try:
            audio_path = await convert_audio_to_opus(original_audio_path)
            # 如果转换后路径与原路径不同，说明生成了新文件
            if audio_path != original_audio_path:
                converted_audio_path = audio_path
            else:
                audio_path = original_audio_path
        except Exception as e:
            logger.error(f"[Lark] 音频格式转换失败，将尝试直接上传: {e}")
            # 如果转换失败，继续尝试直接上传原始文件
            audio_path = original_audio_path

        too_large = LarkMessageEvent._media_size_exceeds(
            audio_path, LARK_FILE_MAX_BYTES
        )
        file_key = None
        if too_large:
            logger.warning(
                "[Lark] 音频超出飞书上传大小限制，跳过上传: path=%s max=%s",
                audio_path,
                _LARK_FILE_MAX_LABEL,
            )
        else:
            # 获取音频时长
            duration = await get_media_duration(audio_path)

            # 上传音频文件
            file_key = await LarkMessageEvent._upload_lark_file(
                lark_client,
                path=audio_path,
                file_type="opus",
                duration=duration,
            )

        # 清理转换后的临时音频文件
        if converted_audio_path and os.path.exists(converted_audio_path):
            try:
                os.remove(converted_audio_path)
                logger.debug(f"[Lark] 已删除转换后的音频文件: {converted_audio_path}")
            except Exception as e:
                logger.warning(f"[Lark] 删除转换后的音频文件失败: {e}")

        if not file_key:
            await LarkMessageEvent._send_media_notice(
                lark_client,
                (
                    f"[audio too large (max {_LARK_FILE_MAX_LABEL})]"
                    if too_large
                    else "[audio upload failed]"
                ),
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        await LarkMessageEvent._send_im_message(
            lark_client,
            content=json.dumps({"file_key": file_key}),
            msg_type="audio",
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            fallback_chat_id=fallback_chat_id,
            reply_in_thread=reply_in_thread,
            raise_on_reply_failure=raise_on_reply_failure,
        )

    @staticmethod
    async def _send_media_message(
        media_comp: Video,
        lark_client: lark.Client,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        fallback_chat_id: str | None = None,
        reply_in_thread: bool = False,
        raise_on_reply_failure: bool = False,
    ) -> None:
        """Upload and send a video message.

        Args:
            media_comp: Video component to upload.
            lark_client: Lark API client.
            reply_message_id: Message to reply to, when sending a reply.
            receive_id: Recipient for proactive messages.
            receive_id_type: Recipient ID type for proactive messages.
            fallback_chat_id: Known private chat to use if open ID is rejected.
            reply_in_thread: Whether a reply should be posted in the Lark thread.
            raise_on_reply_failure: Raise when a reply send fails.

        Raises:
            RuntimeError: A proactive message cannot be delivered.
        """
        # 获取视频文件路径
        try:
            original_video_path = await media_comp.convert_to_file_path()
        except Exception as e:
            logger.error(f"[Lark] 无法获取视频文件路径: {e}")
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[video unavailable]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        if not original_video_path or not os.path.exists(original_video_path):
            logger.error(f"[Lark] 视频文件不存在: {original_video_path}")
            await LarkMessageEvent._send_media_notice(
                lark_client,
                "[video unavailable]",
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        # 转换为mp4格式
        converted_video_path = None
        try:
            video_path = await convert_video_format(original_video_path, "mp4")
            # 如果转换后路径与原路径不同，说明生成了新文件
            if video_path != original_video_path:
                converted_video_path = video_path
            else:
                video_path = original_video_path
        except Exception as e:
            logger.error(f"[Lark] 视频格式转换失败，将尝试直接上传: {e}")
            # 如果转换失败，继续尝试直接上传原始文件
            video_path = original_video_path

        too_large = LarkMessageEvent._media_size_exceeds(
            video_path, LARK_FILE_MAX_BYTES
        )
        file_key = None
        if too_large:
            logger.warning(
                "[Lark] 视频超出飞书上传大小限制，跳过上传: path=%s max=%s",
                video_path,
                _LARK_FILE_MAX_LABEL,
            )
        else:
            # 获取视频时长
            duration = await get_media_duration(video_path)

            # 上传视频文件
            file_key = await LarkMessageEvent._upload_lark_file(
                lark_client,
                path=video_path,
                file_type="mp4",
                duration=duration,
            )

        # 清理转换后的临时视频文件
        if converted_video_path and os.path.exists(converted_video_path):
            try:
                os.remove(converted_video_path)
                logger.debug(f"[Lark] 已删除转换后的视频文件: {converted_video_path}")
            except Exception as e:
                logger.warning(f"[Lark] 删除转换后的视频文件失败: {e}")

        if not file_key:
            await LarkMessageEvent._send_media_notice(
                lark_client,
                (
                    f"[video too large (max {_LARK_FILE_MAX_LABEL})]"
                    if too_large
                    else "[video upload failed]"
                ),
                reply_message_id=reply_message_id,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                fallback_chat_id=fallback_chat_id,
                reply_in_thread=reply_in_thread,
                raise_on_reply_failure=raise_on_reply_failure,
            )
            return

        await LarkMessageEvent._send_im_message(
            lark_client,
            content=json.dumps({"file_key": file_key}),
            msg_type="media",
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            fallback_chat_id=fallback_chat_id,
            reply_in_thread=reply_in_thread,
            raise_on_reply_failure=raise_on_reply_failure,
        )

    async def react(self, emoji: str) -> None:
        if self._bot.im is None:
            logger.error("[Lark] API Client im 模块未初始化，无法发送表情")
            return

        request = (
            CreateMessageReactionRequest.builder()
            .message_id(self.message_obj.message_id)
            .request_body(
                CreateMessageReactionRequestBody.builder()
                .reaction_type(Emoji.builder().emoji_type(emoji).build())
                .build(),
            )
            .build()
        )

        response = await self._bot.im.v1.message_reaction.acreate(request)
        if not response.success():
            logger.error(f"发送飞书表情回应失败({response.code}): {response.msg}")
            return

    async def _create_streaming_card(self) -> str | None:
        """创建一个开启流式更新模式的卡片实体，返回 card_id。"""
        if self._bot.cardkit is None:
            logger.error("[Lark] API Client cardkit 模块未初始化")
            return None

        card_json = {
            "schema": "2.0",
            "header": {
                "title": {"content": "", "tag": "plain_text"},
            },
            "config": {
                "streaming_mode": True,
                "summary": {"content": ""},
                "streaming_config": {
                    "print_frequency_ms": {"default": 50},
                    "print_step": {"default": 2},
                    "print_strategy": "fast",
                },
            },
            "body": {
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "",
                        "element_id": "markdown_1",
                    }
                ]
            },
        }

        request = (
            CreateCardRequest.builder()
            .request_body(
                CreateCardRequestBody.builder()
                .type("card_json")
                .data(json.dumps(card_json, ensure_ascii=False))
                .build()
            )
            .build()
        )

        try:
            response = await self._bot.cardkit.v1.card.acreate(request)
        except Exception as e:
            logger.error(f"[Lark] 创建流式卡片实体失败: {e}")
            return None

        if not response.success():
            logger.error(
                f"[Lark] 创建流式卡片实体失败({response.code}): {response.msg}"
            )
            return None

        if response.data is None or not response.data.card_id:
            logger.error("[Lark] 创建流式卡片实体成功但未返回 card_id")
            return None

        card_id = response.data.card_id
        logger.debug(f"[Lark] 创建流式卡片实体成功: {card_id}")
        return card_id

    async def _send_card_message(
        self,
        card_id: str,
        reply_message_id: str | None = None,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        reply_in_thread: bool = False,
    ) -> bool:
        """将卡片实体作为 interactive 消息发送。"""
        content = json.dumps(
            {"type": "card", "data": {"card_id": card_id}},
            ensure_ascii=False,
        )
        return await self._send_im_message(
            self._bot,
            content=content,
            msg_type="interactive",
            reply_message_id=reply_message_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            reply_in_thread=reply_in_thread,
        )

    async def _update_streaming_text(
        self,
        card_id: str,
        content: str,
        sequence: int,
    ) -> bool | None:
        """调用 CardKit 流式更新文本接口，向 markdown_1 组件推送全量文本。

        Returns:
            True when the update was applied, False when it definitely failed,
            or None when delivery is uncertain and the update may have applied.
        """
        if self._bot.cardkit is None:
            logger.error("[Lark] API Client cardkit 模块未初始化")
            return False

        request = (
            ContentCardElementRequest.builder()
            .card_id(card_id)
            .element_id("markdown_1")
            .request_body(
                ContentCardElementRequestBody.builder()
                .content(content)
                .sequence(sequence)
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )

        try:
            response = await self._bot.cardkit.v1.card_element.acontent(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            logger.debug(f"[Lark] 流式更新文本连接失败: {e}")
            return False
        except Exception as e:
            logger.debug(f"[Lark] 流式更新文本结果未知 (ignored): {e}")
            return None

        if not response.success():
            logger.debug(f"[Lark] 流式更新文本失败({response.code}): {response.msg}")
            return False

        return True

    async def _close_streaming_mode(
        self,
        card_id: str,
        sequence: int,
    ) -> bool:
        """关闭卡片的流式更新模式，使其可正常转发、摘要恢复。"""
        if self._bot.cardkit is None:
            logger.error("[Lark] API Client cardkit 模块未初始化")
            return False

        settings_json = json.dumps(
            {"config": {"streaming_mode": False}},
            ensure_ascii=False,
        )

        request = (
            SettingsCardRequest.builder()
            .card_id(card_id)
            .request_body(
                SettingsCardRequestBody.builder()
                .settings(settings_json)
                .sequence(sequence)
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )

        for attempt in range(1, _STREAMING_CLOSE_MAX_ATTEMPTS + 1):
            try:
                response = await self._bot.cardkit.v1.card.asettings(request)
            except Exception as e:
                if attempt >= _STREAMING_CLOSE_MAX_ATTEMPTS:
                    logger.warning(
                        "[Lark] 关闭流式模式失败，已重试 %d 次: %s",
                        attempt,
                        e,
                    )
                    return False
                logger.debug(
                    "[Lark] 关闭流式模式失败，准备重试 (%d/%d): %s",
                    attempt,
                    _STREAMING_CLOSE_MAX_ATTEMPTS,
                    e,
                )
            else:
                if response.success():
                    logger.debug(f"[Lark] 流式模式已关闭: {card_id}")
                    return True
                if attempt >= _STREAMING_CLOSE_MAX_ATTEMPTS:
                    logger.warning(
                        "[Lark] 关闭流式模式失败，已重试 %d 次(%s): %s",
                        attempt,
                        response.code,
                        response.msg,
                    )
                    return False
                logger.debug(
                    "[Lark] 关闭流式模式失败 (%d/%d)(%s): %s",
                    attempt,
                    _STREAMING_CLOSE_MAX_ATTEMPTS,
                    response.code,
                    response.msg,
                )
            await asyncio.sleep(_STREAMING_CLOSE_RETRY_DELAY_SECONDS)
        return False

    async def send_streaming(self, generator, use_fallback: bool = False):
        """使用 CardKit 流式卡片实现打字机效果。

        流程：首字到来时创建卡片实体 → 发送消息 → 流式更新文本 → 关闭流式模式。
        卡片创建延迟到第一个文本 token 到达时，避免工具调用阶段就渲染空卡片。
        使用解耦发送循环，LLM token 到达时只更新 buffer 并唤醒发送协程，
        发送频率由网络 RTT 自然限流。
        """
        delta = ""
        text_changed = asyncio.Event()
        segment_done = False
        sender_task = None
        fallback = False

        async def _stream_text_card(card_id: str) -> None:
            sequence = 0
            last_sent = ""
            final_snapshot = ""
            while True:
                await text_changed.wait()
                text_changed.clear()
                closing = segment_done
                snapshot = delta
                if closing:
                    final_snapshot = snapshot
                if snapshot and snapshot != last_sent:
                    sequence += 1
                    update_result = await self._update_streaming_text(
                        card_id, snapshot, sequence
                    )
                    if update_result:
                        last_sent = snapshot
                    elif update_result is None:
                        last_sent = snapshot
                        if closing:
                            logger.warning(
                                "[Lark] 流式卡片最终刷新结果未知，跳过补发以避免重复"
                            )
                    elif closing:
                        logger.warning("[Lark] 流式卡片最终刷新失败，将补发未上屏文本")
                if closing:
                    break
            await self._close_streaming_mode(card_id, sequence + 1)
            if final_snapshot == last_sent:
                return
            if final_snapshot.startswith(last_sent):
                unsent = final_snapshot[len(last_sent) :]
            else:
                unsent = final_snapshot
            if unsent:
                logger.warning(
                    "[Lark] 流式卡片最终文本未完整上屏，补发 %d 个字符",
                    len(unsent),
                )
                await self._send_reply(MessageChain([Plain(unsent)]))

        async def _finish_text_segment() -> None:
            nonlocal delta, segment_done, sender_task
            if sender_task is not None:
                segment_done = True
                text_changed.set()
                await sender_task
                sender_task = None
                segment_done = False
                delta = ""
            elif fallback and delta:
                text, delta = delta, ""
                await self._send_reply(MessageChain([Plain(text)]))

        try:
            async for chain in generator:
                if not isinstance(chain, MessageChain):
                    continue
                if chain.type == "break":
                    await _finish_text_segment()
                    continue

                for comp in chain.chain:
                    if not isinstance(comp, Plain):
                        await _finish_text_segment()
                        await self._send_reply(MessageChain([comp]))
                        continue

                    delta += comp.text
                    if fallback:
                        continue
                    if sender_task is None:
                        reply_message_id, reply_in_thread = self._resolve_reply_target()
                        receive_id, receive_id_type = self._resolve_proactive_target()
                        # Only the initial IM send needs ordering. Card edits and
                        # plain-text fallback must run outside the send lock.
                        async with self._reply_send_lock():
                            card_id = await self._create_streaming_card()
                            if card_id is not None:
                                try:
                                    card_sent = await self._send_card_message(
                                        card_id,
                                        reply_message_id=reply_message_id,
                                        receive_id=receive_id,
                                        receive_id_type=receive_id_type,
                                        reply_in_thread=reply_in_thread,
                                    )
                                except (
                                    RuntimeError,
                                    httpx.ConnectError,
                                    httpx.ConnectTimeout,
                                ) as exc:
                                    logger.warning(
                                        "[Lark] 流式卡片消息发送失败，丢弃卡片实体 %s 并回退到非流式发送: %s",
                                        card_id,
                                        safe_error("", exc),
                                    )
                                    card_sent = False
                                if not card_sent:
                                    logger.warning(
                                        "[Lark] 流式卡片消息发送失败，丢弃卡片实体 %s 并回退到非流式发送",
                                        card_id,
                                    )
                                    card_id = None
                        if card_id is None:
                            fallback = True
                            logger.warning("[Lark] 无法发送流式卡片，回退到非流式发送")
                            continue
                        sender_task = asyncio.create_task(_stream_text_card(card_id))
                    text_changed.set()
        finally:
            await _finish_text_segment()

        return await self._record_streaming_send(self._success_send_result())
