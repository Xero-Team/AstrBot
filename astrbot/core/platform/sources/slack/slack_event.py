import asyncio
import os
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from tempfile import mkstemp
from typing import cast
from urllib.parse import urlsplit

from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    BaseMessageComponent,
    Button,
    File,
    Image,
    Mention,
    Plain,
    Record,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import Group, MessageMember
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import group_member_lookup_over_cap
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.group_lookup import assemble_group
from astrbot.core.platform.message_limits import (
    MessageLimitUnit,
    PlatformTextLimit,
    split_platform_text,
)
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import file_uri_to_path
from astrbot.core.utils.outbound_http import OutboundRequestPolicy, download_to_path

_SLACK_FILE_UPLOAD_POLICY = OutboundRequestPolicy(
    allowed_schemes=frozenset({"https"}),
    allowed_hosts=None,
    allowed_ports=frozenset({443}),
    allow_private_network=False,
    max_redirects=3,
    max_url_length=2048,
    max_response_bytes=32 * 1024 * 1024,
    timeout_seconds=120.0,
    allowed_content_types=None,
)


@asynccontextmanager
async def _resolve_slack_file_source(source: str):
    """Resolve a validated Slack upload source and clean remote snapshots."""
    parsed = urlsplit(source)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        if scheme != "https":
            raise ValueError("Slack remote file uploads require HTTPS.")
        source = parsed._replace(scheme=scheme).geturl()
        temp_root = Path(get_astrbot_temp_path())
        temp_root.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = mkstemp(
            prefix="slack-upload-",
            suffix=Path(parsed.path).suffix,
            dir=temp_root,
        )
        os.close(descriptor)
        temp_path = Path(temp_name)
        try:
            await download_to_path(source, temp_path, _SLACK_FILE_UPLOAD_POLICY)
            yield temp_path
        finally:
            temp_path.unlink(missing_ok=True)
        return

    if scheme not in ("", "file") and not PureWindowsPath(source).drive:
        raise ValueError("Slack file URLs must use HTTPS.")
    local_path = Path(file_uri_to_path(source)).absolute()
    if not await asyncio.to_thread(local_path.is_file):
        raise ValueError("Slack file upload requires an existing file.")
    yield local_path


class SlackMessageEvent(AstrMessageEvent):
    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        web_client: AsyncWebClient,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.web_client = web_client

    @staticmethod
    async def _from_segment_to_slack_block(
        segment: BaseMessageComponent,
        web_client: AsyncWebClient,
        text_type: str = "mrkdwn",
    ) -> dict | None:
        """将消息段转换为 Slack 块格式"""
        if isinstance(segment, Plain):
            return {
                "type": "section",
                "text": {"type": text_type, "text": segment.text},
            }
        if isinstance(segment, Image):
            # upload file
            url = segment.url or segment.file
            if url and url.startswith("http"):
                return {
                    "type": "image",
                    "image_url": url,
                    "alt_text": "图片",
                }
            path = await segment.convert_to_file_path()
            response = await web_client.files_upload_v2(
                file=path,
                filename=Path(path).name,
            )
            if not response["ok"]:
                logger.error(f"Slack file upload failed: {response['error']}")
                return {
                    "type": "section",
                    "text": {"type": text_type, "text": "图片上传失败"},
                }
            image_url = cast(list, response["files"])[0]["url_private"]
            logger.debug(f"Slack file upload response: {response}")
            return {
                "type": "image",
                "slack_file": {
                    "url": image_url,
                },
                "alt_text": "图片",
            }
        if isinstance(segment, File):
            source = segment.url or segment.file_
            if not source:
                source = await segment.get_file(allow_return_url=True)
            if not source:
                raise ValueError(
                    "Slack file upload requires a URL or an existing file."
                )
            async with _resolve_slack_file_source(source) as resolved_path:
                response = await web_client.files_upload_v2(
                    file=str(resolved_path),
                    filename=segment.name or "file",
                )
            if not response["ok"]:
                logger.error(f"Slack file upload failed: {response['error']}")
                return {
                    "type": "section",
                    "text": {"type": text_type, "text": "文件上传失败"},
                }
            file_url = cast(list, response["files"])[0]["permalink"]
            return {
                "type": "section",
                "text": {
                    "type": text_type,
                    "text": (
                        f"文件: {file_url}"
                        if text_type == "plain_text"
                        else f"文件: <{file_url}|{segment.name or '文件'}>"
                    ),
                },
            }
        if isinstance(segment, ActionRow):
            elements = []
            for button in segment.buttons:
                if len(button.label) > 75:
                    raise ValueError("Slack button labels cannot exceed 75 characters")
                if len(button.id) > 255:
                    raise ValueError("Slack button IDs cannot exceed 255 characters")

                element = {
                    "type": "button",
                    "text": {"type": "plain_text", "text": button.label},
                    "action_id": button.id,
                }
                if isinstance(button.action, Button.CallbackAction):
                    value = encode_button_callback(
                        button.id,
                        button.action.data,
                        expires_at=segment.action_expires_at,
                    )
                    if len(value.encode("utf-8")) > 2000:
                        raise ValueError(
                            "Slack callback payloads cannot exceed 2000 bytes"
                        )
                    element["value"] = value
                elif isinstance(button.action, Button.UrlAction):
                    element["url"] = button.action.url

                if button.style.value in {"primary", "success"}:
                    element["style"] = "primary"
                elif button.style.value == "danger":
                    element["style"] = "danger"
                elements.append(element)

            if len(elements) > 25:
                raise ValueError(
                    "Slack action rows cannot contain more than 25 buttons"
                )
            return {"type": "actions", "elements": elements}

    @staticmethod
    async def _parse_slack_blocks(
        message_chain: MessageChain,
        web_client: AsyncWebClient,
        channel_id: str | None = None,
        plain_texts: set[str] | None = None,
    ):
        """Build Slack blocks and upload audio to the destination conversation.

        Args:
            message_chain: Message components to send.
            web_client: Slack client used for uploads.
            channel_id: Destination channel or user ID, required for audio uploads.
            plain_texts: Text already included in the reply, possibly sent separately.

        Returns:
            Blocks and fallback text. Both are empty for audio-only uploads.
        """
        blocks = []
        text_content = ""
        fallback_text = ""
        text_type = "plain_text" if message_chain.use_markdown_ is False else "mrkdwn"
        plain_texts = (plain_texts or set()) | {
            segment.text
            for segment in message_chain.chain
            if isinstance(segment, Plain)
        }
        block_limit = PlatformTextLimit(
            max_length=3000,
            unit=MessageLimitUnit.CHARS,
            supports_markdown=text_type == "mrkdwn",
            supports_structured_components=True,
            allows_consecutive_messages=True,
        )

        def append_text_blocks(text: str) -> None:
            for chunk in split_platform_text(text, block_limit).parts:
                blocks.append(
                    {"type": "section", "text": {"type": text_type, "text": chunk}},
                )

        for segment in message_chain.chain:
            if isinstance(segment, Plain):
                text_content += segment.text
                fallback_text += segment.text
            elif isinstance(segment, Mention):
                if not segment.is_everyone_sentinel():
                    text_content += f"<@{segment.target}>"
            elif isinstance(segment, Record):
                try:
                    if not channel_id:
                        raise ValueError("Slack audio upload requires a destination.")
                    path = Path(await segment.convert_to_file_path())
                    # File uploads require a conversation ID, not a user ID.
                    if channel_id.startswith(("U", "W")):
                        response = await web_client.conversations_open(users=channel_id)
                        opened_channel = response.get("channel") or {}
                        channel_id = str(opened_channel.get("id") or channel_id)
                    response = await web_client.files_upload_v2(
                        file=await asyncio.to_thread(path.read_bytes),
                        filename=path.name,
                        channel=channel_id,
                    )
                    if not response["ok"]:
                        raise RuntimeError(response.get("error", "Audio upload failed"))
                except Exception:
                    logger.warning("Slack audio upload failed.", exc_info=True)
                    if segment.text not in plain_texts:
                        text_content += segment.text or "[Audio]"
            else:
                # 如果有文本内容，先添加文本块
                if text_content.strip():
                    append_text_blocks(text_content)
                    text_content = ""

                # 添加其他类型的块
                block = await SlackMessageEvent._from_segment_to_slack_block(
                    segment,
                    web_client,
                    text_type,
                )
                if block:
                    blocks.append(block)
                if isinstance(segment, ActionRow):
                    fallback_text += segment.fallback_text or " / ".join(
                        button.label for button in segment.buttons
                    )

        # 如果最后还有文本内容
        if text_content.strip():
            append_text_blocks(text_content)

        if any(isinstance(segment, ActionRow) for segment in message_chain.chain):
            return blocks, fallback_text
        return blocks, "" if blocks else text_content

    @staticmethod
    async def _send_message(
        message: MessageChain,
        web_client: AsyncWebClient,
        channel_id: str,
        plain_texts: set[str] | None = None,
    ) -> AsyncSlackResponse | None:
        """Send ordered Slack message parts with a plain-text retry.

        Args:
            message: Message components in delivery order.
            web_client: Slack client used to deliver messages.
            channel_id: Destination channel or user ID.
            plain_texts: Text also delivered separately by the response pipeline.

        Returns:
            The last ``chat_postMessage`` response, or ``None`` when nothing was sent.
        """
        plain_texts = (plain_texts or set()) | {
            segment.text for segment in message.chain if isinstance(segment, Plain)
        }
        # Upload each audio segment only after delivering preceding components.
        chains = []
        start = 0
        for index, segment in enumerate(message.chain):
            if isinstance(segment, Record):
                if start < index:
                    chains.append(message.derive(message.chain[start:index]))
                chains.append(message.derive([segment]))
                start = index + 1
        if start < len(message.chain):
            chains.append(message.derive(message.chain[start:]))

        response = None
        for chain in chains:
            blocks, text = await SlackMessageEvent._parse_slack_blocks(
                chain,
                web_client,
                channel_id=channel_id,
                plain_texts=plain_texts,
            )
            if not blocks and not text.strip():
                continue

            try:
                response = await web_client.chat_postMessage(
                    channel=channel_id,
                    text=text,
                    blocks=blocks or None,
                )
            except Exception:
                # Retry only this part so already delivered parts are not repeated.
                parts = []
                for segment in chain.chain:
                    if isinstance(segment, Plain):
                        parts.append(segment.text)
                    elif isinstance(segment, Mention):
                        if not segment.is_everyone_sentinel():
                            parts.append(f"<@{segment.target}>")
                    elif isinstance(segment, File):
                        parts.append(f" [文件: {segment.name}] ")
                    elif isinstance(segment, Image):
                        parts.append(" [图片] ")
                    elif isinstance(segment, ActionRow):
                        parts.append(
                            segment.fallback_text
                            or " / ".join(button.label for button in segment.buttons)
                        )
                    elif (
                        isinstance(segment, Record) and segment.text not in plain_texts
                    ):
                        parts.append(segment.text or "[Audio]")
                response = await web_client.chat_postMessage(
                    channel=channel_id,
                    text="".join(parts),
                )
        return response

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        # RespondStage sends audio separately from the remaining dual-output text.
        result = self.get_result()
        plain_texts = {
            segment.text
            for segment in (result.chain if result else [])
            if isinstance(segment, Plain)
        }
        await self._send_message(
            message,
            self.web_client,
            channel_id=self.get_group_id() or self.get_sender_id(),
            plain_texts=plain_texts,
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
            sleep=asyncio.sleep,
        )

    async def get_group(self, group_id=None, **kwargs):
        """Gets Slack channel information and all visible members.

        Args:
            group_id: Optional Slack channel identifier.
            **kwargs: Reserved compatibility arguments.

        Returns:
            Enriched channel information, or a basic group if lookup fails.
        """
        return await assemble_group(
            self,
            group_id,
            fetch=self._fetch_group,
            failure_label="Slack channel info lookup",
        )

    async def _fetch_group(self, group: Group, channel_id: str) -> Group:
        channel_info = await self.web_client.conversations_info(
            channel=channel_id,
            include_num_members=True,
        )
        channel_data = cast(dict, channel_info["channel"])
        group.group_name = channel_data.get("name") or group.group_name
        group.member_count = channel_data.get("num_members")

        member_ids = await self._collect_member_ids(channel_id)
        if member_ids is None:
            group.members = None
            return group
        members = await self._build_members(member_ids)
        group.members = members
        group.member_count = group.member_count or len(members)
        return group

    async def _collect_member_ids(self, channel_id: str) -> list[str] | None:
        member_ids: list[str] = []
        cursor: str | None = None
        page_count = 0
        try:
            while True:
                if group_member_lookup_over_cap(
                    pages=page_count + 1,
                    members=len(member_ids),
                ):
                    return None
                members_response = await self.web_client.conversations_members(
                    channel=str(channel_id),
                    cursor=cursor,
                    limit=200,
                )
                page_count += 1
                raw_members = members_response.get("members") or []
                page_ids = [str(member_id) for member_id in raw_members]
                if group_member_lookup_over_cap(
                    pages=page_count,
                    members=len(member_ids) + len(page_ids),
                ):
                    return None
                member_ids.extend(page_ids)
                response_metadata = members_response.get("response_metadata") or {}
                cursor = str(response_metadata.get("next_cursor") or "")
                if not cursor:
                    return member_ids
        except Exception as exc:
            logger.debug(
                "Slack channel member lookup failed for %s: %s",
                channel_id,
                safe_error("", exc),
            )
            return None

    async def _build_members(self, member_ids: list[str]) -> list[MessageMember]:
        unique_member_ids = list(dict.fromkeys(member_ids))
        members: list[MessageMember] = []
        for offset in range(0, len(unique_member_ids), 20):
            member_id_batch = unique_member_ids[offset : offset + 20]
            user_responses = await asyncio.gather(
                *(
                    self.web_client.users_info(user=member_id)
                    for member_id in member_id_batch
                ),
                return_exceptions=True,
            )
            for member_id, user_response in zip(
                member_id_batch, user_responses, strict=True
            ):
                if isinstance(user_response, BaseException):
                    members.append(MessageMember(user_id=member_id, nickname=member_id))
                    continue
                try:
                    user_data = cast(dict, user_response["user"])
                    nickname = (
                        user_data.get("real_name") or user_data.get("name") or member_id
                    )
                except KeyError, TypeError, AttributeError:
                    nickname = member_id
                members.append(
                    MessageMember(
                        user_id=member_id,
                        nickname=nickname,
                    ),
                )
        return members
