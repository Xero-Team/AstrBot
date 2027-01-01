import asyncio
import os
import uuid
from typing import Any, cast

from wechatpy.enterprise import WeChatClient
from wechatpy.exceptions import WeChatClientException

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    Button,
    File,
    Image,
    Plain,
    Record,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import AstrBotMessage, PlatformMetadata
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.media_utils import convert_audio_to_amr

from .wecom_kf_message import WeChatKFMessage


class WecomPlatformEvent(AstrMessageEvent):
    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        client: WeChatClient,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._client = client

    async def split_plain(self, plain: str) -> list[str]:
        """将长文本按 UTF-8 字节上限分割成多个小文本。

        Args:
            plain (str): 要分割的长文本
        Returns:
            list[str]: 分割后的文本列表

        """
        byte_limit = 2048
        if len(plain.encode("utf-8")) <= byte_limit:
            return [plain]

        punctuation = {"。", "！", "？", ".", "!", "?", "\n", ";", "；"}
        result: list[str] = []
        start = 0
        length = len(plain)
        while start < length:
            end = start
            bytes_used = 0
            while end < length:
                char_bytes = len(plain[end].encode("utf-8"))
                if bytes_used + char_bytes > byte_limit:
                    break
                bytes_used += char_bytes
                end += 1
            if end <= start:
                end = start + 1
            if end >= length:
                result.append(plain[start:])
                break

            cut_position = end
            for i in range(end, start, -1):
                if plain[i - 1] in punctuation:
                    cut_position = i
                    break

            result.append(plain[start:cut_position])
            start = cut_position

        return result

    async def _send_plain_text(
        self,
        text: str,
        sender_id: str,
        recipient_id: str,
        kf_message_api: WeChatKFMessage | None,
    ) -> None:
        """Send split text through the selected WeCom messaging mode."""
        for chunk in await self.split_plain(text):
            if kf_message_api is None:
                await asyncio.to_thread(
                    self._client.message.send_text,
                    sender_id,
                    recipient_id,
                    chunk,
                )
            else:
                try:
                    await asyncio.to_thread(
                        kf_message_api.send_text,
                        recipient_id,
                        sender_id,
                        chunk,
                    )
                except WeChatClientException as exc:
                    if getattr(exc, "errcode", None) != 40096:
                        raise
                    logger.warning(
                        "kf API error 40096 for user %s, falling back to regular "
                        "message API",
                        recipient_id,
                    )
                    await asyncio.to_thread(
                        self._client.message.send_text,
                        sender_id,
                        recipient_id,
                        chunk,
                    )
            await asyncio.sleep(0.5)

    async def _send_upload_error(
        self,
        error_text: str,
        sender_id: str,
        recipient_id: str,
        kf_message_api: WeChatKFMessage | None,
    ) -> None:
        """Report an upload failure without recursively entering ``send``."""
        await self._send_plain_text(
            error_text,
            sender_id,
            recipient_id,
            kf_message_api,
        )
        await super().send(MessageChain().message(error_text))

    async def _upload_and_send_media(
        self,
        path: str,
        media_type: str,
        sender_id: str,
        recipient_id: str,
        kf_message_api: WeChatKFMessage | None,
    ) -> bool:
        """Upload one media file and deliver it through the selected mode."""
        mode_label = "微信客服" if kf_message_api else "企业微信"
        media_label = {
            "image": "图片",
            "voice": "语音",
            "file": "文件",
            "video": "视频",
        }[media_type]
        try:
            response = await asyncio.to_thread(
                self._upload_media_file,
                path,
                media_type,
            )
        except Exception as exc:
            error_text = f"{mode_label}上传{media_label}失败: {exc}"
            logger.error(error_text)
            await self._send_upload_error(
                error_text,
                sender_id,
                recipient_id,
                kf_message_api,
            )
            return False

        if media_type == "voice":
            logger.info(f"{mode_label}上传语音返回: {response}")
        else:
            logger.debug(f"{mode_label}上传{media_label}返回: {response}")
        media_id = response["media_id"]
        if kf_message_api:
            sender = {
                "image": kf_message_api.send_image,
                "voice": kf_message_api.send_voice,
                "file": kf_message_api.send_file,
            }.get(media_type, kf_message_api.send_video)
            await asyncio.to_thread(
                cast(Any, sender), recipient_id, sender_id, media_id
            )
        else:
            sender = {
                "image": self._client.message.send_image,
                "voice": self._client.message.send_voice,
                "file": self._client.message.send_file,
            }.get(media_type, self._client.message.send_video)
            await asyncio.to_thread(
                cast(Any, sender), sender_id, recipient_id, media_id
            )
        return True

    def _upload_media_file(self, path: str, media_type: str):
        """Upload one media file without blocking the event loop."""
        with open(path, "rb") as media_file:
            return self._client.media.upload(media_type, media_file)

    async def _send_media(
        self,
        component: Image | Record | File | Video,
        sender_id: str,
        recipient_id: str,
        kf_message_api: WeChatKFMessage | None,
    ) -> bool:
        """Prepare, upload, and send a supported media component."""
        if isinstance(component, Image):
            return await self._upload_and_send_media(
                await component.convert_to_file_path(),
                "image",
                sender_id,
                recipient_id,
                kf_message_api,
            )
        if isinstance(component, File):
            return await self._upload_and_send_media(
                await component.get_file(),
                "file",
                sender_id,
                recipient_id,
                kf_message_api,
            )
        if isinstance(component, Video):
            return await self._upload_and_send_media(
                await component.convert_to_file_path(),
                "video",
                sender_id,
                recipient_id,
                kf_message_api,
            )

        record_path = await component.convert_to_file_path()
        record_path_amr = await convert_audio_to_amr(record_path)
        try:
            return await self._upload_and_send_media(
                record_path_amr,
                "voice",
                sender_id,
                recipient_id,
                kf_message_api,
            )
        finally:
            if record_path_amr != record_path and os.path.exists(record_path_amr):
                try:
                    os.remove(record_path_amr)
                except OSError as exc:
                    logger.warning(f"删除临时音频文件失败: {exc}")

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        """Send a message through customer-service or application mode."""
        kf_message_api = getattr(self._client, "kf_message", None)
        if hasattr(self._client, "kf_message") and not isinstance(
            kf_message_api, WeChatKFMessage
        ):
            logger.warning("未找到微信客服发送消息方法。")
            return

        if kf_message_api:
            sender_id = self.get_self_id()
            recipient_id = self.get_sender_id()
        else:
            sender_id = self.message_obj.self_id
            recipient_id = self.message_obj.session_id

        for component in message.chain:
            if isinstance(component, Plain):
                await self._send_plain_text(
                    component.text,
                    sender_id,
                    recipient_id,
                    kf_message_api,
                )
            elif isinstance(component, Image | Record | File | Video):
                if not await self._send_media(
                    component,
                    sender_id,
                    recipient_id,
                    kf_message_api,
                ):
                    return
            elif isinstance(component, ActionRow):
                if not await self._send_action_row(
                    component,
                    sender_id,
                    recipient_id,
                    kf_message_api,
                ):
                    return
            else:
                logger.warning(f"还没实现这个消息类型的发送逻辑: {component.type}。")

        return await super().send(message)

    async def _send_action_row(
        self,
        component: ActionRow,
        sender_id: str,
        recipient_id: str,
        kf_message_api: WeChatKFMessage | None,
    ) -> bool:
        """Send one portable button row through the active WeCom mode.

        Args:
            component: Portable button row to render.
            sender_id: Sender identifier for the active API.
            recipient_id: Recipient identifier for the active API.
            kf_message_api: Customer-service API when in WeChat KF mode.

        Returns:
            Whether delivery succeeded.
        """
        if not component.buttons:
            return True
        if kf_message_api:
            menu_list: list[dict[str, Any]] = []
            for button in component.buttons:
                if isinstance(button.action, Button.CallbackAction):
                    callback_id = encode_button_callback(
                        button.id,
                        button.action.data,
                        expires_at=component.action_expires_at,
                    )
                    if len(callback_id.encode("utf-8")) > 64:
                        raise ValueError(
                            "WeCom customer-service callback IDs cannot exceed 64 bytes."
                        )
                    menu_list.append(
                        {
                            "type": "click",
                            "click": {
                                "id": callback_id,
                                "content": button.label,
                            },
                        }
                    )
                elif isinstance(button.action, Button.UrlAction):
                    menu_list.append(
                        {
                            "type": "view",
                            "view": {
                                "url": button.action.url,
                                "content": button.label,
                            },
                        }
                    )
            await asyncio.to_thread(
                kf_message_api.send_msgmenu,
                recipient_id,
                sender_id,
                component.fallback_text or "",
                menu_list,
                "",
            )
            return True

        if len(component.buttons) > 6:
            raise ValueError("WeCom template cards support at most 6 buttons.")
        style_map = {
            Button.Style.DEFAULT: 1,
            Button.Style.PRIMARY: 2,
            Button.Style.DANGER: 3,
            Button.Style.SUCCESS: 4,
        }
        button_list: list[dict[str, Any]] = []
        for button in component.buttons:
            item: dict[str, Any] = {
                "text": button.label,
                "style": style_map[button.style],
            }
            if isinstance(button.action, Button.CallbackAction):
                item["type"] = 0
                item["key"] = encode_button_callback(
                    button.id,
                    button.action.data,
                    expires_at=component.action_expires_at,
                )
            elif isinstance(button.action, Button.UrlAction):
                item["type"] = 1
                item["url"] = button.action.url
            button_list.append(item)
        await asyncio.to_thread(
            self._client.message.send,
            sender_id,
            recipient_id,
            msg={
                "msgtype": "template_card",
                "template_card": {
                    "card_type": "button_interaction",
                    "main_title": {
                        "title": component.fallback_text or "请选择操作",
                    },
                    "button_list": button_list,
                    "task_id": f"astrbot_{uuid.uuid4().hex}",
                },
            },
        )
        return True

    async def send_streaming(self, generator, use_fallback: bool = False):
        return await self._send_buffered_streaming_response(generator, use_fallback)
