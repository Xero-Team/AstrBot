from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol, cast

from astrbot import logger
from astrbot.core.agent.message import get_checkpoint_id, is_checkpoint_message
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.message.interactive_ui import (
    ViewError,
    resolve_view_spec,
    view_store,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.active_event_registry import ActiveEventControl
from astrbot.core.utils.astrbot_path import (
    get_astrbot_data_path,
    get_astrbot_system_tmp_path,
)
from astrbot.core.utils.datetime_utils import to_utc_isoformat
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import (
    MEDIA_MIME_EXTENSIONS,
    convert_audio_to_wav,
    detect_image_mime_type_async,
)
from astrbot.core.webchat.message_parts import (
    bind_view_message_parts,
    build_webchat_message_parts,
    create_attachment_part_from_existing_file,
    resolve_webchat_attachment_path,
    strip_message_parts_path_fields,
    webchat_message_parts_have_content,
)
from astrbot.core.webchat.request_flags import (
    resolve_webchat_request_flags,
)
from astrbot.core.webchat.result_reducer import (
    BotMessageAccumulator,
    build_bot_history_content,
    collect_plain_text_from_message_parts,
    merge_webchat_refs,
    parse_webchat_attachment,
)
from astrbot.core.webchat.run_coordinator import (
    DuplicateWebChatRunError,
    WebChatRun,
    WebChatRunCoordinator,
)
from astrbot.dashboard.schemas import CHAT_RUN_REQUEST_ID_PATTERN
from astrbot.dashboard.services.chunked_upload_service import (
    ChunkedUploadError,
    ChunkedUploadService,
)
from astrbot.dashboard.upload_utils import UploadLimitError, save_upload_to_path

if TYPE_CHECKING:
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
    from astrbot.core.provider.manager import ProviderManager
    from astrbot.core.star.star import PluginRegistry, StarMetadata
    from astrbot.core.umop_config_router import UmopConfigRouter
    from astrbot.core.utils.shared_preferences import SharedPreferences

SSE_HEARTBEAT = ": heartbeat\n\n"
MAX_UPLOAD_FILE_SIZE_MB = 512
MAX_UPLOAD_FILE_SIZE_BYTES = MAX_UPLOAD_FILE_SIZE_MB * 1024 * 1024
MAX_TRANSCRIPTION_BYTES = 25 * 1024 * 1024
CHAT_RUN_SUBSCRIBER_QUEUE_SIZE = 256
WEBCHAT_IMAGE_MIME_TYPES = {
    **{
        suffix: mime_type
        for mime_type, suffix in MEDIA_MIME_EXTENSIONS.items()
        if mime_type.startswith("image/")
    },
    ".jpeg": "image/jpeg",
}
# Audio attachments keep the container they were written with (MP3 is no longer
# transcoded to WAV), so the served Content-Type follows the extension.
WEBCHAT_AUDIO_MIME_TYPES = {
    ".aac": "audio/aac",
    ".amr": "audio/amr",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".silk": "audio/silk",
    ".wav": "audio/wav",
}


class _SaveableUpload(Protocol):
    async def save(
        self, destination: str | Path, *, max_bytes: int | None = None
    ) -> int:
        raise NotImplementedError


class LocalUploadFile:
    """Adapt a merged local file to the upload contract save_uploaded_file() consumes."""

    def __init__(self, path: Path, filename: str, content_type: str | None) -> None:
        self._path = path
        self.filename = filename
        self.content_type = content_type
        self.size = path.stat().st_size

    async def save(
        self, destination: str | Path, *, max_bytes: int | None = None
    ) -> int:
        if max_bytes is not None and self.size > max_bytes:
            raise UploadLimitError(max_bytes)
        await asyncio.to_thread(os.replace, self._path, destination)
        return self.size


def sanitize_upload_filename(filename: str | None) -> str:
    if not filename:
        return f"{uuid.uuid4()!s}"
    normalized = filename.replace("\\", "/")
    name = (
        PurePosixPath(normalized)
        .name.replace("\x00", "")
        .replace("\r", "")
        .replace("\n", "")
        .strip()
    )
    if name in ("", ".", ".."):
        return f"{uuid.uuid4()!s}"
    return name


def unique_attachment_filename(filename: str) -> str:
    """Prefix an upload name while keeping the stored filename within 255 bytes."""
    prefix = f"{uuid.uuid4().hex}_"
    budget = 255 - len(prefix.encode())
    stem, suffix = os.path.splitext(filename)
    if len(suffix.encode()) >= budget:
        stem, suffix = filename, ""
    stem = stem.encode()[: budget - len(suffix.encode())].decode(errors="ignore")
    return f"{prefix}{stem}{suffix}"


def attachment_path_with_suffix(file_path: Path, suffix: str) -> Path:
    """Replace a stored attachment suffix without exceeding 255 bytes."""
    suffix_bytes = suffix.encode()
    stem_budget = 255 - len(suffix_bytes)
    stem = file_path.stem.encode()[:stem_budget].decode(errors="ignore")
    return file_path.with_name(f"{stem}{suffix}")


def extract_web_search_refs(
    accumulated_text: str,
    accumulated_parts: list,
    preferences,
) -> dict:
    supported = ["web_search"]
    web_search_results = {}
    tool_call_parts = [
        p
        for p in accumulated_parts
        if p.get("type") == "tool_call" and p.get("tool_calls")
    ]

    for part in tool_call_parts:
        for tool_call in part["tool_calls"]:
            if tool_call.get("name") not in supported or not tool_call.get("result"):
                continue
            try:
                result_data = json.loads(tool_call["result"])
                for item in result_data.get("results", []):
                    if idx := item.get("index"):
                        web_search_results[idx] = {
                            "url": item.get("url"),
                            "title": item.get("title"),
                            "snippet": item.get("snippet"),
                        }
            except json.JSONDecodeError, KeyError:
                # Malformed tool results are not search references.
                pass

    if not web_search_results:
        return {}

    ref_indices = {m.strip() for m in re.findall(r"<ref>(.*?)</ref>", accumulated_text)}
    used_refs = []
    for ref_index in ref_indices:
        if ref_index not in web_search_results:
            continue
        payload = {"index": ref_index, **web_search_results[ref_index]}
        if favicon := preferences.temporary_cache.get("_ws_favicon", {}).get(
            payload["url"]
        ):
            payload["favicon"] = favicon
        used_refs.append(payload)

    return {"used": used_refs} if used_refs else {}


def sanitize_message_content(content: dict) -> dict:
    if not isinstance(content, dict):
        raise ValueError("Missing key: content")

    normalized = deepcopy(content)
    message_type = normalized.get("type")
    if message_type not in {"user", "bot"}:
        raise ValueError("Invalid key: content.type")

    message_parts = normalized.get("message")
    if not isinstance(message_parts, list):
        raise ValueError("Missing key: content.message")
    normalized["message"] = strip_message_parts_path_fields(message_parts)
    return normalized


def extract_platform_message_text(content: dict | None) -> str:
    if not isinstance(content, dict):
        return ""
    message_parts = content.get("message")
    if not isinstance(message_parts, list):
        return ""
    texts: list[str] = []
    for part in message_parts:
        if isinstance(part, dict) and part.get("type") == "plain":
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
    return "".join(texts)


def build_webchat_unified_msg_origin(session) -> str:
    return (
        f"{session.platform_id}:{MessageType.FRIEND_MESSAGE.value}:"
        f"{session.platform_id}!{session.creator}!{session.session_id}"
    )


def build_thread_unified_msg_origin(creator: str, thread_id: str) -> str:
    return f"webchat:{MessageType.FRIEND_MESSAGE.value}:webchat!{creator}!{thread_id}"


def serialize_thread(thread) -> dict:
    return {
        "thread_id": thread.thread_id,
        "parent_session_id": thread.parent_session_id,
        "parent_message_id": thread.parent_message_id,
        "base_checkpoint_id": thread.base_checkpoint_id,
        "selected_text": thread.selected_text,
        "created_at": to_utc_isoformat(thread.created_at),
        "updated_at": to_utc_isoformat(thread.updated_at),
    }


def serialize_history_entry(history) -> dict:
    """Serialize a PlatformMessageHistory record with UTC-aware timestamps.

    Args:
        history: A PlatformMessageHistory instance. Must not be None.

    Returns:
        Dict with all model fields plus created_at/updated_at serialized as
        UTC-aware ISO strings (e.g. ``2026-07-06T04:00:00+00:00``).
    """
    return {
        **history.model_dump(),
        "created_at": to_utc_isoformat(getattr(history, "created_at", None)),
        "updated_at": to_utc_isoformat(getattr(history, "updated_at", None)),
    }


_SHARE_TOKEN_BYTES = 32
_SHARE_EXPIRY_DAYS = frozenset({0, 1, 7, 30, 90})
_MAX_SHARE_TRANSCRIPT_MESSAGES = 2000
_REQUEST_ID_RE = re.compile(CHAT_RUN_REQUEST_ID_PATTERN)


def hash_share_token(token: str) -> str:
    """Hash a share token for storage and lookup."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_transcript_text(content: Any) -> str:
    """Extract readable text from a stored message chain without media tokens."""

    if isinstance(content, str):
        return content
    if not isinstance(content, dict):
        return ""
    parts = content.get("message")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text:
                chunks.append(text)
    return "\n".join(chunks)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def find_checkpoint_index(history: list[dict], checkpoint_id: str) -> int | None:
    for index, message in enumerate(history):
        if get_checkpoint_id(message) == checkpoint_id:
            return index
    return None


def find_turn_range(history: list[dict], checkpoint_id: str) -> tuple[int, int] | None:
    checkpoint_index = find_checkpoint_index(history, checkpoint_id)
    if checkpoint_index is None:
        return None

    start = 0
    for index in range(checkpoint_index - 1, -1, -1):
        if is_checkpoint_message(history[index]):
            start = index + 1
            break
    return start, checkpoint_index


def is_latest_checkpoint(history: list[dict], checkpoint_id: str) -> bool:
    for message in reversed(history):
        current_checkpoint_id = get_checkpoint_id(message)
        if current_checkpoint_id:
            return current_checkpoint_id == checkpoint_id
    return False


def replace_user_conversation_content(original_content, edited_text: str):
    if isinstance(original_content, str):
        return edited_text
    if not isinstance(original_content, list):
        return edited_text

    result: list[dict] = []
    inserted_text = False
    for part in original_content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        if part.get("type") != "text":
            result.append(part)
            continue
        text = part.get("text")
        if isinstance(text, str) and text.startswith("<system_reminder>"):
            result.append(part)
            continue
        if not inserted_text and edited_text:
            result.append({"type": "text", "text": edited_text})
            inserted_text = True

    if not inserted_text and edited_text:
        result.insert(0, {"type": "text", "text": edited_text})
    return result


def replace_assistant_conversation_content(
    original_content,
    edited_text: str,
    reasoning: str,
):
    if isinstance(original_content, str):
        return edited_text
    if not isinstance(original_content, list):
        return [{"type": "text", "text": edited_text}] if edited_text else []

    result: list[dict] = []
    inserted_text = False
    inserted_think = False
    for part in original_content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        if part.get("type") == "text":
            if not inserted_text and edited_text:
                result.append({"type": "text", "text": edited_text})
                inserted_text = True
            continue
        if part.get("type") == "think":
            if not inserted_think and reasoning:
                result.append({"type": "think", "think": reasoning})
                inserted_think = True
            continue
        result.append(part)

    if reasoning and not inserted_think:
        result.insert(0, {"type": "think", "think": reasoning})
    if edited_text and not inserted_text:
        result.append({"type": "text", "text": edited_text})
    return result


def find_turn_user_index(history: list[dict], start: int, end: int) -> int | None:
    for index in range(start, end):
        message = history[index]
        if isinstance(message, dict) and message.get("role") == "user":
            return index
    return None


def find_turn_final_assistant_index(
    history: list[dict], start: int, end: int
) -> int | None:
    for index in range(end - 1, start - 1, -1):
        message = history[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if message.get("tool_calls") and not message.get("content"):
            continue
        return index
    return None


def extract_attachment_ids(history_list) -> list[str]:
    attachment_ids = []
    for history in history_list:
        content = history.content
        if not content or "message" not in content:
            continue
        message_parts = content.get("message", [])
        for part in message_parts:
            if isinstance(part, dict) and "attachment_id" in part:
                attachment_ids.append(part["attachment_id"])
    return attachment_ids


class ChatServiceError(Exception):
    pass


async def ensure_webchat_platform_session_owner(
    db: SQLiteDatabase,
    *,
    username: str,
    session_id: str,
) -> None:
    """Create or verify one Dashboard-owned WebChat platform session.

    HTTP and WebSocket transports must use the same ownership rule.  A
    missing row is created for the authenticated owner; an insert race is
    accepted only when the winner created the same owner and platform.
    """

    try:
        platform_session = await db.get_platform_session_by_id(session_id)
    except Exception as exc:
        logger.error(
            "Failed to verify WebChat session %s: %s",
            session_id,
            safe_error("", exc),
        )
        raise ChatServiceError("Failed to verify chat session") from exc
    if platform_session is not None:
        if (
            platform_session.platform_id != "webchat"
            or platform_session.creator != username
        ):
            raise ChatServiceError("Permission denied")
        return

    if not callable(getattr(db, "create_platform_session", None)):
        raise ChatServiceError("Failed to create chat session")

    try:
        await db.create_platform_session(
            creator=username,
            platform_id="webchat",
            session_id=session_id,
        )
    except Exception as exc:
        try:
            existing = await db.get_platform_session_by_id(session_id)
        except Exception as lookup_exc:
            logger.error(
                "Failed to verify WebChat session %s after creation error: %s",
                session_id,
                safe_error("", lookup_exc),
            )
            raise ChatServiceError("Failed to create chat session") from exc
        if (
            existing is not None
            and existing.platform_id == "webchat"
            and existing.creator == username
        ):
            return
        logger.error(
            "Failed to create WebChat session %s: %s",
            session_id,
            safe_error("", exc),
        )
        raise ChatServiceError("Failed to create chat session") from exc


@dataclass(slots=True)
class ChatRunState:
    """State owned by a WebChat generation independently of its subscribers."""

    run: WebChatRun
    llm_checkpoint_id: str
    platform_history_id: str
    branch: dict | None = None
    user_message_created_at: datetime | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    subscribers_closed: bool = False
    message_parts: list[dict] = field(default_factory=list)
    agent_stats: dict = field(default_factory=dict)
    refs: dict = field(default_factory=dict)
    revision: int = 0


class ChatService:
    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        preferences: SharedPreferences,
        conversation_manager: ConversationManager,
        platform_message_history_manager: PlatformMessageHistoryManager,
        umop_config_router: UmopConfigRouter,
        webchat_run_coordinator: WebChatRunCoordinator,
        active_event_control: ActiveEventControl,
        provider_manager: ProviderManager,
        authorization: object | None = None,
        config_manager: AstrBotConfigManager | None = None,
        plugins: PluginRegistry | None = None,
    ) -> None:
        self.db = db
        self.preferences = preferences
        self.webchat_run_coordinator = webchat_run_coordinator
        self.active_event_control = active_event_control
        self.provider_manager = provider_manager
        self.authorization = authorization
        self.config_manager = config_manager
        self.plugins = plugins
        self.attachments_dir = os.path.join(get_astrbot_data_path(), "attachments")
        self.webchat_img_dir = os.path.join(get_astrbot_data_path(), "webchat", "imgs")
        os.makedirs(self.attachments_dir, exist_ok=True)
        self.chunked_uploads = ChunkedUploadService(
            os.path.join(get_astrbot_data_path(), "webchat", ".chunks")
        )

        self.conv_mgr = conversation_manager
        self.platform_history_mgr = platform_message_history_manager
        self.umop_config_router = umop_config_router
        self.chat_run_states: dict[str, ChatRunState] = {}

    async def get_chat_view(self, username: str, view_id: str):
        """Authorize a live view against its source message and session owner.

        Args:
            username: Authenticated Dashboard user.
            view_id: Requested card instance.

        Returns:
            The persisted record, owning plugin, and validated declaration.

        Raises:
            ViewError: If the view, its source message, or plugin is unavailable.
        """
        record = await asyncio.to_thread(view_store.get, view_id)
        if record["platform_id"] != "webchat" or record["owner"] != username:
            raise ViewError("FORBIDDEN", "This view is not accessible.")
        if record["history_platform_id"] == "webchat_thread":
            session = await self.db.get_webchat_thread_by_id(record["session_id"])
        else:
            session = await self.db.get_platform_session_by_id(record["session_id"])
        if not session or session.creator != username:
            raise ViewError(
                "VIEW_UNAVAILABLE", "The source conversation is unavailable."
            )
        if record["message_id"]:
            try:
                message_id = int(record["message_id"])
            except TypeError, ValueError:
                raise ViewError(
                    "VIEW_UNAVAILABLE", "The source message is unavailable."
                ) from None
            message = await self.db.get_platform_message_history_by_id(message_id)
            if (
                not message
                or message.user_id != record["session_id"]
                or message.platform_id != record["history_platform_id"]
            ):
                raise ViewError(
                    "VIEW_UNAVAILABLE", "The source message is unavailable."
                )
            content = message.content if isinstance(message.content, dict) else {}
            parts = content.get("message", [])
            if not isinstance(parts, list) or not any(
                isinstance(part, dict)
                and part.get("type") == "view"
                and part.get("id") == view_id
                for part in parts
            ):
                raise ViewError("VIEW_UNAVAILABLE", "The source card was removed.")
        elif record["run_id"] not in self.chat_run_states:
            raise ViewError("VIEW_UNAVAILABLE", "The source message is unavailable.")
        plugin, spec = resolve_view_spec(
            record["module"],
            record["name"],
            record["version"],
            plugins=self.plugins,
        )
        unified_msg_origin = self._view_session_umo(record, session)
        if not await self._is_plugin_enabled_for_session(plugin, unified_msg_origin):
            raise ViewError("FORBIDDEN", "This view is not accessible.")
        return record, plugin, spec

    @staticmethod
    def _view_session_umo(record: dict, session) -> str:
        """Return the session's unified message origin for plugin scoping."""
        if record["history_platform_id"] == "webchat_thread":
            return build_thread_unified_msg_origin(
                getattr(session, "creator", None) or record["owner"],
                record["session_id"],
            )
        return build_webchat_unified_msg_origin(session)

    async def _is_plugin_enabled_for_session(
        self,
        plugin: StarMetadata,
        umo: str,
    ) -> bool:
        """Check global and per-session plugin enablement for one session."""
        if self.plugins is not None and plugin.name:
            from astrbot.core.star.session_plugin_manager import SessionPluginManager

            if not getattr(plugin, "reserved", False):
                manager = SessionPluginManager(self.preferences, self.plugins)
                if not await manager.is_plugin_enabled_for_session(
                    umo,
                    plugin.name,
                ):
                    return False
        if self.config_manager is not None:
            raw = self.config_manager.get_conf(umo).get("plugin_set", ["*"])
            if isinstance(raw, list) and raw != ["*"]:
                allowed = {str(name) for name in raw if str(name).strip()}
                if plugin.name not in allowed:
                    return False
        return True

    async def build_user_message_parts(self, message: str | list) -> list[dict]:
        return await build_webchat_message_parts(
            message,
            get_attachment_by_id=self.db.get_attachment_by_id,
            strict=False,
            attachment_roots=(self.attachments_dir, self.webchat_img_dir),
        )

    async def create_attachment_from_file(
        self, filename: str, attach_type: str, display_name: str | None = None
    ) -> dict | None:
        return await create_attachment_part_from_existing_file(
            filename,
            attach_type=attach_type,
            insert_attachment=self.db.insert_attachment,
            attachments_dir=self.attachments_dir,
            fallback_dirs=[self.webchat_img_dir],
            display_name=display_name,
        )

    async def resolve_webchat_file(
        self, filename: str | None
    ) -> tuple[str, str | None]:
        if not filename:
            raise ChatServiceError("Missing key: filename")

        safe_name = os.path.basename(filename)
        attachments_dir = Path(self.attachments_dir).resolve(strict=False)
        file_path = (attachments_dir / safe_name).resolve(strict=False)
        file_root = attachments_dir

        if not file_path.exists():
            webchat_img_dir = Path(self.webchat_img_dir).resolve(strict=False)
            webchat_file_path = (webchat_img_dir / safe_name).resolve(strict=False)
            if webchat_file_path.exists():
                file_path = webchat_file_path
                file_root = webchat_img_dir

        if not file_path.is_relative_to(file_root):
            raise ChatServiceError("Invalid file path")
        if not file_path.exists():
            raise ChatServiceError("File access error")

        filename_ext = file_path.suffix.lower()
        if filename_ext in WEBCHAT_AUDIO_MIME_TYPES:
            return str(file_path), WEBCHAT_AUDIO_MIME_TYPES[filename_ext]
        if mime_type := WEBCHAT_IMAGE_MIME_TYPES.get(filename_ext):
            return str(file_path), mime_type
        return str(file_path), None

    async def resolve_webchat_file_from_dashboard_query(
        self,
        filename: str | None,
    ) -> tuple[str, str | None]:
        return await self.resolve_webchat_file(filename)

    async def resolve_attachment_file(
        self,
        attachment_id: str | None,
    ) -> tuple[str, str | None]:
        if not attachment_id:
            raise ChatServiceError("Missing key: attachment_id")

        attachment = await self.db.get_attachment_by_id(attachment_id)
        if not attachment:
            raise ChatServiceError("Attachment not found")

        file_path = resolve_webchat_attachment_path(
            attachment.path,
            roots=(self.attachments_dir, self.webchat_img_dir),
        )
        if file_path is None:
            raise ChatServiceError("Attachment path is unavailable")
        if not file_path.exists():
            raise ChatServiceError("File access error")
        return str(file_path), attachment.mime_type

    async def resolve_attachment_file_from_dashboard_query(
        self,
        attachment_id: str | None,
    ) -> tuple[str, str | None]:
        return await self.resolve_attachment_file(attachment_id)

    async def transcribe_audio(self, file: Any, provider_id: str = "") -> dict:
        """Transcribe a temporary recording without creating a chat message.

        Args:
            file: Uploaded audio with an asynchronous read interface.
            provider_id: Configured STT provider ID, or empty for the first provider.

        Returns:
            Recognized text and the provider ID used for transcription.

        Raises:
            ChatServiceError: If the provider, recording, or transcription is invalid.
        """
        providers = self.provider_manager.stt_provider_insts
        provider = (
            next((item for item in providers if item.meta().id == provider_id), None)
            if provider_id
            else next(iter(providers), None)
        )
        if provider is None:
            raise ChatServiceError(
                "No available STT provider"
                if not provider_id
                else "STT provider is unavailable"
            )
        if not (file.content_type or "").startswith("audio/"):
            raise ChatServiceError("An audio recording is required")

        temp_dir = Path(get_astrbot_system_tmp_path())
        temp_dir.mkdir(parents=True, exist_ok=True)
        recording_id = uuid.uuid4().hex
        source = temp_dir / f"transcription_{recording_id}.audio"
        wav = temp_dir / f"transcription_{recording_id}.wav"
        try:
            size = await save_upload_to_path(
                file, source, root=temp_dir, max_bytes=MAX_TRANSCRIPTION_BYTES
            )
            if not size:
                raise ChatServiceError("Recording is empty")
            await convert_audio_to_wav(
                str(source), str(wav), sample_rate=16000, channels=1
            )
            text = await asyncio.wait_for(provider.get_text(str(wav)), timeout=120)
            if not isinstance(text, str) or not text.strip():
                raise ChatServiceError("No speech was recognized")
            return {"text": text.strip(), "provider_id": provider.meta().id}
        except UploadLimitError as exc:
            raise ChatServiceError("Recording exceeds the 25 MB limit") from exc
        except TimeoutError as exc:
            raise ChatServiceError("Audio transcription timed out") from exc
        except ChatServiceError:
            raise
        except Exception as exc:
            logger.error("Audio transcription failed: %s", safe_error("", exc))
            raise ChatServiceError("Audio transcription failed") from exc
        finally:
            source.unlink(missing_ok=True)
            wav.unlink(missing_ok=True)

    async def save_uploaded_file(self, file: Any) -> dict:
        declared_size = getattr(file, "size", None) or 0
        if declared_size > MAX_UPLOAD_FILE_SIZE_BYTES:
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            )
        filename = sanitize_upload_filename(file.filename)
        content_type = file.content_type or "application/octet-stream"

        if content_type.startswith("image"):
            attach_type = "image"
        elif content_type.startswith("audio"):
            attach_type = "record"
        elif content_type.startswith("video"):
            attach_type = "video"
        else:
            attach_type = "file"

        attachments_dir = Path(self.attachments_dir).resolve(strict=False)
        file_path = (attachments_dir / unique_attachment_filename(filename)).resolve(
            strict=False
        )
        if not file_path.is_relative_to(attachments_dir):
            raise ChatServiceError("Invalid filename")

        try:
            if hasattr(file, "save"):
                await cast(_SaveableUpload, file).save(
                    file_path, max_bytes=MAX_UPLOAD_FILE_SIZE_BYTES
                )
            else:
                await save_upload_to_path(
                    file,
                    file_path,
                    root=attachments_dir,
                    max_bytes=MAX_UPLOAD_FILE_SIZE_BYTES,
                )
        except UploadLimitError as exc:
            file_path.unlink(missing_ok=True)
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            ) from exc
        if attach_type == "image":
            detected_mime_type = await detect_image_mime_type_async(
                file_path,
                default_mime_type=None,
            )
            if detected_mime_type:
                content_type = detected_mime_type
                detected_suffix = MEDIA_MIME_EXTENSIONS.get(detected_mime_type)
                if detected_suffix and file_path.suffix.lower() != detected_suffix:
                    target_path = attachment_path_with_suffix(
                        file_path,
                        detected_suffix,
                    )
                    if target_path.exists():
                        target_path = (
                            attachments_dir / f"{uuid.uuid4().hex}{detected_suffix}"
                        )
                    await asyncio.to_thread(file_path.rename, target_path)
                    file_path = target_path
                    filename = os.path.splitext(filename)[0] + detected_suffix
        attachment = await self.db.insert_attachment(
            path=str(file_path),
            type=attach_type,
            mime_type=content_type,
        )

        if not attachment:
            raise ChatServiceError("Failed to create attachment")

        stored_filename = os.path.basename(attachment.path)
        return {
            "attachment_id": attachment.attachment_id,
            "filename": filename,
            "stored_filename": stored_filename,
            "type": attach_type,
        }

    async def save_uploaded_file_from_dashboard_files(self, files) -> dict:
        if "file" not in files:
            raise ChatServiceError("Missing key: file")
        return await self.save_uploaded_file(files["file"])

    def upload_init(self, data: object, *, owner: str = "") -> dict:
        payload = data if isinstance(data, dict) else {}
        original_filename = str(payload.get("filename") or "")
        total_size = payload.get("total_size", 0)

        if not original_filename:
            raise ChatServiceError("Missing key: filename")
        if not isinstance(total_size, int) or total_size <= 0:
            raise ChatServiceError("Invalid file size")
        if total_size > MAX_UPLOAD_FILE_SIZE_BYTES:
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            )

        self.chunked_uploads.ensure_cleanup_task_started()
        try:
            session = self.chunked_uploads.init_session(
                owner=owner,
                purpose="chat_attachment",
                filename=sanitize_upload_filename(original_filename),
                original_filename=original_filename,
                total_size=total_size,
                meta={
                    "content_type": payload.get("content_type")
                    or "application/octet-stream"
                },
            )
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

        return {
            "upload_id": session.id,
            "chunk_size": session.chunk_size,
            "total_chunks": session.total_chunks,
        }

    async def upload_chunk(
        self,
        *,
        upload_id: str | None,
        chunk_index_str: str | None,
        chunk_file: Any | None,
        owner: str = "",
    ) -> dict:
        if not upload_id or chunk_index_str is None or not chunk_file:
            raise ChatServiceError("Missing required parameters")

        try:
            chunk_index = int(chunk_index_str)
        except ValueError as exc:
            raise ChatServiceError("Invalid chunk_index") from exc

        try:
            return await self.chunked_uploads.save_chunk(
                upload_id, chunk_index, chunk_file, owner=owner
            )
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def upload_complete(self, data: object, *, owner: str = "") -> dict:
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise ChatServiceError("Missing key: upload_id")

        merged_path: Path | None = None
        try:
            try:
                session = self.chunked_uploads.get_session(upload_id, owner=owner)
                # Derive the merge target from the validated session id, never
                # from the caller-supplied upload_id, which may contain path
                # traversal segments.
                merged_path = self.chunked_uploads.chunks_root / f"{session.id}.merged"
                await self.chunked_uploads.assemble(upload_id, merged_path, owner=owner)
            except ChunkedUploadError as exc:
                raise ChatServiceError(str(exc)) from exc
            upload = LocalUploadFile(
                merged_path,
                session.filename,
                session.meta.get("content_type"),
            )
            result = await self.save_uploaded_file(upload)
        finally:
            if merged_path is not None:
                merged_path.unlink(missing_ok=True)

        logger.info(
            "Chunked attachment upload completed: %s, size=%s, chunks=%s",
            session.filename,
            session.total_size,
            session.total_chunks,
        )
        return result

    async def upload_abort(self, data: object, *, owner: str = "") -> None:
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            return

        try:
            if await self.chunked_uploads.abort(upload_id, owner=owner):
                logger.info("Aborted chunked attachment upload: %s", upload_id)
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    def upload_status(self, data: object, *, owner: str = "") -> dict:
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise ChatServiceError("Missing key: upload_id")

        try:
            return self.chunked_uploads.session_status(upload_id, owner=owner)
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def delete_threads_by_ids(self, thread_ids: list[str], creator: str) -> None:
        for thread_id in thread_ids:
            unified_msg_origin = build_thread_unified_msg_origin(creator, thread_id)
            self.active_event_control.request_agent_stop_all(unified_msg_origin)
            await self.webchat_run_coordinator.close_session(
                thread_id,
                remove_input_queue=True,
            )
            await self.conv_mgr.delete_conversations_by_user_id(unified_msg_origin)
            await asyncio.to_thread(
                view_store.delete_session,
                "webchat_thread",
                thread_id,
            )
            await self.platform_history_mgr.delete(
                platform_id="webchat_thread",
                user_id=thread_id,
                offset_sec=99999999,
            )

    async def load_current_conversation_history(self, session) -> tuple[str, list]:
        unified_msg_origin = build_webchat_unified_msg_origin(session)
        conversation_id = await self.conv_mgr.get_curr_conversation_id(
            unified_msg_origin
        )
        if not conversation_id:
            return "", []

        conversation = await self.conv_mgr.get_conversation(
            unified_msg_origin=unified_msg_origin,
            conversation_id=conversation_id,
        )
        if not conversation:
            return "", []

        try:
            history = json.loads(conversation.history or "[]")
        except json.JSONDecodeError:
            return "", []
        return conversation_id, history if isinstance(history, list) else []

    async def get_sorted_platform_history(self, session) -> list:
        history_list = await self.platform_history_mgr.get(
            platform_id=session.platform_id,
            user_id=session.session_id,
            page=1,
            page_size=100000,
        )
        history_list.sort(key=lambda item: (item.created_at, item.id))
        return history_list

    async def delete_platform_history_after(
        self, session, message_id: int
    ) -> list[int]:
        history_list = await self.get_sorted_platform_history(session)
        should_delete = False
        deleted_ids: list[int] = []
        for item in history_list:
            if should_delete:
                if item.id is not None:
                    deleted_ids.append(item.id)
                    await self.platform_history_mgr.delete_by_id(item.id)
                continue
            if item.id == message_id:
                should_delete = True
        return deleted_ids

    async def save_bot_message(
        self,
        webchat_conv_id: str,
        message_parts: list[dict],
        agent_stats: dict,
        refs: dict,
        llm_checkpoint_id: str | None = None,
        platform_history_id: str = "webchat",
        branch: dict | None = None,
        record=None,
    ):
        """Insert the bot message of a turn, or update its existing record.

        Args:
            webchat_conv_id: WebChat conversation ID.
            message_parts: Everything the bot sent in this turn so far.
            agent_stats: Latest agent statistics.
            refs: Web search references.
            llm_checkpoint_id: Turn checkpoint identifier.
            platform_history_id: History bucket (main chat or thread).
            branch: Optional multi-model branch metadata.
            record: This turn's record from an earlier save, if any.

        Returns:
            The turn's history record.
        """
        content = build_bot_history_content(
            message_parts,
            agent_stats=agent_stats,
            refs=refs,
        )
        if branch:
            content["branch"] = branch
        if record is not None:
            await self.platform_history_mgr.update(record.id, content=content)
            return record
        return await self.platform_history_mgr.insert(
            platform_id=platform_history_id,
            user_id=webchat_conv_id,
            content=content,
            sender_id="bot",
            sender_name="bot",
            llm_checkpoint_id=llm_checkpoint_id,
        )

    @staticmethod
    def _parse_branch(value: object) -> dict | None:
        """Validate optional multi-model branch metadata from a chat payload."""

        if not isinstance(value, dict):
            return None
        group_id = value.get("group_id")
        if not isinstance(group_id, str) or not group_id or len(group_id) > 64:
            return None
        index = value.get("index")
        total = value.get("total")
        if not isinstance(index, int) or not isinstance(total, int):
            return None
        if index < 0 or total < 1 or index >= total or total > 8:
            return None
        provider = value.get("provider")
        model = value.get("model")
        return {
            "group_id": group_id,
            "index": index,
            "total": total,
            "provider": provider if isinstance(provider, str) else "",
            "model": model if isinstance(model, str) else "",
        }

    def get_active_chat_runs(self, username: str, session_id: str) -> list[dict]:
        """Return resumable runs owned by a user in one chat session.

        Args:
            username: Authenticated run owner.
            session_id: WebChat session or thread identifier.

        Returns:
            Active run snapshots in creation order.
        """
        snapshots = []
        for webchat_run in self.webchat_run_coordinator.get_session_runs(session_id):
            if webchat_run.username != username:
                continue
            run = self.chat_run_states.get(webchat_run.request_id)
            if run is None:
                continue
            content = build_bot_history_content(
                deepcopy(run.message_parts),
                agent_stats=deepcopy(run.agent_stats),
                refs=deepcopy(run.refs),
            )
            if run.branch:
                content["branch"] = deepcopy(run.branch)
            snapshots.append(
                {
                    "run_id": webchat_run.request_id,
                    "session_id": webchat_run.session_id,
                    "llm_checkpoint_id": run.llm_checkpoint_id,
                    "status": webchat_run.status,
                    "revision": run.revision,
                    "content": content,
                }
            )
        return snapshots

    def _is_session_running(self, session_id: str) -> bool:
        """Return whether a non-subscription request is active for a session."""
        return any(
            run.kind != "subscription"
            for run in self.webchat_run_coordinator.get_session_runs(session_id)
        )

    @staticmethod
    def _publish_chat_run(run: ChatRunState, payload: dict) -> None:
        """Publish one output event without coupling the run to subscribers.

        Args:
            run: Chat run producing the event.
            payload: Existing WebChat event payload.
        """
        run.revision += 1
        item = (run.revision, payload)
        for subscriber in list(run.subscribers):
            try:
                subscriber.put_nowait(item)
            except asyncio.QueueFull:
                # End slow streams so they can reconnect from a fresh snapshot.
                run.subscribers.discard(subscriber)
                while not subscriber.empty():
                    subscriber.get_nowait()
                subscriber.put_nowait(None)

    def _subscribe_chat_run(
        self,
        run: ChatRunState,
        *,
        include_snapshot: bool,
        saved_user_record=None,
    ) -> AsyncIterator[str]:
        """Create an SSE subscriber for a running chat generation.

        Args:
            run: Chat run to observe.
            include_snapshot: Whether to begin with accumulated run state.
            saved_user_record: Newly persisted user record for the legacy stream.

        Returns:
            SSE iterator detached from the generation task lifecycle.
        """
        subscriber: asyncio.Queue = asyncio.Queue(
            maxsize=CHAT_RUN_SUBSCRIBER_QUEUE_SIZE
        )
        run.subscribers.add(subscriber)
        snapshot = None
        if include_snapshot:
            content = build_bot_history_content(
                deepcopy(run.message_parts),
                agent_stats=deepcopy(run.agent_stats),
                refs=deepcopy(run.refs),
            )
            if run.branch:
                content["branch"] = deepcopy(run.branch)
            snapshot = {
                "run_id": run.run.request_id,
                "session_id": run.run.session_id,
                "llm_checkpoint_id": run.llm_checkpoint_id,
                "status": run.run.status,
                "revision": run.revision,
                "content": content,
            }
        snapshot_revision = run.revision

        async def stream():
            try:
                if snapshot is not None:
                    payload = {"type": "run_snapshot", "data": snapshot}
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                else:
                    session_info = {
                        "type": "session_id",
                        "data": (
                            {"llm_checkpoint_id": run.llm_checkpoint_id}
                            if saved_user_record is None
                            else None
                        ),
                        "session_id": run.run.session_id,
                    }
                    yield f"data: {json.dumps(session_info, ensure_ascii=False)}\n\n"
                    if saved_user_record:
                        user_saved_info = {
                            "type": "user_message_saved",
                            "data": {
                                "id": saved_user_record.id,
                                "created_at": to_utc_isoformat(
                                    saved_user_record.created_at
                                ),
                                "llm_checkpoint_id": run.llm_checkpoint_id,
                            },
                        }
                        yield f"data: {json.dumps(user_saved_info, ensure_ascii=False)}\n\n"

                while True:
                    if run.subscribers_closed and subscriber.empty():
                        break
                    try:
                        item = await asyncio.wait_for(subscriber.get(), timeout=1)
                    except TimeoutError:
                        if run.subscribers_closed and subscriber.empty():
                            break
                        yield SSE_HEARTBEAT
                        continue
                    if item is None:
                        break
                    revision, payload = item
                    if include_snapshot and revision <= snapshot_revision:
                        continue
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            finally:
                run.subscribers.discard(subscriber)

        return stream()

    async def build_chat_run_stream(
        self,
        username: str,
        run_id: str,
    ) -> AsyncIterator[str]:
        """Attach a new SSE subscriber to an active chat run.

        Args:
            username: Authenticated run owner.
            run_id: Active run identifier.

        Returns:
            SSE iterator beginning with a full accumulated snapshot.

        Raises:
            ChatServiceError: If the run is absent or owned by another user.
        """
        run = self.chat_run_states.get(run_id)
        if run is None:
            raise ChatServiceError(f"Chat run {run_id} not found")
        if run.run.username != username:
            raise ChatServiceError("Permission denied")
        return self._subscribe_chat_run(run, include_snapshot=True)

    async def _consume_chat_run(self, run: ChatRunState) -> None:
        """Drain runner output, persist it, and fan it out to subscribers.

        Args:
            run: Chat run owning the producer queue and durable state.
        """
        reply = BotMessageAccumulator()
        native_refs: dict = {}
        finalized = False
        cancellation: asyncio.CancelledError | None = None
        end_frame = {
            "type": "end",
            "data": "",
            "streaming": False,
            "message_id": run.run.request_id,
        }

        try:
            while True:
                result = await self.webchat_run_coordinator.next_result(run.run)
                if not result:
                    if self.webchat_run_coordinator.is_stream_closed(run.run):
                        break
                    continue

                result_text = result.get("data", "")
                msg_type = result.get("type")
                streaming = result.get("streaming", False)
                chain_type = result.get("chain_type")

                if msg_type == "end":
                    end_frame = result
                    await self._save_chat_run_reply(run, reply, native_refs, final=True)
                    finalized = True
                    if run.run.status != "failed":
                        run.run.status = "completed"
                    break

                if chain_type == "agent_stats":
                    self._publish_chat_run_agent_stats(run, result_text)
                    continue

                if msg_type == "refs":
                    native_refs = self._publish_chat_run_refs(run, result, native_refs)
                    continue

                result, attachment_saved_payload = await self._apply_chat_run_frame(
                    run,
                    reply,
                    result,
                    msg_type=msg_type,
                    result_text=result_text,
                    streaming=streaming,
                    chain_type=chain_type,
                )
                run.message_parts = deepcopy(reply.build_message_parts())
                self._publish_chat_run(run, result)
                if attachment_saved_payload:
                    self._publish_chat_run(run, attachment_saved_payload)

                if (
                    msg_type not in {"ui_action_result", "run_started"}
                    and (not streaming or msg_type in {"complete", "view"})
                    and chain_type not in ("tool_call", "tool_call_result")
                ):
                    await self._save_chat_run_reply(run, reply, native_refs)
        except asyncio.CancelledError as exc:
            run.run.status = "stopped"
            cancellation = exc
        except Exception as exc:
            run.run.status = "failed"
            logger.error("WebChat run unexpected error: %s", safe_error("", exc))
            error = {"code": "agent_error", "message": "WebChat run failed"}
            reply.add_part({**error, "type": "error"})
            run.message_parts = deepcopy(reply.build_message_parts(final=True))
            self._publish_chat_run(run, {"type": "error", "data": error})
        finally:

            async def finalize_run() -> None:
                try:
                    if not finalized:
                        await self._save_chat_run_reply(
                            run, reply, native_refs, final=True
                        )
                except Exception as exc:
                    logger.error(
                        "Failed to persist pending webchat message: %s",
                        safe_error("", exc),
                    )
                finally:
                    self._release_chat_run(run, end_frame)

            cleanup_task = asyncio.create_task(
                finalize_run(),
                name=f"webchat_run_cleanup:{run.run.request_id}",
            )
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
                await cleanup_task

        if cancellation is not None:
            raise cancellation

    async def _save_chat_run_reply(
        self,
        run: ChatRunState,
        reply: BotMessageAccumulator,
        native_refs: dict,
        *,
        final: bool = False,
    ) -> None:
        """Persist the reply and publish its history record.

        Args:
            run: Chat run owning durable message state.
            reply: Accumulator holding the streamed reply parts.
            native_refs: Provider-native references reported for this run.
            final: Whether pending tool calls should be marked interrupted.
        """
        parts = reply.build_message_parts(final=final)
        if final:
            run.message_parts = deepcopy(parts)
        if self.webchat_run_coordinator.queue_manager.is_back_queue_deleted(
            run.run.back_queue
        ):
            return
        if not (parts or run.refs or run.agent_stats):
            return

        try:
            extracted_refs = extract_web_search_refs(
                collect_plain_text_from_message_parts(parts),
                parts,
                self.preferences,
            )
            run.refs = merge_webchat_refs(extracted_refs, native_refs)
        except Exception as exc:
            logger.error("Failed to extract web search refs: %s", safe_error("", exc))
            if not run.refs:
                run.refs = native_refs

        record = await self.save_bot_message(
            run.run.session_id,
            parts,
            run.agent_stats,
            run.refs,
            run.llm_checkpoint_id,
            run.platform_history_id,
            run.branch,
            record=reply.record,
        )
        reply.record = record
        if record is None:
            return
        if record.id is not None:
            await asyncio.to_thread(
                bind_view_message_parts,
                parts,
                view_store=view_store,
                message_id=str(record.id),
                platform_id=run.platform_history_id,
                session_id=run.run.session_id,
                history_platform_id=run.platform_history_id,
            )
        self._publish_chat_run(
            run,
            {
                "type": "message_saved",
                "data": {
                    "id": record.id,
                    "created_at": to_utc_isoformat(record.created_at),
                    "llm_checkpoint_id": run.llm_checkpoint_id,
                },
            },
        )

    def _publish_chat_run_agent_stats(
        self, run: ChatRunState, result_text: Any
    ) -> None:
        """Store and publish one agent_stats frame for a chat run."""
        try:
            run.agent_stats = json.loads(result_text)
        except TypeError, json.JSONDecodeError:
            run.agent_stats = {}
        self._publish_chat_run(
            run,
            {"type": "agent_stats", "data": run.agent_stats},
        )

    def _publish_chat_run_refs(
        self, run: ChatRunState, result: dict, native_refs: dict
    ) -> dict:
        """Merge a refs frame and publish it, returning the updated refs.

        Args:
            run: Chat run receiving the references.
            result: Ref frame carrying the provider-native references.
            native_refs: References accumulated for this run so far.

        Returns:
            The accumulated provider-native references.
        """
        native = result.get("data")
        if isinstance(native, dict):
            native_refs = merge_webchat_refs(native_refs, native)
            run.refs = merge_webchat_refs(run.refs, native)
        self._publish_chat_run(run, result)
        return native_refs

    async def _apply_chat_run_frame(
        self,
        run: ChatRunState,
        reply: BotMessageAccumulator,
        result: dict,
        *,
        msg_type: str | None,
        result_text: Any,
        streaming: bool,
        chain_type: str | None,
    ) -> tuple[dict, dict | None]:
        """Apply one non-terminal runner frame to the reply accumulator.

        Args:
            run: Chat run receiving the frame.
            reply: Accumulator holding the streamed reply parts.
            result: Runner frame being processed.
            msg_type: Frame message type.
            result_text: Frame data payload.
            streaming: Whether the frame belongs to a streaming segment.
            chain_type: Frame chain type.

        Returns:
            The possibly updated frame and an optional attachment_saved payload.
        """
        attachment_saved_payload = None
        if msg_type == "plain":
            outgoing_text = reply.add_plain(
                result_text,
                chain_type=chain_type,
                streaming=streaming,
            )
            if outgoing_text != result_text:
                result = {**result, "data": outgoing_text}
        elif msg_type == "break":
            reply.end_plain_segment()
        elif msg_type == "error":
            run.run.status = "failed"
            error = (
                result_text
                if isinstance(result_text, dict)
                else {"code": "agent_error", "message": str(result_text)}
            )
            reply.add_part({**error, "type": "error"})
        elif msg_type in {"image", "record", "file", "video"}:
            attachment_saved_payload = await self._store_chat_run_attachment(
                reply, msg_type, result_text
            )
        elif msg_type == "actionrow" and isinstance(result_text, dict):
            reply.add_part({"type": "actionrow", **result_text})
        elif msg_type == "view" and isinstance(result_text, dict):
            reply.add_part({"type": "view", **result_text})
        elif msg_type == "follow_up_captured" and isinstance(result_text, dict):
            target_turn_id = result_text.pop("_target_turn_id", None)
            if target_turn_id and run.user_message_created_at is not None:
                await self._move_reply_below_follow_up(
                    platform_history_id=run.platform_history_id,
                    session_id=run.run.session_id,
                    user_message_created_at=run.user_message_created_at,
                    target_turn_id=target_turn_id,
                )
        return result, attachment_saved_payload

    async def _store_chat_run_attachment(
        self, reply: BotMessageAccumulator, msg_type: str, result_text: Any
    ) -> dict | None:
        """Attach one stored media part to the reply and describe it for clients."""
        attachment = parse_webchat_attachment(msg_type, result_text)
        assert attachment is not None
        filename, attach_type, display_name = attachment
        part = await self.create_attachment_from_file(
            filename, attach_type, display_name=display_name
        )
        reply.add_attachment(part)
        if part and part.get("attachment_id") and part.get("type"):
            return {
                "type": "attachment_saved",
                "data": {
                    "id": part["attachment_id"],
                    "type": part["type"],
                },
            }
        return None

    async def _move_reply_below_follow_up(
        self,
        *,
        platform_history_id: str,
        session_id: str,
        user_message_created_at: datetime,
        target_turn_id: str,
    ) -> None:
        """Move an already-saved reply below its captured follow-up message."""
        from sqlalchemy import update
        from sqlmodel import col

        from astrbot.core.db.po import PlatformMessageHistory

        # Move an already-saved reply below this follow-up.
        # A first insert after this transaction is already in order.
        display_at = user_message_created_at + timedelta(microseconds=1)
        async with self.db.write_transaction() as session:
            await session.execute(
                update(PlatformMessageHistory)
                .where(
                    col(PlatformMessageHistory.platform_id) == platform_history_id,
                    col(PlatformMessageHistory.user_id) == session_id,
                    col(PlatformMessageHistory.llm_checkpoint_id) == target_turn_id,
                    col(PlatformMessageHistory.content)["type"].as_string() == "bot",
                    col(PlatformMessageHistory.created_at) < display_at,
                )
                .values(created_at=display_at)
            )

    def _release_chat_run(
        self, run: ChatRunState, end_frame: dict | None = None
    ) -> None:
        if end_frame is None:
            if self.chat_run_states.get(run.run.request_id) is not run:
                return
            run.run.status = "stopped"
            end_frame = {
                "type": "end",
                "data": "",
                "streaming": False,
                "message_id": run.run.request_id,
            }
        self._publish_chat_run(run, end_frame)
        # A full queue cannot take a sentinel; subscribers notice the closed
        # flag once they drain the queued end frame.
        run.subscribers_closed = True
        # Close the request-scoped queue before signalling the final SSE
        # subscriber item. The coordinator's task wrapper will invoke its own
        # idempotent close after the worker returns.
        self.webchat_run_coordinator.close_run_now(run.run)
        if self.chat_run_states.get(run.run.request_id) is run:
            self.chat_run_states.pop(run.run.request_id, None)
        for subscriber in list(run.subscribers):
            # Preserve final output; a full queue closes after it has drained.
            if not subscriber.full():
                subscriber.put_nowait(None)
        run.subscribers.clear()

    async def build_chat_stream(
        self,
        username: str,
        post_data: dict,
        *,
        api_key_principal: dict[str, object] | None = None,
        dashboard_principal: dict[str, object] | None = None,
        ui_interaction=None,
        ui_plugin_module: str | None = None,
    ) -> AsyncIterator[str]:
        reserved_message_id = post_data.get("message_id")
        reservation_token = post_data.get("_reserved_message_id")
        try:
            return await self._build_chat_stream(
                username,
                post_data,
                api_key_principal=api_key_principal,
                dashboard_principal=dashboard_principal,
                ui_interaction=ui_interaction,
                ui_plugin_module=ui_plugin_module,
            )
        except BaseException:
            if isinstance(reserved_message_id, str) and isinstance(
                reservation_token, str
            ):
                self.webchat_run_coordinator.release_request_id(
                    reserved_message_id,
                    reservation_token,
                )
            raise

    async def _build_chat_stream(
        self,
        username: str,
        post_data: dict,
        *,
        api_key_principal: dict[str, object] | None = None,
        dashboard_principal: dict[str, object] | None = None,
        ui_interaction=None,
        ui_plugin_module: str | None = None,
    ) -> AsyncIterator[str]:
        if "message" not in post_data and "files" not in post_data:
            raise ChatServiceError("Missing key: message or files")
        if "session_id" not in post_data and "conversation_id" not in post_data:
            raise ChatServiceError("Missing key: session_id or conversation_id")

        message = post_data.get("message", post_data.get("files", []))
        session_id = post_data.get("session_id", post_data.get("conversation_id"))
        selected_provider = post_data.get("selected_provider")
        selected_model = post_data.get("selected_model")
        flags = resolve_webchat_request_flags(post_data)
        platform_history_id = post_data.get("_platform_history_id") or "webchat"
        thread_selected_text = post_data.get("_thread_selected_text")
        thread_parent_session_id: str | None = None

        if not session_id:
            raise ChatServiceError("session_id is empty")

        webchat_conv_id = session_id
        message_parts = await self.build_user_message_parts(message)
        if not webchat_message_parts_have_content(message_parts):
            raise ChatServiceError(
                "Message content is empty (reply only is not allowed)"
            )
        await self._ensure_chat_history_owner(
            username=username,
            session_id=webchat_conv_id,
            platform_history_id=platform_history_id,
        )
        if platform_history_id == "webchat_thread":
            thread = await self.db.get_webchat_thread_by_id(webchat_conv_id)
            if thread is not None:
                thread_parent_session_id = thread.parent_session_id

        message_id = str(post_data.get("message_id") or uuid.uuid4())
        llm_checkpoint_id = post_data.get("_llm_checkpoint_id") or str(uuid.uuid4())
        skip_user_history = bool(post_data.get("_skip_user_history"))
        branch = self._parse_branch(post_data.get("_branch"))
        saved_user_record = None

        message_parts_for_storage = strip_message_parts_path_fields(message_parts)
        if not skip_user_history:
            saved_user_record = await self.platform_history_mgr.insert(
                platform_id=platform_history_id,
                user_id=webchat_conv_id,
                content={"type": "user", "message": message_parts_for_storage},
                sender_id=username,
                sender_name=username,
                llm_checkpoint_id=llm_checkpoint_id,
            )

        reservation_token = post_data.get("_reserved_message_id")
        try:
            webchat_run = self.webchat_run_coordinator.create_run(
                session_id=webchat_conv_id,
                username=username,
                request_id=message_id,
                reservation_token=(
                    reservation_token if isinstance(reservation_token, str) else None
                ),
            )
        except DuplicateWebChatRunError:
            if saved_user_record is not None and saved_user_record.id is not None:
                await self.platform_history_mgr.delete_by_id(saved_user_record.id)
            raise ChatServiceError("Duplicate active message_id") from None
        run = ChatRunState(
            run=webchat_run,
            llm_checkpoint_id=llm_checkpoint_id,
            platform_history_id=platform_history_id,
            branch=branch,
            user_message_created_at=(
                saved_user_record.created_at
                if saved_user_record is not None and not skip_user_history
                else None
            ),
        )
        self.chat_run_states[message_id] = run
        stream = self._subscribe_chat_run(
            run,
            include_snapshot=False,
            saved_user_record=saved_user_record,
        )
        task = self.webchat_run_coordinator.start_task(
            webchat_run,
            self._consume_chat_run(run),
            name=f"webchat_run_{message_id}",
        )
        task.add_done_callback(
            lambda _task, current_run=run: self._release_chat_run(current_run)
        )

        try:
            queue_payload = {
                "message": message_parts,
                "selected_provider": selected_provider,
                "selected_model": selected_model,
                "flags": flags,
                "llm_checkpoint_id": llm_checkpoint_id,
                "thread_selected_text": thread_selected_text,
                "locale": post_data.get("locale"),
            }
            if thread_parent_session_id:
                queue_payload["webchat_parent_session_id"] = thread_parent_session_id
            if isinstance(api_key_principal, dict):
                queue_payload["_api_key_principal"] = dict(api_key_principal)
            if isinstance(dashboard_principal, dict):
                queue_payload["_dashboard_principal"] = dict(dashboard_principal)
            if ui_interaction is not None:
                queue_payload["_ui_interaction"] = ui_interaction
                queue_payload["_ui_plugin_module"] = ui_plugin_module
            await self.webchat_run_coordinator.dispatch(
                webchat_run,
                queue_payload,
            )
        except BaseException:
            if webchat_run.task is not None:
                webchat_run.task.cancel()
                await asyncio.gather(webchat_run.task, return_exceptions=True)
            self._release_chat_run(run)
            raise

        return stream

    async def _ensure_chat_history_owner(
        self,
        *,
        username: str,
        session_id: str,
        platform_history_id: str,
    ) -> None:
        """Validate or create the persistent owner for a chat history stream."""
        if platform_history_id == "webchat_thread":
            thread = await self.db.get_webchat_thread_by_id(session_id)
            if thread is None:
                raise ChatServiceError("Chat thread not found")
            if thread.creator != username:
                raise ChatServiceError("Permission denied")
            return

        if platform_history_id != "webchat":
            raise ChatServiceError("Invalid platform history")

        await ensure_webchat_platform_session_owner(
            self.db,
            username=username,
            session_id=session_id,
        )

    async def stop_session(self, username: str, session_id: str) -> dict:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        unified_msg_origin = build_webchat_unified_msg_origin(session)
        stopped_count = self.active_event_control.request_agent_stop_all(
            unified_msg_origin
        )
        return {"stopped_count": stopped_count}

    async def stop_session_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_id = data.get("session_id")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        return await self.stop_session(username, session_id)

    async def delete_session_internal(self, session, username: str) -> None:
        session_id = session.session_id
        unified_msg_origin = (
            f"{session.platform_id}:{MessageType.FRIEND_MESSAGE.value}:"
            f"{session.platform_id}!{username}!{session_id}"
        )
        self.active_event_control.request_agent_stop_all(unified_msg_origin)
        await self.webchat_run_coordinator.close_session(
            session_id,
            remove_input_queue=session.platform_id == "webchat",
        )
        await self.conv_mgr.delete_conversations_by_user_id(unified_msg_origin)

        history_list = await self.platform_history_mgr.get(
            platform_id=session.platform_id,
            user_id=session_id,
            page=1,
            page_size=100000,
        )
        attachment_ids = extract_attachment_ids(history_list)
        if attachment_ids:
            await self.delete_attachments(attachment_ids)

        await self.platform_history_mgr.delete(
            platform_id=session.platform_id,
            user_id=session_id,
            offset_sec=99999999,
        )
        thread_ids = await self.db.delete_webchat_threads_by_parent_session(session_id)
        await self.delete_threads_by_ids(thread_ids, username)

        try:
            await self.umop_config_router.delete_route(unified_msg_origin)
        except ValueError as exc:
            logger.warning(
                "Failed to delete UMO route during session cleanup: %s",
                safe_error("", exc),
            )

        await asyncio.to_thread(
            view_store.delete_session,
            session.platform_id,
            session_id,
        )
        await self.db.delete_platform_session(session_id)

    async def delete_webchat_session(self, username: str, session_id: str) -> None:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        await self.delete_session_internal(session, username)

    async def delete_webchat_session_from_dashboard_query(
        self,
        username: str,
        session_id: str | None,
    ) -> None:
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        await self.delete_webchat_session(username, session_id)

    async def batch_delete_sessions(
        self,
        username: str,
        session_ids: list,
        delete_session=None,
    ) -> dict:
        delete_session = delete_session or self.delete_session_internal
        sessions = await self.db.get_platform_sessions_by_ids(session_ids)
        sessions_by_id = {session.session_id: session for session in sessions}
        deleted_count = 0
        failed_items = []

        for session_id in session_ids:
            session = sessions_by_id.get(session_id)
            if not session:
                failed_items.append({"session_id": session_id, "reason": "not found"})
                continue
            if session.creator != username:
                failed_items.append(
                    {"session_id": session_id, "reason": "permission denied"}
                )
                continue

            try:
                await delete_session(session, username)
                deleted_count += 1
                sessions_by_id.pop(session_id, None)
            except Exception:
                logger.warning("Failed to delete session %s", session_id)
                failed_items.append(
                    {"session_id": session_id, "reason": "internal_error"}
                )

        return {
            "deleted_count": deleted_count,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
        }

    async def batch_delete_sessions_from_dashboard_payload(
        self,
        username: str,
        payload: object,
        delete_session=None,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_ids = data.get("session_ids")
        if not session_ids or not isinstance(session_ids, list):
            raise ChatServiceError("Missing or invalid key: session_ids")
        return await self.batch_delete_sessions(username, session_ids, delete_session)

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete one attachment record and its stored file.

        The database record is removed first. The file is then unlinked unless
        another attachment still references the same path. Missing files are
        tolerated and unlink failures are logged so the record is not left
        undeletable.

        Args:
            attachment_id: Attachment identifier to remove.

        Returns:
            True when the record existed and was deleted, False when absent.
        """

        attachments = await self.db.get_attachments([attachment_id])
        if not attachments:
            return False
        if not await self.db.delete_attachment(attachment_id):
            return False
        for attachment in attachments:
            path = Path(attachment.path)
            if await self.db.is_attachment_path_referenced(
                str(path), exclude_attachment_id=attachment_id
            ):
                continue
            try:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Failed to delete attachment file: %s", safe_error("", exc)
                )
        return True

    async def delete_attachments(self, attachment_ids: list[str]) -> None:
        try:
            attachments = await self.db.get_attachments(attachment_ids)
            for attachment in attachments:
                if not os.path.exists(attachment.path):
                    continue
                try:
                    os.remove(attachment.path)
                except OSError as exc:
                    logger.warning(
                        "Failed to delete attachment file: %s", safe_error("", exc)
                    )
        except Exception as exc:
            logger.warning("Failed to get attachments: %s", safe_error("", exc))

        try:
            await self.db.delete_attachments(attachment_ids)
        except Exception as exc:
            logger.warning("Failed to delete attachments: %s", safe_error("", exc))

    async def new_session(self, username: str, platform_id: str) -> dict:
        session = await self.db.create_platform_session(
            creator=username,
            platform_id=platform_id,
        )
        return {
            "session_id": session.session_id,
            "platform_id": session.platform_id,
        }

    async def new_session_from_dashboard_query(
        self,
        username: str,
        platform_id: str | None,
    ) -> dict:
        return await self.new_session(username, platform_id or "webchat")

    async def get_sessions(self, username: str, platform_id: str | None) -> list[dict]:
        sessions, _ = await self.db.get_platform_sessions_by_creator_paginated(
            creator=username,
            platform_id=platform_id,
            page=1,
            page_size=100,
            exclude_project_sessions=True,
        )

        sessions_data = []
        for item in sessions:
            session = item["session"]
            sessions_data.append(
                {
                    "session_id": session.session_id,
                    "platform_id": session.platform_id,
                    "creator": session.creator,
                    "display_name": session.display_name,
                    "created_at": to_utc_isoformat(session.created_at),
                    "updated_at": to_utc_isoformat(session.updated_at),
                }
            )
        return sessions_data

    async def get_sessions_from_dashboard_query(
        self,
        username: str,
        platform_id: str | None,
    ) -> list[dict]:
        return await self.get_sessions(username, platform_id)

    async def get_session(
        self,
        username: str,
        session_id: str,
        page: int = 1,
        page_size: int = 1000,
    ) -> dict:
        """Get one WebChat session and a page of its history.

        Args:
            username: Authenticated dashboard username.
            session_id: WebChat session identifier.
            page: One-based history page, with page one containing the newest rows.
            page_size: Number of history records to return (at most 1000).

        Returns:
            Session metadata, history page, and pagination metadata.

        Raises:
            ChatServiceError: If pagination is invalid or the session is inaccessible.
        """
        if page < 1:
            raise ChatServiceError("page must be at least 1")
        if page_size < 1 or page_size > 1000:
            raise ChatServiceError("page_size must be between 1 and 1000")
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        platform_id = session.platform_id

        project_info = await self.db.get_project_by_session(
            session_id=session_id, creator=username
        )
        history_ls = await self.platform_history_mgr.get(
            platform_id=platform_id,
            user_id=session_id,
            page=page,
            page_size=page_size,
        )
        total = await self.platform_history_mgr.count(
            platform_id=platform_id,
            user_id=session_id,
        )
        threads = await self.db.get_webchat_threads_by_parent_session(
            parent_session_id=session_id,
            creator=username,
        )

        response_data = {
            "session": {
                "session_id": session.session_id,
                "platform_id": session.platform_id,
                "creator": session.creator,
                "display_name": session.display_name,
                "created_at": to_utc_isoformat(session.created_at),
                "updated_at": to_utc_isoformat(session.updated_at),
            },
            "history": [serialize_history_entry(history) for history in history_ls],
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": (page - 1) * page_size + len(history_ls) < total,
            "threads": [serialize_thread(thread) for thread in threads],
            "is_running": self._is_session_running(session_id),
            "active_runs": self.get_active_chat_runs(username, session_id),
        }
        if project_info:
            response_data["project"] = {
                "project_id": project_info.project_id,
                "title": project_info.title,
                "emoji": project_info.emoji,
            }
        return response_data

    async def get_session_from_dashboard_query(
        self,
        username: str,
        session_id: str | None,
    ) -> dict:
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        return await self.get_session(username, session_id)

    async def _owned_session(self, username: str, session_id: str):
        session = await self.db.get_platform_session_by_id(session_id)
        if not session or session.creator != username:
            raise ChatServiceError("Permission denied")
        return session

    async def create_share(
        self,
        username: str,
        session_id: str,
        expires_in_days: int = 7,
    ) -> dict:
        """Create a revocable read-only link to one owned session.

        Args:
            username: Authenticated owner.
            session_id: Owned WebChat session identifier.
            expires_in_days: ``0`` for no expiry, otherwise 1/7/30/90 days.

        Returns:
            The public share id, the raw token (shown once), and timestamps.

        Raises:
            ChatServiceError: If the expiry is invalid or the session is not owned.
        """
        if expires_in_days not in _SHARE_EXPIRY_DAYS:
            raise ChatServiceError("Invalid share expiry")
        await self._owned_session(username, session_id)

        token = secrets.token_urlsafe(_SHARE_TOKEN_BYTES)
        expires_at = (
            datetime.now(UTC) + timedelta(days=expires_in_days)
            if expires_in_days
            else None
        )
        share = await self.db.create_conversation_share(
            token_hash=hash_share_token(token),
            session_id=session_id,
            creator=username,
            expires_at=expires_at,
        )
        return {
            "share_id": share.share_id,
            "token": token,
            "created_at": to_utc_isoformat(share.created_at),
            "expires_at": to_utc_isoformat(share.expires_at),
        }

    @staticmethod
    def _serialize_share(share) -> dict:
        now = datetime.now(UTC)
        expires_at = _as_utc(share.expires_at)
        active = share.revoked_at is None and (expires_at is None or expires_at > now)
        return {
            "share_id": share.share_id,
            "created_at": to_utc_isoformat(share.created_at),
            "expires_at": to_utc_isoformat(share.expires_at),
            "revoked_at": to_utc_isoformat(share.revoked_at),
            "active": active,
        }

    async def list_shares(self, username: str, session_id: str) -> dict:
        """List every share the owner created for one session."""
        await self._owned_session(username, session_id)
        shares = await self.db.list_conversation_shares(
            session_id=session_id,
            creator=username,
        )
        return {"shares": [self._serialize_share(share) for share in shares]}

    async def revoke_share(self, username: str, share_id: str) -> dict:
        """Revoke one owned share link."""
        share = await self.db.get_conversation_share(share_id)
        if share is None or share.creator != username:
            raise ChatServiceError("Permission denied")
        revoked = await self.db.revoke_conversation_share(share_id)
        return {"revoked": revoked}

    async def get_shared_transcript(self, token: str) -> dict:
        """Resolve a share token to a text-only, read-only transcript.

        Raises:
            ChatServiceError: If the token is unknown, revoked, or expired.
        """
        normalized = (token or "").strip()
        if not normalized or len(normalized) > 512:
            raise ChatServiceError("Share not found")
        share = await self.db.get_conversation_share_by_token_hash(
            hash_share_token(normalized)
        )
        if share is None or share.revoked_at is not None:
            raise ChatServiceError("Share not found")
        expires_at = _as_utc(share.expires_at)
        if expires_at is not None and expires_at <= datetime.now(UTC):
            raise ChatServiceError("Share not found")
        session = await self.db.get_platform_session_by_id(share.session_id)
        if session is None:
            raise ChatServiceError("Share not found")

        history = await self.platform_history_mgr.get(
            platform_id=session.platform_id,
            user_id=session.session_id,
            page=1,
            page_size=_MAX_SHARE_TRANSCRIPT_MESSAGES,
        )
        total = await self.platform_history_mgr.count(
            platform_id=session.platform_id,
            user_id=session.session_id,
        )
        return {
            "title": session.display_name,
            "created_at": to_utc_isoformat(session.created_at),
            "updated_at": to_utc_isoformat(session.updated_at),
            "expires_at": to_utc_isoformat(share.expires_at),
            "truncated": total > len(history),
            "messages": [
                {
                    "role": entry.role,
                    "text": normalize_transcript_text(entry.content),
                    "created_at": to_utc_isoformat(entry.created_at),
                }
                for entry in history
            ],
        }

    async def create_thread(self, username: str, data: dict) -> dict:
        session_id = data.get("session_id")
        parent_message_id = data.get("parent_message_id")
        selected_text = str(data.get("selected_text") or "").strip()
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if parent_message_id is None:
            raise ChatServiceError("Missing key: parent_message_id")
        if not selected_text:
            raise ChatServiceError("Missing key: selected_text")

        try:
            parent_message_id = int(parent_message_id)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError("Invalid key: parent_message_id") from exc

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        parent_record = await self.db.get_platform_message_history_by_id(
            parent_message_id
        )
        if (
            not parent_record
            or parent_record.platform_id != session.platform_id
            or parent_record.user_id != session_id
        ):
            raise ChatServiceError("Parent message not found")
        if not isinstance(parent_record.content, dict):
            raise ChatServiceError("Invalid parent message content")
        if parent_record.content.get("type") != "bot":
            raise ChatServiceError("Only bot messages can create threads")

        checkpoint_id = parent_record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError("Parent message is not linked to LLM history")

        existing = await self.db.get_webchat_thread_by_parent_message_and_text(
            parent_session_id=session_id,
            parent_message_id=parent_message_id,
            selected_text=selected_text,
            creator=username,
        )
        if existing:
            return serialize_thread(existing)

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        if turn_range:
            if not conversation_id:
                raise ChatServiceError("Linked checkpoint not found")
            _start, end = turn_range
            base_history = history[: end + 1]
        else:
            base_history = history
        thread = await self.db.create_webchat_thread(
            creator=username,
            parent_session_id=session_id,
            parent_message_id=parent_message_id,
            base_checkpoint_id=checkpoint_id,
            selected_text=selected_text,
        )
        await self.conv_mgr.new_conversation(
            unified_msg_origin=build_thread_unified_msg_origin(
                username,
                thread.thread_id,
            ),
            platform_id="webchat",
            content=base_history,
        )
        return serialize_thread(thread)

    async def create_thread_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.create_thread(username, self._dashboard_payload(payload))

    async def get_thread(self, username: str, thread_id: str) -> dict:
        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")

        history_ls = await self.platform_history_mgr.get(
            platform_id="webchat_thread",
            user_id=thread_id,
            page=1,
            page_size=1000,
        )
        return {
            "thread": serialize_thread(thread),
            "history": [serialize_history_entry(history) for history in history_ls],
            "is_running": self._is_session_running(thread_id),
            "active_runs": self.get_active_chat_runs(username, thread_id),
        }

    async def get_thread_from_dashboard_query(
        self,
        username: str,
        thread_id: str | None,
    ) -> dict:
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")
        return await self.get_thread(username, thread_id)

    async def prepare_thread_chat_payload(self, username: str, data: dict) -> dict:
        thread_id = data.get("thread_id")
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")

        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")

        message = data.get("message", [])
        is_button_interaction = (
            isinstance(message, list)
            and len(message) == 1
            and isinstance(message[0], dict)
            and message[0].get("type") == "button_interaction"
        )
        payload = {
            "session_id": thread.thread_id,
            "message": message,
            "flags": resolve_webchat_request_flags(data),
            "selected_provider": data.get("selected_provider"),
            "selected_model": data.get("selected_model"),
            "locale": data.get("locale"),
            "_platform_history_id": "webchat_thread",
            "_thread_selected_text": thread.selected_text,
        }
        if is_button_interaction:
            payload["_skip_user_history"] = True
        raw_tokens = data.get(
            "_webchat_step_up_tokens",
            data.get("webchat_step_up_tokens"),
        )
        if isinstance(raw_tokens, dict):
            payload["_webchat_step_up_tokens"] = raw_tokens
        return payload

    async def prepare_thread_chat_payload_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.prepare_thread_chat_payload(
            username,
            self._dashboard_payload(payload),
        )

    async def delete_thread(self, username: str, thread_id: str) -> dict:
        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")

        await self.db.delete_webchat_thread(thread_id)
        await self.delete_threads_by_ids([thread_id], username)
        return {"thread_id": thread_id}

    async def delete_thread_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        thread_id = data.get("thread_id")
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")
        return await self.delete_thread(username, thread_id)

    async def update_message(self, username: str, data: dict) -> dict:
        session_id = data.get("session_id")
        message_id = data.get("message_id")
        content = data.get("content")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if message_id is None:
            raise ChatServiceError("Missing key: message_id")

        try:
            message_id = int(message_id)
            if not isinstance(content, dict):
                raise ValueError("Missing key: content")
            content = sanitize_message_content(content)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError(str(exc)) from exc

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        record = await self.db.get_platform_message_history_by_id(message_id)
        if not record:
            raise ChatServiceError(f"Message {message_id} not found")
        if record.platform_id != session.platform_id or record.user_id != session_id:
            raise ChatServiceError("Message does not belong to the session")
        if not isinstance(record.content, dict):
            raise ChatServiceError("Invalid message content")
        if record.content.get("type") != content.get("type"):
            raise ChatServiceError("Message type cannot be changed")
        if content.get("type") != "user":
            raise ChatServiceError("Only user messages can be edited")

        platform_history = await self.get_sorted_platform_history(session)
        latest_user_record = next(
            (
                item
                for item in reversed(platform_history)
                if isinstance(item.content, dict) and item.content.get("type") == "user"
            ),
            None,
        )
        if not latest_user_record or latest_user_record.id != message_id:
            raise ChatServiceError("Only the latest user message can be edited")

        checkpoint_id = record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError(
                "This message is not linked to LLM history and cannot be edited"
            )

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        truncated_history = None
        if turn_range:
            if not conversation_id:
                raise ChatServiceError("Linked checkpoint not found")
            if not is_latest_checkpoint(history, checkpoint_id):
                raise ChatServiceError("Only the latest turn can be edited")
            start, end = turn_range
            target_index = find_turn_user_index(history, start, end)
            if target_index is None:
                raise ChatServiceError("Linked user message not found")
            truncated_history = history[:start]

        new_checkpoint_id = str(uuid.uuid4())
        await self.platform_history_mgr.update(
            message_id=message_id,
            content=content,
            llm_checkpoint_id=new_checkpoint_id,
        )
        deleted_message_ids = await self.delete_platform_history_after(
            session, message_id
        )
        thread_ids = await self.db.delete_webchat_threads_by_parent_message_ids(
            session_id,
            deleted_message_ids,
        )
        await self.delete_threads_by_ids(thread_ids, username)
        if truncated_history is not None and conversation_id:
            await self.conv_mgr.update_conversation(
                unified_msg_origin=build_webchat_unified_msg_origin(session),
                conversation_id=conversation_id,
                history=truncated_history,
            )
        await self.db.update_platform_session(session_id=session_id)
        updated = await self.db.get_platform_message_history_by_id(message_id)
        return {
            "message": serialize_history_entry(updated) if updated else None,
            "needs_regenerate": True,
            "truncated_after_message": True,
        }

    async def update_message_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.update_message(username, self._dashboard_payload(payload))

    async def prepare_regenerate_message_payload(
        self,
        username: str,
        data: dict,
    ) -> dict:
        session_id = data.get("session_id")
        message_id = data.get("message_id")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if message_id is None:
            raise ChatServiceError("Missing key: message_id")

        try:
            message_id = int(message_id)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError("Invalid key: message_id") from exc

        request_id = data.get("request_id")
        reservation_token: str | None = None
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip():
                raise ChatServiceError("Invalid key: request_id")
            request_id = request_id.strip()
            # The id becomes the run id path segment of the resume route, so
            # only URL-safe tokens can satisfy the recovery contract.
            if not _REQUEST_ID_RE.fullmatch(request_id):
                raise ChatServiceError("Invalid key: request_id")
            try:
                reservation_token = self.webchat_run_coordinator.reserve_request_id(
                    request_id
                )
            except DuplicateWebChatRunError:
                raise ChatServiceError("Request ID is already active") from None

        try:
            payload = await self._rewrite_regenerate_turn(
                username,
                data,
                session_id=session_id,
                message_id=message_id,
            )
        except BaseException:
            if request_id is not None and reservation_token is not None:
                self.webchat_run_coordinator.release_request_id(
                    request_id, reservation_token
                )
            raise
        if request_id is not None and reservation_token is not None:
            payload["message_id"] = request_id
            payload["_reserved_message_id"] = reservation_token
        return payload

    async def _rewrite_regenerate_turn(
        self,
        username: str,
        data: dict,
        *,
        session_id: str,
        message_id: int,
    ) -> dict:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        target_record = await self.db.get_platform_message_history_by_id(message_id)
        if not target_record:
            raise ChatServiceError(f"Message {message_id} not found")
        if (
            target_record.platform_id != session.platform_id
            or target_record.user_id != session_id
        ):
            raise ChatServiceError("Message does not belong to the session")
        if not isinstance(target_record.content, dict):
            raise ChatServiceError("Invalid message content")
        if target_record.content.get("type") != "bot":
            raise ChatServiceError("Only bot messages can be regenerated")

        checkpoint_id = target_record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError("Message is not linked to LLM history")

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        if turn_range:
            if not conversation_id:
                raise ChatServiceError("Linked checkpoint not found")
            if not is_latest_checkpoint(history, checkpoint_id):
                raise ChatServiceError("Regenerating older turns requires branching")
            start, end = turn_range
            user_index = find_turn_user_index(history, start, end)
            if user_index is None:
                raise ChatServiceError("Linked user message not found")

        platform_history = await self.get_sorted_platform_history(session)
        source_user_record = next(
            (
                item
                for item in reversed(platform_history)
                if item.llm_checkpoint_id == checkpoint_id
                and isinstance(item.content, dict)
                and item.content.get("type") == "user"
            ),
            None,
        )
        if not source_user_record:
            raise ChatServiceError("Linked user display message not found")

        old_bot_record_ids = [
            item.id
            for item in platform_history
            if item.id is not None
            and item.llm_checkpoint_id == checkpoint_id
            and isinstance(item.content, dict)
            and item.content.get("type") == "bot"
        ]
        if not old_bot_record_ids:
            raise ChatServiceError("Linked bot display message not found")

        new_checkpoint_id = str(uuid.uuid4())
        if turn_range and conversation_id:
            start, end = turn_range
            new_history = history[:start] + history[end + 1 :]
            await self.conv_mgr.update_conversation(
                unified_msg_origin=build_webchat_unified_msg_origin(session),
                conversation_id=conversation_id,
                history=new_history,
            )
        thread_ids = await self.db.delete_webchat_threads_by_parent_message_ids(
            session_id,
            old_bot_record_ids,
        )
        await self.delete_threads_by_ids(thread_ids, username)
        for old_bot_record_id in old_bot_record_ids:
            await self.platform_history_mgr.delete_by_id(old_bot_record_id)
        await self.platform_history_mgr.update(
            message_id=source_user_record.id,
            llm_checkpoint_id=new_checkpoint_id,
        )

        return {
            "session_id": session_id,
            "message": source_user_record.content.get("message", []),
            "flags": resolve_webchat_request_flags(data),
            "selected_provider": data.get("selected_provider"),
            "selected_model": data.get("selected_model"),
            "locale": data.get("locale"),
            "_skip_user_history": True,
            "_llm_checkpoint_id": new_checkpoint_id,
        }

    async def prepare_regenerate_message_payload_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.prepare_regenerate_message_payload(
            username,
            self._dashboard_payload(payload),
        )

    async def update_session_display_name(
        self,
        username: str,
        session_id: str,
        display_name,
    ) -> dict:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        await self.db.update_platform_session(
            session_id=session_id,
            display_name=display_name,
        )
        return {}

    async def update_session_display_name_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_id = data.get("session_id")
        display_name = data.get("display_name")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if display_name is None:
            raise ChatServiceError("Missing key: display_name")
        return await self.update_session_display_name(
            username, session_id, display_name
        )

    @staticmethod
    def _dashboard_payload(payload: object) -> dict:
        if payload is None:
            raise ChatServiceError("Missing JSON body")
        if not isinstance(payload, dict):
            raise ChatServiceError("Invalid JSON body: expected object")
        return payload
