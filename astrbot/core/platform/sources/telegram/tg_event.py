import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import quote, unquote, urlsplit

import telegramify_markdown
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    ReactionTypeCustomEmoji,
    ReactionTypeEmoji,
    ReplyParameters,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import ExtBot

from astrbot import logger
from astrbot.core.message.components import (
    ActionRow,
    Button,
    Dice,
    File,
    Image,
    Location,
    Mention,
    MentionAll,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import AstrBotMessage, Group, MessageType, PlatformMetadata
from astrbot.core.platform.astr_message_event import (
    STREAMING_DELIVERY_ATTEMPTS_EXTRA,
    AstrMessageEvent,
)
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.send_result import DeliveryAttempt, PlatformSendResult
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.session_lock import SessionLockManager

from .rate_limit import COALESCED, LimitedTelegramClient, TelegramDeliveryLimiter

DraftSendOutcome = Literal["sent", "bad_request", "failed", "skipped"]
MediaKind = Literal["photo", "video", "document", "animation"]
TelegramClient = ExtBot | LimitedTelegramClient
_group_stream_locks = SessionLockManager()
_HTML_TAG_PATTERN = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*\b[^>]*>")


@dataclass(frozen=True, slots=True)
class _TelegramMediaItem:
    kind: MediaKind
    path: str
    filename: str | None = None


def _is_draft_content_bad_request(error: BadRequest) -> bool:
    """Return whether a draft request can succeed after removing Markdown."""
    message = str(error).casefold()
    return "parse entities" in message or "message is too long" in message


def _is_message_not_modified_bad_request(error: BadRequest) -> bool:
    """Return whether an edit failed only because the content is unchanged."""
    return "message is not modified" in str(error).casefold()


def _render_streaming_markdown(text: str, limit: int) -> str | None:
    """Return a MarkdownV2 rendering that keeps raw HTML and stays in *limit*."""
    core = text.strip()
    if not core:
        return None
    try:
        plain, entities = telegramify_markdown.convert(core)
        if not entities:
            return None
        if any(tag not in plain for tag in _HTML_TAG_PATTERN.findall(core)):
            return None
        rendered = text.replace(
            core,
            telegramify_markdown.entities_to_markdownv2(plain, entities),
            1,
        )
    except Exception as exc:
        logger.warning("Telegram Markdown conversion failed: %s", safe_error("", exc))
        return None
    if rendered == text or len(rendered) > limit:
        return None
    return rendered


def normalize_telegram_thread_id[ThreadId: (str, int)](
    message_thread_id: ThreadId | None,
    *,
    is_forum: bool = False,
) -> ThreadId | None:
    """Return the durable topic id, collapsing the forum General topic."""
    if message_thread_id is None:
        return None
    if is_forum and str(message_thread_id) == "1":
        return None
    return message_thread_id


def format_telegram_target(
    chat_id: str | int,
    message_thread_id: str | int | None,
    business_connection_id: str | None = None,
    *,
    is_forum: bool = False,
) -> str:
    """Keep chat, topic and Business namespace in a durable AstrBot target."""
    target = str(chat_id)
    if business_connection_id:
        target = f"business:{quote(business_connection_id, safe='')}:{target}"
    if message_thread_id is not None and not (
        is_forum and str(message_thread_id) == "1"
    ):
        target = f"{target}#{message_thread_id}"
    return target


def resolve_telegram_api_target(
    target_id: str,
) -> tuple[str, str | None, str | None]:
    """Resolve the Bot API chat, topic and Business connection parameters.

    Telegram's General topic has logical thread ID ``1`` but must be addressed
    by the parent chat without an explicit ``message_thread_id`` parameter.

    Returns:
        Chat ID, optional API thread ID, and optional Business connection ID.

    Raises:
        ValueError: The Business target lacks a connection or chat ID.
    """
    business_connection_id = None
    if target_id.startswith("business:"):
        _, encoded_connection_id, target_id = target_id.split(":", 2)
        business_connection_id = unquote(encoded_connection_id)
        if not business_connection_id or not target_id:
            raise ValueError("Invalid Telegram Business target")
    chat_id, separator, message_thread_id = target_id.partition("#")
    api_thread_id = (
        message_thread_id if separator and message_thread_id != "1" else None
    )
    return chat_id, api_thread_id, business_connection_id


def _is_gif(path: str) -> bool:
    if path.lower().endswith(".gif"):
        return True
    try:
        with open(path, "rb") as f:
            return f.read(6) in (b"GIF87a", b"GIF89a")
    except OSError:
        return False


def _escape_markdown_v2_text(text: str) -> str:
    """Escape user-controlled labels embedded in a MarkdownV2 link."""
    return re.sub(r"([_\*\[\]()~`>#+\-=|{}.!])", r"\\\1", text)


class _StreamingEditSession:
    """Mutable segment state for Telegram send/edit streaming."""

    def __init__(
        self,
        event: TelegramPlatformEvent,
        payload: dict[str, Any],
        edit_payload: dict[str, Any],
    ) -> None:
        self.event = event
        self.payload = payload
        self.edit_payload = edit_payload
        self.delta = ""
        self.current_content = ""
        self.message_id = None
        self.attempts: list[DeliveryAttempt] = []
        self.delivery_failed = False
        self._last_accepted_semantic_text = ""
        self._last_accepted_was_marker = False
        self.last_edit_time = 0.0
        self.throttle_interval = 0.6
        self.last_chat_action_time = 0.0
        self.chat_action_interval = 0.5

    def append_text(self, text: str) -> None:
        self.delta += text

    def append_accepted_attempt(
        self,
        semantic_text: str,
        *,
        message_ids: tuple[str, ...],
        is_marker: bool = False,
    ) -> None:
        """Record one accepted submission in local order with marker spacing."""
        if (
            self._last_accepted_semantic_text
            and semantic_text
            and (is_marker or self._last_accepted_was_marker)
            and not self._last_accepted_semantic_text.endswith((" ", "\n"))
            and not semantic_text.startswith((" ", "\n"))
        ):
            semantic_text = f" {semantic_text}"
        self.attempts.append(
            DeliveryAttempt(
                status="accepted",
                message_count=1,
                message_ids=message_ids,
                semantic_text=semantic_text,
            )
        )
        self._last_accepted_semantic_text = semantic_text
        self._last_accepted_was_marker = is_marker

    def record_media_attempt(self, result: Any, component: Any) -> None:
        """Record an accepted direct media submission for streaming delivery."""
        message_id = getattr(result, "message_id", None)
        self.append_accepted_attempt(
            f"[{component.__class__.__name__}]",
            message_ids=(str(message_id),) if message_id is not None else (),
            is_marker=True,
        )

    def build_interrupted_attempts(self) -> tuple[DeliveryAttempt, ...]:
        """Return complete attempts when streaming aborts by exception."""
        if self.current_content:
            self.append_accepted_attempt(
                self.current_content,
                message_ids=(str(self.message_id),)
                if self.message_id is not None
                else (),
            )
        remainder = self.delta
        if self.current_content and self.delta.startswith(self.current_content):
            remainder = self.delta[len(self.current_content) :]
        return (
            *self.attempts,
            DeliveryAttempt(
                status="unknown",
                semantic_text=remainder,
                error_summary="platform streaming interrupted before completion",
            ),
        )

    async def flush_pending_text(self) -> bool:
        """Finalize buffered text in Telegram-sized chunks before later media."""
        limit = self.event.MAX_MESSAGE_LENGTH
        while len(self.delta) > limit:
            overflow = self.delta[limit:]
            self.delta = self.delta[:limit]
            if not await self.finalize_segment():
                self.attempts.append(
                    DeliveryAttempt(
                        status="skipped",
                        semantic_text=overflow,
                        error_summary="telegram stream stopped after submission failure",
                    )
                )
                self.delta = ""
                self.delivery_failed = True
                return False
            self.delta = overflow
        if await self.finalize_segment():
            return True
        self.delivery_failed = True
        return False

    async def update_message(self, text: str, *, final: bool) -> bool:
        """Send or update the active segment and retain its accepted text."""
        try:
            if self.message_id is None:
                message = await self.event._client.send_message(
                    text=text, **cast(Any, self.payload)
                )
                self.message_id = message.message_id
            elif self.current_content != text:
                try:
                    result = await self.event._client.edit_message_text(
                        text=text,
                        message_id=self.message_id,
                        **self.edit_payload,
                    )
                except BadRequest as exc:
                    if not _is_message_not_modified_bad_request(exc):
                        raise
                else:
                    if result is COALESCED:
                        return True
            self.current_content = text
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Telegram streaming submission failed: %s", safe_error("", exc)
            )
            if self.current_content:
                self.append_accepted_attempt(
                    self.current_content,
                    message_ids=(str(self.message_id),),
                )
            self.attempts.append(
                DeliveryAttempt(
                    status="failed",
                    semantic_text=text[len(self.current_content) :],
                    error_summary="telegram streaming submission failed",
                )
            )
            return False

        if final:
            self.append_accepted_attempt(
                text,
                message_ids=(str(self.message_id),),
            )
        return True

    async def finalize_segment(self) -> bool:
        """Persist the active raw segment before opening another message."""
        if not self.delta.strip():
            self.delta = ""
            return True
        text = self.delta
        if not await self.update_message(text, final=True):
            return False
        self.current_content = ""
        self.delta = ""
        rendered = _render_streaming_markdown(text, self.event.MAX_MESSAGE_LENGTH)
        if rendered is not None:
            try:
                await self.event._client.edit_message_text(
                    text=rendered,
                    message_id=self.message_id,
                    parse_mode="MarkdownV2",
                    **self.edit_payload,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Telegram streaming Markdown finalization failed: %s",
                    safe_error("", exc),
                )
        self.message_id = None
        return True


class TelegramPlatformEvent(AstrMessageEvent):
    # Telegram 的最大消息长度限制
    MAX_MESSAGE_LENGTH = 4096

    # Telegram 的媒体说明上限
    MAX_CAPTION_LENGTH = 1024

    # sendMessageDraft 的 draft_id 类级递增计数器
    _TELEGRAM_DRAFT_ID_MAX = 2_147_483_647
    _next_draft_id: int = 0

    @classmethod
    def _allocate_draft_id(cls) -> int:
        """分配一个递增的 draft_id，溢出时归 1。"""
        cls._next_draft_id = (
            1
            if cls._next_draft_id >= cls._TELEGRAM_DRAFT_ID_MAX
            else cls._next_draft_id + 1
        )
        return cls._next_draft_id

    # 消息类型到 chat action 的映射，用于优先级判断
    ACTION_BY_TYPE: dict[type, str] = {
        Record: ChatAction.UPLOAD_VOICE,
        Video: ChatAction.UPLOAD_VIDEO,
        File: ChatAction.UPLOAD_DOCUMENT,
        Image: ChatAction.UPLOAD_PHOTO,
        Plain: ChatAction.TYPING,
    }

    def is_callback_event(self) -> bool:
        """Return whether this event carries a normalized Telegram callback."""
        from astrbot.core.platform.contracts.telegram import TelegramCallbackEvent

        return isinstance(self.get_extra("telegram_callback"), TelegramCallbackEvent)

    def get_callback_data(self) -> str | None:
        """Return the Telegram callback value, or None for other events."""
        from astrbot.core.platform.contracts.telegram import TelegramCallbackEvent

        callback = self.get_extra("telegram_callback")
        if isinstance(callback, TelegramCallbackEvent):
            return callback.data
        return None

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        client: ExtBot,
        limiter: TelegramDeliveryLimiter | None = None,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._client: TelegramClient = (
            LimitedTelegramClient(client, limiter) if limiter is not None else client
        )

    @classmethod
    def _split_message(cls, text: str) -> list[str]:
        """Split raw Telegram text without changing or truncating it."""
        return [
            text[offset : offset + cls.MAX_MESSAGE_LENGTH]
            for offset in range(0, len(text), cls.MAX_MESSAGE_LENGTH)
        ]

    @classmethod
    def _split_caption(cls, caption: str | None) -> tuple[str | None, str | None]:
        """Fit a media caption within Telegram's limit and return the overflow."""
        if not caption or len(caption) <= cls.MAX_CAPTION_LENGTH:
            return caption, None
        return caption[: cls.MAX_CAPTION_LENGTH], caption[cls.MAX_CAPTION_LENGTH :]

    @staticmethod
    def _reply_parameters(message_id: object) -> ReplyParameters | None:
        """Build a tolerant reply reference, ignoring non-numeric message IDs."""
        try:
            parsed = int(str(message_id))
        except TypeError, ValueError:
            return None
        return ReplyParameters(message_id=parsed, allow_sending_without_reply=True)

    @classmethod
    async def _send_text_chunks(
        cls,
        client: TelegramClient,
        text: str,
        payload: dict[str, Any],
        *,
        use_markdown: bool = True,
    ) -> list[str]:
        """按 Telegram 限制切分文本后逐段发送。"""
        message_ids: list[str] = []
        chunks = [chunk for chunk in cls._split_message(text) if chunk.strip()]
        for index, chunk in enumerate(chunks):
            chunk_payload = dict(payload)
            if index < len(chunks) - 1:
                chunk_payload.pop("reply_markup", None)
            if not use_markdown:
                result = await client.send_message(
                    text=chunk, **cast(Any, chunk_payload)
                )
            else:
                try:
                    markdown_text = telegramify_markdown.markdownify(
                        chunk,
                    )
                    result = await client.send_message(
                        text=markdown_text,
                        parse_mode="MarkdownV2",
                        **cast(Any, chunk_payload),
                    )
                except (ValueError, BadRequest) as e:
                    logger.warning(
                        f"Failed to convert message to Markdown，using normal text: {e!s}"
                    )
                    result = await client.send_message(
                        text=chunk, **cast(Any, chunk_payload)
                    )
            message_id = getattr(result, "message_id", None)
            if message_id is not None:
                message_ids.append(str(message_id))
        return message_ids

    @classmethod
    def _build_inline_keyboard(
        cls,
        rows: list[ActionRow],
    ) -> InlineKeyboardMarkup | None:
        """Render common button rows as a Telegram inline keyboard.

        Args:
            rows: Common action rows to render.

        Returns:
            Telegram markup, or ``None`` when no valid buttons remain.
        """
        keyboard: list[list[InlineKeyboardButton]] = []
        for row in rows:
            telegram_row: list[InlineKeyboardButton] = []
            for button in row.buttons:
                if isinstance(button.action, Button.UrlAction):
                    telegram_row.append(
                        InlineKeyboardButton(button.label, url=button.action.url)
                    )
                    continue

                if not isinstance(button.action, Button.CallbackAction):
                    continue
                callback_data = encode_button_callback(
                    button.id, button.action.data, expires_at=row.action_expires_at
                )
                if len(callback_data.encode("utf-8")) > 64:
                    logger.warning(
                        "Skipping Telegram button %r because its callback token "
                        "exceeds 64 bytes.",
                        button.id,
                    )
                    continue
                telegram_row.append(
                    InlineKeyboardButton(
                        button.label,
                        callback_data=callback_data,
                    )
                )
            if telegram_row:
                keyboard.append(telegram_row)

        return InlineKeyboardMarkup(keyboard) if keyboard else None

    @staticmethod
    def _last_renderable_index(
        chain: list[Any],
        *,
        mention_pending: bool,
    ) -> int | None:
        """Return the index of the last component that will send a message."""
        last: int | None = None
        pending_mention = mention_pending
        for index, component in enumerate(chain):
            if isinstance(component, Plain):
                if pending_mention or component.text.strip():
                    last = index
                    pending_mention = False
            elif isinstance(
                component,
                Image | Video | File | Record | Location | Dice,
            ):
                last = index
        return last

    @classmethod
    async def _send_chat_action(
        cls,
        client: TelegramClient,
        chat_id: str,
        action: ChatAction | str,
        message_thread_id: str | None = None,
        business_connection_id: str | None = None,
    ) -> Any:
        """Send a chat action in the originating Telegram namespace."""
        try:
            payload: dict[str, Any] = {"chat_id": chat_id, "action": action}
            if message_thread_id:
                payload["message_thread_id"] = message_thread_id
            if business_connection_id:
                payload["business_connection_id"] = business_connection_id
            await client.send_chat_action(**payload)
        except Exception as e:
            logger.warning(f"[Telegram] 发送 chat action 失败: {e}")

    @classmethod
    def _get_chat_action_for_chain(cls, chain: list[Any]) -> ChatAction | str:
        """根据消息链中的组件类型确定合适的 chat action（按优先级）"""
        for seg_type, action in cls.ACTION_BY_TYPE.items():
            if any(isinstance(seg, seg_type) for seg in chain):
                return action
        return ChatAction.TYPING

    @classmethod
    async def _send_media_with_action(
        cls,
        client: TelegramClient,
        upload_action: ChatAction | str,
        send_coro,
        *,
        user_name: str,
        message_thread_id: str | None = None,
        **payload: Any,
    ) -> None:
        """发送媒体时显示 upload action，发送完成后恢复 typing"""
        effective_thread_id = message_thread_id or cast(
            str | None, payload.get("message_thread_id")
        )
        await cls._send_chat_action(
            client,
            user_name,
            upload_action,
            effective_thread_id,
            payload.get("business_connection_id"),
        )
        send_payload = dict(payload)
        if effective_thread_id and "message_thread_id" not in send_payload:
            send_payload["message_thread_id"] = effective_thread_id
        result = await send_coro(**send_payload)
        await cls._send_chat_action(
            client,
            user_name,
            ChatAction.TYPING,
            effective_thread_id,
            payload.get("business_connection_id"),
        )
        return result

    @classmethod
    async def _send_location(
        cls,
        client: TelegramClient,
        component: Location,
        payload: dict[str, Any],
    ) -> Any:
        """Send a venue when title and address exist, otherwise a plain location."""
        title = (component.title or "").strip()
        address = (component.content or "").strip()
        if title and address:
            return await client.send_venue(
                latitude=component.lat,
                longitude=component.lon,
                title=title,
                address=address,
                **cast(Any, payload),
            )
        return await client.send_location(
            latitude=component.lat,
            longitude=component.lon,
            **cast(Any, payload),
        )

    @classmethod
    async def _send_voice_with_fallback(
        cls,
        client: TelegramClient,
        path: str,
        payload: dict[str, Any],
        *,
        caption: str | None = None,
        user_name: str = "",
        message_thread_id: str | None = None,
        use_media_action: bool = False,
    ) -> Any:
        """Send a voice message, falling back to a document if the user's
        privacy settings forbid voice messages (``BadRequest`` with
        ``Voice_messages_forbidden``).

        When *use_media_action* is ``True`` the helper wraps the send calls
        with ``_send_media_with_action`` (used by the streaming path).
        """
        caption, overflow = cls._split_caption(caption)
        try:
            if use_media_action:
                media_payload = dict(payload)
                if message_thread_id and "message_thread_id" not in media_payload:
                    media_payload["message_thread_id"] = message_thread_id
                return await cls._send_media_with_action(
                    client,
                    ChatAction.UPLOAD_VOICE,
                    client.send_voice,
                    user_name=user_name,
                    voice=path,
                    **cast(Any, media_payload),
                )
            else:
                return await client.send_voice(voice=path, **cast(Any, payload))
        except BadRequest as e:
            # python-telegram-bot raises BadRequest for Voice_messages_forbidden;
            # distinguish the voice-privacy case via the API error message.
            if "Voice_messages_forbidden" not in e.message:
                raise
            logger.warning(
                "User privacy settings prevent receiving voice messages, falling back to sending an audio file. "
                "To enable voice messages, go to Telegram Settings → Privacy and Security → Voice Messages → set to 'Everyone'."
            )
            if use_media_action:
                media_payload = dict(payload)
                if message_thread_id and "message_thread_id" not in media_payload:
                    media_payload["message_thread_id"] = message_thread_id
                result = await cls._send_media_with_action(
                    client,
                    ChatAction.UPLOAD_DOCUMENT,
                    client.send_document,
                    user_name=user_name,
                    document=path,
                    caption=caption,
                    **cast(Any, media_payload),
                )
            else:
                result = await client.send_document(
                    document=path,
                    caption=caption,
                    **cast(Any, payload),
                )
            if overflow is not None:
                await cls._send_text_chunks(
                    client, overflow, payload, use_markdown=False
                )
            return result

    async def _ensure_typing(
        self,
        user_name: str,
        message_thread_id: str | None = None,
    ) -> None:
        """确保显示 typing 状态"""
        _, _, business_connection_id = resolve_telegram_api_target(
            self.route_identity.target_id
        )
        await self._send_chat_action(
            self._client,
            user_name,
            ChatAction.TYPING,
            message_thread_id,
            business_connection_id,
        )

    async def send_typing(self) -> None:
        user_name, message_thread_id, _ = resolve_telegram_api_target(
            self.route_identity.target_id
        )

        await self._ensure_typing(user_name, message_thread_id)

    @classmethod
    async def send_with_client(
        cls,
        client: TelegramClient,
        message: MessageChain,
        user_name: str,
        limiter: TelegramDeliveryLimiter | None = None,
        *,
        platform_id: str = "",
    ) -> PlatformSendResult:
        if limiter is not None:
            client = LimitedTelegramClient(client, limiter)
        route_target = user_name
        has_reply = False
        reply_message_id = None
        mention_prefix: list[str] = []
        use_markdown = message.use_markdown_ is not False
        for component in message.chain:
            if isinstance(component, Reply):
                has_reply = True
                reply_message_id = component.id
            elif isinstance(component, Mention):
                target = str(component.target)
                name = component.name or target
                if use_markdown and target.isdigit():
                    mention_prefix.append(
                        f"[{_escape_markdown_v2_text(name)}](tg://user?id={target})"
                    )
                else:
                    mention_prefix.append(f"@{name.lstrip('@')}")
            elif isinstance(component, MentionAll):
                logger.warning(
                    "Telegram has no Bot API token for notifying every group member; "
                    "ignoring MentionAll"
                )

        user_name, message_thread_id, business_connection_id = (
            resolve_telegram_api_target(user_name)
        )
        await cls._send_chat_action(
            client,
            user_name,
            cls._get_chat_action_for_chain(message.chain),
            message_thread_id,
            business_connection_id,
        )

        action_rows = [
            component for component in message.chain if isinstance(component, ActionRow)
        ]
        reply_markup = (
            await asyncio.to_thread(cls._build_inline_keyboard, action_rows)
            if action_rows
            else None
        )
        last_renderable_index = cls._last_renderable_index(
            list(message.chain),
            mention_pending=bool(mention_prefix),
        )

        message_ids: list[str] = []
        message_count = 0
        mention_prefix_text = " ".join(mention_prefix)
        index = 0
        while index < len(message.chain):
            component = message.chain[index]
            payload = cls._base_send_payload(
                user_name,
                has_reply=has_reply,
                reply_message_id=reply_message_id,
                message_thread_id=message_thread_id,
                business_connection_id=business_connection_id,
            )

            if isinstance(component, Plain):
                text = (
                    f"{mention_prefix_text} {component.text}"
                    if mention_prefix_text
                    else component.text
                )
                if not text.strip():
                    index += 1
                    continue
                if reply_markup is not None and index == last_renderable_index:
                    payload["reply_markup"] = reply_markup
                ids = await cls._send_text_chunks(
                    client, text, payload, use_markdown=use_markdown
                )
                message_ids.extend(ids)
                message_count += len(ids) or len(
                    [chunk for chunk in cls._split_message(text) if chunk.strip()]
                )
                mention_prefix_text = ""
            elif isinstance(component, Image | Video | File):
                ids, count, index = await cls._send_media_components(
                    client,
                    message.chain,
                    index,
                    payload,
                    mention_prefix_text,
                    use_markdown=use_markdown,
                    reply_markup=reply_markup,
                    last_renderable_index=last_renderable_index,
                )
                message_ids.extend(ids)
                message_count += count
                mention_prefix_text = ""
                continue
            elif isinstance(component, Record):
                if reply_markup is not None and index == last_renderable_index:
                    payload["reply_markup"] = reply_markup
                path = await component.convert_to_file_path()
                result = await cls._send_voice_with_fallback(
                    client,
                    path,
                    payload,
                    caption=component.text or None,
                    use_media_action=False,
                )
                message_count += 1
                if (message_id := getattr(result, "message_id", None)) is not None:
                    message_ids.append(str(message_id))
            elif isinstance(component, Location):
                if reply_markup is not None and index == last_renderable_index:
                    payload["reply_markup"] = reply_markup
                result = await cls._send_location(client, component, payload)
                message_count += 1
                if (message_id := getattr(result, "message_id", None)) is not None:
                    message_ids.append(str(message_id))
            elif isinstance(component, Dice):
                if reply_markup is not None and index == last_renderable_index:
                    payload["reply_markup"] = reply_markup
                result = await client.send_dice(**cast(Any, payload))
                message_count += 1
                if (message_id := getattr(result, "message_id", None)) is not None:
                    message_ids.append(str(message_id))
            index += 1

        if action_rows and last_renderable_index is None:
            payload = cls._base_send_payload(
                user_name,
                has_reply=has_reply,
                reply_message_id=reply_message_id,
                message_thread_id=message_thread_id,
                business_connection_id=business_connection_id,
            )
            ids, count = await cls._send_action_row_fallback(
                client,
                action_rows,
                payload,
                use_markdown=use_markdown,
                reply_markup=reply_markup,
            )
            message_ids.extend(ids)
            message_count += count

        return PlatformSendResult(
            platform_id=platform_id,
            success=True,
            target=route_target,
            message_count=message_count,
            message_ids=tuple(message_ids),
        )

    @staticmethod
    def _base_send_payload(
        user_name: str,
        *,
        has_reply: bool,
        reply_message_id: Any,
        message_thread_id: str | None,
        business_connection_id: str | None,
    ) -> dict[str, Any]:
        """Build the shared Telegram send payload for one component."""
        payload: dict[str, Any] = {"chat_id": user_name}
        if has_reply:
            reply_parameters = TelegramPlatformEvent._reply_parameters(reply_message_id)
            if reply_parameters is not None:
                payload["reply_parameters"] = reply_parameters
        if message_thread_id:
            payload["message_thread_id"] = message_thread_id
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id
        return payload

    @classmethod
    async def _send_media_components(
        cls,
        client: TelegramClient,
        chain: list[Any],
        index: int,
        payload: dict[str, Any],
        mention_prefix_text: str,
        *,
        use_markdown: bool,
        reply_markup: InlineKeyboardMarkup | None,
        last_renderable_index: int | None,
    ) -> tuple[list[str], int, int]:
        """Send a contiguous media run and return its ids, count, and next index."""
        run: list[Image | Video | File] = []
        while index < len(chain) and isinstance(chain[index], Image | Video | File):
            run.append(cast(Image | Video | File, chain[index]))
            index += 1
        items = [await cls._resolve_media_item(item) for item in run]
        caption = None
        if len(run) >= 2 and index < len(chain):
            following = chain[index]
            if isinstance(following, Plain) and following.text:
                caption = following.text
                index += 1
        elif len(run) == 1 and isinstance(run[0], Video):
            caption = getattr(run[0], "text", None) or None
        message_ids: list[str] = []
        count = 0
        if mention_prefix_text:
            if caption:
                caption = f"{mention_prefix_text} {caption}"
            elif len(run) < 2:
                ids = await cls._send_text_chunks(
                    client,
                    mention_prefix_text,
                    payload,
                    use_markdown=use_markdown,
                )
                message_ids.extend(ids)
                count += len(ids) or 1
        if (
            reply_markup is not None
            and last_renderable_index is not None
            and last_renderable_index < index
        ):
            payload["reply_markup"] = reply_markup
        ids = await cls._send_media_run(client, items, payload, caption=caption)
        message_ids.extend(ids)
        count += len(ids) or len(items)
        return message_ids, count, index

    @classmethod
    async def _send_action_row_fallback(
        cls,
        client: TelegramClient,
        action_rows: list[ActionRow],
        payload: dict[str, Any],
        *,
        use_markdown: bool,
        reply_markup: InlineKeyboardMarkup | None,
    ) -> tuple[list[str], int]:
        """Send the prompt text that carries button rows with no other content."""
        fallback_text = next(
            (
                row.fallback_text
                for row in action_rows
                if row.fallback_text and row.fallback_text.strip()
            ),
            "Choose an option:",
        )
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        ids = await cls._send_text_chunks(
            client, fallback_text, payload, use_markdown=use_markdown
        )
        return ids, len(ids) or 1

    @staticmethod
    async def _resolve_media_item(
        component: Image | Video | File,
    ) -> _TelegramMediaItem:
        """Resolve one media component into the payload shared by every send path."""
        if isinstance(component, Image):
            path = await component.convert_to_file_path()
            kind: MediaKind = (
                "animation"
                if component.sub_type == "animation" or _is_gif(path)
                else "photo"
            )
            return _TelegramMediaItem(kind=kind, path=path)
        if isinstance(component, Video):
            return _TelegramMediaItem(
                kind="video",
                path=await component.convert_to_file_path(),
            )
        path = await component.get_file()
        return _TelegramMediaItem(
            kind="document",
            path=path,
            filename=component.name or os.path.basename(path),
        )

    @staticmethod
    def _build_album_media(
        items: list[_TelegramMediaItem],
        caption: str | None,
    ) -> list[Any]:
        media: list[Any] = []
        for offset, item in enumerate(items):
            # InputMedia* treats local path strings as ``file://`` URIs, which
            # the hosted Bot API rejects. Attach each file as multipart data.
            with open(item.path, "rb") as file_handle:
                media_file = InputFile(
                    file_handle,
                    filename=item.filename or os.path.basename(item.path),
                    attach=True,
                )
            item_caption = caption if offset == 0 else None
            if item.kind == "photo":
                media.append(InputMediaPhoto(media=media_file, caption=item_caption))
            elif item.kind == "video":
                media.append(InputMediaVideo(media=media_file, caption=item_caption))
            else:
                media.append(InputMediaDocument(media=media_file, caption=item_caption))
        return media

    @staticmethod
    async def _send_media_item(
        client: TelegramClient,
        item: _TelegramMediaItem,
        payload: dict[str, Any],
        *,
        caption: str | None = None,
    ) -> Any:
        send_payload = dict(payload)
        if caption is not None:
            send_payload["caption"] = caption
        if item.kind == "animation":
            return await client.send_animation(
                animation=item.path, **cast(Any, send_payload)
            )
        if item.kind == "video":
            return await client.send_video(video=item.path, **cast(Any, send_payload))
        if item.kind == "document":
            return await client.send_document(
                document=item.path,
                filename=item.filename,
                **cast(Any, send_payload),
            )
        return await client.send_photo(photo=item.path, **cast(Any, send_payload))

    @classmethod
    async def _send_media_run(
        cls,
        client: TelegramClient,
        items: list[_TelegramMediaItem],
        payload: dict[str, Any],
        *,
        caption: str | None = None,
    ) -> list[str]:
        """Send compatible media runs as bounded albums with ordered fallback."""
        caption, overflow = cls._split_caption(caption)
        reply_markup = payload.pop("reply_markup", None)
        message_ids: list[str] = []
        compatible = (
            reply_markup is None
            and len(items) >= 2
            and all(item.kind != "animation" for item in items)
        )
        sent = 0
        if compatible:
            for start in range(0, len(items), 10):
                chunk = items[start : start + 10]
                if len(chunk) < 2:
                    break
                try:
                    result = await client.send_media_group(
                        media=cls._build_album_media(
                            chunk,
                            caption if start == 0 else None,
                        ),
                        **cast(Any, payload),
                    )
                except Exception as exc:
                    logger.warning(
                        "Telegram media group failed; falling back to ordered uploads: %s",
                        safe_error("", exc),
                    )
                    break
                sent += len(chunk)
                if isinstance(result, list):
                    message_ids.extend(
                        str(item.message_id)
                        for item in result
                        if getattr(item, "message_id", None) is not None
                    )
        if sent:
            caption = None
        remaining = items[sent:]
        for offset, item in enumerate(remaining):
            item_payload = payload
            if (
                reply_markup is not None
                and overflow is None
                and offset == len(remaining) - 1
            ):
                item_payload = {**payload, "reply_markup": reply_markup}
            result = await cls._send_media_item(
                client,
                item,
                item_payload,
                caption=caption if offset == 0 else None,
            )
            if (message_id := getattr(result, "message_id", None)) is not None:
                message_ids.append(str(message_id))
        if overflow is not None:
            overflow_payload = (
                {**payload, "reply_markup": reply_markup}
                if reply_markup is not None
                else payload
            )
            message_ids.extend(
                await cls._send_text_chunks(
                    client, overflow, overflow_payload, use_markdown=False
                )
            )
        return message_ids

    async def send(self, message: MessageChain):
        result = await self.send_with_client(
            self._client,
            message,
            self.route_identity.target_id,
            platform_id=self.get_platform_id(),
        )
        # Preserve AstrMessageEvent's metrics and outbound-state bookkeeping
        # while returning the platform's concrete message IDs.
        await self._record_send(message, outcome=result)
        return result

    async def get_group(
        self, group_id: str | None = None, **kwargs: Any
    ) -> Group | None:
        """Get Telegram group metadata available to the bot.

        Telegram topics use ``<chat_id>#<thread_id>`` inside AstrBot. The Bot API
        calls target the parent chat while the returned group keeps the topic-aware ID.

        Args:
            group_id: AstrBot group ID to query. Defaults to the current group.
            **kwargs: Reserved for compatibility with the platform event interface.

        Returns:
            Enriched group metadata, or ``None`` when no group ID is available.
        """
        requested_group_id = str(group_id or self.get_group_id())
        if not requested_group_id:
            return None

        current_group = self.message_obj.group
        group = Group.from_inbound(current_group, requested_group_id)
        topic_name = (
            getattr(self.message_obj, "_telegram_topic_name", None)
            if current_group and current_group.group_id == requested_group_id
            else None
        )
        chat_id, _, _ = resolve_telegram_api_target(requested_group_id)
        api_chat_id: str | int = (
            int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        )

        try:
            chat = await self._client.get_chat(chat_id=api_chat_id)
            title = getattr(chat, "title", None)
            if isinstance(title, str):
                group.group_name = (
                    f"{title}-{topic_name}"
                    if isinstance(topic_name, str) and topic_name
                    else title
                )

            photo = getattr(chat, "photo", None)
            file_id = getattr(photo, "big_file_id", None) if photo else None
            if file_id:
                try:
                    photo_file = await self._client.get_file(file_id=file_id)
                    group.group_avatar = self._resolve_telegram_file_url(
                        getattr(photo_file, "file_path", None),
                    )
                except Exception as exc:
                    logger.warning(
                        "[Telegram] Failed to get group photo for %s: %s",
                        chat_id,
                        safe_error("", exc),
                    )
                    group.group_avatar = None
        except Exception as exc:
            logger.warning(
                "[Telegram] Failed to get group information for %s: %s",
                chat_id,
                safe_error("", exc),
            )

        try:
            group.member_count = await self._client.get_chat_member_count(
                chat_id=api_chat_id
            )
        except Exception as exc:
            logger.warning(
                "[Telegram] Failed to get group member count for %s: %s",
                chat_id,
                safe_error("", exc),
            )

        try:
            administrators = await self._client.get_chat_administrators(
                chat_id=api_chat_id
            )
            group.group_admins = []
            for administrator in administrators:
                status = getattr(administrator, "status", None)
                user = getattr(administrator, "user", None)
                user_id = getattr(user, "id", None)
                if user_id is None:
                    continue
                if status == "creator":
                    group.group_owner = str(user_id)
                elif status == "administrator":
                    group.group_admins.append(str(user_id))
        except Exception as exc:
            logger.warning(
                "[Telegram] Failed to get group administrators for %s: %s",
                chat_id,
                safe_error("", exc),
            )

        return group

    def _resolve_telegram_file_url(self, file_path: object) -> str | None:
        """Join a Bot API file path with the adapter file base URL.

        Args:
            file_path: Relative Bot API path or already-absolute file URL.

        Returns:
            A usable file URL, or ``None`` when the path cannot be resolved.
        """
        path = str(file_path or "").strip()
        if not path:
            return None
        if urlsplit(path).scheme:
            return path
        base = str(getattr(self._client, "base_file_url", "") or "").rstrip("/")
        if not base:
            return None
        return f"{base}/{path.lstrip('/')}"

    async def react(self, emoji: str | None, big: bool = False) -> None:
        """给原消息添加 Telegram 反应：
        - 普通 emoji：传入 '👍'、'😂' 等
        - 自定义表情：传入其 custom_emoji_id（纯数字字符串）
        - 取消本机器人的反应：传入 None 或空字符串
        """
        try:
            chat_id, _, business_connection_id = resolve_telegram_api_target(
                self.route_identity.target_id
            )
            if business_connection_id:
                logger.debug("Telegram Business reactions are unsupported")
                return
            message_id = int(self.message_obj.message_id)

            # 组装 reaction 参数（必须是 ReactionType 的列表）
            if not emoji:  # 清空本 bot 的反应
                reaction_param = []  # 空列表表示移除本 bot 的反应
            elif emoji.isdigit():  # 自定义表情：传 custom_emoji_id
                reaction_param = [ReactionTypeCustomEmoji(emoji)]
            else:  # 普通 emoji
                reaction_param = [ReactionTypeEmoji(emoji)]

            await self._client.set_message_reaction(
                chat_id=chat_id,
                message_id=message_id,
                reaction=reaction_param,  # 注意是列表
                is_big=big,  # 可选：大动画
            )
        except Exception as e:
            logger.error(f"[Telegram] 添加反应失败: {e}")

    async def _send_message_draft(
        self,
        chat_id: str,
        draft_id: int,
        text: str,
        message_thread_id: str | None = None,
        parse_mode: str | None = None,
    ) -> DraftSendOutcome:
        """通过 Bot.send_message_draft 发送草稿消息（流式推送部分消息）。

        该 API 仅支持私聊。

        Args:
            chat_id: 目标私聊的 chat_id
            draft_id: 草稿唯一标识，非零整数；相同 draft_id 的变更会以动画展示
            text: 消息文本，1-4096 字符
            message_thread_id: 可选，目标消息线程 ID
            parse_mode: 可选，消息文本的解析模式

        Returns:
            ``sent``、``bad_request``、``failed`` 或 ``skipped``。
        """
        if not text or not text.strip():
            return "skipped"

        try:
            kwargs: dict[str, Any] = {}
            if message_thread_id:
                kwargs["message_thread_id"] = int(message_thread_id)
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            logger.debug(
                f"[Telegram] sendMessageDraft: chat_id={chat_id}, draft_id={draft_id}, text_len={len(text)}"
            )
            result = await self._client.send_message_draft(
                chat_id=int(chat_id),
                draft_id=draft_id,
                text=text,
                **kwargs,
            )
            if result is COALESCED:
                return "skipped"
            return "sent"
        except asyncio.CancelledError:
            raise
        except (TypeError, ValueError) as e:
            logger.warning(f"[Telegram] sendMessageDraft 参数无效: {safe_error('', e)}")
            return "failed"
        except BadRequest as e:
            logger.warning(f"[Telegram] sendMessageDraft 请求无效: {safe_error('', e)}")
            if parse_mode and _is_draft_content_bad_request(e):
                return "bad_request"
            return "failed"
        except Exception as e:
            logger.warning(f"[Telegram] sendMessageDraft 失败: {safe_error('', e)}")
            return "failed"

    async def _process_chain_items(
        self,
        chain: MessageChain,
        payload: dict[str, Any],
        user_name: str,
        message_thread_id: str | None,
        on_text: Callable[[str], None],
        before_media: Callable[[], Awaitable[bool]] | None = None,
        on_media_attempt: Callable[[Any, Any], None] | None = None,
    ) -> None:
        """处理 MessageChain 中的各类组件，文本通过 on_text 回调追加，媒体直接发送。"""
        for i in chain.chain:
            if isinstance(i, Plain):
                on_text(i.text)
                continue
            if not isinstance(i, (Image, File, Record, Video, Location, Dice)):
                logger.warning(f"不支持的消息类型: {type(i)}")
                continue
            if before_media is not None and not await before_media():
                return
            if isinstance(i, Image):
                image_path = await i.convert_to_file_path()
                if i.sub_type == "animation" or _is_gif(image_path):
                    action = ChatAction.UPLOAD_VIDEO
                    send_coro = self._client.send_animation
                    media_kwarg = {"animation": image_path}
                else:
                    action = ChatAction.UPLOAD_PHOTO
                    send_coro = self._client.send_photo
                    media_kwarg = {"photo": image_path}
                result = await self._send_media_with_action(
                    self._client,
                    action,
                    send_coro,
                    user_name=user_name,
                    **media_kwarg,
                    **cast(Any, payload),
                )
                if on_media_attempt is not None:
                    on_media_attempt(result, i)
            elif isinstance(i, File):
                path = await i.get_file()
                name = i.name or os.path.basename(path)
                result = await self._send_media_with_action(
                    self._client,
                    ChatAction.UPLOAD_DOCUMENT,
                    self._client.send_document,
                    user_name=user_name,
                    document=path,
                    filename=name,
                    **cast(Any, payload),
                )
                if on_media_attempt is not None:
                    on_media_attempt(result, i)
            elif isinstance(i, Record):
                path = await i.convert_to_file_path()
                result = await self._send_voice_with_fallback(
                    self._client,
                    path,
                    payload,
                    caption=i.text or None,
                    user_name=user_name,
                    message_thread_id=message_thread_id,
                    use_media_action=True,
                )
                if on_media_attempt is not None:
                    on_media_attempt(result, i)
            elif isinstance(i, Video):
                path = await i.convert_to_file_path()
                result = await self._send_media_with_action(
                    self._client,
                    ChatAction.UPLOAD_VIDEO,
                    self._client.send_video,
                    user_name=user_name,
                    video=path,
                    **cast(Any, payload),
                )
                if on_media_attempt is not None:
                    on_media_attempt(result, i)
            elif isinstance(i, Location):
                result = await self._send_location(self._client, i, payload)
                if on_media_attempt is not None:
                    on_media_attempt(result, i)
            elif isinstance(i, Dice):
                result = await self._client.send_dice(**cast(Any, payload))
                if on_media_attempt is not None:
                    on_media_attempt(result, i)

    async def _send_final_segment(
        self,
        delta: str,
        payload: dict[str, Any],
    ) -> list[str]:
        """将累积文本作为 MarkdownV2 真实消息发送，失败时回退到纯文本。"""
        return await self._send_text_chunks(self._client, delta, payload)

    async def send_streaming(self, generator, use_fallback: bool = False):
        user_name, message_thread_id, business_connection_id = (
            resolve_telegram_api_target(self.route_identity.target_id)
        )
        payload = {
            "chat_id": user_name,
        }
        if message_thread_id:
            payload["message_thread_id"] = message_thread_id
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id

        # Drafts cannot address a Business connection.
        use_draft = (
            self.get_message_type() == MessageType.FRIEND_MESSAGE
            and business_connection_id is None
        )

        if use_draft:
            logger.info("[Telegram] 流式输出: 使用 sendMessageDraft (私聊)")
            result = await self._send_streaming_draft(
                user_name, message_thread_id, payload, generator
            )
            return await self._record_streaming_send(result)
        logger.info("[Telegram] Streaming through send/edit messages")
        # One stream per bot and destination; group IDs include the topic.
        destination = self.get_group_id() or self.route_identity.target_id
        key = f"{self.get_platform_id()}:{destination}"
        async with _group_stream_locks.acquire_lock(key):
            return await self._send_streaming_edit(
                user_name, message_thread_id, payload, generator
            )

    def _final_segment_attempt(self, text: str, sent: Any) -> DeliveryAttempt:
        """Convert one final-segment submission into a delivery attempt."""
        if sent is None:
            return DeliveryAttempt(
                status="unknown",
                semantic_text=text,
                error_summary="telegram final segment returned no receipt",
            )
        if isinstance(sent, PlatformSendResult):
            return sent.to_delivery_attempt(semantic_text=text)
        message_ids = tuple(str(message_id) for message_id in sent)
        if not message_ids:
            return DeliveryAttempt(
                status="skipped",
                semantic_text=text,
            )
        return DeliveryAttempt(
            status="accepted",
            message_count=len(message_ids),
            message_ids=message_ids,
            semantic_text=text,
        )

    async def _send_streaming_draft(
        self,
        user_name: str,
        message_thread_id: str | None,
        payload: dict[str, Any],
        generator,
    ) -> PlatformSendResult:
        """使用 sendMessageDraft API 进行流式推送（私聊专用）。

        流式过程中使用 sendMessageDraft 推送草稿动画，
        流式结束后发送一条真实消息保留最终内容（draft 是临时的，会消失）。
        使用信号驱动的发送循环：每次有新 token 到达时唤醒发送，
        发送频率由网络 RTT 自然限制（最多一个请求 in-flight）。
        """
        draft_id = self._allocate_draft_id()
        delta = ""
        last_sent_text = ""
        done = False  # 信号：生成器已结束
        text_changed = asyncio.Event()  # 有新 token 到达时触发
        attempts: list[DeliveryAttempt] = []

        async def _send_real_segment(text: str) -> None:
            sent = await self._send_final_segment(text, payload)
            attempts.append(self._final_segment_attempt(text, sent))

        def _record_media_attempt(result: Any, component: Any) -> None:
            message_id = getattr(result, "message_id", None)
            attempts.append(
                DeliveryAttempt(
                    status="accepted",
                    message_count=1,
                    message_ids=(str(message_id),) if message_id is not None else (),
                    semantic_text=f"[{component.__class__.__name__}]",
                )
            )

        async def _draft_sender_loop() -> None:
            """信号驱动的草稿发送循环，有新内容就发，RTT 自然限流。"""
            nonlocal last_sent_text
            while not done:
                await text_changed.wait()
                text_changed.clear()
                if done:
                    break
                # 发送最新的缓冲区内容（MarkdownV2 渲染，与真实消息一致）
                if delta and delta != last_sent_text:
                    draft_text = delta[: self.MAX_MESSAGE_LENGTH]
                    if draft_text != last_sent_text:
                        try:
                            md = telegramify_markdown.markdownify(
                                draft_text,
                            )
                            outcome = await self._send_message_draft(
                                user_name,
                                draft_id,
                                md,
                                message_thread_id,
                                parse_mode="MarkdownV2",
                            )
                            if outcome == "bad_request":
                                outcome = await self._send_message_draft(
                                    user_name,
                                    draft_id,
                                    draft_text,
                                    message_thread_id,
                                )
                            if outcome == "sent":
                                last_sent_text = draft_text
                        except Exception:
                            # markdownify 对未闭合语法可能失败，回退纯文本
                            outcome = await self._send_message_draft(
                                user_name,
                                draft_id,
                                draft_text,
                                message_thread_id,
                            )
                            if outcome == "sent":
                                last_sent_text = draft_text

        sender_task = asyncio.create_task(_draft_sender_loop())

        def _append_text(t: str) -> None:
            nonlocal delta
            delta += t
            text_changed.set()  # 唤醒发送循环

        async def _flush_before_media() -> bool:
            nonlocal delta, draft_id, last_sent_text
            if not delta:
                return True
            pending = delta
            delta = ""
            last_sent_text = ""
            await self._send_message_draft(
                user_name,
                draft_id,
                "\u23f3",
                message_thread_id,
            )
            await _send_real_segment(pending)
            draft_id = self._allocate_draft_id()
            return True

        try:
            try:
                async for chain in generator:
                    if not isinstance(chain, MessageChain):
                        continue

                    if chain.type == "break":
                        # 分割符：发送真实消息保留内容，重置缓冲区
                        if delta:
                            # 用 emoji 清空 draft 显示，避免 draft 和真实消息同时可见
                            await self._send_message_draft(
                                user_name,
                                draft_id,
                                "\u23f3",
                                message_thread_id,
                            )
                            await _send_real_segment(delta)
                        delta = ""
                        last_sent_text = ""
                        draft_id = self._allocate_draft_id()
                        continue

                    await self._process_chain_items(
                        chain,
                        payload,
                        user_name,
                        message_thread_id,
                        _append_text,
                        _flush_before_media,
                        _record_media_attempt,
                    )
            finally:
                done = True
                text_changed.set()  # 唤醒循环使其退出
                await sender_task

            # 流式结束：用 emoji 清空 draft，然后发真实消息持久化
            if delta:
                await self._send_message_draft(
                    user_name,
                    draft_id,
                    "\u23f3",
                    message_thread_id,
                )
                await _send_real_segment(delta)
        except BaseException:
            attempts.append(
                DeliveryAttempt(
                    status="unknown",
                    semantic_text=delta,
                    error_summary="platform streaming interrupted before completion",
                )
            )
            await self._publish_streaming_attempts(attempts)
            raise

        return PlatformSendResult.from_delivery_attempts(
            attempts,
            platform_id=self.get_platform_id(),
            target=self.route_identity.target_id,
        )

    async def _send_streaming_edit(
        self,
        user_name: str,
        message_thread_id: str | None,
        payload: dict[str, Any],
        generator,
    ) -> PlatformSendResult:
        """Stream with sends and edits for group or Business chats."""
        edit_payload = {"chat_id": payload["chat_id"]}
        if "business_connection_id" in payload:
            edit_payload["business_connection_id"] = payload["business_connection_id"]
        session = _StreamingEditSession(self, payload, edit_payload)

        # 发送初始 typing 状态
        await self._ensure_typing(user_name, message_thread_id)
        session.last_chat_action_time = asyncio.get_running_loop().time()

        try:
            async for chain in generator:
                if not isinstance(chain, MessageChain):
                    continue

                if chain.type == "break":
                    if not await session.finalize_segment():
                        session.delivery_failed = True
                        break
                    continue

                for component in chain.chain:
                    if isinstance(component, Reply):
                        reply_parameters = self._reply_parameters(component.id)
                        if reply_parameters is not None:
                            payload["reply_parameters"] = reply_parameters

                await self._process_chain_items(
                    chain,
                    payload,
                    user_name,
                    message_thread_id,
                    session.append_text,
                    session.flush_pending_text,
                    session.record_media_attempt,
                )

                while len(session.delta) > self.MAX_MESSAGE_LENGTH:
                    overflow = session.delta[self.MAX_MESSAGE_LENGTH :]
                    session.delta = session.delta[: self.MAX_MESSAGE_LENGTH]
                    if not await session.finalize_segment():
                        if overflow:
                            session.attempts.append(
                                DeliveryAttempt(
                                    status="skipped",
                                    semantic_text=overflow,
                                    error_summary="telegram stream stopped after submission failure",
                                )
                            )
                        session.delivery_failed = True
                        break
                    session.delta = overflow
                if (
                    not session.delivery_failed
                    and session.delta.strip()
                    and session.delta != session.current_content
                ):
                    current_time = asyncio.get_running_loop().time()
                    time_since_last_edit = current_time - session.last_edit_time
                    if (
                        session.message_id is None
                        or time_since_last_edit >= session.throttle_interval
                    ):
                        current_time = asyncio.get_running_loop().time()
                        if (
                            current_time - session.last_chat_action_time
                            >= session.chat_action_interval
                        ):
                            await self._ensure_typing(user_name, message_thread_id)
                            session.last_chat_action_time = current_time
                        if not await session.update_message(session.delta, final=False):
                            session.delivery_failed = True
                            break
                        session.last_edit_time = asyncio.get_running_loop().time()

                if session.delivery_failed:
                    break

            if session.delta and not session.delivery_failed:
                await session.finalize_segment()
        except BaseException:
            await self._publish_streaming_attempts(session.build_interrupted_attempts())
            raise
        result = PlatformSendResult.from_delivery_attempts(
            session.attempts,
            platform_id=self.get_platform_id(),
            target=self.route_identity.target_id,
        )
        await self._record_streaming_send(result)
        return result

    async def _publish_streaming_attempts(
        self,
        attempts: list[DeliveryAttempt] | tuple[DeliveryAttempt, ...],
    ) -> None:
        """Publish already submitted attempts when streaming aborts by exception."""
        if not attempts:
            return
        self.set_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA, tuple(attempts))
        result = PlatformSendResult.from_delivery_attempts(
            attempts,
            platform_id=self.get_platform_id(),
            target=self.route_identity.target_id,
        )
        await self._record_streaming_send(result)
