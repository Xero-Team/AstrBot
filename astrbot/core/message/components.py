"""MIT License

Copyright (c) 2021 Lxns-Network

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

import asyncio
import base64
import json
import os
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol
from urllib.parse import unquote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)

from astrbot import logger
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.io import download_file
from astrbot.core.utils.media_utils import MediaResolver, file_uri_to_path, is_file_uri


class ComponentType(StrEnum):
    # Basic Segment Types
    Plain = "Plain"  # plain text message
    Image = "Image"  # image
    Record = "Record"  # audio
    Video = "Video"  # video
    File = "File"  # file attachment
    ActionRow = "ActionRow"  # a row of interactive controls
    Button = "Button"  # an interactive button
    ButtonInteraction = "ButtonInteraction"  # an inbound button click
    InteractiveView = "InteractiveView"  # an outbound interactive view reference
    UIInteraction = "UIInteraction"  # an inbound interactive view action

    # IM-specific Segment Types
    Face = "Face"  # Emoji segment for Tencent QQ platform
    MFace = "MFace"  # NapCat market-face emoji segment
    Anonymous = "Anonymous"  # NapCat/OneBot anonymous segment
    Mention = "Mention"  # mention a user in IM apps
    MentionAll = "MentionAll"  # mention all members in IM apps
    Node = "Node"  # a node in a forwarded message
    Nodes = "Nodes"  # a forwarded message consisting of multiple nodes
    Poke = "Poke"  # a poke message for Tencent QQ platform
    Reply = "Reply"  # a reply message segment
    Forward = "Forward"  # a forwarded message segment
    RPS = "RPS"
    Dice = "Dice"
    Shake = "Shake"
    Share = "Share"
    Contact = "Contact"
    Location = "Location"
    Markdown = "Markdown"
    MiniApp = "MiniApp"
    OnlineFile = "OnlineFile"
    Music = "Music"
    FlashTransfer = "FlashTransfer"
    Json = "Json"
    Xml = "Xml"
    Unknown = "Unknown"


class _FileTokenRegistrar(Protocol):
    """Runtime capability required to publish local message attachments."""

    async def register_file(self, file_path: str) -> str: ...


class BaseMessageComponent(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: ComponentType
    _callback_api_base: str = PrivateAttr(default="")
    _file_token_service: _FileTokenRegistrar | None = PrivateAttr(default=None)

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)

    def __repr_args__(self):
        """截断超长 / base64 字段值，避免 repr() 与日志输出被 base64 正文污染。

        覆盖 pydantic 默认 repr，作用于所有消息组件（Image/Record/Video/File 等），
        因此任何 logger、异常信息中的组件输出都自动安全，无需在调用点单独处理。
        """
        max_len = 64

        def truncate(value):
            if isinstance(value, str):
                if value.startswith("base64://"):
                    return f"base64://<{len(value) - 9} chars>"
                if len(value) > max_len:
                    return f"{value[:max_len]}...<{len(value)} chars>"
            return value

        for key, value in super().__repr_args__():
            yield key, truncate(value)

    async def to_dict(self) -> dict:
        data = {}
        for k, v in self.__dict__.items():
            if k == "type" or v is None:
                continue
            if k == "sub_type":
                k = "type"
            data[k] = v
        return {"type": self.type.lower(), "data": data}

    def bind_file_service(
        self,
        callback_api_base: str,
        file_token_service: _FileTokenRegistrar,
    ) -> None:
        """Bind the runtime file capability needed for callback URLs."""
        self._callback_api_base = callback_api_base.rstrip("/")
        self._file_token_service = file_token_service

    async def _register_runtime_file(self, file_path: str) -> str:
        if not self._callback_api_base or self._file_token_service is None:
            raise RuntimeError("File service capability is not bound to this message")
        token = await self._file_token_service.register_file(file_path)
        url = f"{self._callback_api_base}/api/v1/files/tokens/{token}"
        logger.debug("已注册：%s", url)
        return url


class DeferredMediaSourceComponent(BaseMessageComponent):
    """Internal base for media components that resolve a source lazily."""

    _source_resolver: Callable[[], Awaitable[str | None]] | None = PrivateAttr(
        default=None
    )

    def set_source_resolver(
        self,
        resolver: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._source_resolver = resolver

    async def _resolve_deferred_source(self) -> None:
        if self._source_resolver is None or self.file or self.url or self.path:
            return
        resolved = await self._source_resolver()
        self._source_resolver = None
        if not resolved:
            return
        if resolved.startswith(
            ("http://", "https://", "file://", "data:", "base64://")
        ):
            self.url = resolved
            self.file = resolved
            return
        self.file = resolved
        self.path = resolved


class Plain(BaseMessageComponent):
    type: ComponentType = ComponentType.Plain
    text: str

    def __init__(self, text: str, convert: bool = True, **_) -> None:
        super().__init__(text=text, convert=convert, **_)

    async def to_dict(self) -> dict:
        return {"type": "text", "data": {"text": self.text}}


type JSONValue = (
    StrictStr | StrictInt | StrictFloat | StrictBool | None | list[Any] | dict[str, Any]
)


class Button(BaseMessageComponent):
    """A portable interactive button."""

    class Style(StrEnum):
        """Portable visual intent for a button."""

        DEFAULT = "default"
        PRIMARY = "primary"
        SUCCESS = "success"
        DANGER = "danger"

    class CallbackAction(BaseModel):
        """Run bot-side logic when a button is clicked."""

        type: Literal["callback"] = "callback"
        data: JSONValue | None = None

        def __init__(self, **values) -> None:
            """Validate callback context when the component is constructed.

            Args:
                **values: Pydantic field values for the callback action.

            Raises:
                ValueError: If data is not valid JSON.
            """
            super().__init__(**values)
            try:
                json.dumps(self.data, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "Button callback data must be JSON-compatible."
                ) from exc

    class UrlAction(BaseModel):
        """Open a URL when a button is clicked."""

        type: Literal["url"] = "url"
        url: str = Field(min_length=1)

    type: ComponentType = ComponentType.Button
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    action: CallbackAction | UrlAction = Field(discriminator="type")
    style: Style = Style.DEFAULT

    def toDict(self) -> dict:
        """Serialize the button using the public message component format."""
        action: dict[str, Any] = {"type": self.action.type}
        if isinstance(self.action, Button.CallbackAction):
            if self.action.data is not None:
                action["data"] = self.action.data
        else:
            action["url"] = self.action.url
        return {
            "type": "button",
            "data": {
                "id": self.id,
                "label": self.label,
                "action": action,
                "style": self.style.value,
            },
        }

    async def to_dict(self) -> dict:
        return self.toDict()


_action_row_deadline_lock = threading.Lock()


class ActionRow(BaseMessageComponent):
    """A group of buttons that should be displayed on one row when possible."""

    type: ComponentType = ComponentType.ActionRow
    buttons: list[Button]
    fallback_text: str | None = None
    action_timeout: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    _action_expires_at: float | None = PrivateAttr(default=None)

    @property
    def action_expires_at(self) -> float | None:
        """Get the shared callback deadline, starting on first rendering.

        Returns:
            Unix timestamp for this row's callback expiry, or None if unlimited.
        """
        timeout = self.action_timeout
        if timeout is not None and self._action_expires_at is None:
            with _action_row_deadline_lock:
                if self._action_expires_at is None:
                    self._action_expires_at = time.time() + timeout
        return self._action_expires_at

    def toDict(self) -> dict[str, Any]:
        """Serialize the row using the public message component format."""
        data: dict[str, Any] = {
            "buttons": [button.toDict()["data"] for button in self.buttons],
        }
        if self.fallback_text is not None:
            data["fallback_text"] = self.fallback_text
        if self.action_timeout is not None:
            data["action_timeout"] = self.action_timeout
        return {"type": "actionrow", "data": data}

    async def to_dict(self) -> dict:
        return self.toDict()


class ButtonInteraction(BaseMessageComponent):
    """Normalized inbound event produced by a callback button click."""

    type: ComponentType = ComponentType.ButtonInteraction
    action_id: str
    data: JSONValue | None = None
    interaction_id: str
    source_message_id: str | None = None
    # Retain the opaque token for expiry validation before plugin dispatch.
    callback_data: str | None = None

    def toDict(self) -> dict:
        return {
            "type": "button_interaction",
            "data": {
                "action_id": self.action_id,
                "data": self.data,
                "interaction_id": self.interaction_id,
                "source_message_id": self.source_message_id,
            },
        }

    async def to_dict(self) -> dict:
        return self.toDict()


class InteractiveView(BaseMessageComponent):
    """An outbound reference to a persisted interactive view."""

    type: ComponentType = ComponentType.InteractiveView
    view_id: str
    module: str
    name: str
    version: int
    fallback_text: str
    title: str = ""

    def toDict(self) -> dict:
        return {
            "type": "interactive_view",
            "data": {
                "view_id": self.view_id,
                "module": self.module,
                "name": self.name,
                "version": self.version,
                "fallback_text": self.fallback_text,
                "title": self.title,
            },
        }

    async def to_dict(self) -> dict:
        return self.toDict()


class ViewContext(BaseModel):
    """Persisted snapshot of the card that initiated an interaction."""

    id: str
    name: str
    version: int
    revision: int
    data: dict[str, Any]


class UIInteraction(BaseMessageComponent):
    """Authenticated user input from a plugin-owned interactive view."""

    type: ComponentType = ComponentType.UIInteraction
    action_id: str
    interaction_id: str
    data: JSONValue | None = None
    source: Literal["view"] = "view"
    source_message_id: str | None = None
    view: ViewContext

    def toDict(self) -> dict:
        return {
            "type": "ui_interaction",
            "data": {
                "action_id": self.action_id,
                "interaction_id": self.interaction_id,
                "data": self.data,
                "source": self.source,
                "source_message_id": self.source_message_id,
                "view": self.view.model_dump(),
            },
        }

    async def to_dict(self) -> dict:
        return self.toDict()


class Face(BaseMessageComponent):
    type: ComponentType = ComponentType.Face
    id: int

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Anonymous(BaseMessageComponent):
    type: ComponentType = ComponentType.Anonymous
    ignore: int | None = None

    def __init__(self, *, ignore: int | None = None, **_) -> None:
        super().__init__(ignore=ignore, **_)

    async def to_dict(self) -> dict:
        data: dict[str, int] = {}
        if self.ignore is not None:
            data["ignore"] = int(self.ignore)
        return {"type": "anonymous", "data": data}


class MFace(BaseMessageComponent):
    type: ComponentType = ComponentType.MFace
    emoji_package_id: int | float
    emoji_id: str
    key: str
    summary: str

    def __init__(
        self,
        *,
        emoji_package_id: int | float,
        emoji_id: str,
        key: str,
        summary: str,
        **_,
    ) -> None:
        super().__init__(
            emoji_package_id=emoji_package_id,
            emoji_id=emoji_id,
            key=key,
            summary=summary,
            **_,
        )


class Record(DeferredMediaSourceComponent):
    type: ComponentType = ComponentType.Record
    file: str | None = ""
    url: str | None = ""
    # Original text content (e.g. TTS source text), used as caption in fallback scenarios
    text: str | None = None
    # 额外
    path: str | None = None
    metadata: dict[str, str | int | float | None] | None = None

    @staticmethod
    def fromFileSystem(path: str | Path, **_: Any) -> Record:
        file_path = Path(path).resolve(strict=False)
        return Record(file=file_path.as_uri(), path=str(file_path), **_)

    @staticmethod
    def fromURL(url: str, **_):
        if url.startswith("http://") or url.startswith("https://"):
            return Record(file=url, **_)
        raise Exception("not a valid url")

    @staticmethod
    def fromBase64(bs64_data: str, **_):
        return Record(file=f"base64://{bs64_data}", **_)

    @staticmethod
    def _decode_file_uri(uri: str) -> str:
        """解码 file:/// URI 为本地文件路径。

        file:///C:/Users/...  → C:/Users/...  (Windows)
        file:///home/user/... → /home/user/... (Linux)
        其中的 URL 编码（如 %20 空格）也会被解码。
        """
        return file_uri_to_path(uri)

    async def _resolve_file_source(self) -> str:
        """选择可用的文件源。

        NapCat 在 Windows 上可能只给 file 字段一个裸文件名（如 0d2bb1468a87d64414f8e563cc61c33c.amr），
        而真实路径在 url（如 file:///C:/Users/...）或 path（如 C:\\Users\\...）中。
        Image.convert_to_file_path 使用 self.url or self.file，Record 同样需要 fallback。
        """
        await self._resolve_deferred_source()
        # 1) 优先尝试 file：如果它已包含完整 URI 或已知格式，直接使用
        if self.file:
            file_exists = False
            try:
                file_exists = os.path.exists(self.file)
            except OSError:
                # A path that cannot be probed is treated as absent.
                pass
            if (
                is_file_uri(self.file)
                or self.file.startswith("http")
                or self.file.startswith("base64://")
                or self.file.startswith("data:")
                or file_exists
            ):
                return self.file

        # 2) 尝试 url（可能是 file:/// 或 http 链接）
        if self.url:
            url_exists = False
            decoded_url_exists = False
            try:
                url_exists = os.path.exists(self.url)
            except OSError:
                # A path that cannot be probed is treated as absent.
                pass
            if is_file_uri(self.url):
                try:
                    decoded_url_exists = os.path.exists(self._decode_file_uri(self.url))
                except OSError:
                    # A path that cannot be probed is treated as absent.
                    pass
            if (
                is_file_uri(self.url)
                or self.url.startswith("http")
                or self.url.startswith("data:")
                or url_exists
                or decoded_url_exists
            ):
                return self.url

        # 3) 尝试 path（可能是 Windows 绝对路径如 C:\Users\...）
        if self.path:
            try:
                if os.path.exists(self.path):
                    return self.path
            except OSError:
                # A path that cannot be probed is treated as absent.
                pass

        # 4) 最后裸返回 file（即使不行也要让调用方看到原始内容）
        return self.file or self.url or ""

    async def convert_to_file_path(self) -> str:
        """将这个语音统一转换为本地文件路径。这个方法避免了手动判断语音数据类型，直接返回语音数据的本地路径（如果是网络 URL, 则会自动进行下载）。

        Returns:
            str: 语音的本地路径，以绝对路径表示。

        """
        file_source = await self._resolve_file_source()
        if not file_source:
            raise Exception(f"not a valid file: {self.file}")
        return await MediaResolver(
            file_source,
            media_type="audio",
            default_suffix=".wav",
        ).to_path(target_format="wav")

    async def convert_to_base64(self) -> str:
        """将语音统一转换为 base64 编码。这个方法避免了手动判断语音数据类型，直接返回语音数据的 base64 编码。

        MP3 payloads keep their original container so the base64 body stays
        small; every other format is still converted to WAV, so the returned
        payload is not guaranteed to be WAV.

        Returns:
            str: 语音的 base64 编码，不以 base64:// 或者 data:image/jpeg;base64, 开头。

        """
        file_source = await self._resolve_file_source()
        if not file_source:
            raise Exception(f"not a valid file: {self.file}")
        # v4.26.0 (#8764) started transcoding every record to WAV before base64
        # encoding, which inflates MP3 payloads by roughly 4.4x and can exceed
        # platform frame limits. Keep MP3 in its original container; the format is
        # sniffed from the payload bytes by the resolver, so references without a
        # usable suffix behave the same. Non-MP3 formats still take the v4.26.0
        # WAV path; their inflation is tracked separately.
        return await MediaResolver(
            file_source,
            media_type="audio",
            default_suffix=".wav",
        ).to_base64(preserve_mp3=True)

    async def register_to_file_service(self) -> str:
        """将语音注册到文件服务。

        Returns:
            str: 注册后的URL

        Raises:
            Exception: 如果未配置 callback_api_base

        """
        file_path = await self.convert_to_file_path()
        return await self._register_runtime_file(file_path)


class Video(DeferredMediaSourceComponent):
    type: ComponentType = ComponentType.Video
    file: str
    url: str | None = ""
    cover: str | None = ""
    # 额外
    path: str | None = ""
    metadata: dict[str, str | int | float | None] | None = None

    @staticmethod
    def fromFileSystem(path: str | Path, **_: Any) -> Video:
        file_path = Path(path).resolve(strict=False)
        return Video(file=file_path.as_uri(), path=str(file_path), **_)

    @staticmethod
    def fromURL(url: str, **_):
        if url.startswith("http://") or url.startswith("https://"):
            return Video(file=url, **_)
        raise Exception("not a valid url")

    @staticmethod
    def fromBase64(base64_data: str, **_):
        return Video(file=f"base64://{base64_data}", **_)

    async def _resolve_file_source(self) -> str:
        await self._resolve_deferred_source()
        for candidate in (self.file, self.url):
            if not candidate:
                continue
            candidate_exists = False
            try:
                candidate_exists = os.path.exists(candidate)
            except OSError:
                # A path that cannot be probed is treated as absent.
                pass
            if (
                is_file_uri(candidate)
                or candidate.startswith("http")
                or candidate.startswith("base64://")
                or candidate.startswith("data:")
                or candidate_exists
            ):
                return candidate

        if self.path:
            try:
                if os.path.exists(self.path):
                    return self.path
            except OSError:
                # A path that cannot be probed is treated as absent.
                pass

        return self.file or self.url or ""

    async def convert_to_file_path(self) -> str:
        """将这个视频统一转换为本地文件路径。这个方法避免了手动判断视频数据类型，直接返回视频数据的本地路径（如果是网络 URL，则会自动进行下载）。

        Returns:
            str: 视频的本地路径，以绝对路径表示。

        """
        file_source = await self._resolve_file_source()
        if not file_source:
            raise Exception(f"not a valid file: {self.file}")

        if is_file_uri(file_source):
            return file_uri_to_path(file_source)
        if file_source.startswith(("http://", "https://", "base64://", "data:")):
            return await MediaResolver(
                file_source,
                media_type="video",
                default_suffix=".mp4",
            ).to_path()
        try:
            if os.path.exists(file_source):
                return os.path.abspath(file_source)
        except OSError:
            # An unreadable path is reported as invalid below.
            pass
        raise Exception(f"not a valid file: {file_source}")

    async def convert_to_base64(self) -> str:
        """将视频统一转换为 base64 编码。

        Returns:
            str: 视频的 base64 编码，不以 base64:// 开头。

        """
        file_source = await self._resolve_file_source()
        if not file_source:
            raise Exception(f"not a valid file: {self.file}")
        return await MediaResolver(
            file_source,
            media_type="video",
            default_suffix=".mp4",
        ).to_base64()

    async def register_to_file_service(self) -> str:
        """将视频注册到文件服务。

        Returns:
            str: 注册后的URL

        Raises:
            Exception: 如果未配置 callback_api_base

        """
        file_path = await self.convert_to_file_path()
        return await self._register_runtime_file(file_path)

    async def to_dict(self) -> dict:
        """Serialize the video after resolving its public file reference."""
        await self._resolve_deferred_source()
        url_or_path = self.file or self.url or self.path or ""
        if url_or_path.startswith("http"):
            payload_file = url_or_path
        elif self._callback_api_base and self._file_token_service:
            payload_file = await self._register_runtime_file(
                await self.convert_to_file_path()
            )
        else:
            payload_file = url_or_path
        data: dict[str, object] = {
            "file": payload_file,
        }
        if self.metadata:
            data["metadata"] = self.metadata
        return {
            "type": "video",
            "data": data,
        }


class Mention(BaseMessageComponent):
    type: ComponentType = ComponentType.Mention
    target: int | str
    name: str | None = ""

    def __init__(self, **_) -> None:
        super().__init__(**_)

    def is_everyone_sentinel(self) -> bool:
        """Return whether ``target`` is the reserved everyone marker.

        Adapters must not map this value to a platform @everyone token.
        Use MentionAll for everyone.
        """
        return str(self.target) == "all"

    async def to_dict(self) -> dict:
        return {
            "type": "mention",
            "data": {"target": str(self.target)},
        }


class MentionAll(BaseMessageComponent):
    type: ComponentType = ComponentType.MentionAll
    name: str | None = ""

    def __init__(self, **_) -> None:
        super().__init__(**_)

    async def to_dict(self) -> dict:
        return {"type": "mention_all", "data": {}}


class RPS(BaseMessageComponent):
    type: ComponentType = ComponentType.RPS

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Dice(BaseMessageComponent):
    type: ComponentType = ComponentType.Dice

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Shake(BaseMessageComponent):
    type: ComponentType = ComponentType.Shake

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Share(BaseMessageComponent):
    type: ComponentType = ComponentType.Share
    url: str
    title: str
    content: str | None = ""
    image: str | None = ""

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Contact(BaseMessageComponent):
    type: ComponentType = ComponentType.Contact
    sub_type: str = Field(alias="_type")
    id: int | None = 0

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Location(BaseMessageComponent):
    type: ComponentType = ComponentType.Location
    lat: float
    lon: float
    title: str | None = ""
    content: str | None = ""

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Markdown(BaseMessageComponent):
    type: ComponentType = ComponentType.Markdown
    content: str

    def __init__(self, content: str, **_) -> None:
        super().__init__(content=content, **_)


class MiniApp(BaseMessageComponent):
    type: ComponentType = ComponentType.MiniApp
    data: str

    def __init__(self, data: str, **_) -> None:
        super().__init__(data=data, **_)


class OnlineFile(BaseMessageComponent):
    type: ComponentType = ComponentType.OnlineFile
    msg_id: str
    element_id: str
    file_name: str
    file_size: str
    is_dir: bool

    def __init__(
        self,
        *,
        msg_id: str,
        element_id: str,
        file_name: str,
        file_size: str,
        is_dir: bool,
        **_,
    ) -> None:
        super().__init__(
            msg_id=msg_id,
            element_id=element_id,
            file_name=file_name,
            file_size=file_size,
            is_dir=is_dir,
            **_,
        )

    async def to_dict(self) -> dict:
        return {
            "type": "onlinefile",
            "data": {
                "msgId": self.msg_id,
                "elementId": self.element_id,
                "fileName": self.file_name,
                "fileSize": self.file_size,
                "isDir": self.is_dir,
            },
        }


class Music(BaseMessageComponent):
    type: ComponentType = ComponentType.Music
    sub_type: str = Field(alias="_type")
    id: int | None = 0
    url: str | None = ""
    audio: str | None = ""
    title: str | None = ""
    content: str | None = ""
    image: str | None = ""

    def __init__(self, **_) -> None:
        super().__init__(**_)


class Image(DeferredMediaSourceComponent):
    type: ComponentType = ComponentType.Image
    file: str | None = ""
    sub_type: str | None = Field(default="", alias="_type")
    url: str | None = ""
    # 额外
    path: str | None = ""
    metadata: dict[str, str | int | float | None] | None = None

    @staticmethod
    def fromURL(url: str, **_):
        if url.startswith("http://") or url.startswith("https://"):
            return Image(file=url, **_)
        raise Exception("not a valid url")

    @staticmethod
    def fromFileSystem(path: str | Path, **_: Any) -> Image:
        file_path = Path(path).resolve(strict=False)
        return Image(file=file_path.as_uri(), path=str(file_path), **_)

    @staticmethod
    def fromBase64(base64: str, **_):
        return Image(file=f"base64://{base64}", **_)

    @staticmethod
    def fromBytes(byte: bytes):
        return Image.fromBase64(base64.b64encode(byte).decode())

    @staticmethod
    def fromIO(IO):
        return Image.fromBytes(IO.read())

    async def convert_to_file_path(self) -> str:
        """将这个图片统一转换为本地文件路径。这个方法避免了手动判断图片数据类型，直接返回图片数据的本地路径（如果是网络 URL, 则会自动进行下载）。

        Returns:
            str: 图片的本地路径，以绝对路径表示。

        Raises:
            FileNotFoundError: 图片引用既不是存在的本地文件，也不是可下载的 URL
                或合法的 base64 数据。
            ValueError: 图片引用指向已存在但非普通文件的路径（例如目录），
                或者 url/file 均为空。

        """
        await self._resolve_deferred_source()
        url = self.url or self.file
        if not url:
            raise ValueError("No valid file or URL provided")
        return await MediaResolver(url, media_type="image").to_path()

    async def convert_to_base64(self) -> str:
        """将这个图片统一转换为 base64 编码。这个方法避免了手动判断图片数据类型，直接返回图片数据的 base64 编码。

        Returns:
            str: 图片的 base64 编码，不以 base64:// 或者 data:image/jpeg;base64, 开头。

        """
        # convert to base64
        await self._resolve_deferred_source()
        url = self.url or self.file
        if not url:
            raise ValueError("No valid file or URL provided")
        return await MediaResolver(url, media_type="image").to_base64()

    async def register_to_file_service(self) -> str:
        """将图片注册到文件服务。

        Returns:
            str: 注册后的URL

        Raises:
            Exception: 如果未配置 callback_api_base

        """
        file_path = await self.convert_to_file_path()
        return await self._register_runtime_file(file_path)


class Reply(BaseMessageComponent):
    type: ComponentType = ComponentType.Reply
    id: str | int
    """所引用的消息 ID"""
    chain: list[BaseMessageComponent] | None = []
    """被引用的消息段列表"""
    sender_id: int | None | str = 0
    """被引用的消息对应的发送者的 ID"""
    sender_nickname: str | None = ""
    """被引用的消息对应的发送者的昵称"""
    time: int | None = 0
    """被引用的消息发送时间"""
    message_str: str | None = ""
    """被引用的消息解析后的纯文本消息字符串"""

    text: str | None = ""
    """Historical plain-text mirror."""
    qq: int | None = 0
    """Historical sender mirror."""
    seq: int | None = 0
    """Historical sequence mirror."""

    def __init__(self, **_) -> None:
        super().__init__(**_)

    async def to_dict(self) -> dict:
        """仅输出 id 字段，符合 OneBot V11 reply 段标准格式。"""
        return {"type": "reply", "data": {"id": str(self.id)}}


class Poke(BaseMessageComponent):
    type: ComponentType = ComponentType.Poke
    poke_type: str | int = Field(default="126", alias="_type")
    id: int | str | None = 0

    def __init__(
        self, id: int | str | None = 0, poke_type: str | int | None = None, **_
    ) -> None:
        if poke_type in (None, "", "poke", "Poke"):
            poke_type = "126"
        super().__init__(id=id, poke_type=str(poke_type), **_)

    async def to_dict(self) -> dict:
        data = {"type": str(self.poke_type or "126")}
        if self.id is not None:
            target_id = str(self.id).strip()
            if target_id and target_id != "0":
                data["id"] = target_id
        return {"type": "poke", "data": data}


class Forward(BaseMessageComponent):
    type: ComponentType = ComponentType.Forward
    id: str
    content: list[BaseMessageComponent] | None = None

    def __init__(self, **_) -> None:
        super().__init__(**_)

    async def to_dict(self) -> dict:
        return {"type": "forward", "data": {"id": self.id}}


class Node(BaseMessageComponent):
    """群合并转发消息"""

    type: ComponentType = ComponentType.Node
    id: int | str | None = 0  # existing-message node id, ignored for custom node sends
    name: str | None = ""  # qq昵称
    uin: str | None = "0"  # qq号
    content: list[BaseMessageComponent] = []
    seq: str | list | None = ""  # 忽略
    time: int | None = 0  # 忽略
    source: str | None = None
    news: list[dict[str, object]] | None = None
    summary: str | None = None
    prompt: str | None = None

    def __init__(self, content: list[BaseMessageComponent], **_) -> None:
        if isinstance(content, Node):
            # back
            content = [content]
        super().__init__(content=content, **_)

    async def to_dict(self) -> dict:
        data_content = []
        for comp in self.content:
            if isinstance(comp, Image | Record | Video | File):
                bs64 = await comp.convert_to_base64()
                data_content.append(
                    {
                        "type": comp.type.lower(),
                        "data": {"file": f"base64://{bs64}"},
                    },
                )
            elif isinstance(comp, MentionAll):
                data_content.append({"type": "at", "data": {"qq": "all"}})
            elif isinstance(comp, Mention):
                if comp.is_everyone_sentinel():
                    data_content.append({"type": "text", "data": {"text": "@all"}})
                else:
                    data_content.append(
                        {"type": "at", "data": {"qq": str(comp.target)}}
                    )
            else:
                d = await comp.to_dict()
                data_content.append(d)
        return {
            "type": "node",
            "data": {
                "user_id": str(self.uin),
                "nickname": self.name,
                "content": data_content,
            },
        }


class Nodes(BaseMessageComponent):
    type: ComponentType = ComponentType.Nodes
    nodes: list[Node]

    def __init__(self, nodes: list[Node], **_) -> None:
        super().__init__(nodes=nodes, **_)

    async def to_dict(self) -> dict:
        """将 Nodes 转换为字典格式，适用于 OneBot JSON 格式"""
        ret = {"messages": []}
        for node in self.nodes:
            d = await node.to_dict()
            ret["messages"].append(d)
        return ret


def bind_file_service(
    components: list[BaseMessageComponent],
    callback_api_base: str,
    file_token_service: _FileTokenRegistrar,
) -> None:
    """Bind file capabilities to a message chain before it reaches an adapter."""
    for component in components:
        component.bind_file_service(callback_api_base, file_token_service)
        if isinstance(component, Node):
            bind_file_service(component.content, callback_api_base, file_token_service)
        elif isinstance(component, Nodes):
            for node in component.nodes:
                bind_file_service(node.content, callback_api_base, file_token_service)


class Json(BaseMessageComponent):
    type: ComponentType = ComponentType.Json
    data: dict[str, Any]

    def __init__(self, data: str | dict, **_) -> None:
        if isinstance(data, str):
            data = json.loads(data)
        super().__init__(data=data, **_)


class Xml(BaseMessageComponent):
    type: ComponentType = ComponentType.Xml
    data: str

    def __init__(self, data: str, **_) -> None:
        super().__init__(data=data, **_)


class FlashTransfer(BaseMessageComponent):
    type: ComponentType = ComponentType.FlashTransfer
    file_set_id: str

    def __init__(self, *, file_set_id: str, **_) -> None:
        super().__init__(file_set_id=file_set_id, **_)

    async def to_dict(self) -> dict:
        return {
            "type": "flashtransfer",
            "data": {
                "fileSetId": self.file_set_id,
            },
        }


class Unknown(BaseMessageComponent):
    type: ComponentType = ComponentType.Unknown
    text: str
    segment_type: str = "unknown"


def _sanitize_file_component_name(name: str | None) -> str:
    if not name:
        return "file"

    normalized = str(name).replace("\\", "/")
    basename = "".join(
        c for c in PurePosixPath(normalized).name if ord(c) >= 0x20 and ord(c) != 0x7F
    ).strip()
    for char in ':*?"<>|':
        basename = basename.replace(char, "_")
    if basename in {"", ".", ".."}:
        return "file"
    return basename


class File(BaseMessageComponent):
    """文件消息段"""

    type: ComponentType = ComponentType.File
    name: str | None = ""  # 名字
    file_: str | None = ""  # 本地路径
    url: str | None = ""  # url
    _file_resolver: Callable[[], Awaitable[str | None]] | None = PrivateAttr(
        default=None
    )
    _url_resolver: Callable[[], Awaitable[tuple[str | None, str | None]]] | None = (
        PrivateAttr(default=None)
    )

    def __init__(self, name: str, file: str = "", url: str = "") -> None:
        """文件消息段。"""
        super().__init__(name=name, file_=file, url=url)

    @staticmethod
    def fromURL(url: str, name: str = "") -> File:
        """Construct a File component from an HTTP(S) URL.

        Args:
            url: Remote HTTP or HTTPS URL.
            name: Optional filename; inferred from the URL path when omitted.

        Returns:
            A File component with a normalized HTTP(S) URL and display name.

        Raises:
            ValueError: If ``url`` is not a valid HTTP(S) URL with a hostname.
        """
        if not isinstance(url, str):
            raise ValueError("not a valid url: expected an HTTP or HTTPS URL")
        normalized_url = url.strip()
        if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in normalized_url):
            raise ValueError(
                "not a valid url: file url must not contain whitespace or control characters"
            )
        try:
            parsed = urlsplit(normalized_url)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"not a valid url: {exc}") from exc
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(
                "not a valid url: file url must be an http:// or https:// URL "
                "with a valid hostname (use path for local or sandbox files)"
            )
        if not normalized_url.startswith(f"{parsed.scheme}://"):
            normalized_url = f"{parsed.scheme}:{normalized_url.partition(':')[2]}"
        resolved_name = name or _sanitize_file_component_name(unquote(parsed.path))
        return File(name=resolved_name, url=normalized_url)

    @property
    def file(self) -> str:
        """获取文件路径，如果文件不存在但有URL，则同步下载文件

        Returns:
            str: 文件路径

        """
        if self.file_:
            path = (
                file_uri_to_path(self.file_) if is_file_uri(self.file_) else self.file_
            )
            if os.path.exists(path):
                return os.path.abspath(path)

        if self.url:
            try:
                # 检查是否有正在运行的 event loop
                asyncio.get_running_loop()
                logger.warning(
                    "不可以在异步上下文中同步等待下载! "
                    "这个警告通常发生于某些逻辑试图通过 <File>.file 获取文件消息段的文件内容。"
                    "请使用 await get_file() 代替直接获取 <File>.file 字段",
                )
                return ""
            except RuntimeError:
                # 没有运行中的 event loop，可以同步执行
                try:
                    # 使用 asyncio.run 安全地创建和关闭事件循环
                    asyncio.run(self._download_file())
                except Exception:
                    logger.exception("文件下载失败")

                if self.file_ and os.path.exists(self.file_):
                    return os.path.abspath(self.file_)

        return ""

    @file.setter
    def file(self, value: str) -> None:
        """Set the file source from either a local path or an HTTP URL.

        Args:
            value: 文件路径或 URL。

        """
        if value.startswith("http://") or value.startswith("https://"):
            self.url = value
        else:
            self.file_ = value

    def set_url_resolver(
        self,
        resolver: Callable[[], Awaitable[tuple[str | None, str | None]]],
    ) -> None:
        self._url_resolver = resolver

    def set_file_resolver(
        self,
        resolver: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._file_resolver = resolver

    async def _resolve_file_if_needed(self) -> None:
        if self.file_ or self._file_resolver is None:
            return
        resolved_file = await self._file_resolver()
        self._file_resolver = None
        if resolved_file:
            self.file_ = resolved_file

    async def _resolve_url_if_needed(self) -> None:
        if self.url or self._url_resolver is None:
            return
        resolved_url, resolved_name = await self._url_resolver()
        if resolved_url:
            self.url = resolved_url
        if resolved_name:
            self.name = resolved_name
        self._url_resolver = None

    async def get_file(self, allow_return_url: bool = False) -> str:
        """异步获取文件。请注意在使用后清理下载的文件, 以免占用过多空间

        Args:
            allow_return_url: 是否允许以文件 http 下载链接的形式返回，这允许您自行控制是否需要下载文件。
            注意，如果为 True，也可能返回文件路径。
        Returns:
            str: 文件路径或者 http 下载链接

        """
        if not self.file_ and self._file_resolver is not None:
            await self._resolve_file_if_needed()
        if not self.url and self._url_resolver is not None:
            await self._resolve_url_if_needed()

        if allow_return_url and self.url:
            return self.url

        if self.file_:
            path = self.file_
            if is_file_uri(path):
                path = file_uri_to_path(path)

            if os.path.exists(path):
                return os.path.abspath(path)

        if self.url:
            await self._download_file()
            if self.file_:
                path = self.file_
                if is_file_uri(path):
                    path = file_uri_to_path(path)
                return os.path.abspath(path)

        return ""

    async def convert_to_base64(self) -> str:
        """将文件统一转换为 base64 编码。

        Returns:
            str: 文件的 base64 编码，不以 base64:// 开头。

        """
        file_source = await self.get_file(allow_return_url=True)
        if not file_source:
            raise Exception(f"not a valid file: {self.file_ or self.url}")
        return await MediaResolver(file_source, media_type="file").to_base64()

    async def _download_file(self) -> None:
        """下载文件"""
        if not self.url:
            raise ValueError("Download failed: No URL provided in File component.")
        download_dir = Path(get_astrbot_temp_path())
        download_dir.mkdir(parents=True, exist_ok=True)
        if self.name:
            safe_name = _sanitize_file_component_name(self.name)
            name = Path(safe_name).stem
            ext = Path(safe_name).suffix
            filename = f"fileseg_{name}_{uuid.uuid4().hex[:8]}{ext}"
        else:
            filename = f"fileseg_{uuid.uuid4().hex}"
        file_path = download_dir / filename
        await download_file(self.url, str(file_path))
        self.file_ = str(file_path.resolve())

    async def register_to_file_service(self) -> str:
        """将文件注册到文件服务。

        Returns:
            str: 注册后的URL

        Raises:
            Exception: 如果未配置 callback_api_base

        """
        file_path = await self.get_file()
        return await self._register_runtime_file(file_path)

    async def to_dict(self) -> dict:
        """Serialize the file after resolving its public file reference."""
        url_or_path = await self.get_file(allow_return_url=True)
        if url_or_path.startswith("http"):
            payload_file = url_or_path
        elif self._callback_api_base and self._file_token_service:
            payload_file = await self._register_runtime_file(url_or_path)
        else:
            payload_file = url_or_path
        return {
            "type": "file",
            "data": {
                "name": self.name,
                "file": payload_file,
            },
        }


ComponentTypes = {
    # Basic Message Segments
    "plain": Plain,
    "text": Plain,
    "image": Image,
    "record": Record,
    "video": Video,
    "file": File,
    "actionrow": ActionRow,
    "button": Button,
    "buttoninteraction": ButtonInteraction,
    "interactiveview": InteractiveView,
    "uiinteraction": UIInteraction,
    # IM-specific Message Segments
    "face": Face,
    "mface": MFace,
    "anonymous": Anonymous,
    "mention": Mention,
    "mention_all": MentionAll,
    "rps": RPS,
    "dice": Dice,
    "shake": Shake,
    "share": Share,
    "contact": Contact,
    "location": Location,
    "markdown": Markdown,
    "miniapp": MiniApp,
    "onlinefile": OnlineFile,
    "music": Music,
    "reply": Reply,
    "poke": Poke,
    "forward": Forward,
    "node": Node,
    "nodes": Nodes,
    "json": Json,
    "xml": Xml,
    "flashtransfer": FlashTransfer,
    "unknown": Unknown,
}
