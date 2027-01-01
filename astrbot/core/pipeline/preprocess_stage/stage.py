import asyncio
import random
import traceback
from pathlib import Path

from astrbot import logger
from astrbot.core.message.components import Image, Plain, Record, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.media_utils import (
    EventMediaStore,
    describe_media_ref,
    detect_image_mime_type_async,
    ensure_wav,
    file_uri_to_path,
    is_file_uri,
)

from ..context import PipelineContext
from ..stage import Stage


def _split_path_mapping(mapping: str) -> tuple[str, str] | None:
    """Split a ``from:to`` path-mapping entry into its two paths.

    Naive ``str.split(":")`` breaks on Windows drive letters (e.g.
    ``C:\\src:C:\\dst`` yields four parts). This finds the separator colon
    while ignoring colons that belong to a ``X:`` drive prefix.

    Args:
        mapping: A ``from:to`` mapping string.

    Returns:
        The ``(from, to)`` pair, or None when the entry is malformed.
    """

    def _is_drive_colon(text: str, index: int) -> bool:
        # A drive-letter colon sits at position 1 and is preceded by a letter,
        # either at the very start or right after a path separator.
        return (index == 1 or (index >= 2 and text[index - 2] in "/\\")) and text[
            index - 1
        ].isalpha()

    for i, char in enumerate(mapping):
        if char == ":" and not _is_drive_colon(mapping, i):
            return mapping[:i], mapping[i + 1 :]
    return None


class PreProcessStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.config = ctx.astrbot_config

        self.stt_settings: dict = self.config.get("provider_stt_settings", {})
        self.platform_settings: dict = self.config.get("platform_settings", {})

    @staticmethod
    def _track_temp_media(
        event: AstrMessageEvent,
        media_path: str,
        *,
        own_media: bool = True,
    ) -> None:
        """Track a media file owned by the current event.

        Args:
            event: Message event whose lifecycle owns the temporary file.
            media_path: Local media path to track when it lives under AstrBot temp.
            own_media: Whether tracking also registers the file as event-owned.
        """

        try:
            path = Path(media_path).resolve()
            temp_dir = Path(get_astrbot_temp_path()).resolve()
            path.relative_to(temp_dir)
        except OSError, ValueError:
            return
        event.track_temporary_local_file(str(path), own_media=own_media)

    @staticmethod
    def _is_adapter_declared_media_path(
        event: AstrMessageEvent,
        media_path: str,
    ) -> bool:
        """Return whether an adapter declared this exact local media file."""
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return False
        resolved = EventMediaStore.resolve_safe_local_file(media_path)
        if resolved is None:
            return False
        for attr in ("temporary_file_paths", "attachment_file_paths"):
            for declared in getattr(message_obj, attr, None) or ():
                if not isinstance(declared, str) or not declared:
                    continue
                if EventMediaStore.resolve_safe_local_file(declared) == resolved:
                    return True
        return False

    @staticmethod
    def _is_existing_local_image_ref(media_ref: str | None) -> bool:
        """Return whether an image reference already points at a local file."""
        if not media_ref:
            return False
        if is_file_uri(media_ref):
            return True
        if media_ref.startswith(("http://", "https://", "data:", "base64://")):
            return False
        try:
            return Path(media_ref).exists()
        except OSError:
            return False

    async def _send_pre_ack_emoji(self, event: AstrMessageEvent) -> None:
        """React before processing when the platform configuration allows it."""
        supported = {"telegram", "lark", "discord"}
        platform = event.get_platform_name()
        cfg = (
            self.config.get("platform_specific", {})
            .get(platform, {})
            .get("pre_ack_emoji", {})
        ) or {}
        emojis = cfg.get("emojis") or []
        if not (
            cfg.get("enable", False)
            and platform in supported
            and emojis
            and (
                event.get_extra("should_run_command")
                or event.get_extra("should_run_llm")
            )
        ):
            return
        try:
            await event.react(random.choice(emojis))  # noqa: S311  # non-cryptographic jitter/identifier selection
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("%s 预回应表情发送失败: %s", platform, exc)

    def _apply_path_mappings(self, message_chain: list) -> None:
        """Apply configured local path prefixes to top-level media components."""
        for component in message_chain:
            if not isinstance(component, Record | Image) or not component.url:
                continue
            for mapping in self.platform_settings.get("path_mapping", []):
                split_result = _split_path_mapping(mapping)
                if split_result is None:
                    logger.warning("无效的路径映射配置，已跳过: %s", mapping)
                    continue
                from_, to_ = split_result
                from_ = from_.removesuffix("/").removesuffix("\\")
                to_ = to_.removesuffix("/").removesuffix("\\")
                url = (
                    file_uri_to_path(component.url)
                    if is_file_uri(component.url)
                    else component.url
                )
                if url.startswith(from_):
                    component.url = url.replace(from_, to_, 1)
                    logger.debug("路径映射: %s -> %s", url, component.url)

    async def _normalize_media_component(
        self,
        event: AstrMessageEvent,
        component: Record | Image,
        *,
        is_reply: bool,
    ) -> None:
        """Normalize one media component without deleting usable image attachments."""
        media_ref = component.url or component.file
        image_path: str | None = None
        materialized = False
        media_store = getattr(event, "_media", None)
        try:
            original_path = await component.convert_to_file_path()
            if isinstance(component, Record):
                self._track_temp_media(event, original_path)
                media_path = await ensure_wav(original_path)
                self._track_temp_media(event, media_path)
            else:
                image_path = original_path
                is_local_file = Path(image_path).is_file()
                raw_source = (
                    media_ref
                    or getattr(component, "url", None)
                    or getattr(component, "file", None)
                    or ""
                )
                source_is_external = raw_source.startswith(
                    ("http://", "https://", "data:", "base64://")
                )
                source_path = (
                    EventMediaStore.resolve_safe_local_file(raw_source)
                    if raw_source and not source_is_external
                    else None
                )
                source_blocked = (
                    bool(raw_source) and not source_is_external and source_path is None
                )
                adapter_declared = (
                    is_local_file
                    and not source_blocked
                    and self._is_adapter_declared_media_path(event, image_path)
                )
                materialized = (
                    not self._is_existing_local_image_ref(media_ref)
                    and is_local_file
                    and not source_blocked
                )
                if materialized:
                    self._track_temp_media(event, image_path, own_media=False)
                    detected_mime_type = await detect_image_mime_type_async(
                        image_path,
                        default_mime_type=None,
                    )
                    if detected_mime_type is None:
                        raise ValueError("image content could not be identified")
                elif adapter_declared:
                    adapter_declared = (
                        await detect_image_mime_type_async(
                            image_path,
                            default_mime_type=None,
                        )
                        is not None
                    )
                    if not adapter_declared and media_store is not None:
                        media_store.unregister_owned_path(image_path)
                if (
                    is_local_file
                    and media_store is not None
                    and (materialized or adapter_declared)
                ):
                    media_store.register_owned_path(image_path)
                media_path = original_path
                event.untrack_temporary_local_file(media_path)
            component.file = media_path
            component.path = media_path
            if isinstance(component, Image):
                # Image.convert_to_file_path() prefers url, so keep it aligned.
                component.url = media_path
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(component, Image) and image_path:
                if media_store is not None:
                    media_store.unregister_owned_path(image_path)
                if not materialized:
                    event.untrack_temporary_local_file(image_path)
            prefix = " in reply chain" if is_reply else ""
            if isinstance(component, Image):
                logger.warning(
                    "Image processing%s failed for %s: %s",
                    prefix,
                    describe_media_ref(media_ref),
                    exc,
                )
            else:
                logger.warning("Voice processing%s failed: %s", prefix, exc)

    async def _normalize_media_chain(
        self,
        event: AstrMessageEvent,
        message_chain: list,
        *,
        is_reply: bool,
    ) -> None:
        """Normalize all supported media components in one message component chain."""
        for component in message_chain:
            if isinstance(component, Record | Image):
                await self._normalize_media_component(
                    event,
                    component,
                    is_reply=is_reply,
                )

    async def _stt_record(
        self,
        record_comp: Record,
        stt_provider,
        *,
        is_reply: bool,
    ) -> Plain | None:
        """Transcribe one record component, retrying only unavailable local files."""
        prefix = "引用消息" if is_reply else ""
        try:
            path = await record_comp.convert_to_file_path()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("获取%s语音路径失败: %s", prefix, exc)
            return None

        retry = 5
        for attempt in range(retry):
            try:
                result = await stt_provider.get_text(audio_url=path)
                if result:
                    suffix = "(引用消息)" if is_reply else ""
                    logger.info("语音转文本%s成功", suffix)
                    return Plain(result)
                return None
            except FileNotFoundError:
                logger.debug("文件尚未就绪 (%s)，重试 %s/%s", path, attempt + 1, retry)
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(traceback.format_exc())
                suffix = "(引用消息)" if is_reply else ""
                logger.error("语音转文本%s失败: %s", suffix, exc)
                return None
        return None

    async def _transcribe_chain(
        self,
        event: AstrMessageEvent,
        message_chain: list,
        stt_provider,
        *,
        is_reply: bool,
    ) -> None:
        """Replace successfully transcribed records and update text mirrors."""
        for index, component in enumerate(message_chain):
            if not isinstance(component, Record):
                continue
            plain_comp = await self._stt_record(
                component,
                stt_provider,
                is_reply=is_reply,
            )
            if plain_comp is not None:
                message_chain[index] = plain_comp
                if not is_reply:
                    event.message_str += plain_comp.text
                    event.message_obj.message_str += plain_comp.text

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """在处理事件之前的预处理"""
        message_chain = event.get_messages()
        await self._send_pre_ack_emoji(event)
        self._apply_path_mappings(message_chain)
        await self._normalize_media_chain(event, message_chain, is_reply=False)
        for component in message_chain:
            if isinstance(component, Reply) and component.chain:
                await self._normalize_media_chain(
                    event,
                    component.chain,
                    is_reply=True,
                )

        # STT
        if self.stt_settings.get("enable", False):
            # TODO: 独立
            ctx = self.ctx.execution_context
            stt_provider = ctx.get_using_stt_provider(event.unified_msg_origin)
            if not stt_provider:
                logger.warning(
                    f"会话 {event.unified_msg_origin} 未配置语音转文本模型。",
                )
                return

            await self._transcribe_chain(
                event,
                message_chain,
                stt_provider,
                is_reply=False,
            )
            for component in message_chain:
                if isinstance(component, Reply) and component.chain:
                    await self._transcribe_chain(
                        event,
                        component.chain,
                        stt_provider,
                        is_reply=True,
                    )
