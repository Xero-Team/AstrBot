import asyncio
import importlib
import json
import ssl
import sys
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest
from telegram import (
    Animation,
    Audio,
    Chat,
    Document,
    Message,
    MessageEntity,
    PhotoSize,
    TextQuote,
    Update,
    User,
    Video,
    Voice,
)
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.request import HTTPXRequest

import astrbot.api.message_components as Comp
from astrbot.api.event import MessageChain
from astrbot.core.command import CommandCatalog, CommandCatalogRegistration
from astrbot.core.pipeline.turn_router import LlmAccess, TurnRouteInput, route_turn
from astrbot.core.platform import Group
from astrbot.core.platform.astr_message_event import STREAMING_DELIVERY_ATTEMPTS_EXTRA
from astrbot.core.platform.contracts.onebot import OneBotActionValidationError
from astrbot.core.platform.contracts.telegram import (
    TELEGRAM_CAPABILITY_NAME,
    TelegramCallbackEvent,
)
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform import PlatformStatus
from astrbot.core.platform.sources.telegram.rate_limit import TelegramDeliveryLimiter
from astrbot.core.platform.sources.telegram.tg_adapter import (
    TelegramPlatformAdapter as RealTelegramPlatformAdapter,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.core.star.star_handler import (
    EventType,
    HandlerRegistry,
    StarHandlerMetadata,
)
from astrbot.core.utils.proxy_route import set_global_network_config
from tests.fixtures.helpers import (
    create_mock_file,
    create_mock_update,
    make_platform_config,
)
from tests.fixtures.mocks.telegram import (
    MockTelegramBuilder,
    create_mock_telegram_modules,
)

pytestmark = pytest.mark.platform


_TELEGRAM_PLATFORM_ADAPTER = None
_TELEGRAM_PLATFORM_EVENT = None
_TELEGRAM_MODULES: dict[str, object] = {}


def _build_telegram_patched_modules():
    mocks = create_mock_telegram_modules()
    return {
        "telegram": mocks["telegram"],
        "telegram.constants": mocks["telegram"].constants,
        "telegram.error": mocks["telegram"].error,
        "telegram.ext": mocks["telegram.ext"],
        "telegramify_markdown": mocks["telegramify_markdown"],
        "apscheduler": mocks["apscheduler"],
        "apscheduler.schedulers": mocks["apscheduler"].schedulers,
        "apscheduler.schedulers.asyncio": mocks["apscheduler"].schedulers.asyncio,
        "apscheduler.schedulers.background": mocks["apscheduler"].schedulers.background,
    }


def _load_telegram_module(module_name: str):
    module = _TELEGRAM_MODULES.get(module_name)
    if module is not None:
        return module

    with patch.dict(sys.modules, _build_telegram_patched_modules()):
        sys.modules.pop(module_name, None)
        module = importlib.import_module(module_name)

    sys.modules[module_name] = module
    _TELEGRAM_MODULES[module_name] = module
    return module


def _load_telegram_adapter():
    global _TELEGRAM_PLATFORM_ADAPTER
    if _TELEGRAM_PLATFORM_ADAPTER is not None:
        return _TELEGRAM_PLATFORM_ADAPTER

    module = _load_telegram_module("astrbot.core.platform.sources.telegram.tg_adapter")
    _TELEGRAM_PLATFORM_ADAPTER = module.TelegramPlatformAdapter
    return _TELEGRAM_PLATFORM_ADAPTER


def _load_telegram_platform_event():
    global _TELEGRAM_PLATFORM_EVENT
    if _TELEGRAM_PLATFORM_EVENT is not None:
        return _TELEGRAM_PLATFORM_EVENT

    module = _load_telegram_module("astrbot.core.platform.sources.telegram.tg_event")
    _TELEGRAM_PLATFORM_EVENT = module.TelegramPlatformEvent
    return _TELEGRAM_PLATFORM_EVENT


def _build_context() -> MagicMock:
    context = MagicMock()
    context.bot.username = "test_bot"
    context.bot.id = 12345678
    return context


def _build_real_reply_update(
    text: str,
    *,
    reply_user_id: int = 12345678,
    reply_username: str = "test_bot",
) -> Update:
    chat = Chat(id=-10001, type="group", title="Test group")
    replied_message = Message(
        message_id=22,
        date=datetime.now(UTC),
        chat=chat,
        from_user=User(
            id=reply_user_id,
            first_name="Reply sender",
            is_bot=reply_user_id == 12345678,
            username=reply_username,
        ),
        text="earlier reply",
    )
    message = Message(
        message_id=23,
        date=datetime.now(UTC),
        chat=chat,
        from_user=User(
            id=987654321,
            first_name="Test user",
            is_bot=False,
            username="test_user",
        ),
        reply_to_message=replied_message,
        text=text,
    )
    return Update(update_id=1, message=message)


def _build_real_topic_update(
    *,
    chat_type: str,
    chat_id: int,
    message_thread_id: int,
    is_forum: bool | None = None,
    text: str = "topic message",
) -> Update:
    chat = Chat(id=chat_id, type=chat_type, is_forum=is_forum)
    message = Message(
        message_id=message_thread_id,
        date=datetime.now(UTC),
        chat=chat,
        from_user=User(42, "Alice", False),
        text=text,
        message_thread_id=message_thread_id,
        is_topic_message=True,
    )
    return Update(update_id=message_thread_id, message=message)


def _bind_runtime_registries(adapter) -> tuple[HandlerRegistry, PluginRegistry]:
    plugins = PluginRegistry()
    handlers = HandlerRegistry(plugins)
    adapter.bind_runtime_registries(handlers, plugins)
    return handlers, plugins


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("global_proxy", "no_proxy", "expected_proxy"),
    [
        ("http://127.0.0.1:7890", [], "http://127.0.0.1:7890"),
        ("", [], None),
        ("http://127.0.0.1:7890", ["api.telegram.org"], None),
    ],
)
async def test_telegram_request_clients_use_explicit_proxy_route(
    monkeypatch: pytest.MonkeyPatch,
    global_proxy: str,
    no_proxy: list[str],
    expected_proxy: str | None,
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    module_globals = TelegramPlatformAdapter.__init__.__globals__
    builder = MagicMock()
    builder.token.return_value = builder
    builder.base_url.return_value = builder
    builder.base_file_url.return_value = builder
    builder.build.return_value = MockTelegramBuilder.create_application()
    monkeypatch.setenv("HTTP_PROXY", "http://environment.example:8080")
    set_global_network_config(http_proxy=global_proxy, no_proxy=no_proxy)

    with patch.dict(
        module_globals,
        {
            "ApplicationBuilder": MagicMock(return_value=builder),
            "AsyncIOScheduler": MagicMock(
                return_value=MockTelegramBuilder.create_scheduler()
            ),
            "HTTPXRequest": HTTPXRequest,
        },
    ):
        TelegramPlatformAdapter(
            make_platform_config("telegram"),
            {},
            asyncio.Queue(),
        )

    bot_request = builder.request.call_args.args[0]
    updates_request = builder.get_updates_request.call_args.args[0]
    assert bot_request is not updates_request

    for request in (bot_request, updates_request):
        try:
            assert isinstance(request, HTTPXRequest)
            assert request._client_kwargs["proxy"] == expected_proxy
            assert request._client_kwargs["trust_env"] is False
            ssl_context = request._client_kwargs["verify"]
            assert isinstance(ssl_context, ssl.SSLContext)
            assert ssl_context.check_hostname is True
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        finally:
            await request._client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("no_proxy", "api_uses_proxy", "file_uses_proxy"),
    [
        (["files.telegram.example"], True, False),
        (["api.telegram.example"], False, True),
    ],
)
async def test_telegram_request_client_routes_distinct_file_host(
    no_proxy: list[str],
    api_uses_proxy: bool,
    file_uses_proxy: bool,
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    module_globals = TelegramPlatformAdapter.__init__.__globals__
    builder = MagicMock()
    builder.token.return_value = builder
    builder.base_url.return_value = builder
    builder.base_file_url.return_value = builder
    builder.build.return_value = MockTelegramBuilder.create_application()
    set_global_network_config(
        http_proxy="http://127.0.0.1:7890",
        no_proxy=no_proxy,
    )

    with patch.dict(
        module_globals,
        {
            "ApplicationBuilder": MagicMock(return_value=builder),
            "AsyncIOScheduler": MagicMock(
                return_value=MockTelegramBuilder.create_scheduler()
            ),
            "HTTPXRequest": HTTPXRequest,
        },
    ):
        TelegramPlatformAdapter(
            make_platform_config(
                "telegram",
                telegram_api_base_url="https://api.telegram.example/bot",
                telegram_file_base_url="https://files.telegram.example/file/bot",
            ),
            {},
            asyncio.Queue(),
        )

    bot_request = builder.request.call_args.args[0]
    updates_request = builder.get_updates_request.call_args.args[0]
    try:
        api_transport = bot_request._client._transport_for_url(
            httpx.URL("https://api.telegram.example/botTEST/getMe")
        )
        file_transport = bot_request._client._transport_for_url(
            httpx.URL("https://files.telegram.example/file/botTEST/photo.jpg")
        )
        updates_transport = updates_request._client._transport_for_url(
            httpx.URL("https://api.telegram.example/botTEST/getUpdates")
        )

        assert (getattr(api_transport._pool, "_proxy_url", None) is not None) is (
            api_uses_proxy
        )
        assert (getattr(file_transport._pool, "_proxy_url", None) is not None) is (
            file_uses_proxy
        )
        assert (getattr(updates_transport._pool, "_proxy_url", None) is not None) is (
            api_uses_proxy
        )
    finally:
        await bot_request._client.aclose()
        await updates_request._client.aclose()


@pytest.mark.asyncio
async def test_telegram_partial_quote_uses_exact_quote_text():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    reply_update = create_mock_update(
        message_text="😀 prefix target suffix",
        message_id=42,
        user_id=1001,
        username="original_sender",
    )
    update = create_mock_update(
        message_text="What does this mean?",
        reply_to_message=reply_update.message,
        quote=MagicMock(text="target", position=10),
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    reply = result.message[0]
    assert isinstance(reply, Comp.Reply)
    assert reply.id == "42"
    assert reply.message_str == "target"
    assert reply.text == "target"
    assert reply.chain is not None
    assert len(reply.chain) == 1
    assert isinstance(reply.chain[0], Comp.Plain)
    assert reply.chain[0].text == "target"


@pytest.mark.asyncio
@pytest.mark.parametrize("quote_text", [None, ""])
async def test_telegram_reply_without_quote_text_uses_full_message(quote_text):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    reply_update = create_mock_update(
        message_text="Use the complete replied message",
        message_id=43,
        user_id=1002,
        username="original_sender",
    )
    update = create_mock_update(
        message_text="Follow-up question",
        reply_to_message=reply_update.message,
        quote=MagicMock(text=quote_text) if quote_text is not None else None,
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    reply = result.message[0]
    assert isinstance(reply, Comp.Reply)
    assert reply.message_str == "Use the complete replied message"
    assert reply.text == "Use the complete replied message"
    assert reply.chain is not None
    assert len(reply.chain) == 1
    assert isinstance(reply.chain[0], Comp.Plain)
    assert reply.chain[0].text == "Use the complete replied message"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_caption", [False, True], ids=["text", "caption"])
async def test_telegram_hidden_links_survive_conversion_and_reply(in_caption):
    """Preserve linked text and URLs in messages and full replies."""
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    text = "😀 查看文档 和 示例"
    entities = [
        MessageEntity("bold", 3, 4),
        MessageEntity("text_link", 3, 4, url="https://example.com/docs"),
        MessageEntity("text_link", 10, 2, url="https://example.com/demo"),
    ]
    content = {"text": text, "entities": entities}
    if in_caption:
        content = {
            "caption": text,
            "caption_entities": entities,
            "photo": [PhotoSize("file", "unique", 1, 1)],
        }
    original = Message(
        message_id=41,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(1001, "original_sender", False),
        **content,
    )
    expected = (
        "😀 查看文档 (https://example.com/docs) 和 示例 (https://example.com/demo)"
    )

    result = await adapter.convert_message(
        Update(1, message=original), _build_context()
    )

    assert result is not None
    assert result.message_str == expected
    assert [part.text for part in result.message if isinstance(part, Comp.Plain)] == [
        expected
    ]

    reply = Message(
        message_id=42,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(1002, "replier", False),
        text="Which link?",
        reply_to_message=original,
    )
    result = await adapter.convert_message(Update(2, message=reply), _build_context())

    assert result is not None
    reply_component = result.message[0]
    assert isinstance(reply_component, Comp.Reply)
    assert reply_component.message_str == reply_component.text == expected
    assert [
        part.text for part in reply_component.chain if isinstance(part, Comp.Plain)
    ] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [5, 0], ids=["matched", "stale"])
async def test_telegram_partial_quote_preserves_only_overlapping_links(position):
    """Recover a quoted link without including links outside the selected text."""
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    original = Message(
        message_id=43,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(1001, "original_sender", False),
        text="😀 查看文档 和 示例",
        entities=[
            MessageEntity("text_link", 3, 4, url="https://example.com/docs"),
            MessageEntity("text_link", 10, 2, url="https://example.com/demo"),
        ],
    )
    reply = Message(
        message_id=44,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(1002, "replier", False),
        text="Which?",
        reply_to_message=original,
        quote=TextQuote(text="文档", position=position),
    )

    result = await adapter.convert_message(Update(1, message=reply), _build_context())

    assert result is not None
    expected = "文档 (https://example.com/docs)" if position == 5 else "文档"
    reply_component = result.message[0]
    assert isinstance(reply_component, Comp.Reply)
    assert reply_component.message_str == reply_component.text == expected
    assert reply_component.chain == [Comp.Plain(expected)]


@pytest.mark.asyncio
async def test_telegram_hidden_links_and_mentions_use_original_offsets():
    """Keep link positions intact when self mentions are removed."""
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    text = "😀 @test_bot 文档 @test_bot https://example.com"
    message = Message(
        message_id=45,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(42, "Alice", False),
        text=text,
        entities=[
            MessageEntity("mention", 3, 9),
            MessageEntity("text_link", 13, 2, url="https://example.com/docs"),
            MessageEntity("mention", 16, 9),
            MessageEntity("url", 26, 19),
        ],
    )
    context = _build_context()

    result = await adapter.convert_message(Update(1, message=message), context)

    assert result is not None
    assert result.message_str == (
        "😀  文档 (https://example.com/docs)  https://example.com"
    )
    assert [
        part.target for part in result.message if isinstance(part, Comp.Mention)
    ] == [str(context.bot.id), str(context.bot.id)]


def test_telegram_parse_keeps_link_ending_inside_removed_mention():
    """A link ending inside a removed self mention still keeps its URL."""
    adapter = _load_telegram_adapter()
    text = "hi @test_bot there"
    entities = [
        MessageEntity("mention", 3, 9),
        MessageEntity("text_link", 5, 4, url="https://example.com/x"),
    ]

    normalized, components = adapter._parse_text_entities(
        text, entities, "test_bot", 42, strip_self_mention=True
    )

    assert "https://example.com/x" in normalized
    assert "@test_bot" not in normalized
    assert [part.target for part in components if isinstance(part, Comp.Mention)] == [
        "42"
    ]
    assert (
        "".join(part.text for part in components if isinstance(part, Comp.Plain))
        == "hi  (https://example.com/x) there"
    )


@pytest.mark.asyncio
async def test_telegram_document_caption_populates_message_text_and_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    document = create_mock_file("https://api.telegram.org/file/test/report.md")
    document.file_name = "report.md"
    mention = MagicMock(type="mention", offset=0, length=6)
    update = create_mock_update(
        message_text=None,
        document=document,
        caption="@alice 请总结这份文档",
        caption_entities=[mention],
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.message_str == "@alice 请总结这份文档"
    assert any(isinstance(component, Comp.File) for component in result.message)
    file_component = next(
        component for component in result.message if isinstance(component, Comp.File)
    )
    assert file_component.url == ""
    document.get_file.assert_not_awaited()
    assert await file_component.get_file(allow_return_url=True) == (
        "https://api.telegram.org/file/test/report.md"
    )
    document.get_file.assert_awaited_once()
    assert result.message[1:] == [
        Comp.Mention(target="alice", name="alice"),
        Comp.Plain(" 请总结这份文档"),
    ]


@pytest.mark.asyncio
async def test_telegram_video_caption_populates_message_text_and_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    video = create_mock_file("https://api.telegram.org/file/test/lesson.mp4")
    video.file_name = "lesson.mp4"
    update = create_mock_update(
        message_text=None,
        video=video,
        caption="这段视频讲了什么",
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.message_str == "这段视频讲了什么"
    assert any(isinstance(component, Comp.Video) for component in result.message)
    video_component = next(
        component for component in result.message if isinstance(component, Comp.Video)
    )
    assert video_component.file == ""
    video.get_file.assert_not_awaited()
    assert any(
        isinstance(component, Comp.Plain) and component.text == "这段视频讲了什么"
        for component in result.message
    )


@pytest.mark.asyncio
async def test_telegram_voice_message_creates_record_component(tmp_path):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    voice = create_mock_file("https://api.telegram.org/file/test/voice.oga")
    update = create_mock_update(
        message_text=None,
        voice=voice,
    )
    wav_path = tmp_path / "voice.oga.wav"
    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 1
    assert isinstance(result.message[0], Comp.Record)
    assert result.message[0].file == ""
    assert result.message[0].url == ""
    voice.get_file.assert_not_awaited()

    media_resolver = MagicMock()
    media_resolver.to_path = AsyncMock(return_value=str(wav_path))
    with patch(
        "astrbot.core.message.components.MediaResolver",
        MagicMock(return_value=media_resolver),
    ):
        resolved_path = await result.message[0].convert_to_file_path()

    assert resolved_path == str(wav_path)
    voice.get_file.assert_awaited_once()
    media_resolver.to_path.assert_awaited_once_with(target_format="wav")
    assert result.message[0].url == "https://api.telegram.org/file/test/voice.oga"


@pytest.mark.asyncio
async def test_telegram_voice_caption_and_metadata_are_preserved():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    voice = Voice(
        file_id="voice-id",
        file_unique_id="voice-unique",
        duration=7,
        mime_type="audio/ogg",
        file_size=1234,
    )
    update = create_mock_update(message_text=None, voice=voice, caption="listen")

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    record = result.message[0]
    assert isinstance(record, Comp.Record)
    assert record.metadata == {
        "file_id": "voice-id",
        "file_unique_id": "voice-unique",
        "mime_type": "audio/ogg",
        "duration": 7,
        "file_size": 1234,
    }
    assert result.message_str == "listen"
    assert isinstance(result.message[1], Comp.Plain)


@pytest.mark.asyncio
async def test_telegram_animation_is_distinct_and_lazy():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    animation = Animation(
        file_id="animation-id",
        file_unique_id="animation-unique",
        width=320,
        height=240,
        duration=3,
        file_name="clip.gif",
        mime_type="image/gif",
        file_size=88,
    )
    update = create_mock_update(message_text=None, animation=animation, caption="clip")

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    image = result.message[0]
    assert isinstance(image, Comp.Image)
    assert image.sub_type == "animation"
    assert image.metadata["file_id"] == "animation-id"
    assert image.metadata["file_name"] == "clip.gif"
    assert image.file == ""


@pytest.mark.asyncio
async def test_telegram_text_mention_preserves_numeric_identity():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    text = "😀 Alice"
    entity = MessageEntity(
        type="text_mention",
        offset=3,
        length=5,
        user=User(2468, "Alice", False),
    )
    update = create_mock_update(message_text=text, entities=[entity])

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    mention = next(part for part in result.message if isinstance(part, Comp.Mention))
    assert mention.target == "2468"
    assert mention.name == "Alice"
    assert result.message_str == text


@pytest.mark.asyncio
async def test_telegram_audio_caption_populates_message_text_and_plain(tmp_path):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    audio = create_mock_file("https://api.telegram.org/file/test/song.mp3")
    update = create_mock_update(
        message_text=None,
        audio=audio,
        caption="这首歌是什么",
    )
    wav_path = tmp_path / "song.mp3.wav"
    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.message_str == "这首歌是什么"
    assert len(result.message) == 2
    assert isinstance(result.message[0], Comp.Record)
    assert result.message[0].file == ""
    assert result.message[0].url == ""
    audio.get_file.assert_not_awaited()
    assert isinstance(result.message[1], Comp.Plain)
    assert result.message[1].text == "这首歌是什么"

    media_resolver = MagicMock()
    media_resolver.to_path = AsyncMock(return_value=str(wav_path))
    with patch(
        "astrbot.core.message.components.MediaResolver",
        MagicMock(return_value=media_resolver),
    ):
        resolved_path = await result.message[0].convert_to_file_path()

    assert resolved_path == str(wav_path)
    audio.get_file.assert_awaited_once()
    media_resolver.to_path.assert_awaited_once_with(target_format="wav")
    assert result.message[0].url == "https://api.telegram.org/file/test/song.mp3"


@pytest.mark.asyncio
async def test_telegram_topic_group_message_uses_thread_scoped_session():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update(
        chat_type="supergroup",
        chat_id=-1001234567890,
        message_thread_id=42,
        is_topic_message=True,
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group_id == "-1001234567890#42"
    assert result.session_id == "-1001234567890#42"
    assert result.message_str == "Hello World"


@pytest.mark.asyncio
async def test_telegram_real_private_topics_use_distinct_route_identities():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    context = _build_context()

    first = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=41),
        context,
    )
    second = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=42),
        context,
    )
    ordinary = await adapter.convert_message(
        create_mock_update(chat_type="private", chat_id=99),
        context,
    )

    assert first is not None and second is not None and ordinary is not None
    assert first.session_id == "99#41"
    assert second.session_id == "99#42"
    assert ordinary.session_id == "99"

    first_event = adapter.create_event(first)
    second_event = adapter.create_event(second)
    assert first_event.unified_msg_origin != second_event.unified_msg_origin
    assert first_event.route_identity.target_id == "99#41"
    assert second_event.route_identity.target_id == "99#42"


@pytest.mark.asyncio
async def test_telegram_real_topic_routes_keep_general_and_group_semantics():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    context = _build_context()

    private_general = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=1),
        context,
    )
    group_general = await adapter.convert_message(
        _build_real_topic_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=1,
            is_forum=True,
        ),
        context,
    )
    group_topic = await adapter.convert_message(
        _build_real_topic_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=42,
            is_forum=True,
        ),
        context,
    )

    assert private_general is not None
    assert private_general.session_id == "99#1"
    client = MockTelegramBuilder.create_bot()
    TelegramPlatformEvent = _load_telegram_platform_event()
    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Plain("general")]),
        private_general.session_id,
    )
    assert client.send_message.await_args.kwargs == {
        "text": "general",
        "parse_mode": "MarkdownV2",
        "chat_id": "99",
    }
    assert group_general is not None
    assert group_general.group_id == "-100123"
    assert group_topic is not None
    assert group_topic.group_id == "-100123#42"


@pytest.mark.asyncio
async def test_telegram_topic_standard_and_proactive_sends_restore_thread():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    client = MockTelegramBuilder.create_bot()
    adapter.client = client
    context = _build_context()
    message = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=42),
        context,
    )
    assert message is not None

    event = adapter.create_event(message)
    event.session_id = "99"
    await event.send(MessageChain([Comp.Plain("reply")]))
    client.send_message.assert_awaited_once_with(
        text="reply",
        parse_mode="MarkdownV2",
        chat_id="99",
        message_thread_id="42",
    )

    client.reset_mock()
    result = await adapter.send_by_session(
        MessageSession(
            platform_name="test_telegram",
            message_type=MessageType.FRIEND_MESSAGE,
            session_id="99#42",
        ),
        MessageChain([Comp.Plain("proactive")]),
    )
    assert result is not None and result.success
    assert result.target == "99#42"
    client.send_message.assert_awaited_once_with(
        text="proactive",
        parse_mode="MarkdownV2",
        chat_id="99",
        message_thread_id="42",
    )


@pytest.mark.asyncio
async def test_telegram_proactive_send_records_instance_platform_metric():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client = MockTelegramBuilder.create_bot()
    metrics = SimpleNamespace(record_platform_event=AsyncMock())
    adapter.bind_metrics(metrics)

    result = await adapter.send_by_session(
        MessageSession(
            platform_name="test_telegram",
            message_type=MessageType.FRIEND_MESSAGE,
            session_id="99",
        ),
        MessageChain([Comp.Plain("proactive")]),
    )

    assert result is not None
    assert result.success
    assert result.platform_id == "test_telegram"
    assert result.target == "99"
    pending = set(adapter._background_tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending), timeout=2)
    metrics.record_platform_event.assert_awaited_once_with(
        platform_id="test_telegram",
        platform_type="telegram",
    )


@pytest.mark.asyncio
async def test_telegram_private_topic_typing_uses_route_identity():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    client = MockTelegramBuilder.create_bot()
    adapter.client = client
    message = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=42),
        _build_context(),
    )
    assert message is not None

    event = adapter.create_event(message)
    event.session_id = "99"
    await event.send_typing()

    client.send_chat_action.assert_awaited_once_with(
        chat_id="99",
        action="typing",
        message_thread_id="42",
    )


@pytest.mark.asyncio
async def test_telegram_private_topic_streaming_routes_draft_and_final_message():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    client = MockTelegramBuilder.create_bot()
    adapter.client = client
    message = await adapter.convert_message(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=42),
        _build_context(),
    )
    assert message is not None

    async def generator():
        yield MessageChain([Comp.Plain("streamed")])

    event = adapter.create_event(message)
    event.session_id = "99"
    result = await event.send_streaming(generator())

    assert result is not None and result.success
    assert result.target == "99#42"
    assert client.send_message_draft.await_count == 1
    draft_call = client.send_message_draft.await_args.kwargs
    assert draft_call["chat_id"] == 99
    assert draft_call["message_thread_id"] == 42
    client.send_message.assert_awaited_once_with(
        text="streamed",
        parse_mode="MarkdownV2",
        chat_id="99",
        message_thread_id="42",
    )


@pytest.mark.asyncio
async def test_telegram_group_topic_streaming_keeps_thread():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    adapter.client = client
    message = await adapter.convert_message(
        _build_real_topic_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=42,
            is_forum=True,
        ),
        _build_context(),
    )
    assert message is not None

    async def generator():
        yield MessageChain([Comp.Plain("streamed")])

    event = adapter.create_event(message)
    await event.send_streaming(generator())

    client.send_chat_action.assert_awaited_once_with(
        chat_id="-100123",
        action="typing",
        message_thread_id="42",
    )
    assert client.send_message.await_args.kwargs["chat_id"] == "-100123"
    assert client.send_message.await_args.kwargs["message_thread_id"] == "42"


@pytest.mark.asyncio
async def test_telegram_private_topic_start_reply_restores_thread():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram", start_message="hello start"),
        {},
        asyncio.Queue(),
    )
    context = _build_context()
    context.bot.send_message = AsyncMock()

    await adapter.start(
        _build_real_topic_update(chat_type="private", chat_id=99, message_thread_id=42),
        context,
    )

    context.bot.send_message.assert_awaited_once_with(
        chat_id=99,
        text="hello start",
        message_thread_id="42",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["summarize this", "/help"])
async def test_telegram_group_reply_to_bot_preserves_text_and_identity(text):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    context = _build_context()
    update = _build_real_reply_update(text)

    result = await adapter.convert_message(update, context)

    assert result is not None
    assert result.self_id == str(context.bot.id)
    assert result.message_str == text
    assert isinstance(result.message[0], Comp.Reply)
    assert result.message[0].sender_id == str(context.bot.id)
    assert any(
        isinstance(component, Comp.Plain) and component.text == text
        for component in result.message
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply_user_id", "reply_to_bot", "group", "expected_wake"),
    [
        (12345678, True, "off", True),
        (12345678, False, "off", False),
        (20000000, True, "off", False),
        (12345678, True, "prefix", True),
        (12345678, False, "prefix", False),
    ],
)
async def test_telegram_group_reply_wake_modes(
    reply_user_id,
    reply_to_bot,
    group,
    expected_wake,
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    result = await adapter.convert_message(
        _build_real_reply_update(
            "summarize this",
            reply_user_id=reply_user_id,
            reply_username="test_bot" if reply_user_id == 12345678 else "other_user",
        ),
        _build_context(),
    )

    assert result is not None
    route = route_turn(
        TurnRouteInput(
            message_str=result.message_str,
            messages=tuple(result.message),
            is_private=False,
            command_prefixes=("/",),
            llm_access=LlmAccess(group=group, reply_to_bot=reply_to_bot),
            catalog=CommandCatalog(),
            self_id=result.self_id,
        )
    )
    assert route.should_run_llm is expected_wake
    assert ("reply_to_bot" in route.wake_reasons) is expected_wake


@pytest.mark.asyncio
async def test_telegram_convert_message_with_get_reply_false_skips_reply_chain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    reply_to_message = create_mock_update(
        message_text="quoted",
        chat_type="group",
        chat_id=-10001,
        user_id=200,
        username="quoted_user",
        message_id=22,
    ).message
    update = create_mock_update(
        message_text="current",
        chat_type="group",
        chat_id=-10001,
        reply_to_message=reply_to_message,
    )

    result = await adapter.convert_message(update, _build_context(), get_reply=False)

    assert result is not None
    assert not any(isinstance(component, Comp.Reply) for component in result.message)
    assert result.message_str == "current"


@pytest.mark.asyncio
async def test_telegram_group_command_strips_only_current_bot_mention():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.client.username = "test_bot"
    context = _build_context()
    context.bot.username = "test_bot"
    mention = MagicMock(type="mention", offset=4, length=9)
    update = create_mock_update(
        message_text="/ask@test_bot hi",
        chat_type="group",
        chat_id=-10001,
        entities=[mention],
    )

    result = await adapter.convert_message(update, context)

    assert result is not None
    assert result.message_str == "/ask hi"
    assert result.message == [
        Comp.Plain("/ask"),
        Comp.Mention(target=str(context.bot.id), name="test_bot"),
        Comp.Plain(" hi"),
    ]

    async def ask_handler(self, event) -> None:
        return None

    metadata = StarHandlerMetadata(
        EventType.AdapterMessageEvent,
        "plugin.ask",
        "ask",
        "plugin.ask",
        ask_handler,
        [],
    )
    command_filter = CommandFilter("ask")
    command_filter.init_handler_md(metadata)
    route = route_turn(
        TurnRouteInput(
            message_str=result.message_str,
            messages=tuple(result.message),
            is_private=False,
            command_prefixes=("/",),
            llm_access=LlmAccess(group="off"),
            catalog=CommandCatalog(
                [
                    CommandCatalogRegistration(
                        metadata.handler_full_name,
                        metadata,
                        command_filter.schema,
                        (("ask",),),
                        command_filter,
                    )
                ]
            ),
            self_id=result.self_id,
        )
    )
    assert route.should_run_command is True


@pytest.mark.asyncio
async def test_telegram_group_command_keeps_other_bot_mentions():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.client.username = "test_bot"
    context = _build_context()
    context.bot.username = "test_bot"
    mention = MagicMock(type="mention", offset=5, length=10)
    update = create_mock_update(
        message_text="ping @other_bot",
        chat_type="group",
        chat_id=-10001,
        entities=[mention],
    )

    result = await adapter.convert_message(update, context)

    assert result is not None
    assert result.message_str == "ping @other_bot"
    assert result.message == [
        Comp.Plain("ping "),
        Comp.Mention(target="other_bot", name="other_bot"),
    ]


@pytest.mark.asyncio
async def test_telegram_topic_reply_to_thread_marker_does_not_create_reply_component():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    thread_marker = create_mock_update(
        message_text="topic marker",
        chat_type="supergroup",
        chat_id=-10001,
        message_id=42,
    ).message
    update = create_mock_update(
        message_text="topic reply",
        chat_type="supergroup",
        chat_id=-10001,
        message_thread_id=42,
        is_topic_message=True,
        reply_to_message=thread_marker,
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group_id == "-10001#42"
    assert not any(isinstance(component, Comp.Reply) for component in result.message)
    assert any(
        isinstance(component, Comp.Plain) and component.text == "topic reply"
        for component in result.message
    )


@pytest.mark.asyncio
async def test_telegram_document_with_missing_file_path_does_not_append_caption_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    document = create_mock_file(None)
    document.file_name = "report.md"
    update = create_mock_update(
        message_text=None,
        document=document,
        caption="ignored caption",
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 2
    assert isinstance(result.message[0], Comp.File)
    assert isinstance(result.message[1], Comp.Plain)
    assert result.message_str == "ignored caption"
    assert await result.message[0].get_file(allow_return_url=True) == ""


@pytest.mark.asyncio
async def test_telegram_video_with_missing_file_path_does_not_append_caption_plain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    video = create_mock_file(None)
    video.file_name = "lesson.mp4"
    update = create_mock_update(
        message_text=None,
        video=video,
        caption="ignored caption",
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 2
    assert isinstance(result.message[0], Comp.Video)
    assert isinstance(result.message[1], Comp.Plain)
    assert result.message_str == "ignored caption"
    with pytest.raises(Exception, match="not a valid file"):
        await result.message[0].convert_to_file_path()


@pytest.mark.asyncio
async def test_telegram_sticker_with_emoji_adds_image_and_plain_text():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    sticker = create_mock_file("https://api.telegram.org/file/test/sticker.webp")
    sticker.emoji = "🙂"
    update = create_mock_update(
        message_text=None,
        sticker=sticker,
    )

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert isinstance(result.message[0], Comp.Image)
    assert result.message[0].file == ""
    assert result.message[0].url == ""
    sticker.get_file.assert_not_awaited()
    assert result.message_str == "Sticker: 🙂"
    assert any(
        isinstance(component, Comp.Plain) and component.text == "Sticker: 🙂"
        for component in result.message
    )


_STICKER_URL = "https://api.telegram.org/file/test/sticker_1.webp"
_ANIMATED_URL = "https://api.telegram.org/file/test/sticker_1.tgs"
_VIDEO_URL = "https://api.telegram.org/file/test/sticker_1.webm"
_THUMBNAIL_URL = "https://api.telegram.org/file/test/thumb_1.webp"


def _make_sticker(
    file_path: str,
    *,
    is_animated: bool = False,
    is_video: bool = False,
    thumbnail_path: str | None = None,
):
    sticker = create_mock_file(file_path)
    sticker.emoji = "🙄"
    sticker.is_animated = is_animated
    sticker.is_video = is_video
    sticker.thumbnail = (
        create_mock_file(thumbnail_path) if thumbnail_path is not None else None
    )
    return sticker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_path", "flags", "expected_url"),
    [
        (_STICKER_URL, {}, _STICKER_URL),
        (_ANIMATED_URL, {"is_animated": True}, _THUMBNAIL_URL),
        (_VIDEO_URL, {"is_video": True}, _THUMBNAIL_URL),
    ],
    ids=["static", "animated", "video"],
)
async def test_telegram_sticker_uses_thumbnail_only_when_animated(
    file_path, flags, expected_url
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    sticker = _make_sticker(file_path, thumbnail_path=_THUMBNAIL_URL, **flags)
    update = create_mock_update(message_text=None, sticker=sticker)

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    images = [c for c in result.message if isinstance(c, Comp.Image)]
    assert len(images) == 1
    assert images[0].file == ""
    assert images[0].url == ""
    assert result.message_str == "Sticker: 🙄"


@pytest.mark.asyncio
async def test_telegram_animated_sticker_without_thumbnail_skips_image():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    sticker = _make_sticker(_ANIMATED_URL, is_animated=True, thumbnail_path=None)
    update = create_mock_update(message_text=None, sticker=sticker)

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert not any(isinstance(c, Comp.Image) for c in result.message)
    assert result.message_str == "Sticker: 🙄"


@pytest.mark.asyncio
async def test_telegram_video_note_becomes_video_component():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    video_note = create_mock_file("https://api.telegram.org/file/test/note.mp4")
    update = create_mock_update(message_text=None, video_note=video_note)

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert len(result.message) == 1
    assert isinstance(result.message[0], Comp.Video)
    assert result.message[0].file == ""
    assert result.message[0].url == ""
    video_note.get_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_start_command_sends_welcome_and_returns_none():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram", start_message="hello start"),
        {},
        asyncio.Queue(),
    )
    context = _build_context()
    context.bot.send_message = AsyncMock()
    update = create_mock_update(message_text="/start")

    result = await adapter.convert_message(update, context)

    assert result is None
    context.bot.send_message.assert_awaited_once_with(
        chat_id=update.effective_chat.id,
        text="hello start",
    )


@pytest.mark.asyncio
async def test_telegram_convert_message_returns_none_without_sender():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update()
    update.message.from_user = None

    result = await adapter.convert_message(update, _build_context())

    assert result is None


@pytest.mark.asyncio
async def test_telegram_register_commands_updates_commands_only_when_snapshot_changes():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.client.delete_my_commands = AsyncMock()
    adapter.client.set_my_commands = AsyncMock()
    command = SimpleNamespace(command="ask", description="Ask something")
    adapter.collect_commands = MagicMock(return_value=[command])

    await adapter.register_commands()
    await adapter.register_commands()

    adapter.client.delete_my_commands.assert_not_called()
    adapter.client.set_my_commands.assert_awaited_once_with([command])
    assert adapter._last_command_snapshot == (("ask", "Ask something"),)


@pytest.mark.asyncio
async def test_telegram_register_commands_clears_stale_menu_when_no_commands():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.client.delete_my_commands = AsyncMock()
    adapter.client.set_my_commands = AsyncMock()
    adapter.collect_commands = MagicMock(return_value=[])

    await adapter.register_commands()
    await adapter.register_commands()

    adapter.client.delete_my_commands.assert_awaited_once()
    adapter.client.set_my_commands.assert_not_awaited()
    assert adapter._last_command_snapshot == ()


@pytest.mark.asyncio
async def test_telegram_register_commands_retries_after_rejected_write():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    command = SimpleNamespace(command="ask", description="Ask something")
    adapter.collect_commands = MagicMock(return_value=[command])
    adapter.client.set_my_commands = AsyncMock(side_effect=RuntimeError("rejected"))

    await adapter.register_commands()

    assert adapter._last_command_snapshot is None
    adapter.client.set_my_commands.side_effect = None
    await adapter.register_commands()

    adapter.client.delete_my_commands.assert_not_called()
    assert adapter.client.set_my_commands.await_count == 2
    assert adapter._last_command_snapshot == (("ask", "Ask something"),)


@pytest.mark.asyncio
async def test_telegram_register_commands_retries_after_timeout():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    command = SimpleNamespace(command="ask", description="Ask something")
    adapter.collect_commands = MagicMock(return_value=[command])
    adapter.client.set_my_commands = AsyncMock(side_effect=TimedOut())

    await adapter.register_commands()

    assert adapter._last_command_snapshot is None
    adapter.client.set_my_commands.side_effect = None
    await adapter.register_commands()

    assert adapter.client.set_my_commands.await_count == 2
    assert adapter._last_command_snapshot == (("ask", "Ask something"),)


@pytest.mark.asyncio
async def test_telegram_periodic_command_refresh_reconciles_unchanged_snapshot():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    command = SimpleNamespace(command="ask", description="Ask something")
    adapter.collect_commands = MagicMock(return_value=[command])
    adapter.client.set_my_commands = AsyncMock()

    await adapter.register_commands()
    await adapter.register_commands(reconcile=True)

    adapter.client.delete_my_commands.assert_not_called()
    assert adapter.client.set_my_commands.await_count == 2


def test_telegram_command_scheduler_requests_reconciliation():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.scheduler.running = False

    adapter._start_command_scheduler()

    assert adapter.scheduler.add_job.call_args.kwargs["kwargs"] == {"reconcile": True}


@pytest.mark.asyncio
async def test_telegram_native_command_refresh_requires_started_application():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.register_commands = AsyncMock()

    await adapter.refresh_registered_commands()
    adapter.register_commands.assert_not_awaited()

    adapter._application_started = True
    await adapter.refresh_registered_commands()
    adapter.register_commands.assert_awaited_once()


def test_telegram_collect_commands_filters_duplicates_invalid_and_inactive_handlers():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    handlers, plugins = _bind_runtime_registries(adapter)
    for metadata in (
        StarMetadata(
            name="Alpha",
            module_path="plugin.alpha",
            activated=True,
        ),
        StarMetadata(
            name="Beta",
            module_path="plugin.beta",
            activated=True,
        ),
        StarMetadata(
            name="Off",
            module_path="plugin.off",
            activated=False,
        ),
    ):
        plugins.publish(metadata)

    async def handler_alpha(event):
        return None

    async def handler_beta(event):
        return None

    async def handler_invalid(event):
        return None

    async def handler_off(event):
        return None

    handlers.append(
        StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="plugin.alpha_handler_alpha",
            handler_name="handler_alpha",
            handler_module_path="plugin.alpha",
            handler=handler_alpha,
            event_filters=[
                CommandFilter("ask", alias={"ask_alias"}),
                CommandFilter("child", parent_command_names=["root"]),
            ],
            desc="Primary ask command",
            enabled=True,
        )
    )
    handlers.append(
        StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="plugin.beta_handler_beta",
            handler_name="handler_beta",
            handler_module_path="plugin.beta",
            handler=handler_beta,
            event_filters=[
                CommandFilter("ask"),
                CommandGroupFilter("tools", alias={"toolbox"}),
            ],
            desc="Duplicate ask command should lose",
            enabled=True,
        )
    )
    handlers.append(
        StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="plugin.beta_handler_invalid",
            handler_name="handler_invalid",
            handler_module_path="plugin.beta",
            handler=handler_invalid,
            event_filters=[CommandFilter("Bad-Name")],
            desc="Should be filtered out",
            enabled=True,
        )
    )
    handlers.append(
        StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="plugin.off_handler_off",
            handler_name="handler_off",
            handler_module_path="plugin.off",
            handler=handler_off,
            event_filters=[CommandFilter("hidden")],
            desc="Inactive plugin",
            enabled=True,
        )
    )

    module_globals = adapter.collect_commands.__func__.__globals__
    with patch.dict(
        module_globals,
        {
            "BotCommand": lambda command, description: SimpleNamespace(
                command=command,
                description=description,
            )
        },
    ):
        commands = adapter.collect_commands()

    assert [(cmd.command, cmd.description) for cmd in commands] == [
        ("ask", "Primary ask command"),
        ("tools", "Duplicate ask command should l..."),
        ("ask_alias", "Primary ask command"),
        ("toolbox", "Duplicate ask command should l..."),
    ]


def test_telegram_collect_commands_caps_menu_at_100_entries():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    handlers, plugins = _bind_runtime_registries(adapter)
    plugins.publish(
        StarMetadata(
            name="Many commands",
            module_path="plugin.many",
            activated=True,
        )
    )

    async def handler(event):
        return None

    for index in range(101):
        handlers.append(
            StarHandlerMetadata(
                event_type=EventType.AdapterMessageEvent,
                handler_full_name=f"plugin.many_handler_{index}",
                handler_name=f"handler_{index}",
                handler_module_path="plugin.many",
                handler=handler,
                event_filters=[CommandFilter(f"cmd_{index:03d}")],
                desc=f"Command {index}",
                enabled=True,
            )
        )

    commands = adapter.collect_commands()

    assert len(commands) == 100
    assert commands[0].command == "cmd_000"
    assert commands[-1].command == "cmd_099"


def test_telegram_collect_commands_prioritizes_primary_commands_over_aliases():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    handlers, plugins = _bind_runtime_registries(adapter)
    plugins.publish(
        StarMetadata(
            name="Many commands",
            module_path="plugin.many",
            activated=True,
        )
    )

    async def handler(event):
        return None

    for index in range(100):
        handlers.append(
            StarHandlerMetadata(
                event_type=EventType.AdapterMessageEvent,
                handler_full_name=f"plugin.many_handler_{index}",
                handler_name=f"handler_{index}",
                handler_module_path="plugin.many",
                handler=handler,
                event_filters=[CommandFilter(f"cmd_{index:03d}")],
                desc=f"Command {index}",
                enabled=True,
            )
        )
    handlers.append(
        StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="plugin.many_handler_primary",
            handler_name="handler_primary",
            handler_module_path="plugin.many",
            handler=handler,
            event_filters=[CommandFilter("aaa_primary", alias={"aaa_alias"})],
            desc="Primary command",
            enabled=True,
        )
    )

    commands = adapter.collect_commands()
    command_names = {command.command for command in commands}

    assert len(commands) == 100
    assert "aaa_primary" in command_names
    assert "aaa_alias" not in command_names


def test_telegram_extract_command_info_skips_nested_groups_and_long_descriptions():
    TelegramPlatformAdapter = _load_telegram_adapter()
    root_group = CommandGroupFilter("root")
    nested_group = CommandGroupFilter("nested", parent_group=root_group)
    handler_md = SimpleNamespace(
        desc="A very long description that should be truncated for Telegram clients",
    )

    group_result = TelegramPlatformAdapter._extract_command_info(
        nested_group,
        handler_md,
        {"start"},
    )
    command_result = TelegramPlatformAdapter._extract_command_info(
        CommandFilter("valid_name", alias={"alias_name"}),
        handler_md,
        {"start"},
    )

    assert group_result is None
    assert command_result == [
        ("valid_name", "A very long description that s..."),
        ("alias_name", "A very long description that s..."),
    ]


@pytest.mark.asyncio
async def test_telegram_message_handler_routes_media_groups_and_regular_messages():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    converted = SimpleNamespace(message_id="m1")
    adapter.handle_media_group_message = AsyncMock()
    adapter.convert_message = AsyncMock(return_value=converted)
    adapter.handle_msg = AsyncMock()
    context = _build_context()

    media_group_update = create_mock_update(media_group_id="album-1")
    await adapter.message_handler(media_group_update, context)

    regular_update = create_mock_update(media_group_id=None)
    regular_update.update_id = 2
    await adapter.message_handler(regular_update, context)

    adapter.handle_media_group_message.assert_awaited_once_with(
        media_group_update, context
    )
    adapter.convert_message.assert_awaited_once_with(regular_update, context)
    adapter.handle_msg.assert_awaited_once_with(converted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_register", "command_refresh"),
    [(False, False), (False, True), (True, False), (True, True)],
)
async def test_telegram_media_group_delivery_independent_of_menu(
    command_register: bool, command_refresh: bool
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.enable_command_register = command_register
    adapter.enable_command_refresh = command_refresh
    adapter.media_group_timeout = 0.01
    adapter.media_group_max_wait = 0.05
    adapter.scheduler = MockTelegramBuilder.create_scheduler()
    adapter.scheduler.running = False
    context = _build_context()
    update = create_mock_update(media_group_id="album-menu-independent")
    delivered = asyncio.Event()

    async def process(media_group_id: str, entry: dict) -> None:
        assert media_group_id == "album-menu-independent"
        assert entry["items"] == [(update, context)]
        delivered.set()

    adapter._process_media_group_entry = process
    adapter._start_command_scheduler()

    await adapter.handle_media_group_message(update, context)

    await asyncio.wait_for(delivered.wait(), timeout=0.5)
    assert not adapter.media_group_cache
    assert not adapter._media_group_tasks
    if command_register and command_refresh:
        adapter.scheduler.start.assert_called_once()
    else:
        adapter.scheduler.start.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_media_group_cleanup_cancels_pending_collection():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.media_group_timeout = 60.0
    adapter.media_group_max_wait = 60.0

    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-cleanup"), _build_context()
    )
    assert adapter._media_group_tasks

    await adapter._cleanup_media_groups()

    assert not adapter.media_group_cache
    assert not adapter._media_group_tasks
    assert not adapter._accept_media_groups


@pytest.mark.asyncio
async def test_telegram_media_group_max_wait_is_a_hard_deadline():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    # Debounce is much longer than max_wait so a quiet album would wait 5s.
    # The hard cap must still flush around created_at + max_wait. Do not assert a
    # tight wall-clock bound: overloaded CI can stretch a 50ms sleep past 0.3s.
    adapter.media_group_timeout = 5.0
    adapter.media_group_max_wait = 0.05
    delivered = asyncio.Event()
    processed_count = 0

    async def process(media_group_id: str, entry: dict) -> None:
        nonlocal processed_count
        assert media_group_id == "album-deadline"
        processed_count = len(entry["items"])
        delivered.set()

    adapter._process_media_group_entry = process
    context = _build_context()
    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-deadline", message_id=1), context
    )
    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-deadline", message_id=2), context
    )
    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-deadline", message_id=3), context
    )
    entry = next(iter(adapter.media_group_cache.values()))
    assert entry["deadline"] <= entry["created_at"] + adapter.media_group_max_wait

    await asyncio.wait_for(delivered.wait(), timeout=1.5)
    assert processed_count == 3
    assert not adapter.media_group_cache


@pytest.mark.asyncio
async def test_telegram_media_group_capacity_rejects_new_albums():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter._MEDIA_GROUP_MAX_ACTIVE = 1
    adapter.media_group_timeout = 60.0
    adapter.media_group_max_wait = 60.0

    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-first"), _build_context()
    )
    await adapter.handle_media_group_message(
        create_mock_update(media_group_id="album-second"), _build_context()
    )

    assert len(adapter.media_group_cache) == 1
    assert len(adapter._media_group_tasks) == 1
    await adapter._cleanup_media_groups()


@pytest.mark.asyncio
async def test_telegram_media_group_entry_merges_media_without_later_reply_chain():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.handle_msg = AsyncMock()
    first_reply = create_mock_update(
        message_text="first quoted",
        chat_type="group",
        chat_id=-20001,
        user_id=200,
        username="first_user",
        message_id=51,
    ).message
    second_reply = create_mock_update(
        message_text="second quoted",
        chat_type="group",
        chat_id=-20001,
        user_id=201,
        username="second_user",
        message_id=52,
    ).message
    first_update = create_mock_update(
        message_text=None,
        chat_type="group",
        chat_id=-20001,
        media_group_id="album-1",
        photo=[create_mock_file("https://api.telegram.org/file/test/photo.jpg")],
        caption="first caption",
        reply_to_message=first_reply,
    )
    second_document = create_mock_file("https://api.telegram.org/file/test/notes.txt")
    second_document.file_name = "notes.txt"
    second_update = create_mock_update(
        message_text=None,
        chat_type="group",
        chat_id=-20001,
        media_group_id="album-1",
        document=second_document,
        caption="second caption",
        reply_to_message=second_reply,
    )
    await adapter._process_media_group_entry(
        "album-1",
        {
            "items": [
                (first_update, _build_context()),
                (second_update, _build_context()),
            ]
        },
    )

    adapter.handle_msg.assert_awaited_once()
    merged_message = adapter.handle_msg.await_args.args[0]
    assert (
        sum(isinstance(component, Comp.Reply) for component in merged_message.message)
        == 1
    )
    assert any(
        isinstance(component, Comp.Image) for component in merged_message.message
    )
    assert any(isinstance(component, Comp.File) for component in merged_message.message)
    plain_texts = [
        component.text
        for component in merged_message.message
        if isinstance(component, Comp.Plain)
    ]
    assert plain_texts == ["first caption", "second caption"]
    assert merged_message.message_str == "first caption\nsecond caption"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item_texts", "expected"),
    [
        (["first caption", ""], "first caption"),
        (["", "later caption"], "later caption"),
        (
            ["first caption", "second caption", "third caption"],
            "first caption\nsecond caption\nthird caption",
        ),
        (["", ""], ""),
    ],
)
async def test_telegram_media_group_entry_merges_non_empty_item_texts(
    item_texts, expected
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.handle_msg = AsyncMock()

    updates = []
    for index, caption in enumerate(item_texts):
        if index % 2:
            document = create_mock_file(
                f"https://api.telegram.org/file/test/document-{index}.txt"
            )
            document.file_name = f"document-{index}.txt"
            media = {"document": document}
        else:
            media = {
                "photo": [
                    create_mock_file(
                        f"https://api.telegram.org/file/test/photo-{index}.jpg"
                    )
                ]
            }
        updates.append(
            create_mock_update(
                message_text=None,
                chat_type="group",
                chat_id=-20001,
                message_id=index + 1,
                media_group_id="album-text",
                caption=caption,
                **media,
            )
        )

    entry = {"items": [(update, _build_context()) for update in updates]}

    await adapter._process_media_group_entry("album-text", entry)

    merged_message = adapter.handle_msg.await_args.args[0]
    assert merged_message.message_str == expected
    assert [
        component.text
        for component in merged_message.message
        if isinstance(component, Comp.Plain)
    ] == [text for text in item_texts if text]


@pytest.mark.asyncio
async def test_telegram_media_group_entry_returns_when_first_message_cannot_convert():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.convert_message = AsyncMock(return_value=None)
    adapter.handle_msg = AsyncMock()
    await adapter._process_media_group_entry(
        "album-empty",
        {
            "items": [
                (create_mock_update(media_group_id="album-empty"), _build_context())
            ]
        },
    )

    adapter.handle_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_media_group_entry_skips_later_items_that_convert_to_none():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.handle_msg = AsyncMock()
    first_abm = SimpleNamespace(
        message=[Comp.Plain("first"), Comp.Image(file="photo.jpg", url="photo.jpg")],
        message_str="first",
        message_id="m1",
        session_id="session-1",
    )
    entry = {
        "items": [
            (create_mock_update(media_group_id="album-skip-none"), _build_context()),
            (create_mock_update(media_group_id="album-skip-none"), _build_context()),
        ],
    }
    adapter.convert_message = AsyncMock(side_effect=[first_abm, None])

    await adapter._process_media_group_entry("album-skip-none", entry)

    adapter.handle_msg.assert_awaited_once_with(first_abm)


@pytest.mark.asyncio
async def test_telegram_media_group_entry_returns_when_items_empty():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.handle_msg = AsyncMock()
    await adapter._process_media_group_entry("album-empty-items", {"items": []})

    adapter.handle_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_media_group_entry_swallows_exceptions_from_later_items():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter.handle_msg = AsyncMock()
    first_abm = SimpleNamespace(
        message=[Comp.Plain("first")],
        message_str="first",
        message_id="m1",
        session_id="session-1",
    )
    second_update = create_mock_update(media_group_id="album-error")
    entry = {
        "items": [
            (create_mock_update(media_group_id="album-error"), _build_context()),
            (second_update, _build_context()),
        ],
    }
    adapter.convert_message = AsyncMock(
        side_effect=[first_abm, RuntimeError("extra convert failed")]
    )

    await adapter._process_media_group_entry("album-error", entry)

    adapter.handle_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_send_voice_with_privacy_fallback_sends_document():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_voice = AsyncMock(
        side_effect=Exception("Voice_messages_forbidden by privacy")
    )
    client.send_document = AsyncMock()

    class FakeBadRequest(Exception):
        def __init__(self, message: str):
            super().__init__(message)
            self.message = message

    send_voice_error = FakeBadRequest("Voice_messages_forbidden by privacy")
    client.send_voice.side_effect = send_voice_error
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )

    with patch.object(tg_event_module, "BadRequest", FakeBadRequest):
        await TelegramPlatformEvent._send_voice_with_fallback(
            client,
            "voice.wav",
            {"chat_id": "123"},
            caption="voice caption",
            use_media_action=False,
        )

    client.send_voice.assert_awaited_once_with(voice="voice.wav", chat_id="123")
    client.send_document.assert_awaited_once_with(
        document="voice.wav",
        caption="voice caption",
        chat_id="123",
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_prefixes_at_and_reuses_reply_and_thread_id():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain(
            [
                Comp.Reply(id="42", chain=[]),
                Comp.Mention(target="alice", name="alice"),
                Comp.Plain("hello there"),
            ]
        ),
        "123#99",
    )

    client.send_chat_action.assert_awaited_once_with(
        chat_id="123",
        action="typing",
        message_thread_id="99",
    )
    client.send_message.assert_awaited_once_with(
        text="@alice hello there",
        parse_mode="MarkdownV2",
        chat_id="123",
        reply_parameters=SimpleNamespace(
            message_id=42,
            allow_sending_without_reply=True,
        ),
        message_thread_id="99",
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_does_not_mutate_plain_component_when_prefixing():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    plain = Comp.Plain("body")
    message = MessageChain([Comp.Mention(target="42", name="alice"), plain])

    await TelegramPlatformEvent.send_with_client(client, message, "123")

    assert plain.text == "body"
    assert client.send_message.await_args.kwargs["text"] == (
        "[alice](tg://user?id=42) body"
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_includes_voice_message_id_in_result():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_voice.return_value = SimpleNamespace(message_id=77)
    record = Comp.Record(file="voice.wav")

    with patch.object(
        type(record), "convert_to_file_path", AsyncMock(return_value="voice.wav")
    ):
        result = await TelegramPlatformEvent.send_with_client(
            client, MessageChain([record]), "123"
        )

    assert result.message_ids == ("77",)


@pytest.mark.asyncio
async def test_telegram_portable_text_is_not_interpreted_as_native_markdown():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    text = "[literal](tg://user?id=42) *text*"
    await event_type.send_with_client(
        client, MessageChain([Comp.Plain(text)]).use_markdown(False), "123"
    )
    client.send_message.assert_awaited_once_with(text=text, chat_id="123")


@pytest.mark.asyncio
async def test_telegram_send_with_client_prefixes_mention_target_when_name_missing():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Mention(target="alice"), Comp.Plain("hello there")]),
        "123",
    )

    client.send_message.assert_awaited_once_with(
        text="@alice hello there",
        parse_mode="MarkdownV2",
        chat_id="123",
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_prefixes_mention_all():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.MentionAll(), Comp.Plain("hello there")]),
        "123",
    )

    client.send_message.assert_awaited_once_with(
        text="hello there", parse_mode="MarkdownV2", chat_id="123"
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_preserves_multiple_numeric_mentions():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain(
            [
                Comp.Mention(target="11", name="Alice"),
                Comp.Mention(target="22", name="Bob"),
                Comp.Plain("hello"),
            ]
        ),
        "123",
    )

    assert client.send_message.await_args.kwargs["text"] == (
        "[Alice](tg://user?id=11) [Bob](tg://user?id=22) hello"
    )


@pytest.mark.asyncio
async def test_telegram_send_with_client_batches_compatible_images(tmp_path):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    first = Comp.Image(file="first.jpg")
    second = Comp.Image(file="second.jpg")
    first_path = tmp_path / "first.jpg"
    second_path = tmp_path / "second.jpg"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")

    with patch.object(
        type(first),
        "convert_to_file_path",
        AsyncMock(side_effect=[str(first_path), str(second_path)]),
    ):
        await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([first, second, Comp.Plain("caption")]),
            "123",
        )

    client.send_media_group.assert_awaited_once()
    media = client.send_media_group.await_args.kwargs["media"]
    assert len(media) == 2
    assert all(item.media.attach_name for item in media)
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )
    assert (
        tg_event_module.InputMediaPhoto.call_args_list[0].kwargs["caption"] == "caption"
    )
    assert tg_event_module.InputMediaPhoto.call_args_list[1].kwargs["caption"] is None
    client.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_send_with_client_uses_animation_for_gif(monkeypatch):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_animation = AsyncMock()
    image = Comp.Image(file="C:/tmp/anim.gif")
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )
    monkeypatch.setattr(tg_event_module, "_is_gif", lambda _path: True)

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(return_value="C:/tmp/anim.gif"),
    ):
        await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([image]),
            "456",
        )

    client.send_animation.assert_awaited_once_with(
        animation="C:/tmp/anim.gif", chat_id="456"
    )
    client.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_send_with_client_sends_record_caption_as_document_fallback():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    record = Comp.Record(file="voice.wav")
    record.text = "voice caption"

    with (
        patch.object(
            type(record),
            "convert_to_file_path",
            AsyncMock(return_value="voice.wav"),
        ),
        patch.object(
            TelegramPlatformEvent,
            "_send_voice_with_fallback",
            AsyncMock(),
        ) as send_voice_with_fallback,
    ):
        await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([record]),
            "789",
        )

    send_voice_with_fallback.assert_awaited_once_with(
        client,
        "voice.wav",
        {"chat_id": "789"},
        caption="voice caption",
        use_media_action=False,
    )


@pytest.mark.asyncio
async def test_telegram_final_segment_splits_long_markdown_messages():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_message = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)

    delta = "A" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH + 32)
    payload = {"chat_id": "123456"}

    await event._send_final_segment(delta, payload)

    assert client.send_message.await_count == 2
    first_call = client.send_message.await_args_list[0].kwargs
    second_call = client.send_message.await_args_list[1].kwargs
    assert len(first_call["text"]) == TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    assert len(second_call["text"]) == 32
    assert first_call["parse_mode"] == "MarkdownV2"
    assert second_call["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_telegram_send_returns_message_ids_and_keeps_base_send_bookkeeping():
    TelegramPlatformEvent = _load_telegram_platform_event()
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "99"
    message.sender = MessageMember("42", "tester")
    message.message = []
    message.message_str = "hello"
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=101)
    event = TelegramPlatformEvent(
        "hello",
        message,
        PlatformMetadata(name="telegram", description="test", id="telegram-test"),
        "99",
        client,
    )

    result = await event.send(MessageChain([Comp.Plain("hello")]))

    assert result.message_ids == ("101",)
    assert result.platform_id == "telegram-test"
    assert event._has_send_oper is True


@pytest.mark.asyncio
async def test_telegram_final_segment_splits_long_plaintext_when_markdown_fails():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MagicMock()
    client.send_message = AsyncMock()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)

    delta = "B" * (TelegramPlatformEvent.MAX_MESSAGE_LENGTH + 18)
    payload = {"chat_id": "123456"}

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.telegramify_markdown.markdownify",
        side_effect=Exception("boom"),
    ):
        await event._send_final_segment(delta, payload)

    assert client.send_message.await_count == 2
    first_call = client.send_message.await_args_list[0].kwargs
    second_call = client.send_message.await_args_list[1].kwargs
    assert len(first_call["text"]) == TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    assert len(second_call["text"]) == 18
    assert "parse_mode" not in first_call
    assert "parse_mode" not in second_call


@pytest.mark.asyncio
async def test_telegram_streaming_draft_break_flushes_real_message_and_resets_draft():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._send_message_draft = AsyncMock()
    event._send_final_segment = AsyncMock()
    event._process_chain_items = AsyncMock(
        side_effect=lambda chain, payload, user_name, message_thread_id, on_text, *_args: (
            on_text(chain.get_plain_text())
        )
    )
    allocated = iter([11, 12])

    with patch.object(
        TelegramPlatformEvent,
        "_allocate_draft_id",
        side_effect=lambda: next(allocated),
    ):

        async def generator():
            yield MessageChain([Comp.Plain("hello ")])
            yield MessageChain(type="break")
            yield MessageChain([Comp.Plain("world")])

        await event._send_streaming_draft("123", None, {"chat_id": "123"}, generator())

    assert event._send_message_draft.await_args_list == [
        call("123", 11, "\u23f3", None),
        call("123", 12, "\u23f3", None),
    ]
    assert event._send_final_segment.await_args_list == [
        call("hello ", {"chat_id": "123"}),
        call("world", {"chat_id": "123"}),
    ]


@pytest.mark.asyncio
async def test_telegram_streaming_draft_flushes_pending_text_before_media():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._send_message_draft = AsyncMock()
    order: list[tuple[str, str]] = []

    async def final_segment(text: str, _payload: dict) -> None:
        order.append(("text", text))

    async def send_photo(**kwargs):
        order.append(("media", str(kwargs.get("photo"))))
        return SimpleNamespace(message_id=800)

    event._send_final_segment = AsyncMock(side_effect=final_segment)
    client.send_photo.side_effect = send_photo
    image = Comp.Image(file="photo.jpg")

    async def generator():
        yield MessageChain([Comp.Plain("caption"), image])

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(return_value="photo.jpg"),
    ):
        await event._send_streaming_draft("123", None, {"chat_id": "123"}, generator())

    assert order == [("text", "caption"), ("media", "photo.jpg")]
    event._send_final_segment.assert_awaited_once_with("caption", {"chat_id": "123"})


@pytest.mark.asyncio
async def test_telegram_send_message_draft_returns_explicit_success():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)

    outcome = await event._send_message_draft("123", 11, "hello")

    assert outcome == "sent"
    client.send_message_draft.assert_awaited_once_with(
        chat_id=123,
        draft_id=11,
        text="hello",
    )


@pytest.mark.asyncio
async def test_telegram_streaming_draft_bad_request_falls_back_to_plain_text():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message_draft.side_effect = [BadRequest("can't parse entities"), None]
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._send_final_segment = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        await asyncio.sleep(0)

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.BadRequest", BadRequest
    ):
        await event._send_streaming_draft("123", None, {"chat_id": "123"}, generator())

    assert client.send_message_draft.await_count == 3
    first_draft_id = client.send_message_draft.await_args_list[0].kwargs["draft_id"]
    assert client.send_message_draft.await_args_list[:2] == [
        call(
            chat_id=123,
            draft_id=first_draft_id,
            text="hello",
            parse_mode="MarkdownV2",
        ),
        call(chat_id=123, draft_id=first_draft_id, text="hello"),
    ]
    event._send_final_segment.assert_awaited_once_with("hello", {"chat_id": "123"})


@pytest.mark.asyncio
async def test_telegram_streaming_draft_non_content_bad_request_does_not_retry_plain_text():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message_draft.side_effect = BadRequest("Message thread not found")
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._send_final_segment = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        await asyncio.sleep(0)

    await event._send_streaming_draft("123", None, {"chat_id": "123"}, generator())

    draft_text_calls = [
        item
        for item in client.send_message_draft.await_args_list
        if item.kwargs.get("text") == "hello"
    ]
    assert len(draft_text_calls) == 1
    assert draft_text_calls[0].kwargs["parse_mode"] == "MarkdownV2"
    assert all("parse_mode" in item.kwargs for item in draft_text_calls)
    event._send_final_segment.assert_awaited_once_with("hello", {"chat_id": "123"})


@pytest.mark.asyncio
async def test_telegram_streaming_draft_retry_after_does_not_retry_or_block_final_send():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message_draft.side_effect = RetryAfter(1)
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._send_final_segment = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        await asyncio.sleep(0)

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.BadRequest", BadRequest
    ):
        await event._send_streaming_draft("123", None, {"chat_id": "123"}, generator())

    draft_text_calls = [
        item
        for item in client.send_message_draft.await_args_list
        if item.kwargs.get("text") == "hello"
    ]
    assert len(draft_text_calls) == 1
    assert draft_text_calls[0].kwargs["parse_mode"] == "MarkdownV2"
    event._send_final_segment.assert_awaited_once_with("hello", {"chat_id": "123"})


@pytest.mark.asyncio
async def test_telegram_send_message_draft_reports_invalid_thread_id_without_request():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)

    outcome = await event._send_message_draft("123", 11, "hello", "invalid")

    assert outcome == "failed"
    client.send_message_draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_streaming_draft_final_send_survives_thread_id_failure():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._send_final_segment = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        await asyncio.sleep(0)

    await event._send_streaming_draft("123", "invalid", {"chat_id": "123"}, generator())

    client.send_message_draft.assert_not_awaited()
    event._send_final_segment.assert_awaited_once_with("hello", {"chat_id": "123"})


@pytest.mark.asyncio
async def test_telegram_streaming_edit_break_resets_message_id_and_sends_new_message():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.side_effect = [
        SimpleNamespace(message_id=100),
        SimpleNamespace(message_id=101),
    ]
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    event._process_chain_items = AsyncMock(
        side_effect=lambda chain, payload, user_name, message_thread_id, on_text, *_args: (
            on_text(chain.get_plain_text())
        )
    )

    async def generator():
        yield MessageChain([Comp.Plain("first")])
        yield MessageChain(type="break")
        yield MessageChain([Comp.Plain("second")])

    await event._send_streaming_edit("123", None, {"chat_id": "123"}, generator())

    client.send_message.assert_awaited()
    assert client.send_message.await_args_list[0].kwargs == {
        "text": "first",
        "chat_id": "123",
    }
    assert client.send_message.await_args_list[1].kwargs == {
        "text": "second",
        "chat_id": "123",
    }
    assert client.edit_message_text.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        ("A" * 4000, "B" * 200),
        ("A" * 4200,),
    ],
)
async def test_telegram_streaming_edit_splits_oversized_group_response(chunks):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    visible: dict[int, str] = {}

    async def send_message(*, text, **_kwargs):
        if len(text) > TelegramPlatformEvent.MAX_MESSAGE_LENGTH:
            raise ValueError("message too long")
        message_id = len(visible) + 1
        visible[message_id] = text
        return SimpleNamespace(message_id=message_id)

    async def edit_message_text(*, text, message_id, **_kwargs):
        if len(text) > TelegramPlatformEvent.MAX_MESSAGE_LENGTH:
            raise ValueError("message too long")
        visible[message_id] = text

    client.send_message.side_effect = send_message
    client.edit_message_text.side_effect = edit_message_text
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def generator():
        for chunk in chunks:
            yield MessageChain([Comp.Plain(chunk)])

    result = await event._send_streaming_edit(
        "123", None, {"chat_id": "123"}, generator()
    )

    assert "".join(visible.values()) == "".join(chunks)
    assert all(
        len(text) <= TelegramPlatformEvent.MAX_MESSAGE_LENGTH
        for text in visible.values()
    )
    assert result.status == "accepted"
    assert result.message_count == 2


@pytest.mark.asyncio
async def test_telegram_streaming_edit_reports_failed_suffix_without_new_segment():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.side_effect = [SimpleNamespace(message_id=100)]
    client.edit_message_text.side_effect = RuntimeError("transport rejected")
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("A" * 4000)])
        yield MessageChain([Comp.Plain("B" * 200)])
        yield MessageChain([Comp.Plain("C" * 10)])

    result = await event._send_streaming_edit(
        "123", None, {"chat_id": "123"}, generator()
    )

    assert result.status == "partial"
    assert event._has_send_oper is True
    assert result.message_count == 1
    assert result.delivery_attempts[0].semantic_text == "A" * 4000
    assert result.delivery_attempts[1].semantic_text == "B" * 96
    assert result.delivery_attempts[2].status == "skipped"
    assert result.delivery_attempts[2].semantic_text == "B" * 104
    assert "".join(a.semantic_text for a in result.delivery_attempts) == (
        "A" * 4000 + "B" * 200
    )
    client.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_telegram_streaming_edit_reports_initial_send_failure():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.side_effect = RuntimeError("transport rejected")
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("undelivered")])

    result = await event._send_streaming_edit(
        "123", None, {"chat_id": "123"}, generator()
    )

    assert result.status == "failed"
    assert event._has_send_oper is False
    assert result.delivery_attempts[0].semantic_text == "undelivered"


@pytest.mark.asyncio
async def test_telegram_streaming_edit_retains_prefix_on_intermediate_failure():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    client.edit_message_text.side_effect = TimedOut()
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    event._record_streaming_send = AsyncMock()
    clock = SimpleNamespace(time=lambda: next(ticks))
    ticks = iter([10, 10, 10, 11, 11])

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        yield MessageChain([Comp.Plain(" world")])

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.asyncio.get_running_loop",
        return_value=clock,
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "partial"
    assert result.message_count == 1
    assert result.message_ids == ("100",)
    assert [(a.status, a.semantic_text) for a in result.delivery_attempts] == [
        ("accepted", "hello"),
        ("failed", " world"),
    ]


@pytest.mark.asyncio
async def test_telegram_streaming_edit_records_accepted_media_attempts():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_photo.return_value = SimpleNamespace(message_id=501)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    image = Comp.Image(file="photo.jpg")

    async def generator():
        yield MessageChain([image])

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(return_value="photo.jpg"),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "accepted"
    assert result.has_output is True
    assert result.message_count == 1
    assert result.message_ids == ("501",)
    assert [(a.status, a.message_ids) for a in result.delivery_attempts] == [
        ("accepted", ("501",))
    ]
    assert [a.semantic_text for a in result.delivery_attempts] == ["[Image]"]
    assert event._has_send_oper is True


@pytest.mark.asyncio
async def test_telegram_streaming_edit_orders_text_before_later_media():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.side_effect = [
        SimpleNamespace(message_id=601),
        SimpleNamespace(message_id=603),
    ]
    client.send_photo.return_value = SimpleNamespace(message_id=602)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    image = Comp.Image(file="photo.jpg")

    async def generator():
        yield MessageChain([Comp.Plain("hello"), image])
        yield MessageChain([Comp.Plain(" world")])

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(return_value="photo.jpg"),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "accepted"
    assert [
        (a.status, a.message_ids, a.semantic_text) for a in result.delivery_attempts
    ] == [
        ("accepted", ("601",), "hello"),
        ("accepted", ("602",), " [Image]"),
        ("accepted", ("603",), " world"),
    ]
    assert "".join(a.semantic_text for a in result.delivery_attempts) == (
        "hello [Image] world"
    )
    assert result.message_ids == ("601", "602", "603")


@pytest.mark.asyncio
async def test_telegram_streaming_edit_flushes_oversized_pending_text_before_media():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    visible: dict[int, str] = {}

    async def send_message(*, text, **_kwargs):
        if len(text) > TelegramPlatformEvent.MAX_MESSAGE_LENGTH:
            raise ValueError("message too long")
        message_id = len(visible) + 1
        visible[message_id] = text
        return SimpleNamespace(message_id=message_id)

    async def edit_message_text(*, text, message_id, **_kwargs):
        if len(text) > TelegramPlatformEvent.MAX_MESSAGE_LENGTH:
            raise ValueError("message too long")
        visible[message_id] = text

    client.send_message.side_effect = send_message
    client.edit_message_text.side_effect = edit_message_text
    client.send_photo.return_value = SimpleNamespace(message_id=500)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    image = Comp.Image(file="photo.jpg")

    async def generator():
        yield MessageChain([Comp.Plain("A" * 4500), image, Comp.Plain("B" * 200)])

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(return_value="photo.jpg"),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert "".join(visible.values()).startswith("A" * 4500)
    assert "".join(visible.values()).endswith("B" * 200)
    assert all(
        len(text) <= TelegramPlatformEvent.MAX_MESSAGE_LENGTH
        for text in visible.values()
    )
    assert client.send_photo.await_count == 1
    assert result.status == "accepted"


@pytest.mark.asyncio
async def test_telegram_streaming_edit_records_media_before_failed_text_suffix():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_document.return_value = SimpleNamespace(message_id=601)
    client.send_message.return_value = SimpleNamespace(message_id=602)
    client.edit_message_text.side_effect = RuntimeError("transport rejected")
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    file_component = Comp.File(file="report.pdf", name="report.pdf")

    async def generator():
        yield MessageChain([file_component])

    with (
        patch.object(
            type(file_component),
            "get_file",
            AsyncMock(return_value="report.pdf"),
        ),
        patch(
            "astrbot.core.platform.sources.telegram.tg_event.asyncio.get_running_loop",
            return_value=SimpleNamespace(time=lambda: 100.0),
        ),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "accepted"
    assert event._has_send_oper is True
    assert result.message_ids == ("601",)
    assert result.message_count == 1
    assert [a.semantic_text for a in result.delivery_attempts] == ["[File]"]


@pytest.mark.asyncio
async def test_telegram_streaming_edit_publishes_flushed_text_when_media_raises():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=701)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    image = Comp.Image(file="photo.jpg")

    async def generator():
        yield MessageChain([Comp.Plain("hello"), image])

    with patch.object(
        type(image),
        "convert_to_file_path",
        AsyncMock(side_effect=RuntimeError("media download failed")),
    ):
        with pytest.raises(RuntimeError, match="media download failed"):
            await event._send_streaming_edit(
                "123", None, {"chat_id": "123"}, generator()
            )

    published = event.get_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA)
    assert [(a.status, a.semantic_text) for a in published] == [
        ("accepted", "hello"),
        ("unknown", ""),
    ]
    assert event._has_send_oper is True


@pytest.mark.asyncio
async def test_telegram_streaming_edit_publishes_current_content_and_unknown_remainder():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=702)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    event._record_streaming_send = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        yield MessageChain([Comp.Plain(" world")])
        raise RuntimeError("stream interrupted")

    with patch(
        "astrbot.core.platform.sources.telegram.tg_event.asyncio.get_running_loop",
        return_value=SimpleNamespace(time=lambda: 10.0),
    ):
        with pytest.raises(RuntimeError, match="stream interrupted"):
            await event._send_streaming_edit(
                "123", None, {"chat_id": "123"}, generator()
            )

    published = event.get_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA)
    assert [(a.status, a.message_ids, a.semantic_text) for a in published] == [
        ("accepted", ("702",), "hello"),
        ("unknown", (), " world"),
    ]
    result = event._record_streaming_send.await_args.args[0]
    assert result.status == "partial"


@pytest.mark.asyncio
async def test_telegram_streaming_edit_treats_not_modified_retry_as_accepted():
    event_type = _load_telegram_platform_event()
    module = "astrbot.core.platform.sources.telegram.tg_event"
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    attempts = 0

    async def edit_message_text(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimedOut()
        if attempts == 2:
            raise BadRequest("Message is not modified")

    client.edit_message_text.side_effect = edit_message_text
    limiter = TelegramDeliveryLimiter(
        global_interval=0.0,
        chat_interval=0.0,
        max_retries=2,
        retry_budget=5.0,
        sleep=lambda _delay: asyncio.sleep(0),
    )
    event = event_type("msg", MagicMock(), MagicMock(), "session", client, limiter)
    event._ensure_typing = AsyncMock()
    clock = SimpleNamespace(time=lambda: next(ticks))
    ticks = iter(range(10, 100))

    async def generator():
        yield MessageChain([Comp.Plain("hello")])
        yield MessageChain([Comp.Plain(" world")])
        yield MessageChain([Comp.Plain(" again")])

    with (
        patch(
            module + ".asyncio.get_running_loop",
            return_value=clock,
        ),
        patch(
            module + ".telegramify_markdown.convert",
            return_value=("hello world again", []),
        ),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert attempts == 3
    assert client.edit_message_text.await_args_list[0].kwargs["text"] == "hello world"
    assert (
        client.edit_message_text.await_args_list[-1].kwargs["text"]
        == "hello world again"
    )
    assert result.status == "accepted"
    assert [a.semantic_text for a in result.delivery_attempts] == ["hello world again"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimedOut(), NetworkError("offline"), RetryAfter(1), ValueError("conversion")],
)
async def test_telegram_streaming_edit_continues_after_markdown_failure(error):
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.side_effect = [
        SimpleNamespace(message_id=100),
        SimpleNamespace(message_id=101),
    ]
    client.edit_message_text.side_effect = error
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    module = "astrbot.core.platform.sources.telegram.tg_event"

    async def generator():
        yield MessageChain([Comp.Plain("!" * 4096 + "tail")])

    with (
        patch(
            module + ".telegramify_markdown.convert",
            return_value=("text", [object()]),
        ),
        patch(
            module + ".telegramify_markdown.entities_to_markdownv2",
            return_value="formatted",
        ),
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "accepted"
    assert result.message_count == 2
    assert "".join(a.semantic_text for a in result.delivery_attempts) == (
        "!" * 4096 + "tail"
    )
    assert client.edit_message_text.await_count == 2


@pytest.mark.asyncio
async def test_telegram_streaming_edit_propagates_markdown_cancellation():
    event_type = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    client.edit_message_text.side_effect = asyncio.CancelledError()
    event = event_type("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello!")])

    module = "astrbot.core.platform.sources.telegram.tg_event"
    with (
        patch(
            module + ".telegramify_markdown.convert",
            return_value=("hello!", [object()]),
        ),
        patch(
            module + ".telegramify_markdown.entities_to_markdownv2",
            return_value="formatted",
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await event._send_streaming_edit("123", None, {"chat_id": "123"}, generator())


@pytest.mark.asyncio
async def test_telegram_group_stream_keeps_text_across_message_limits():
    TelegramPlatformEvent = _load_telegram_platform_event()
    module = "astrbot.core.platform.sources.telegram.tg_event"
    limit = TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    payload = {"chat_id": "-100123", "message_thread_id": "42"}
    messages: dict[int, str] = {}
    destinations: list[dict] = []

    async def send_message(*, text, **kwargs):
        if not text.strip():
            raise ValueError("empty message")
        if len(text) > limit:
            raise ValueError("message too long")
        destinations.append(kwargs)
        message_id = len(messages) + 1
        messages[message_id] = text
        return SimpleNamespace(message_id=message_id)

    async def edit_message_text(*, text, message_id, **kwargs):
        if len(text) > limit:
            raise ValueError("message too long")
        messages[message_id] = text

    client = SimpleNamespace(
        send_message=send_message,
        edit_message_text=edit_message_text,
        send_chat_action=AsyncMock(),
    )
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)

    async def stream(parts):
        for text in parts:
            yield MessageChain([Comp.Plain(text)])

    parts = ["intro", "x" * (limit - 6) + "😀  " + "y" * limit, "tail"]
    with patch(module + ".telegramify_markdown.convert", return_value=("", [])):
        await event._send_streaming_edit("-100123", "42", payload.copy(), stream(parts))
    assert messages[1].endswith("😀")
    assert "".join(messages.values()) == "".join(parts)
    assert destinations == [payload] * 3

    messages.clear()
    with patch(module + ".telegramify_markdown.convert", return_value=("", [])):
        await event._send_streaming_edit(
            "-100123", "42", payload.copy(), stream(["a" * (limit - 1) + "Z", "\n"])
        )
    assert messages == {1: "a" * (limit - 1) + "Z"}


@pytest.mark.asyncio
async def test_telegram_group_stream_preserves_raw_html():
    TelegramPlatformEvent = _load_telegram_platform_event()
    module = "astrbot.core.platform.sources.telegram.tg_event"
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    event._ensure_typing = AsyncMock()
    html = "**a**\n\n<pre>some code here</pre>"

    async def generator():
        yield MessageChain([Comp.Plain(html)])

    with (
        patch(
            module + ".telegramify_markdown.convert",
            return_value=("a\n\nsome code here", [object()]),
        ) as convert,
        patch(module + ".telegramify_markdown.entities_to_markdownv2") as markdown,
    ):
        result = await event._send_streaming_edit(
            "123", None, {"chat_id": "123"}, generator()
        )

    assert result.status == "accepted"
    client.send_message.assert_awaited_once_with(text=html, chat_id="123")
    client.edit_message_text.assert_not_awaited()
    convert.assert_called_once_with(html)
    markdown.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_group_streams_are_serialized_per_destination():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config(
            "telegram",
            telegram_delivery_global_interval=0,
            telegram_delivery_chat_interval=0,
        ),
        {},
        asyncio.Queue(),
    )
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=100)
    adapter.client = client
    first_message = await adapter.convert_message(
        _build_real_topic_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=42,
            is_forum=True,
        ),
        _build_context(),
    )
    second_message = await adapter.convert_message(
        _build_real_topic_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=42,
            is_forum=True,
            text="second",
        ),
        _build_context(),
    )
    assert first_message is not None and second_message is not None
    order: list[str] = []
    release = asyncio.Event()

    def stream(label: str):
        async def generator():
            order.append(f"{label}:start")
            yield MessageChain([Comp.Plain(label)])
            await release.wait()
            order.append(f"{label}:end")

        return generator()

    first = adapter.create_event(first_message)
    second = adapter.create_event(second_message)
    first_task = asyncio.create_task(first.send_streaming(stream("A")))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    second_task = asyncio.create_task(second.send_streaming(stream("B")))
    await asyncio.sleep(0)
    assert "A:start" in order
    assert "B:start" not in order
    release.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["A:start", "A:end", "B:start", "B:end"]


_GET_ME_RESULT = {
    "id": 123456,
    "is_bot": True,
    "first_name": "Test",
    "username": "test_bot",
}


def _tg_ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def _tg_update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 1,
            "date": 0,
            "chat": {"id": 123, "type": "private"},
            "text": text,
        },
    }


def _tg_params(req: httpx.Request) -> dict[str, str]:
    from urllib.parse import parse_qsl

    return dict(parse_qsl(req.content.decode()))


def _patch_telegram_transport(monkeypatch, handler):
    clients: list[httpx.AsyncClient] = []
    poll_clients: list[httpx.AsyncClient] = []

    def build_client(request: HTTPXRequest) -> httpx.AsyncClient:
        is_polling = request._client_kwargs["limits"].max_connections == 1
        poll_index = len(poll_clients) if is_polling else -1

        async def respond(http_request: httpx.Request) -> httpx.Response:
            method = http_request.url.path.rsplit("/", 1)[-1]
            res = await handler(method, http_request, poll_index)
            if res is not None:
                return res
            return _tg_ok(_GET_ME_RESULT if method == "getMe" else True)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        if is_polling:
            poll_clients.append(client)
        return client

    monkeypatch.setattr(HTTPXRequest, "_build_client", build_client)
    return clients, poll_clients


def _make_real_telegram_adapter(**overrides) -> RealTelegramPlatformAdapter:
    return RealTelegramPlatformAdapter(
        make_platform_config(
            "telegram",
            **{
                "telegram_token": "123456:SECRET_TEST_TOKEN",
                "telegram_command_register": False,
                "telegram_command_auto_refresh": False,
                "telegram_polling_restart_delay": 0.1,
                **overrides,
            },
        ),
        {},
        asyncio.Queue(),
    )


@pytest.mark.asyncio
async def test_telegram_polling_recycles_client_preserves_app_and_acks_offset(
    monkeypatch,
):
    seen_polls: list[tuple[str | None, str | None]] = []
    webhook_calls: list[dict[str, str]] = []
    received, second_poll = asyncio.Event(), asyncio.Event()
    delivered, del_cmd_calls = False, 0

    async def handle(method, req, poll_idx):
        nonlocal delivered, del_cmd_calls
        if method == "deleteWebhook":
            webhook_calls.append(_tg_params(req))
            return _tg_ok(True)
        if method == "deleteMyCommands":
            del_cmd_calls += 1
            return _tg_ok(True)
        if method != "getUpdates":
            return None
        params = _tg_params(req)
        seen_polls.append((params.get("offset"), params.get("timeout")))
        if poll_idx == 0:
            raise httpx.PoolTimeout("pool exhausted")
        if not delivered:
            delivered = True
            return _tg_ok([_tg_update(42, "recovered")])
        if params.get("offset") == "43":
            second_poll.set()
        await asyncio.sleep(0.01)
        return _tg_ok([])

    clients, poll_clients = _patch_telegram_transport(monkeypatch, handle)
    monkeypatch.setattr(
        RealTelegramPlatformAdapter,
        "message_handler",
        AsyncMock(
            side_effect=lambda u, _c: (
                received.set() if u.message.text == "recovered" else None
            )
        ),
    )
    monkeypatch.setattr(RealTelegramPlatformAdapter, "_sleep_if_running", AsyncMock())
    monkeypatch.setattr(
        RealTelegramPlatformAdapter, "collect_commands", lambda self: []
    )

    adapter = _make_real_telegram_adapter(telegram_command_register=True)
    first_app, first_bot, api_client = (
        adapter.application,
        adapter.client,
        adapter._api_request._client,
    )
    task = asyncio.create_task(adapter.run())
    try:
        await asyncio.wait_for(received.wait(), timeout=5)
        await asyncio.wait_for(second_poll.wait(), timeout=5)
        assert (
            len(poll_clients) == 2
            and poll_clients[0].is_closed
            and not poll_clients[1].is_closed
        )
        assert adapter.application is first_app and adapter.client is first_bot
        assert (
            not api_client.is_closed
            and len(webhook_calls) == 1
            and webhook_calls[0].get("drop_pending_updates") == "true"
            and adapter._next_update_id == 43
        )
    finally:
        await adapter.terminate()
        await asyncio.wait_for(task, timeout=5)

    assert seen_polls[-1] == ("43", "0") and del_cmd_calls == 2
    assert all(c.is_closed for c in clients)


@pytest.mark.asyncio
async def test_telegram_polling_exception_classification_and_watchdog(monkeypatch):
    sleep_delays: list[float] = []
    recovered = asyncio.Event()
    step = 0

    async def handle(method, _req, _poll_idx):
        nonlocal step
        if method != "getUpdates":
            return None
        step += 1
        if step in (1, 2, 10):
            raise httpx.ReadTimeout("read timeout")
        if step == 3:
            return httpx.Response(
                400, json={"ok": False, "error_code": 400, "description": "bad"}
            )
        if step == 4:
            return httpx.Response(
                409, json={"ok": False, "error_code": 409, "description": "conflict"}
            )
        if step == 5:
            return httpx.Response(
                429,
                json={
                    "ok": False,
                    "error_code": 429,
                    "description": "limit",
                    "parameters": {"retry_after": 7},
                },
            )
        if step in (6, 7, 11):
            raise httpx.ConnectError("down")
        if step == 8:
            return _tg_ok([])
        if step == 9:
            await asyncio.sleep(5)
        recovered.set()
        await asyncio.sleep(0.01)
        return _tg_ok([])

    _, poll_clients = _patch_telegram_transport(monkeypatch, handle)

    async def fake_sleep(self, delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(RealTelegramPlatformAdapter, "_sleep_if_running", fake_sleep)
    adapter = _make_real_telegram_adapter()
    adapter._POLL_WATCHDOG_TIMEOUT = 0.05

    task = asyncio.create_task(adapter.run())
    try:
        await asyncio.wait_for(recovered.wait(), timeout=5)
        assert len(poll_clients) == 2 and poll_clients[0].is_closed
        assert 7.5 in sleep_delays
    finally:
        await adapter.terminate()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_telegram_partial_init_cleanup_and_fatal_invalid_token(monkeypatch):
    get_me_calls = 0

    async def handle(method, _req, _poll_idx):
        nonlocal get_me_calls
        assert method == "getMe"
        get_me_calls += 1
        if get_me_calls == 1:
            raise httpx.ConnectError("down during getMe")
        return httpx.Response(
            401, json={"ok": False, "error_code": 401, "description": "Unauthorized"}
        )

    clients, _ = _patch_telegram_transport(monkeypatch, handle)
    monkeypatch.setattr(RealTelegramPlatformAdapter, "_sleep_if_running", AsyncMock())

    adapter = _make_real_telegram_adapter()
    await asyncio.wait_for(adapter.run(), timeout=5)

    assert get_me_calls == 2 and adapter.status == PlatformStatus.ERROR
    assert adapter.errors and "SECRET_TEST_TOKEN" not in adapter.errors[-1].message
    assert all(c.is_closed for c in clients)


@pytest.mark.asyncio
async def test_telegram_terminate_during_registration_and_forced_shutdown(monkeypatch):
    from astrbot.core.platform.catalog import PlatformCatalog
    from astrbot.core.platform.manager import PlatformManager
    from astrbot.core.webchat.queue_manager import WebChatQueueManager

    # 1. Termination during slow command registration leaks no clients or scheduler.
    registering = asyncio.Event()
    clients_reg, _ = _patch_telegram_transport(
        monkeypatch, AsyncMock(return_value=None)
    )

    async def slow_register(self):
        registering.set()
        await asyncio.sleep(30)

    with patch.object(RealTelegramPlatformAdapter, "register_commands", slow_register):
        reg_adapter = _make_real_telegram_adapter(
            telegram_command_register=True, telegram_command_auto_refresh=True
        )
        reg_task = asyncio.create_task(reg_adapter.run())
        await asyncio.wait_for(registering.wait(), timeout=5)
        await asyncio.wait_for(reg_adapter.terminate(), timeout=3)
        await asyncio.wait_for(reg_task, timeout=3)
    assert not reg_adapter.scheduler.running and all(c.is_closed for c in clients_reg)

    # 2. PlatformManager.terminate() beats slow handler + cancellation-resistant poll.
    handler_started, poll_stuck, release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    delivered = False

    async def handle(method, _req, _poll_idx):
        nonlocal delivered
        if method != "getUpdates":
            return None
        if not delivered:
            delivered = True
            return _tg_ok([_tg_update(10, "slow")])
        poll_stuck.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return _tg_ok([])

    clients, _ = _patch_telegram_transport(monkeypatch, handle)

    async def slow_handler(_u, _c):
        handler_started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(
        RealTelegramPlatformAdapter,
        "message_handler",
        AsyncMock(side_effect=slow_handler),
    )
    adapter = _make_real_telegram_adapter()
    adapter._SHUTDOWN_BUDGET = 0.25
    plugins = PluginRegistry()
    handlers = HandlerRegistry(plugins)
    mgr = PlatformManager(
        {"platform": [], "platform_settings": {}},
        asyncio.Queue(),
        WebChatQueueManager(),
        PlatformCatalog(),
        handlers,
        plugins,
        metrics=SimpleNamespace(record_platform_event=AsyncMock()),
    )
    mgr._platform_insts.append(adapter)
    mgr._start_platform_task("telegram", adapter)

    await asyncio.wait_for(handler_started.wait(), timeout=5)
    await asyncio.wait_for(poll_stuck.wait(), timeout=5)
    try:
        await asyncio.wait_for(mgr.terminate(), timeout=2.0)
        fetcher = getattr(
            adapter.application, "_Application__update_fetcher_task", None
        )
        assert (fetcher is None or fetcher.done()) and not adapter.scheduler.running
        assert all(c.is_closed for c in clients)
    finally:
        release.set()


def _telegram_role_adapter():
    TelegramPlatformAdapter = _load_telegram_adapter()
    queue: asyncio.Queue = asyncio.Queue()
    adapter = TelegramPlatformAdapter(make_platform_config("telegram"), {}, queue)
    adapter.client = MockTelegramBuilder.create_bot()
    return adapter, queue


def _telegram_group_update(
    *,
    chat_id: int = -1001,
    user_id: int = 42,
    chat_type: str = "supergroup",
    update_id: int = 1,
) -> Update:
    if chat_type == "private":
        chat = {"id": chat_id, "type": "private"}
    else:
        chat = {"id": chat_id, "type": chat_type, "title": "Group"}
    return _real_contract_update(
        update_id=update_id,
        chat=chat,
        message_thread_id=None,
        is_topic_message=False,
        **{"from": {"id": user_id, "first_name": "Tester", "is_bot": False}},
    )


def _member_with_status(status: str) -> SimpleNamespace:
    return SimpleNamespace(status=SimpleNamespace(value=status))


async def _handle_update(adapter, queue, update: Update):
    message = await adapter.convert_message(update, _build_context())
    assert message is not None
    await adapter.handle_msg(message)
    return queue.get_nowait()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("creator", "owner"),
        ("administrator", "admin"),
        ("member", "member"),
        ("restricted", "member"),
        ("kicked", "unknown"),
    ],
)
async def test_telegram_group_role_resolves_via_get_chat_member(status, expected):
    adapter, queue = _telegram_role_adapter()
    adapter.client.get_chat_member.return_value = _member_with_status(status)

    event = await _handle_update(adapter, queue, _telegram_group_update())

    adapter.client.get_chat_member.assert_awaited_once_with(
        chat_id=-1001,
        user_id=42,
    )
    assert event.platform_member_role == expected
    assert event.platform_role_source == "adapter"


@pytest.mark.asyncio
async def test_telegram_private_chat_skips_member_role_lookup():
    adapter, queue = _telegram_role_adapter()
    adapter.client.get_chat_member.return_value = _member_with_status("creator")

    event = await _handle_update(
        adapter,
        queue,
        _telegram_group_update(chat_id=99, user_id=99, chat_type="private"),
    )

    adapter.client.get_chat_member.assert_not_awaited()
    assert event.platform_member_role == "member"
    assert event.platform_role_source == "none"


@pytest.mark.asyncio
async def test_telegram_group_role_falls_back_to_unknown_on_api_failure():
    adapter, queue = _telegram_role_adapter()
    adapter.client.get_chat_member.side_effect = RuntimeError("member lookup failed")

    event = await _handle_update(adapter, queue, _telegram_group_update())

    assert event.platform_member_role == "unknown"
    assert event.platform_role_source == "adapter"


@pytest.mark.asyncio
async def test_telegram_group_role_lookup_propagates_cancellation():
    adapter, queue = _telegram_role_adapter()
    adapter.client.get_chat_member.side_effect = asyncio.CancelledError()
    message = await adapter.convert_message(_telegram_group_update(), _build_context())
    assert message is not None

    with pytest.raises(asyncio.CancelledError):
        await adapter.handle_msg(message)

    assert queue.empty()


@pytest.mark.asyncio
async def test_telegram_group_role_lookup_is_cached_and_bounded(monkeypatch):
    adapter, queue = _telegram_role_adapter()
    monkeypatch.setattr(adapter, "_MEMBER_ROLE_CACHE_MAX_SIZE", 2)
    adapter.client.get_chat_member.side_effect = [
        _member_with_status("administrator"),
        _member_with_status("member"),
        _member_with_status("creator"),
    ]

    first = await _handle_update(
        adapter, queue, _telegram_group_update(user_id=42, update_id=1)
    )
    cached = await _handle_update(
        adapter, queue, _telegram_group_update(user_id=42, update_id=2)
    )
    assert first.platform_member_role == "admin"
    assert cached.platform_member_role == "admin"
    assert adapter.client.get_chat_member.await_count == 1

    await _handle_update(
        adapter, queue, _telegram_group_update(user_id=43, update_id=3)
    )
    await _handle_update(
        adapter, queue, _telegram_group_update(user_id=44, update_id=4)
    )

    assert adapter.client.get_chat_member.await_count == 3
    assert list(adapter._member_roles) == [(-1001, 43), (-1001, 44)]


@pytest.mark.asyncio
async def test_telegram_group_admin_role_stays_in_current_session(tmp_path):
    from astrbot.core.auth.service import AuthorizationService
    from astrbot.core.db.sqlite import SQLiteDatabase
    from tests.fixtures.auth import assert_platform_role_stays_in_session

    adapter, queue = _telegram_role_adapter()
    adapter.client.get_chat_member.return_value = _member_with_status("administrator")
    event = await _handle_update(adapter, queue, _telegram_group_update())
    assert event.platform_member_role == "admin"
    db = SQLiteDatabase(str(tmp_path / "telegram-auth.db"))
    await db.initialize()
    service = AuthorizationService(db)
    await service.start()
    try:
        await assert_platform_role_stays_in_session(
            service,
            platform_instance="telegram",
            sender_id="42",
            platform_role=event.platform_member_role,
            current_umo="telegram:GroupMessage:-1001",
            other_umo="telegram:GroupMessage:-2002",
        )
    finally:
        await service.close()
        await db.close()


@pytest.mark.asyncio
async def test_telegram_topic_with_missing_name_falls_back_to_group_name():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    update.message.chat.title = "Engineering"

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group is not None
    assert result.group.group_id == "-100123#42"
    assert result.group.group_name == "Engineering"


@pytest.mark.asyncio
async def test_telegram_regular_supergroup_message_uses_group_name():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update(chat_type="supergroup", chat_id=-100123)
    update.message.chat.title = "Engineering"
    update.message.chat.is_forum = False

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group is not None
    assert result.group.group_id == "-100123"
    assert result.group.group_name == "Engineering"


@pytest.mark.asyncio
async def test_telegram_forum_topic_name_is_learned_and_updated_from_events():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    created_update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    created_update.message.chat.title = "Engineering"
    created_update.message.chat.is_forum = True
    created_update.message.forum_topic_created = SimpleNamespace(name="Backend")

    created = await adapter.convert_message(created_update, _build_context())

    assert created is not None
    assert created.group is not None
    assert created.group.group_name == "Engineering-Backend"

    regular_update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    regular_update.message.chat.title = "Engineering"
    regular_update.message.chat.is_forum = True

    regular = await adapter.convert_message(regular_update, _build_context())

    assert regular is not None
    assert regular.group is not None
    assert regular.group.group_name == "Engineering-Backend"

    empty_edit_update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    empty_edit_update.message.chat.title = "Engineering"
    empty_edit_update.message.chat.is_forum = True
    empty_edit_update.message.forum_topic_edited = SimpleNamespace(name="   ")

    empty_edit = await adapter.convert_message(empty_edit_update, _build_context())

    assert empty_edit is not None
    assert empty_edit.group is not None
    assert empty_edit.group.group_name == "Engineering-Backend"

    edited_update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    edited_update.message.chat.title = "Engineering"
    edited_update.message.chat.is_forum = True
    edited_update.message.forum_topic_edited = SimpleNamespace(name="Platform")

    edited = await adapter.convert_message(edited_update, _build_context())

    assert edited is not None
    assert edited.group is not None
    assert edited.group.group_name == "Engineering-Platform"


@pytest.mark.asyncio
async def test_telegram_forum_topic_cache_evicts_oldest_entry():
    TelegramPlatformAdapter = _load_telegram_adapter()
    assert TelegramPlatformAdapter._FORUM_TOPIC_NAME_CACHE_MAX_SIZE == 1000
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    adapter._FORUM_TOPIC_NAME_CACHE_MAX_SIZE = 2

    for thread_id, topic_name in [(41, "One"), (42, "Two"), (43, "Three")]:
        update = create_mock_update(
            chat_type="supergroup",
            chat_id=-100123,
            message_thread_id=thread_id,
            is_topic_message=True,
        )
        update.message.chat.title = "Engineering"
        update.message.chat.is_forum = True
        update.message.forum_topic_created = SimpleNamespace(name=topic_name)
        await adapter.convert_message(update, _build_context())

    assert list(adapter._forum_topic_names) == [("-100123", 42), ("-100123", 43)]


@pytest.mark.asyncio
async def test_telegram_forum_topic_name_is_read_from_topic_root_reply():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    topic_root = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_id=42,
    ).message
    topic_root.forum_topic_created = SimpleNamespace(name="Backend")
    update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
        reply_to_message=topic_root,
    )
    update.message.chat.title = "Engineering"
    update.message.chat.is_forum = True

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group is not None
    assert result.group.group_name == "Engineering-Backend"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message_thread_id", "is_topic_message"),
    [(None, False), (1, True)],
)
async def test_telegram_general_forum_topic_without_known_name_uses_group_name(
    message_thread_id, is_topic_message
):
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=message_thread_id,
        is_topic_message=is_topic_message,
    )
    update.message.chat.title = "Engineering"
    update.message.chat.is_forum = True

    result = await adapter.convert_message(update, _build_context())

    assert result is not None
    assert result.group is not None
    assert result.group.group_id == "-100123"
    assert result.group.group_name == "Engineering"


@pytest.mark.asyncio
async def test_telegram_general_forum_topic_uses_observed_custom_name():
    TelegramPlatformAdapter = _load_telegram_adapter()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    edited_update = create_mock_update(chat_type="supergroup", chat_id=-100123)
    edited_update.message.chat.title = "Engineering"
    edited_update.message.chat.is_forum = True
    edited_update.message.forum_topic_edited = SimpleNamespace(name="Lobby")

    edited = await adapter.convert_message(edited_update, _build_context())

    assert edited is not None
    assert edited.group is not None
    assert edited.group.group_name == "Engineering-Lobby"

    regular_update = create_mock_update(chat_type="supergroup", chat_id=-100123)
    regular_update.message.chat.title = "Engineering"
    regular_update.message.chat.is_forum = True

    regular = await adapter.convert_message(regular_update, _build_context())

    assert regular is not None
    assert regular.group is not None
    assert regular.group.group_name == "Engineering-Lobby"


@pytest.mark.asyncio
async def test_telegram_get_group_keeps_forum_topic_name():
    TelegramPlatformAdapter = _load_telegram_adapter()
    TelegramPlatformEvent = _load_telegram_platform_event()
    adapter = TelegramPlatformAdapter(
        make_platform_config("telegram"),
        {},
        asyncio.Queue(),
    )
    update = create_mock_update(
        chat_type="supergroup",
        chat_id=-100123,
        message_thread_id=42,
        is_topic_message=True,
    )
    update.message.chat.title = "Engineering"
    update.message.chat.is_forum = True
    update.message.forum_topic_created = SimpleNamespace(name="Backend")
    message = await adapter.convert_message(update, _build_context())
    assert message is not None

    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = message
    event._client = SimpleNamespace(
        get_chat=AsyncMock(
            return_value=SimpleNamespace(title="Engineering 2", photo=None)
        ),
        get_chat_member_count=AsyncMock(return_value=24),
        get_chat_administrators=AsyncMock(return_value=[]),
    )

    group = await event.get_group()

    assert group is not None
    assert group.group_name == "Engineering 2-Backend"


@pytest.mark.asyncio
async def test_telegram_get_group_enriches_available_metadata():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = SimpleNamespace(
        get_chat=AsyncMock(
            return_value=SimpleNamespace(
                title="Engineering",
                photo=SimpleNamespace(big_file_id="photo-1"),
            )
        ),
        get_file=AsyncMock(
            return_value=SimpleNamespace(
                file_path="https://api.telegram.org/file/group.jpg"
            )
        ),
        get_chat_member_count=AsyncMock(return_value=24),
        get_chat_administrators=AsyncMock(
            return_value=[
                SimpleNamespace(status="creator", user=SimpleNamespace(id=1)),
                SimpleNamespace(status="administrator", user=SimpleNamespace(id=2)),
            ]
        ),
    )
    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = SimpleNamespace(
        group=Group(group_id="-100123#42", group_name="Cached title"),
        group_id="-100123#42",
    )
    event._client = client

    group = await event.get_group()

    assert group is not None
    assert group.group_id == "-100123#42"
    assert group.group_name == "Engineering"
    assert group.group_avatar == "https://api.telegram.org/file/group.jpg"
    assert group is not event.message_obj.group
    assert group.member_count == 24
    assert group.group_owner == "1"
    assert group.group_admins == ["2"]
    assert group.members is None
    client.get_chat.assert_awaited_once_with(chat_id=-100123)
    client.get_chat_member_count.assert_awaited_once_with(chat_id=-100123)
    client.get_chat_administrators.assert_awaited_once_with(chat_id=-100123)


@pytest.mark.asyncio
async def test_telegram_get_group_keeps_basic_metadata_when_apis_fail():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = SimpleNamespace(
        get_chat=AsyncMock(side_effect=RuntimeError("chat unavailable")),
        get_chat_member_count=AsyncMock(side_effect=RuntimeError("count unavailable")),
        get_chat_administrators=AsyncMock(
            side_effect=RuntimeError("administrators unavailable")
        ),
    )
    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = SimpleNamespace(
        group=Group(group_id="-100123#42", group_name="Cached title"),
        group_id="-100123#42",
    )
    event._client = client

    group = await event.get_group()

    assert group is not event.message_obj.group
    assert group == Group(group_id="-100123#42", group_name="Cached title")


@pytest.mark.asyncio
async def test_telegram_get_group_joins_relative_avatar_with_file_base_url():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = SimpleNamespace(
        base_file_url="https://api.telegram.org/file/botTESTTOKEN",
        get_chat=AsyncMock(
            return_value=SimpleNamespace(
                title="Engineering",
                photo=SimpleNamespace(big_file_id="photo-1"),
            )
        ),
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="photos/group.jpg")),
        get_chat_member_count=AsyncMock(return_value=3),
        get_chat_administrators=AsyncMock(return_value=[]),
    )
    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = SimpleNamespace(
        group=Group(group_id="-100123", group_name="Cached title"),
        group_id="-100123",
    )
    event._client = client

    group = await event.get_group()

    assert (
        group.group_avatar
        == "https://api.telegram.org/file/botTESTTOKEN/photos/group.jpg"
    )


@pytest.mark.asyncio
async def test_telegram_get_group_leaves_avatar_none_when_file_path_unusable():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = SimpleNamespace(
        get_chat=AsyncMock(
            return_value=SimpleNamespace(
                title="Engineering",
                photo=SimpleNamespace(big_file_id="photo-1"),
            )
        ),
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="photos/group.jpg")),
        get_chat_member_count=AsyncMock(return_value=3),
        get_chat_administrators=AsyncMock(return_value=[]),
    )
    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = SimpleNamespace(
        group=Group(group_id="-100123", group_name="Cached title"),
        group_id="-100123",
    )
    event._client = client

    group = await event.get_group()

    assert group.group_avatar is None


@pytest.mark.asyncio
async def test_telegram_get_group_does_not_use_topic_name_for_other_group():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(title="Other", photo=None)),
        get_chat_member_count=AsyncMock(return_value=2),
        get_chat_administrators=AsyncMock(return_value=[]),
    )
    event = TelegramPlatformEvent.__new__(TelegramPlatformEvent)
    event.message_obj = SimpleNamespace(
        group=Group(group_id="-100123#42", group_name="Engineering-Backend"),
        group_id="-100123#42",
        _telegram_topic_name="Backend",
    )
    event._client = client

    group = await event.get_group(group_id="-100999")

    assert group.group_id == "-100999"
    assert group.group_name == "Other"


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [None, "audio", "photo", "document", "video"])
@pytest.mark.parametrize(
    ("text", "ranges", "expected", "names"),
    [
        ("😀 @test_bot hello", [(2, 9)], "😀  hello", ["test_bot"]),
        (
            "@test_bot hello @test_bot!",
            [(0, 9), (16, 9)],
            " hello !",
            ["test_bot", "test_bot"],
        ),
        (
            "😀@other@test_bot🚀@TEST_BOT",
            [(1, 6), (7, 9), (17, 9)],
            "😀@other🚀",
            ["other", "test_bot", "TEST_BOT"],
        ),
        ("@test_bot@test_bot", [(0, 9), (9, 9)], "", ["test_bot", "test_bot"]),
        (
            "@test_bot x @other",
            [(12, 6), (0, 9), (0, 9)],
            " x @other",
            ["other", "test_bot", "test_bot"],
        ),
        ("😀 untouched\n text 🚀", [], "😀 untouched\n text 🚀", []),
    ],
)
async def test_telegram_real_entities_preserve_text(
    media, text, ranges, expected, names
):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    entities = [
        MessageEntity.adjust_message_entities_to_utf_16(
            text, [MessageEntity("mention", offset, length)]
        )[0]
        for offset, length in ranges
    ]
    content = {"text": text, "entities": entities}
    if media:
        attachments = {
            "audio": Audio("file", "unique", 1),
            "photo": [PhotoSize("file", "unique", 1, 1)],
            "document": Document("file", "unique"),
            "video": Video("file", "unique", 1, 1, 1),
        }
        content = {
            "caption": text,
            "caption_entities": entities,
            media: attachments[media],
        }
    message = Message(
        message_id=1,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(42, "Alice", False),
        **content,
    )
    parser = message.parse_caption_entity if media else message.parse_entity
    assert [parser(entity)[1:] for entity in entities] == names

    context = _build_context()
    result = await adapter.convert_message(Update(1, message=message), context)

    assert result is not None
    assert result.message_str == expected
    for part in result.message:
        if isinstance(part, Comp.Mention):
            expected_target = (
                str(context.bot.id)
                if part.name and part.name.lower() == context.bot.username.lower()
                else part.name
            )
            assert part.target == expected_target
    rendered = "".join(
        f"@{part.name}"
        if isinstance(part, Comp.Mention)
        else part.text
        if isinstance(part, Comp.Plain)
        else ""
        for part in result.message
    )
    assert rendered == text


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [False, True])
@pytest.mark.parametrize(
    ("offset", "length"),
    [
        (-1, 9),
        (99, 9),
        (3, 99),
        (3, 0),
        (3, -1),
        (1, 11),
        (0, 1),
        (4, 8),
        (0, 12),
        (13, 5),
    ],
)
async def test_telegram_malformed_entities_leave_original_text(caption, offset, length):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    text = "😀 @test_bot hello"
    entities = [MessageEntity("mention", offset, length), MessageEntity("bold", 3, 9)]
    content = {"text": text, "entities": entities}
    if caption:
        content = {
            "caption": text,
            "caption_entities": entities,
            "photo": [PhotoSize("file", "unique", 1, 1)],
        }
    message = Message(
        message_id=1,
        date=datetime.now(),
        chat=Chat(-10001, "group"),
        from_user=User(42, "Alice", False),
        **content,
    )

    result = await adapter.convert_message(Update(1, message=message), _build_context())

    assert result is not None
    assert result.message_str == text
    assert not any(isinstance(part, Comp.Mention) for part in result.message)


def _real_contract_update(
    field: str = "message",
    *,
    update_id: int = 1,
    connection_id: str = "connection:a",
    **message_fields,
) -> Update:
    user = {"id": 99, "first_name": "Customer", "is_bot": False}
    chat = {"id": 99, "type": "private"}
    message = {
        "message_id": update_id,
        "date": 1_700_000_000,
        "chat": chat,
        "from": user,
        "text": "hello",
        "message_thread_id": 42,
        "is_topic_message": True,
    }
    if field in {"channel_post", "edited_channel_post"}:
        message["chat"] = {"id": -10099, "type": "channel", "title": "News"}
        message["sender_chat"] = message["chat"]
        message.pop("from")
    if field in {"business_message", "edited_business_message"}:
        message["business_connection_id"] = connection_id
    message.update(message_fields)
    if field == "callback_query":
        return Update.de_json(
            {
                "update_id": update_id,
                "callback_query": {
                    "id": "callback-1",
                    "from": user,
                    "chat_instance": "instance",
                    "data": "ab1_token",
                    "message": message,
                },
            },
            bot=None,
        )
    return Update.de_json({"update_id": update_id, field: message}, bot=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "target", "sender", "message_type"),
    [
        ("message", "99#42", "99", MessageType.FRIEND_MESSAGE),
        ("channel_post", "-10099#42", "-10099", MessageType.GROUP_MESSAGE),
        (
            "business_message",
            "business:connection%3Aa:99#42",
            "99",
            MessageType.FRIEND_MESSAGE,
        ),
    ],
)
async def test_telegram_update_supported_variants(field, target, sender, message_type):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    update = _real_contract_update(field)

    message = await adapter.convert_message(update, _build_context())

    assert message is not None
    assert message.type == message_type
    assert message.session_id == target
    assert message.sender.user_id == sender
    assert message.message_str == "hello"
    assert message.raw_message is update
    assert adapter.create_event(message).route_identity.target_id == target


def _ignored_telegram_updates() -> dict[str, Update]:
    user = {"id": 99, "first_name": "Alice", "is_bot": False}
    chat = {"id": 99, "type": "private"}
    member = {"status": "member", "user": user}
    member_change = {
        "chat": chat,
        "from": user,
        "date": 1,
        "old_chat_member": member,
        "new_chat_member": member,
    }
    boost_source = {"source": "premium", "user": user}
    payloads = {
        "inline_query": {"id": "q", "from": user, "query": "q", "offset": ""},
        "chosen_inline_result": {"result_id": "r", "from": user, "query": "q"},
        "callback_query": {
            "id": "q",
            "from": user,
            "chat_instance": "c",
            "message": _real_contract_update().message.to_dict(),
        },
        "shipping_query": {
            "id": "q",
            "from": user,
            "invoice_payload": "p",
            "shipping_address": dict.fromkeys(
                [
                    "country_code",
                    "state",
                    "city",
                    "street_line1",
                    "street_line2",
                    "post_code",
                ],
                "x",
            ),
        },
        "pre_checkout_query": {
            "id": "q",
            "from": user,
            "currency": "USD",
            "total_amount": 1,
            "invoice_payload": "p",
        },
        "poll": {
            "id": "p",
            "question": "q",
            "options": [],
            "total_voter_count": 0,
            "is_closed": False,
            "is_anonymous": True,
            "type": "regular",
            "allows_multiple_answers": False,
            "allows_revoting": False,
            "members_only": False,
        },
        "poll_answer": {
            "poll_id": "p",
            "option_ids": [],
            "option_persistent_ids": [],
            "user": user,
        },
        "my_chat_member": member_change,
        "chat_member": member_change,
        "chat_join_request": {
            "chat": chat,
            "from": user,
            "user_chat_id": 99,
            "date": 1,
        },
        "chat_boost": {
            "chat": chat,
            "boost": {
                "boost_id": "b",
                "add_date": 1,
                "expiration_date": 2,
                "source": boost_source,
            },
        },
        "removed_chat_boost": {
            "chat": chat,
            "boost_id": "b",
            "remove_date": 1,
            "source": boost_source,
        },
        "message_reaction": {
            "chat": chat,
            "message_id": 1,
            "date": 1,
            "old_reaction": [],
            "new_reaction": [],
            "user": user,
        },
        "message_reaction_count": {
            "chat": chat,
            "message_id": 1,
            "date": 1,
            "reactions": [],
        },
        "business_connection": {
            "id": "b",
            "user": user,
            "user_chat_id": 99,
            "date": 1,
            "is_enabled": True,
        },
        "deleted_business_messages": {
            "business_connection_id": "b",
            "chat": chat,
            "message_ids": [1],
        },
        "purchased_paid_media": {"from": user, "paid_media_payload": "p"},
        "managed_bot": {"user": user, "bot": {**user, "is_bot": True}},
    }
    updates = {
        field: Update.de_json({"update_id": 1, field: payload}, bot=None)
        for field, payload in payloads.items()
    }
    for field in (
        "edited_message",
        "edited_channel_post",
        "edited_business_message",
        "guest_message",
    ):
        updates[field] = _real_contract_update(
            field, guest_query_id="guest-query" if field == "guest_message" else None
        )
    return updates


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(_ignored_telegram_updates()))
async def test_telegram_update_ignored_variants(field):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.handle_msg = AsyncMock()
    update = _ignored_telegram_updates()[field]

    assert await adapter.convert_message(update, _build_context()) is None
    await adapter.message_handler(update, _build_context())

    adapter.handle_msg.assert_not_awaited()
    assert not adapter._media_group_tasks


def test_telegram_update_handler_and_matrix_cover_ptb_types():
    from telegram.ext import MessageHandler, filters

    adapter_type = _load_telegram_adapter()
    with patch.dict(
        adapter_type.__init__.__globals__,
        {"filters": filters, "TelegramMessageHandler": MessageHandler},
    ):
        adapter = adapter_type(make_platform_config("telegram"), {}, asyncio.Queue())
    handler = adapter.application.add_handler.call_args.args[0]
    supported = adapter_type.run.__globals__["TELEGRAM_ALLOWED_UPDATES"]
    ignored = _ignored_telegram_updates()
    assert set(supported) | set(ignored) == set(Update.ALL_TYPES)
    message_supported = adapter_type.__init__.__globals__["TELEGRAM_MESSAGE_UPDATES"]
    for field in message_supported:
        assert handler.check_update(_real_contract_update(field))
    callback_handler = adapter.application.add_handler.call_args_list[0].args[0]
    assert callback_handler.check_update(_real_contract_update("callback_query"))
    for update in ignored.values():
        assert not handler.check_update(update)


@pytest.mark.asyncio
async def test_telegram_polling_allowed_updates_are_explicit(monkeypatch):
    seen: list[dict[str, str]] = []
    webhook_params: list[dict[str, str]] = []
    polled = asyncio.Event()

    async def handle(method, req, _poll_idx):
        if method == "deleteWebhook":
            webhook_params.append(_tg_params(req))
            return _tg_ok(True)
        if method == "getUpdates":
            seen.append(_tg_params(req))
            polled.set()
            await asyncio.sleep(5)
            return _tg_ok([])
        return None

    _patch_telegram_transport(monkeypatch, handle)
    adapter = _make_real_telegram_adapter()
    task = asyncio.create_task(adapter.run())
    try:
        await asyncio.wait_for(polled.wait(), timeout=5)
        assert json.loads(seen[0]["allowed_updates"]) == [
            "message",
            "channel_post",
            "business_message",
            "callback_query",
        ]
        assert seen[0]["timeout"] == "10"
        assert webhook_params[0]["drop_pending_updates"] == "true"
    finally:
        await adapter.terminate()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_telegram_update_duplicate_and_edit_replays_do_not_dispatch_twice():
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.handle_msg = AsyncMock()
    update = _real_contract_update()
    await adapter.message_handler(update, _build_context())
    await adapter.message_handler(update, _build_context())
    await adapter.message_handler(
        _real_contract_update("edited_message", update_id=2), _build_context()
    )
    assert adapter.handle_msg.await_count == 1
    adapter._UPDATE_REPLAY_CACHE_SIZE = 2
    for update_id in (3, 4):
        await adapter.message_handler(
            _real_contract_update(update_id=update_id), _build_context()
        )
    assert list(adapter._seen_update_ids) == [3, 4]


def _interaction_adapter():
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client = MockTelegramBuilder.create_bot()
    adapter.client.id = 12345678
    adapter.client.send_message.return_value = SimpleNamespace(message_id=44)
    return adapter


def _callback_update(
    token: str,
    *,
    update_id: int = 10,
    user_id: int = 99,
    chat_id: int = 99,
    chat_type: str = "private",
    is_forum: bool = False,
    message_thread_id: int | None = None,
    is_topic_message: bool = False,
):
    message = SimpleNamespace(
        message_id=44,
        chat=SimpleNamespace(id=chat_id, type=chat_type, is_forum=is_forum),
        message_thread_id=message_thread_id,
        is_topic_message=is_topic_message,
        business_connection_id=None,
    )
    query = SimpleNamespace(
        id=f"query-{update_id}",
        data=token,
        message=message,
        from_user=SimpleNamespace(id=user_id, username="alice", full_name="Alice"),
    )
    return SimpleNamespace(update_id=update_id, callback_query=query)


@pytest.mark.asyncio
async def test_telegram_interactive_send_binds_tokens_and_callback_is_one_shot():
    adapter = _interaction_adapter()
    receipt = await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
        allowed_user_ids=[99],
    )

    assert receipt.success
    assert receipt.message_ids == ("44",)
    token = next(iter(adapter._callback_bindings))
    await adapter.callback_query_handler(_callback_update(token), _build_context())
    event = await adapter._event_queue.get()
    callback = event.get_extra("telegram_callback")
    assert isinstance(callback, TelegramCallbackEvent)
    assert callback.data == "confirm"
    assert callback.message_id == "44"
    assert not adapter._callback_bindings

    await adapter.callback_query_handler(
        _callback_update(token, update_id=11), _build_context()
    )
    assert adapter.client.answer_callback_query.await_count == 2
    assert adapter._event_queue.empty()


@pytest.mark.asyncio
async def test_telegram_general_topic_callback_matches_message_target():
    adapter = _interaction_adapter()
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="-10001",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
    )
    token = next(iter(adapter._callback_bindings))

    await adapter.callback_query_handler(
        _callback_update(
            token,
            chat_id=-10001,
            chat_type="supergroup",
            is_forum=True,
            message_thread_id=1,
            is_topic_message=True,
        ),
        _build_context(),
    )

    event = await adapter._event_queue.get()
    callback = event.get_extra("telegram_callback")
    assert isinstance(callback, TelegramCallbackEvent)
    assert callback.data == "confirm"
    assert event.get_session_id() == "-10001"
    assert event.get_group_id() == "-10001"


@pytest.mark.asyncio
async def test_telegram_general_topic_callback_accepts_an_explicit_topic_one_target():
    adapter = _interaction_adapter()
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="-10001#1",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
    )
    token = next(iter(adapter._callback_bindings))

    await adapter.callback_query_handler(
        _callback_update(
            token,
            chat_id=-10001,
            chat_type="supergroup",
            is_forum=True,
            message_thread_id=1,
            is_topic_message=True,
        ),
        _build_context(),
    )

    event = await adapter._event_queue.get()
    callback = event.get_extra("telegram_callback")
    assert isinstance(callback, TelegramCallbackEvent)
    assert callback.data == "confirm"
    assert event.get_session_id() == "-10001"


@pytest.mark.asyncio
async def test_telegram_callback_rejects_unauthorized_actor_and_expired_token():
    adapter = _interaction_adapter()
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
        allowed_user_ids=[99],
        ttl_seconds=1,
    )
    token = next(iter(adapter._callback_bindings))
    await adapter.callback_query_handler(
        _callback_update(token, user_id=100), _build_context()
    )
    assert adapter._event_queue.empty()
    assert token in adapter._callback_bindings

    await adapter.callback_query_handler(
        _callback_update(token, user_id=99, update_id=12), _build_context()
    )
    assert not adapter._event_queue.empty()
    assert not adapter._callback_bindings

    await adapter.callback_query_handler(
        _callback_update(token, user_id=99, update_id=13), _build_context()
    )
    assert adapter._event_queue.qsize() == 1

    adapter = _interaction_adapter()
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
    )
    token = next(iter(adapter._callback_bindings))
    adapter._callback_bindings[token] = replace(
        adapter._callback_bindings[token], expires_at=0
    )
    await adapter.callback_query_handler(_callback_update(token), _build_context())
    assert adapter._event_queue.empty()
    assert not adapter._callback_bindings


@pytest.mark.asyncio
async def test_telegram_interactive_send_failure_removes_callback_bindings():
    adapter = _interaction_adapter()
    adapter.client.send_message.side_effect = RuntimeError("network")
    receipt = await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
    )
    assert not receipt.success
    assert not adapter._callback_bindings


@pytest.mark.asyncio
async def test_telegram_callback_pruning_handles_mixed_ttl_order():
    adapter = _interaction_adapter()
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Long-lived",
        buttons=[[{"text": "One", "value": "one"}]],
        ttl_seconds=3600,
    )
    long_token = next(iter(adapter._callback_bindings))
    await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Short-lived",
        buttons=[[{"text": "Two", "value": "two"}]],
        ttl_seconds=1,
    )
    short_token = next(
        token for token in adapter._callback_bindings if token != long_token
    )
    adapter._callback_bindings[short_token] = replace(
        adapter._callback_bindings[short_token], expires_at=0
    )

    adapter._prune_callback_bindings()

    assert list(adapter._callback_bindings) == [long_token]


@pytest.mark.asyncio
async def test_telegram_interactive_input_rejects_invalid_ids_and_large_button_sets():
    adapter = _interaction_adapter()
    with pytest.raises(OneBotActionValidationError):
        adapter._normalize_allowed_users([None])
    with pytest.raises(OneBotActionValidationError):
        adapter._normalize_allowed_roles(["owner"])
    with pytest.raises(OneBotActionValidationError):
        await adapter.invoke_capability(
            TELEGRAM_CAPABILITY_NAME,
            "send_interactive",
            target="99",
            text="Too many",
            buttons=[[{"text": "x", "value": str(index)} for index in range(2049)]],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"sender_business_bot": {"id": 12, "first_name": "Bot", "is_bot": True}},
        {"from": {"id": 100, "first_name": "Owner", "is_bot": False}},
        {"from": None},
        {"business_connection_id": None},
        {"chat": {"id": 99, "type": "group"}},
    ],
)
async def test_telegram_business_update_rejects_outgoing_or_unroutable_messages(fields):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.handle_msg = AsyncMock()
    update = _real_contract_update("business_message", **fields)
    await adapter.message_handler(update, _build_context())
    adapter.handle_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_update_sender_chat_takes_precedence_over_fake_user():
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    update = _real_contract_update(
        "message",
        chat={"id": -10099, "type": "supergroup", "title": "Group"},
        sender_chat={"id": -10099, "type": "supergroup", "title": "Group"},
    )
    message = await adapter.convert_message(update, _build_context())
    assert message is not None
    assert message.sender.user_id == "-10099"
    assert message.sender.nickname == "Group"


@pytest.mark.asyncio
async def test_telegram_business_reply_proactive_typing_and_start_keep_namespace(
    tmp_path,
):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client = MockTelegramBuilder.create_bot()
    update = _real_contract_update("business_message")
    message = await adapter.convert_message(update, _build_context())
    assert message is not None
    event = adapter.create_event(message)
    ordinary = await adapter.convert_message(_real_contract_update(), _build_context())
    assert ordinary is not None
    assert event.unified_msg_origin != adapter.create_event(ordinary).unified_msg_origin
    path = tmp_path / "report.txt"
    path.write_text("report")
    await event.send(
        MessageChain(
            [Comp.Plain("reply"), Comp.File(file=str(path), name="report.txt")]
        )
    )
    await adapter.send_by_session(
        MessageSession.from_str(event.unified_msg_origin),
        MessageChain([Comp.Plain("proactive")]),
    )
    await event.send_typing()
    for method in (
        adapter.client.send_message,
        adapter.client.send_document,
        adapter.client.send_chat_action,
    ):
        for api_call in method.await_args_list:
            assert api_call.kwargs["chat_id"] == "99"
            assert api_call.kwargs["message_thread_id"] == "42"
            assert api_call.kwargs["business_connection_id"] == "connection:a"
    context = _build_context()
    context.bot.send_message = AsyncMock()
    await adapter.start(update, context)
    assert (
        context.bot.send_message.await_args.kwargs["business_connection_id"]
        == "connection:a"
    )
    await event.react("👍")
    adapter.client.set_message_reaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_business_streaming_preserves_identity_on_media_and_edits(
    tmp_path,
):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client = MockTelegramBuilder.create_bot()
    adapter.client.send_message.return_value = SimpleNamespace(message_id=100)
    message = await adapter.convert_message(
        _real_contract_update("business_message"), _build_context()
    )
    assert message is not None
    path = tmp_path / "report.txt"
    path.write_text("report")

    async def generator():
        yield MessageChain([Comp.Plain("first")])
        yield MessageChain(
            [Comp.Plain(" second"), Comp.File(file=str(path), name="report.txt")]
        )

    event = adapter.create_event(message)
    with patch.dict(
        event.send_streaming.__globals__,
        {
            "telegramify_markdown": SimpleNamespace(
                convert=lambda text: (text, [object()]),
                entities_to_markdownv2=lambda plain, entities: plain + "!",
            )
        },
    ):
        await event.send_streaming(generator())
    adapter.client.send_message_draft.assert_not_awaited()
    assert adapter.client.edit_message_text.await_count == 2
    for method in (
        adapter.client.send_message,
        adapter.client.send_document,
        adapter.client.send_chat_action,
        adapter.client.edit_message_text,
    ):
        for api_call in method.await_args_list:
            assert api_call.kwargs["chat_id"] == "99"
            assert api_call.kwargs["business_connection_id"] == "connection:a"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["message", "channel_post", "business_message"])
async def test_telegram_update_albums_use_supported_message_fields(field):
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.media_group_timeout = 0.01
    adapter.handle_msg = AsyncMock()
    context = _build_context()
    for update_id in (1, 1, 2):
        update = _real_contract_update(
            field,
            update_id=update_id,
            text=None,
            caption="caption" if update_id == 1 else None,
            media_group_id="album",
            photo=[
                {
                    "file_id": str(update_id),
                    "file_unique_id": str(update_id),
                    "width": 1,
                    "height": 1,
                }
            ],
        )
        await adapter.message_handler(update, context)
    await asyncio.gather(*adapter._media_group_tasks.values())
    adapter.handle_msg.assert_awaited_once()
    message = adapter.handle_msg.await_args.args[0]
    assert message.message_str == "caption"
    assert sum(isinstance(item, Comp.Image) for item in message.message) == 2


@pytest.mark.asyncio
async def test_telegram_business_albums_separate_connections():
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    for update_id, connection_id in enumerate(("one", "two"), 1):
        await adapter.message_handler(
            _real_contract_update(
                "business_message",
                update_id=update_id,
                connection_id=connection_id,
                media_group_id="same",
            ),
            _build_context(),
        )
    assert len(adapter._media_group_tasks) == 2
    await adapter._cleanup_media_groups()


@pytest.mark.asyncio
async def test_telegram_preserves_mention_on_whitespace_only_text():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Mention(target="alice", name="alice"), Comp.Plain("  ")]),
        "123456",
    )

    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.kwargs["text"].strip() == "@alice"


@pytest.mark.asyncio
async def test_telegram_skips_blank_plain_and_whitespace_chunks():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    limit = TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    body = "A" * (limit + 10)

    result = await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain(
            [
                Comp.Plain("  "),
                Comp.Plain(body),
                Comp.Plain(" " * 4),
            ]
        ),
        "123456",
    )

    sent = [call.kwargs["text"] for call in client.send_message.await_args_list]
    assert sent == [body[:limit], body[limit:]]
    assert "reply_markup" not in client.send_message.await_args.kwargs
    assert result.message_count == 2


@pytest.mark.asyncio
async def test_telegram_skips_whitespace_only_split_chunk():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    limit = TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    body = "A" * limit + "   "

    result = await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Plain(body)]),
        "123456",
    )

    sent = [call.kwargs["text"] for call in client.send_message.await_args_list]
    assert sent == [body[:limit]]
    assert result.message_count == 1


@pytest.mark.asyncio
async def test_telegram_message_count_fallback_ignores_blank_chunks():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace()
    limit = TelegramPlatformEvent.MAX_MESSAGE_LENGTH
    body = "A" * limit + " " * limit + "B" * 10

    result = await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Plain(body)]),
        "123456",
    )

    sent = [call.kwargs["text"] for call in client.send_message.await_args_list]
    assert sent == [body[:limit], body[-10:]]
    assert result.message_ids == ()
    assert result.message_count == 2


def _real_content_update(**message_fields) -> Update:
    return Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "date": 1_700_000_000,
                "chat": {"id": 99, "type": "private"},
                "from": {"id": 99, "first_name": "Customer", "is_bot": False},
                **message_fields,
            },
        },
        bot=None,
    )


@pytest.mark.asyncio
async def test_telegram_inbound_location_venue_and_dice_components():
    adapter = _load_telegram_adapter()(
        make_platform_config("telegram"), {}, asyncio.Queue()
    )
    adapter.client = MockTelegramBuilder.create_bot()

    location_message = await adapter.convert_message(
        _real_content_update(location={"latitude": 52.52, "longitude": 13.405}),
        _build_context(),
    )
    assert location_message is not None
    assert location_message.message_str == ""
    location = location_message.message[0]
    assert isinstance(location, Comp.Location)
    assert location.lat == pytest.approx(52.52)
    assert location.lon == pytest.approx(13.405)
    assert location.title == ""
    assert location.content == ""

    venue_message = await adapter.convert_message(
        _real_content_update(
            venue={
                "location": {"latitude": 52.52, "longitude": 13.405},
                "title": "Museum",
                "address": "1 Main St",
            }
        ),
        _build_context(),
    )
    assert venue_message is not None
    assert venue_message.message_str == ""
    venue = venue_message.message[0]
    assert isinstance(venue, Comp.Location)
    assert venue.title == "Museum"
    assert venue.content == "1 Main St"

    dice_message = await adapter.convert_message(
        _real_content_update(dice={"emoji": "🎲", "value": 4}),
        _build_context(),
    )
    assert dice_message is not None
    assert dice_message.message_str == ""
    assert isinstance(dice_message.message[0], Comp.Dice)


@pytest.mark.asyncio
async def test_telegram_send_with_client_sends_location_venue_and_dice():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_location.side_effect = [
        SimpleNamespace(message_id=81),
        SimpleNamespace(message_id=83),
    ]
    client.send_venue.return_value = SimpleNamespace(message_id=82)
    client.send_dice.return_value = SimpleNamespace(message_id=84)

    result = await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain(
            [
                Comp.Location(lat=1.25, lon=2.5),
                Comp.Location(lat=3.5, lon=4.25, title="Museum", content="1 Main St"),
                Comp.Location(lat=5.0, lon=6.0, title="Only title"),
                Comp.Dice(),
            ]
        ),
        "123",
    )

    assert [item.kwargs for item in client.send_location.await_args_list] == [
        {"latitude": 1.25, "longitude": 2.5, "chat_id": "123"},
        {"latitude": 5.0, "longitude": 6.0, "chat_id": "123"},
    ]
    client.send_venue.assert_awaited_once_with(
        latitude=3.5,
        longitude=4.25,
        title="Museum",
        address="1 Main St",
        chat_id="123",
    )
    client.send_dice.assert_awaited_once_with(chat_id="123")
    assert result.message_ids == ("81", "82", "83", "84")


@pytest.mark.asyncio
async def test_telegram_streaming_chain_items_send_location_and_dice():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    appended: list[str] = []

    await event._process_chain_items(
        MessageChain([Comp.Location(lat=1.5, lon=2.5), Comp.Dice()]),
        {"chat_id": "123"},
        "123",
        None,
        appended.append,
    )

    client.send_location.assert_awaited_once_with(
        latitude=1.5, longitude=2.5, chat_id="123"
    )
    client.send_dice.assert_awaited_once_with(chat_id="123")
    assert appended == []


@pytest.mark.asyncio
async def test_telegram_streaming_chain_items_flush_only_before_media():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    event = TelegramPlatformEvent("msg", MagicMock(), MagicMock(), "session", client)
    appended: list[str] = []
    flushed: list[bool] = []

    async def before_media() -> bool:
        flushed.append(True)
        return True

    await event._process_chain_items(
        MessageChain([Comp.Plain("hello"), Comp.Reply(id="1"), Comp.Plain(" tail")]),
        {"chat_id": "123"},
        "123",
        None,
        appended.append,
        before_media,
    )

    assert appended == ["hello", " tail"]
    assert flushed == []

    client.send_location.return_value = SimpleNamespace(message_id=1)
    await event._process_chain_items(
        MessageChain([Comp.Plain("media"), Comp.Location(lat=1.5, lon=2.5)]),
        {"chat_id": "123"},
        "123",
        None,
        appended.append,
        before_media,
    )

    assert flushed == [True]
    assert appended == ["hello", " tail", "media"]


@pytest.mark.asyncio
async def test_telegram_reply_with_non_numeric_id_omits_reply_parameters():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()

    await TelegramPlatformEvent.send_with_client(
        client,
        MessageChain([Comp.Reply(id="not-a-number", chain=[]), Comp.Plain("hi")]),
        "123",
    )

    client.send_message.assert_awaited_once_with(
        text="hi", parse_mode="MarkdownV2", chat_id="123"
    )


@pytest.mark.asyncio
async def test_telegram_voice_fallback_caption_truncates_and_sends_overflow_text():
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_message.return_value = SimpleNamespace(message_id=92)
    client.send_document.return_value = SimpleNamespace(message_id=91)
    caption = "A" * TelegramPlatformEvent.MAX_CAPTION_LENGTH + "overflow tail"
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )

    class FakeBadRequest(Exception):
        def __init__(self, message: str):
            super().__init__(message)
            self.message = message

    client.send_voice.side_effect = FakeBadRequest("Voice_messages_forbidden")
    with patch.object(tg_event_module, "BadRequest", FakeBadRequest):
        result = await TelegramPlatformEvent._send_voice_with_fallback(
            client,
            "voice.wav",
            {"chat_id": "123"},
            caption=caption,
        )

    client.send_document.assert_awaited_once_with(
        document="voice.wav",
        caption="A" * TelegramPlatformEvent.MAX_CAPTION_LENGTH,
        chat_id="123",
    )
    client.send_message.assert_awaited_once_with(text="overflow tail", chat_id="123")
    assert result.message_id == 91


@pytest.mark.asyncio
async def test_telegram_album_caption_truncates_and_sends_overflow_after_album(
    tmp_path,
):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_media_group.return_value = [
        SimpleNamespace(message_id=101),
        SimpleNamespace(message_id=102),
    ]
    client.send_message.return_value = SimpleNamespace(message_id=103)
    first = Comp.Image(file="first.jpg")
    second = Comp.Image(file="second.jpg")
    first_path = tmp_path / "first.jpg"
    second_path = tmp_path / "second.jpg"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    caption = "B" * TelegramPlatformEvent.MAX_CAPTION_LENGTH + "tail"
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )

    with patch.object(
        type(first),
        "convert_to_file_path",
        AsyncMock(side_effect=[str(first_path), str(second_path)]),
    ):
        result = await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([first, second, Comp.Plain(caption)]),
            "123",
        )

    assert [
        item.kwargs["caption"]
        for item in tg_event_module.InputMediaPhoto.call_args_list[-2:]
    ] == ["B" * TelegramPlatformEvent.MAX_CAPTION_LENGTH, None]
    client.send_message.assert_awaited_once_with(text="tail", chat_id="123")
    assert result.message_ids == ("101", "102", "103")


@pytest.mark.asyncio
async def test_telegram_send_with_client_batches_mixed_media_album(tmp_path):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_media_group.return_value = [
        SimpleNamespace(message_id=1),
        SimpleNamespace(message_id=2),
        SimpleNamespace(message_id=3),
    ]
    photo_path = tmp_path / "photo.jpg"
    video_path = tmp_path / "clip.mp4"
    document_path = tmp_path / "report.txt"
    for path, content in (
        (photo_path, b"photo"),
        (video_path, b"video"),
        (document_path, b"report"),
    ):
        path.write_bytes(content)
    photo = Comp.Image(file="photo.jpg")
    video = Comp.Video(file="clip.mp4")
    document = Comp.File(file="report.txt", name="report.txt")
    tg_event_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_event"
    )

    with (
        patch.object(
            type(photo),
            "convert_to_file_path",
            AsyncMock(return_value=str(photo_path)),
        ),
        patch.object(
            type(video),
            "convert_to_file_path",
            AsyncMock(return_value=str(video_path)),
        ),
        patch.object(
            type(document),
            "get_file",
            AsyncMock(return_value=str(document_path)),
        ),
    ):
        result = await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([photo, video, document, Comp.Plain("caption")]),
            "123",
        )

    media = client.send_media_group.await_args.kwargs["media"]
    assert len(media) == 3
    assert tg_event_module.InputMediaPhoto.call_args.kwargs["caption"] == "caption"
    assert tg_event_module.InputMediaVideo.call_args.kwargs["caption"] is None
    assert tg_event_module.InputMediaDocument.call_args.kwargs["caption"] is None
    client.send_photo.assert_not_awaited()
    client.send_video.assert_not_awaited()
    client.send_document.assert_not_awaited()
    assert result.message_ids == ("1", "2", "3")


@pytest.mark.asyncio
async def test_telegram_media_album_excludes_animation_and_falls_back(tmp_path):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    client.send_photo.return_value = SimpleNamespace(message_id=201)
    client.send_animation.return_value = SimpleNamespace(message_id=202)
    photo_path = tmp_path / "photo.jpg"
    gif_path = tmp_path / "anim.gif"
    photo_path.write_bytes(b"photo")
    gif_path.write_bytes(b"GIF89a")
    photo = Comp.Image(file="photo.jpg")
    animation = Comp.Image(file="anim.gif", _type="animation")

    with patch.object(
        type(photo),
        "convert_to_file_path",
        AsyncMock(side_effect=[str(photo_path), str(gif_path)]),
    ):
        result = await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([photo, animation, Comp.Plain("caption")]),
            "123",
        )

    client.send_media_group.assert_not_awaited()
    client.send_photo.assert_awaited_once_with(
        photo=str(photo_path), caption="caption", chat_id="123"
    )
    client.send_animation.assert_awaited_once_with(
        animation=str(gif_path), chat_id="123"
    )
    assert result.message_ids == ("201", "202")


@pytest.mark.asyncio
async def test_telegram_album_failure_falls_back_from_failed_chunk(tmp_path):
    TelegramPlatformEvent = _load_telegram_platform_event()
    client = MockTelegramBuilder.create_bot()
    paths = []
    images = []
    for index in range(12):
        path = tmp_path / f"image-{index}.jpg"
        path.write_bytes(b"image")
        paths.append(str(path))
        images.append(Comp.Image(file=f"image-{index}.jpg"))
    client.send_media_group.side_effect = [
        [SimpleNamespace(message_id=100 + index) for index in range(10)],
        Exception("media group failed"),
    ]
    client.send_photo.side_effect = [
        SimpleNamespace(message_id=201),
        SimpleNamespace(message_id=202),
    ]

    with patch.object(
        type(images[0]),
        "convert_to_file_path",
        AsyncMock(side_effect=paths),
    ):
        result = await TelegramPlatformEvent.send_with_client(
            client,
            MessageChain([*images, Comp.Plain("caption")]),
            "123",
        )

    assert client.send_media_group.await_count == 2
    assert client.send_photo.await_count == 2
    assert all(
        "caption" not in item.kwargs for item in client.send_photo.await_args_list
    )
    assert result.message_ids == (
        *(str(100 + index) for index in range(10)),
        "201",
        "202",
    )


@pytest.mark.asyncio
async def test_telegram_interactive_url_button_skips_callback_binding():
    adapter = _interaction_adapter()
    receipt = await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "send_interactive",
        target="99",
        text="Docs",
        buttons=[
            [
                {"text": "Docs", "url": "https://example.com"},
                {"text": "Yes", "value": "confirm"},
            ]
        ],
    )

    assert receipt.success
    assert len(adapter._callback_bindings) == 1
    tg_adapter_module = _load_telegram_module(
        "astrbot.core.platform.sources.telegram.tg_adapter"
    )
    url_button, callback_button = (
        item.kwargs
        for item in tg_adapter_module.InlineKeyboardButton.call_args_list[-2:]
    )
    assert url_button == {"text": "Docs", "url": "https://example.com"}
    assert callback_button["text"] == "Yes"
    assert callback_button["callback_data"].startswith("ab1_")


@pytest.mark.asyncio
async def test_telegram_interactive_button_requires_exactly_one_target():
    adapter = _interaction_adapter()
    invalid_rows = (
        [[{"text": "No target"}]],
        [[{"text": "Both", "value": "v", "url": "https://example.com"}]],
        [[{"text": "Bad scheme", "url": "ftp://example.com"}]],
        [[{"text": "Script", "url": "javascript:alert(1)"}]],
        [[{"text": "Whitespace", "url": "https://example.com/a b"}]],
    )
    for buttons in invalid_rows:
        with pytest.raises(OneBotActionValidationError):
            await adapter.invoke_capability(
                TELEGRAM_CAPABILITY_NAME,
                "send_interactive",
                target="99",
                text="Docs",
                buttons=buttons,
            )


@pytest.mark.asyncio
async def test_telegram_answer_callback_passes_show_alert():
    adapter = _interaction_adapter()

    result = await adapter.invoke_capability(
        TELEGRAM_CAPABILITY_NAME,
        "answer_callback",
        callback_id="query-1",
        text="Heads up",
        show_alert=True,
    )

    assert result is True
    adapter.client.answer_callback_query.assert_awaited_once_with(
        callback_query_id="query-1",
        text="Heads up",
        show_alert=True,
    )


@pytest.mark.asyncio
async def test_telegram_answer_callback_rejects_non_boolean_show_alert():
    adapter = _interaction_adapter()

    with pytest.raises(OneBotActionValidationError):
        await adapter.invoke_capability(
            TELEGRAM_CAPABILITY_NAME,
            "answer_callback",
            callback_id="query-1",
            show_alert="yes",
        )
