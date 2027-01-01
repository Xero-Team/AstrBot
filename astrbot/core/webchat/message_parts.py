"""WebChat message-part conversion shared by transports."""

import json
import mimetypes
import shutil
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, cast

from astrbot.core.db.po import Attachment
from astrbot.core.message.components import (
    BaseMessageComponent,
    File,
    Image,
    Json,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

MessagePart = dict[str, Any]

AttachmentGetter = Callable[[str], Awaitable[Attachment | None]]
AttachmentInserter = Callable[[str, str, str], Awaitable[Attachment | None]]
ReplyHistoryGetter = Callable[
    [Any],
    Awaitable[tuple[list[MessagePart], str | None, str | None] | None],
]

MEDIA_PART_TYPES = {"image", "record", "file", "video"}


def webchat_attachment_roots() -> tuple[Path, ...]:
    """Return trusted directories that may store WebChat attachment files."""
    data_path = Path(get_astrbot_data_path())
    return (
        (data_path / "attachments").resolve(strict=False),
        (data_path / "webchat" / "imgs").resolve(strict=False),
    )


def resolve_webchat_attachment_path(
    path: str | Path,
    *,
    roots: Sequence[str | Path] | None = None,
) -> Path | None:
    """Resolve an attachment file only when it stays inside trusted storage.

    Args:
        path: Candidate stored attachment path.
        roots: Trusted attachment directories. Defaults to AstrBot's WebChat
            attachment storage.

    Returns:
        The resolved path inside a trusted root, otherwise None.
    """
    try:
        resolved = Path(path).resolve(strict=False)
    except OSError, ValueError, RuntimeError:
        return None
    candidate_roots = (
        tuple(Path(root) for root in roots)
        if roots is not None
        else webchat_attachment_roots()
    )
    for root in candidate_roots:
        try:
            resolved_root = root.resolve(strict=False)
        except OSError, ValueError, RuntimeError:
            continue
        if resolved.is_relative_to(resolved_root):
            return resolved
    return None


def _message_part_or_skip(value: Any, *, strict: bool) -> MessagePart | None:
    if isinstance(value, dict):
        return cast(MessagePart, value)
    if strict:
        raise ValueError("message part must be an object")
    return None


def _safe_display_filename(filename: str | None) -> str:
    """Return a safe basename for display-only filenames.

    Args:
        filename: Candidate filename from a message payload or component.

    Returns:
        Sanitized basename, or an empty string when the value is unusable.
    """
    if not filename:
        return ""
    basename = (
        PurePosixPath(str(filename).replace("\\", "/")).name.replace("\x00", "").strip()
    )
    return "" if basename in {"", ".", ".."} else basename


def strip_message_parts_path_fields(
    message_parts: Sequence[MessagePart],
) -> list[MessagePart]:
    return [{k: v for k, v in part.items() if k != "path"} for part in message_parts]


def webchat_message_parts_have_content(message_parts: Sequence[MessagePart]) -> bool:
    return any(
        part.get("type") in ("plain", "image", "record", "file", "video")
        and (part.get("text") or part.get("attachment_id") or part.get("filename"))
        for part in message_parts
    )


async def parse_webchat_message_parts(
    message_parts: Sequence[Any],
    *,
    strict: bool = False,
    include_empty_plain: bool = False,
    verify_media_path_exists: bool = True,
    attachment_roots: Sequence[str | Path] | None = None,
    reply_history_getter: ReplyHistoryGetter | None = None,
    current_depth: int = 0,
    max_reply_depth: int = 0,
    cast_reply_id_to_str: bool = True,
) -> tuple[list[BaseMessageComponent], list[str], bool]:
    """Parse webchat message parts into components/text parts.

    Returns:
        tuple[list, list[str], bool]:
            (components, plain_text_parts, has_non_reply_content)
    """
    components: list[BaseMessageComponent] = []
    text_parts: list[str] = []
    has_content = False

    for raw_part in message_parts:
        part = _message_part_or_skip(raw_part, strict=strict)
        if part is None:
            continue

        part_type = str(part.get("type", "")).strip()
        if part_type == "plain":
            text = str(part.get("text", ""))
            if text or include_empty_plain:
                components.append(Plain(text=text))
                text_parts.append(text)
            if text:
                has_content = True
            continue

        if part_type == "reply":
            message_id = part.get("message_id")
            if message_id is None:
                if strict:
                    raise ValueError("reply part missing message_id")
                continue

            reply_chain: list[BaseMessageComponent] = []
            reply_message_str = str(part.get("selected_text", ""))
            sender_id: str | None = None
            sender_name: str | None = None

            if reply_message_str:
                reply_chain = [Plain(text=reply_message_str)]
            elif (
                reply_history_getter
                and current_depth < max_reply_depth
                and message_id is not None
            ):
                reply_info = await reply_history_getter(message_id)
                if reply_info:
                    reply_parts, sender_id, sender_name = reply_info
                    (
                        reply_chain,
                        reply_text_parts,
                        _,
                    ) = await parse_webchat_message_parts(
                        reply_parts,
                        strict=strict,
                        include_empty_plain=include_empty_plain,
                        verify_media_path_exists=verify_media_path_exists,
                        attachment_roots=attachment_roots,
                        reply_history_getter=reply_history_getter,
                        current_depth=current_depth + 1,
                        max_reply_depth=max_reply_depth,
                        cast_reply_id_to_str=cast_reply_id_to_str,
                    )
                    reply_message_str = "".join(reply_text_parts)

            reply_id = str(message_id) if cast_reply_id_to_str else message_id
            components.append(
                Reply(
                    id=reply_id,
                    message_str=reply_message_str,
                    chain=reply_chain,
                    sender_id=sender_id,
                    sender_nickname=sender_name,
                )
            )
            continue

        if part_type not in MEDIA_PART_TYPES:
            if strict:
                raise ValueError(f"unsupported message part type: {part_type}")
            continue

        path = part.get("path")
        if not path:
            if strict:
                raise ValueError(f"{part_type} part missing path")
            continue

        if attachment_roots is not None:
            confined_path = resolve_webchat_attachment_path(
                str(path),
                roots=attachment_roots,
            )
            if confined_path is None:
                if strict:
                    raise ValueError(f"{part_type} part path is unavailable")
                continue
            file_path = confined_path
        else:
            file_path = Path(str(path))
        if verify_media_path_exists and not file_path.exists():
            if strict:
                raise ValueError(f"file not found: {file_path!s}")
            continue

        file_path_str = (
            str(file_path.resolve()) if verify_media_path_exists else str(file_path)
        )
        has_content = True
        if part_type == "image":
            components.append(Image.fromFileSystem(file_path_str))
        elif part_type == "record":
            components.append(Record(file=file_path_str, url=file_path_str))
        elif part_type == "video":
            components.append(Video.fromFileSystem(file_path_str))
        else:
            filename = str(part.get("filename", "")).strip() or file_path.name
            components.append(File(name=filename, file=file_path_str))

    return components, text_parts, has_content


async def build_webchat_message_parts(
    message_payload: object,
    *,
    get_attachment_by_id: AttachmentGetter,
    strict: bool = False,
    attachment_roots: Sequence[str | Path] | None = None,
) -> list[MessagePart]:
    if isinstance(message_payload, str):
        text = message_payload.strip()
        return [{"type": "plain", "text": text}] if text else []

    if not isinstance(message_payload, list):
        if strict:
            raise ValueError("message must be a string or list")
        return []

    message_parts: list[MessagePart] = []
    for raw_part in cast(list[Any], message_payload):
        part = _message_part_or_skip(raw_part, strict=strict)
        if part is None:
            continue

        part_type = str(part.get("type", "")).strip()
        if part_type == "plain":
            text = str(part.get("text", ""))
            if text:
                message_parts.append({"type": "plain", "text": text})
            continue

        if part_type == "reply":
            message_id = part.get("message_id")
            if message_id is None:
                if strict:
                    raise ValueError("reply part missing message_id")
                continue
            message_parts.append(
                {
                    "type": "reply",
                    "message_id": message_id,
                    "selected_text": str(part.get("selected_text", "")),
                }
            )
            continue

        if part_type not in MEDIA_PART_TYPES:
            if strict:
                raise ValueError(f"unsupported message part type: {part_type}")
            continue

        attachment_id = part.get("attachment_id")
        if not attachment_id:
            if strict:
                raise ValueError(f"{part_type} part missing attachment_id")
            continue

        attachment = await get_attachment_by_id(str(attachment_id))
        if not attachment:
            if strict:
                raise ValueError(f"attachment not found: {attachment_id}")
            continue

        attachment_path = resolve_webchat_attachment_path(
            attachment.path,
            roots=attachment_roots,
        )
        if attachment_path is None:
            if strict:
                raise ValueError(f"attachment path is unavailable: {attachment_id}")
            continue
        display_name = (
            _safe_display_filename(part.get("filename")) or attachment_path.name
        )
        message_parts.append(
            {
                "type": attachment.type,
                "attachment_id": attachment.attachment_id,
                "filename": display_name,
                "path": str(attachment_path),
            }
        )
        if display_name != attachment_path.name:
            message_parts[-1]["stored_filename"] = attachment_path.name

    return message_parts


async def build_message_chain_from_payload(
    message_payload: object,
    *,
    get_attachment_by_id: AttachmentGetter,
    strict: bool = True,
    attachment_roots: Sequence[str | Path] | None = None,
) -> MessageChain:
    message_parts = await build_webchat_message_parts(
        message_payload,
        get_attachment_by_id=get_attachment_by_id,
        strict=strict,
        attachment_roots=attachment_roots,
    )
    components, _, has_content = await parse_webchat_message_parts(
        message_parts,
        strict=strict,
        attachment_roots=attachment_roots,
    )
    if strict and (not components or not has_content):
        raise ValueError("Message content is empty (reply only is not allowed)")
    return MessageChain(chain=components)


async def create_attachment_part_from_existing_file(
    filename: str,
    *,
    attach_type: str,
    insert_attachment: AttachmentInserter,
    attachments_dir: str | Path,
    fallback_dirs: Sequence[str | Path] = (),
    display_name: str | None = None,
) -> MessagePart | None:
    basename = Path(filename).name
    candidate_paths = [Path(attachments_dir) / basename]
    candidate_paths.extend(Path(p) / basename for p in fallback_dirs)

    file_path = next((path for path in candidate_paths if path.exists()), None)
    if not file_path:
        return None

    mime_type, _ = mimetypes.guess_type(str(file_path))
    attachment = await insert_attachment(
        str(file_path),
        attach_type,
        mime_type or "application/octet-stream",
    )
    if not attachment:
        return None

    safe_display_name = _safe_display_filename(display_name)
    part: MessagePart = {
        "type": attach_type,
        "attachment_id": attachment.attachment_id,
        "filename": safe_display_name or file_path.name,
    }
    if part["filename"] != file_path.name:
        part["stored_filename"] = file_path.name
    return part


async def message_chain_to_storage_message_parts(
    message_chain: MessageChain,
    *,
    insert_attachment: AttachmentInserter,
    attachments_dir: str | Path,
) -> list[MessagePart]:
    target_dir = Path(attachments_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    parts: list[MessagePart] = []
    for comp in message_chain.chain:
        if isinstance(comp, Plain):
            if comp.text:
                parts.append({"type": "plain", "text": comp.text})
            continue

        if isinstance(comp, Json):
            parts.append(
                {"type": "plain", "text": json.dumps(comp.data, ensure_ascii=False)}
            )
            continue

        if isinstance(comp, Image):
            file_path = await comp.convert_to_file_path()
            attachment_part = await _copy_file_to_attachment_part(
                file_path=file_path,
                attach_type="image",
                insert_attachment=insert_attachment,
                attachments_dir=target_dir,
            )
            if attachment_part:
                parts.append(attachment_part)
            continue

        if isinstance(comp, Record):
            file_path = await comp.convert_to_file_path()
            attachment_part = await _copy_file_to_attachment_part(
                file_path=file_path,
                attach_type="record",
                insert_attachment=insert_attachment,
                attachments_dir=target_dir,
            )
            if attachment_part:
                parts.append(attachment_part)
            continue

        if isinstance(comp, Video):
            file_path = await comp.convert_to_file_path()
            attachment_part = await _copy_file_to_attachment_part(
                file_path=file_path,
                attach_type="video",
                insert_attachment=insert_attachment,
                attachments_dir=target_dir,
            )
            if attachment_part:
                parts.append(attachment_part)
            continue

        if isinstance(comp, File):
            file_path = await comp.get_file()
            attachment_part = await _copy_file_to_attachment_part(
                file_path=file_path,
                attach_type="file",
                insert_attachment=insert_attachment,
                attachments_dir=target_dir,
                display_name=comp.name,
            )
            if attachment_part:
                parts.append(attachment_part)
            continue

    return parts


async def _copy_file_to_attachment_part(
    *,
    file_path: str,
    attach_type: str,
    insert_attachment: AttachmentInserter,
    attachments_dir: Path,
    display_name: str | None = None,
) -> MessagePart | None:
    src_path = Path(file_path)
    if not src_path.exists() or not src_path.is_file():
        return None

    suffix = src_path.suffix
    target_path = attachments_dir / f"{uuid.uuid4().hex}{suffix}"
    shutil.copy2(src_path, target_path)

    mime_type, _ = mimetypes.guess_type(target_path.name)
    attachment = await insert_attachment(
        str(target_path),
        attach_type,
        mime_type or "application/octet-stream",
    )
    if not attachment:
        return None

    part: MessagePart = {
        "type": attach_type,
        "attachment_id": attachment.attachment_id,
        "filename": _safe_display_filename(display_name) or src_path.name,
    }
    if part["filename"] != target_path.name:
        part["stored_filename"] = target_path.name
    return part
