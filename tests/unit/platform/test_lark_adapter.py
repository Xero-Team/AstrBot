import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import astrbot.api.message_components as Comp
import astrbot.core.platform.sources.lark.lark_adapter as lark_adapter_module
import astrbot.core.platform.sources.lark.lark_event as lark_event_module
from astrbot.api.platform import MessageType
from astrbot.core.platform.sources.lark.lark_adapter import LarkPlatformAdapter
from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent
from astrbot.core.utils.session_lock import SessionLockManager

pytestmark = pytest.mark.platform


def _adapter() -> LarkPlatformAdapter:
    adapter = LarkPlatformAdapter.__new__(LarkPlatformAdapter)
    adapter.bot_name = "astrbot"
    adapter.bot_open_id = "bot-open"
    adapter.preferences = None
    adapter.event_id_timestamps = {}
    adapter._shutdown_event = asyncio.Event()
    adapter._background_tasks = set()
    adapter.lark_api = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(aget=AsyncMock()),
            )
        )
    )
    return adapter


def _receive_event(
    *,
    message_type: str = "text",
    content: str = '{"text":"hello"}',
    chat_type: str = "p2p",
    chat_id: str = "chat-1",
    parent_id: str | None = None,
    thread_id: str | None = None,
    root_id: str | None = None,
    sender_open_id: str | None = "user-open-1",
    sender_type: str | None = "user",
    mentions: list | None = None,
    message_id: str | None = "msg-1",
):
    sender = SimpleNamespace(
        sender_id=SimpleNamespace(open_id=sender_open_id),
    )
    if sender_type is not None:
        setattr(sender, "sender_type", sender_type)
    message = SimpleNamespace(
        create_time="1710000000123",
        chat_type=chat_type,
        chat_id=chat_id,
        parent_id=parent_id,
        thread_id=thread_id,
        root_id=root_id,
        mentions=mentions or [],
        content=content,
        message_type=message_type,
        message_id=message_id,
    )
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def _mock_lark_chat(adapter: LarkPlatformAdapter, chat_mode: str) -> None:
    adapter.lark_api.im.v1.chat = SimpleNamespace(
        aget=AsyncMock(
            return_value=SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(
                    name="Chat",
                    avatar=None,
                    owner_id=None,
                    user_manager_id_list=None,
                    user_count="2",
                    chat_mode=chat_mode,
                ),
            )
        )
    )


def _mock_lark_message_chat(
    adapter: LarkPlatformAdapter,
    chat_id: str,
    *,
    sender_open_id: str = "",
) -> None:
    adapter.lark_api.im.v1.message.aget = AsyncMock(
        return_value=SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(
                items=[
                    SimpleNamespace(
                        chat_id=chat_id,
                        sender=SimpleNamespace(
                            id=sender_open_id,
                            id_type="open_id",
                        ),
                    )
                ]
            ),
        )
    )


async def _drain_background_tasks(adapter: LarkPlatformAdapter) -> None:
    if adapter._background_tasks:
        await asyncio.gather(*list(adapter._background_tasks))


def test_lark_parse_post_content_flattens_nested_and_mixed_components():
    adapter = _adapter()

    result = adapter._parse_post_content(
        {
            "content": [
                [{"tag": "text", "text": "hello"}],
                {"tag": "img", "image_key": "img-1"},
                "skip-me",
                [{"tag": "a", "text": "Doc", "href": "https://example.com"}],
            ]
        }
    )

    assert result == [
        {"tag": "text", "text": "hello"},
        {"tag": "text", "text": "\n"},
        {"tag": "img", "image_key": "img-1"},
        {"tag": "text", "text": "\n"},
        {"tag": "text", "text": "\n"},
        {"tag": "a", "text": "Doc", "href": "https://example.com"},
    ]


@pytest.mark.asyncio
async def test_lark_parse_post_prefers_content_v2_for_md_tags():
    adapter = _adapter()

    components = await adapter._parse_post_or_image_message_components(
        message_id="msg-post-v2",
        message_type="post",
        content={
            "title": "Title",
            "content": [[{"tag": "text", "text": "converted"}]],
            "content_v2": [
                [{"tag": "md", "text": "**bold**"}],
                [{"tag": "hr"}],
            ],
        },
        at_map={},
        tracked_paths=[],
    )

    assert [component.text for component in components] == [
        "Title",
        "\n",
        "**bold**",
        "\n",
        "---",
    ]


@pytest.mark.asyncio
async def test_lark_parse_post_supports_code_block_emotion_hr_and_md_tags():
    adapter = _adapter()

    components = await adapter._parse_post_or_image_message_components(
        message_id="msg-post-tags",
        message_type="post",
        content={
            "title": "",
            "content": [
                [
                    {"tag": "code_block", "language": "PYTHON", "text": "print(1)"},
                    {"tag": "emotion", "emoji_type": "SMILE"},
                    {"tag": "emotion"},
                    {"tag": "hr"},
                    {"tag": "md", "text": "**bold**"},
                    {"tag": "code_block", "language": "GO", "text": ""},
                ]
            ],
        },
        at_map={},
        tracked_paths=[],
    )

    assert [type(component) for component in components] == [Comp.Plain] * 5
    assert [component.text for component in components] == [
        "```PYTHON\nprint(1)\n```",
        "[SMILE]",
        "[emotion]",
        "---",
        "**bold**",
    ]
    assert (
        adapter._build_message_str_from_components(components, preserve_whitespace=True)
        == "```PYTHON\nprint(1)\n```[SMILE][emotion]---**bold**"
    )


def test_lark_post_preserves_title_paragraphs_and_indentation():
    adapter = _adapter()

    result = adapter._parse_post_content(
        {
            "title": "Report",
            "content": [
                [{"tag": "text", "text": "    ABC"}, {"tag": "text", "text": "123"}],
                [],
                [{"tag": "text", "text": "    "}, {"tag": "text", "text": "1.item  "}],
            ],
        }
    )
    components = [Comp.Plain(item["text"]) for item in result]

    assert (
        adapter._build_message_str_from_components(components, preserve_whitespace=True)
        == "Report\n    ABC123\n\n    1.item  "
    )


def test_lark_post_title_only_has_no_trailing_break():
    adapter = _adapter()

    result = adapter._parse_post_content({"title": "Title only", "content": []})
    components = [Comp.Plain(item["text"]) for item in result]

    assert (
        adapter._build_message_str_from_components(components, preserve_whitespace=True)
        == "Title only"
    )


def test_lark_build_message_str_skips_leading_self_mention_after_whitespace():
    adapter = _adapter()
    components = [
        Comp.Plain("   "),
        Comp.Mention(target="bot-open", name="astrbot"),
        Comp.Plain("hi"),
    ]

    assert (
        adapter._build_message_str_from_components(
            components,
            bot_self_id="bot-open",
            preserve_whitespace=True,
        )
        == "   hi"
    )


@pytest.mark.asyncio
async def test_lark_parse_message_components_text_dispatches_mentions_and_plain_text():
    adapter = _adapter()

    components = await adapter._parse_message_components(
        message_id="msg-text",
        message_type="text",
        content={"text": " hello @_user_1 world "},
        at_map={"@_user_1": Comp.Mention(target="ou_1", name="Alice")},
    )

    assert [type(component) for component in components] == [
        Comp.Plain,
        Comp.Mention,
        Comp.Plain,
    ]
    assert adapter._build_message_str_from_components(components) == (
        "hello @Alice world"
    )


def test_lark_build_message_str_skips_leading_self_mention_by_id():
    adapter = _adapter()
    components = [
        Comp.Mention(target="bot-open", name="astrbot"),
        Comp.Plain("hi"),
    ]

    assert (
        adapter._build_message_str_from_components(
            components,
            bot_self_id="bot-open",
            bot_name="astrbot",
        )
        == "hi"
    )
    assert [type(component) for component in components] == [Comp.Mention, Comp.Plain]


def test_lark_build_message_str_skips_leading_self_mention_by_name():
    adapter = _adapter()
    components = [
        Comp.Mention(target="", name="astrbot"),
        Comp.Plain("help"),
    ]

    assert (
        adapter._build_message_str_from_components(
            components,
            bot_self_id="bot-open",
            bot_name="astrbot",
        )
        == "help"
    )


def test_lark_build_message_str_keeps_non_self_and_quoted_mentions():
    adapter = _adapter()
    components = [
        Comp.Mention(target="ou_1", name="Alice"),
        Comp.Plain("hi"),
        Comp.Mention(target="bot-open", name="astrbot"),
    ]

    assert (
        adapter._build_message_str_from_components(
            components,
            bot_self_id="bot-open",
            bot_name="astrbot",
        )
        == "@Alice hi @astrbot"
    )
    assert adapter._build_message_str_from_components(components) == (
        "@Alice hi @astrbot"
    )


def test_lark_parse_text_treats_all_placeholder_as_mention_all():
    adapter = _adapter()
    components = adapter._parse_text_message_components(
        {"text": "hello @_all world"},
        {},
    )

    assert [type(component) for component in components] == [
        Comp.Plain,
        Comp.MentionAll,
        Comp.Plain,
    ]
    assert adapter._build_message_str_from_components(components) == "hello @all world"


def test_lark_build_at_map_maps_at_all_mention_to_mention_all():
    adapter = _adapter()
    at_map = adapter._build_at_map(
        [SimpleNamespace(key="@_all", id=None, name="所有人")]
    )

    assert isinstance(at_map["@_all"], Comp.MentionAll)


def test_lark_parse_text_at_all_without_mention_entry_is_mention_all():
    adapter = _adapter()
    components = adapter._parse_text_message_components(
        {"text": "@_all hello"},
        {},
    )

    assert [type(component) for component in components] == [
        Comp.MentionAll,
        Comp.Plain,
    ]
    assert components[1].text == "hello"


def test_lark_parse_text_does_not_split_at_all_prefixed_identifier():
    adapter = _adapter()
    components = adapter._parse_text_message_components(
        {"text": "@_all_employees hello"},
        {},
    )

    assert components == [Comp.Plain("@_all_employees hello")]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["@_all", "all"])
async def test_lark_parse_post_at_all_placeholder_is_mention_all(user_id):
    adapter = _adapter()
    components = await adapter._parse_post_or_image_message_components(
        message_id="msg-all",
        message_type="post",
        content={
            "content": [
                [
                    {"tag": "at", "user_id": user_id},
                    {"tag": "text", "text": "hi"},
                ]
            ]
        },
        at_map={},
        tracked_paths=[],
    )

    assert [type(component) for component in components] == [
        Comp.MentionAll,
        Comp.Plain,
    ]


@pytest.mark.asyncio
async def test_lark_convert_msg_maps_at_all_mentions_to_mention_all():
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    event = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                create_time="1710000000123",
                chat_type="group",
                chat_id="chat-group-1",
                parent_id=None,
                mentions=[SimpleNamespace(key="@_all", id=None, name="所有人")],
                content='{"text":"@_all hello"}',
                message_type="text",
                message_id="msg-at-all",
            ),
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="user-open-1"),
            ),
        )
    )

    await adapter.convert_msg(event)

    abm = adapter.handle_msg.await_args.args[0]
    assert any(isinstance(part, Comp.MentionAll) for part in abm.message)
    assert "@_all" not in abm.message_str
    assert "hello" in abm.message_str
    assert all("@_all" not in getattr(part, "text", "") for part in abm.message)


@pytest.mark.asyncio
async def test_lark_parse_post_at_all_is_mention_all():
    adapter = _adapter()
    components = await adapter._parse_post_or_image_message_components(
        message_id="msg-all",
        message_type="post",
        content={
            "content": [
                [
                    {"tag": "at", "user_id": "all"},
                    {"tag": "text", "text": "hi"},
                ]
            ]
        },
        at_map={},
        tracked_paths=[],
    )

    assert [type(component) for component in components] == [
        Comp.MentionAll,
        Comp.Plain,
    ]


@pytest.mark.asyncio
async def test_lark_convert_mention_all_uses_user_id_all():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    result = await LarkMessageEvent._convert_to_lark(
        MessageChain(chain=[Comp.MentionAll(), Comp.Plain("hi")]),
        None,
    )

    assert result == [
        [
            {"tag": "at", "user_id": "all", "style": []},
            {"tag": "md", "text": "hi"},
        ]
    ]


@pytest.mark.asyncio
async def test_lark_convert_mention_target_all_is_plain_text():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    result = await LarkMessageEvent._convert_to_lark(
        MessageChain(chain=[Comp.Mention(target="all"), Comp.Plain("hi")]),
        None,
    )

    assert result == [
        [
            {"tag": "md", "text": "@all"},
            {"tag": "md", "text": "hi"},
        ]
    ]


@pytest.mark.asyncio
async def test_lark_parse_message_components_post_parses_mentions_links_and_images():
    adapter = _adapter()

    async def fake_download_message_resource(**kwargs):
        assert kwargs == {
            "message_id": "msg-1",
            "file_key": "img-1",
            "resource_type": "image",
        }
        return b"image-bytes"

    adapter._download_message_resource = fake_download_message_resource

    components = await adapter._parse_message_components(
        message_id="msg-1",
        message_type="post",
        content={
            "content": [
                [
                    {"tag": "at", "user_id": "ou_1"},
                    {"tag": "text", "text": " hello "},
                    {
                        "tag": "a",
                        "text": "Doc",
                        "href": "https://example.com/docs",
                    },
                    {"tag": "img", "image_key": "img-1"},
                ]
            ]
        },
        at_map={"ou_1": Comp.Mention(target="ou_1", name="Alice")},
    )

    assert [type(component) for component in components] == [
        Comp.Mention,
        Comp.Plain,
        Comp.Plain,
        Comp.Image,
    ]
    assert components[0].target == "ou_1"
    assert components[0].name == "Alice"
    assert components[1].text == " hello "
    assert components[2].text == "Doc(https://example.com/docs)"
    assert components[3].file == ""
    await components[3]._resolve_deferred_source()
    assert components[3].file.startswith("base64://")
    assert adapter._build_message_str_from_components(components) == (
        "@Alice hello Doc(https://example.com/docs) [image]"
    )


@pytest.mark.asyncio
async def test_lark_parse_message_components_file_requires_message_id_and_file_key():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock()

    no_message_id = await adapter._parse_message_components(
        message_id=None,
        message_type="file",
        content={"file_key": "file-1", "file_name": "report.pdf"},
        at_map={},
    )
    no_file_key = await adapter._parse_message_components(
        message_id="msg-1",
        message_type="file",
        content={"file_name": "report.pdf"},
        at_map={},
    )

    assert no_message_id == []
    assert no_file_key == []
    adapter._download_file_resource_to_temp.assert_not_called()


@pytest.mark.asyncio
async def test_lark_parse_message_components_file_resolves_lazily_and_tracks_path():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock(
        return_value="C:/tmp/report.pdf"
    )
    tracked_paths: list[str] = []

    components = await adapter._parse_message_components(
        message_id="msg-file",
        message_type="file",
        content={"file_key": "file-1", "file_name": "report.pdf"},
        at_map={},
        temporary_file_paths=tracked_paths,
    )

    assert len(components) == 1
    assert isinstance(components[0], Comp.File)
    adapter._download_file_resource_to_temp.assert_not_awaited()
    await components[0]._resolve_file_if_needed()
    assert components[0].file_ == "C:/tmp/report.pdf"
    assert tracked_paths == ["C:/tmp/report.pdf"]


@pytest.mark.asyncio
async def test_lark_parse_message_components_audio_keeps_lazy_record():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock(return_value="/tmp/audio.opus")

    components = await adapter._parse_message_components(
        message_id="msg-2",
        message_type="audio",
        content={"file_key": "audio-1"},
        at_map={},
    )

    assert len(components) == 1
    assert isinstance(components[0], Comp.Record)
    assert components[0].file == ""
    adapter._download_file_resource_to_temp.assert_not_awaited()


@pytest.mark.asyncio
async def test_lark_parse_message_components_audio_requires_file_key():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock()

    components = await adapter._parse_message_components(
        message_id="msg-audio",
        message_type="audio",
        content={},
        at_map={},
    )

    assert components == []
    adapter._download_file_resource_to_temp.assert_not_awaited()


@pytest.mark.asyncio
async def test_lark_parse_message_components_image_and_media_require_message_id(
    monkeypatch,
):
    adapter = _adapter()
    adapter._download_message_resource = AsyncMock()
    adapter._download_file_resource_to_temp = AsyncMock()
    logger_error = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", logger_error)

    image_components = await adapter._parse_message_components(
        message_id=None,
        message_type="image",
        content={"image_key": "img-1"},
        at_map={},
    )
    media_components = await adapter._parse_message_components(
        message_id=None,
        message_type="post",
        content={"content": [[{"tag": "media", "file_key": "media-1"}]]},
        at_map={},
    )

    assert image_components == []
    assert media_components == []
    adapter._download_message_resource.assert_not_awaited()
    adapter._download_file_resource_to_temp.assert_not_awaited()
    assert logger_error.call_count == 2


@pytest.mark.asyncio
async def test_lark_parse_standalone_image_keeps_lazy_failure_as_empty_source():
    adapter = _adapter()
    adapter._download_message_resource = AsyncMock(return_value=None)

    components = await adapter._parse_message_components(
        message_id="msg-image",
        message_type="image",
        content={"image_key": "image-1"},
        at_map={},
    )

    assert len(components) == 1
    assert isinstance(components[0], Comp.Image)
    adapter._download_message_resource.assert_not_awaited()
    await components[0]._resolve_deferred_source()
    assert components[0].file == ""


@pytest.mark.asyncio
async def test_lark_parse_post_media_resolves_lazily_and_tracks_path():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock(
        return_value="C:/tmp/post-video.mp4"
    )
    tracked_paths: list[str] = []

    components = await adapter._parse_message_components(
        message_id="msg-post",
        message_type="post",
        content={
            "content": [
                [
                    {
                        "tag": "media",
                        "file_key": "media-1",
                        "file_name": "clip.mp4",
                    }
                ]
            ]
        },
        at_map={},
        temporary_file_paths=tracked_paths,
    )

    assert len(components) == 1
    assert isinstance(components[0], Comp.Video)
    adapter._download_file_resource_to_temp.assert_not_awaited()
    await components[0]._resolve_deferred_source()
    assert components[0].file == "C:/tmp/post-video.mp4"
    assert tracked_paths == ["C:/tmp/post-video.mp4"]


@pytest.mark.asyncio
async def test_lark_parse_media_resolves_lazily_and_requires_file_key():
    adapter = _adapter()
    adapter._download_file_resource_to_temp = AsyncMock(return_value="C:/tmp/video.mp4")
    tracked_paths: list[str] = []

    missing_key = await adapter._parse_message_components(
        message_id="msg-media",
        message_type="media",
        content={"file_name": "clip.mp4"},
        at_map={},
    )
    components = await adapter._parse_message_components(
        message_id="msg-media",
        message_type="media",
        content={"file_key": "media-1", "file_name": "clip.mp4"},
        at_map={},
        temporary_file_paths=tracked_paths,
    )

    assert missing_key == []
    assert len(components) == 1
    assert isinstance(components[0], Comp.Video)
    await components[0]._resolve_deferred_source()
    assert components[0].file == "C:/tmp/video.mp4"
    assert tracked_paths == ["C:/tmp/video.mp4"]


@pytest.mark.asyncio
async def test_lark_parse_unknown_message_type_logs_and_returns_empty_components(
    monkeypatch,
):
    adapter = _adapter()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    components = await adapter._parse_message_components(
        message_id="msg-unknown",
        message_type="unsupported",
        content={"text": "ignored"},
        at_map={},
    )

    assert components == []
    logger_warning.assert_called_once()
    assert "msg-unknown" in logger_warning.call_args.args
    assert "unsupported" in logger_warning.call_args.args


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message_type", "placeholder"),
    [
        ("sticker", "[sticker]"),
        ("interactive", "[interactive card]"),
        ("share_chat", "[shared chat]"),
        ("share_user", "[shared user]"),
        ("system", "[system message]"),
        ("merge_forward", "[merged forward]"),
    ],
)
async def test_lark_parse_known_unsupported_message_type_degrades_to_placeholder(
    message_type,
    placeholder,
    monkeypatch,
):
    adapter = _adapter()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    components = await adapter._parse_message_components(
        message_id="msg-placeholder",
        message_type=message_type,
        content={},
        at_map={},
    )

    assert [component.text for component in components] == [placeholder]
    assert all(isinstance(component, Comp.Plain) for component in components)
    logger_warning.assert_called_once()
    assert "msg-placeholder" in logger_warning.call_args.args
    assert message_type in logger_warning.call_args.args


@pytest.mark.asyncio
async def test_lark_build_reply_from_parent_id_builds_reply_chain_from_message():
    adapter = _adapter()
    parent_message = SimpleNamespace(
        message_id="parent-1",
        sender=SimpleNamespace(id="open-parent-123456"),
        create_time=1710000000123,
        body=SimpleNamespace(content='{"text":"hello @_user_1"}'),
        msg_type="text",
        mentions=[
            SimpleNamespace(
                key="@_user_1",
                id=SimpleNamespace(open_id="ou_1"),
                name="Alice",
            )
        ],
    )
    adapter.lark_api.im.v1.message.aget = AsyncMock(
        return_value=SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(items=[parent_message]),
            code=0,
            msg="ok",
        )
    )

    reply, quoted_type = await adapter._build_reply_from_parent_id("parent-1")

    assert reply is not None
    assert quoted_type == "text"
    assert reply.id == "parent-1"
    assert reply.sender_id == "open-parent-123456"
    assert reply.sender_nickname == "open-par"
    assert reply.time == 1710000000
    assert reply.message_str == "hello @Alice"
    assert reply.text == "hello @Alice"
    assert [type(component) for component in reply.chain] == [Comp.Plain, Comp.Mention]


@pytest.mark.asyncio
async def test_lark_build_reply_from_parent_id_falls_back_to_lightweight_reply_on_timeout():
    adapter = _adapter()
    adapter.lark_api.im.v1.message.aget = AsyncMock(side_effect=TimeoutError)

    reply, quoted_type = await adapter._build_reply_from_parent_id("parent-timeout")

    assert reply is not None
    assert quoted_type == ""
    assert reply.id == "parent-timeout"
    assert not reply.chain
    assert reply.message_str == ""


@pytest.mark.asyncio
async def test_lark_convert_msg_builds_group_message_with_reply_and_self_mention():
    adapter = _adapter()
    adapter._build_reply_from_parent_id = AsyncMock(
        return_value=(
            Comp.Reply(
                id="parent-1",
                chain=[Comp.Plain("quoted")],
                sender_id="open-parent",
                sender_nickname="open-par",
                time=1,
                message_str="quoted",
                text="quoted",
            ),
            "text",
        )
    )
    adapter.handle_msg = AsyncMock()
    event = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                create_time="1710000000123",
                chat_type="group",
                chat_id="chat-group-1",
                parent_id="parent-1",
                mentions=[
                    SimpleNamespace(
                        key="@_user_1",
                        id=SimpleNamespace(open_id="bot-open"),
                        name="astrbot",
                    )
                ],
                content='{"text":"@_user_1 hi"}',
                message_type="text",
                message_id="msg-1",
            ),
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="user-open-1"),
            ),
        )
    )

    await adapter.convert_msg(event)

    adapter._build_reply_from_parent_id.assert_awaited_once()
    assert adapter._build_reply_from_parent_id.await_args.args[0] == "parent-1"
    assert adapter._build_reply_from_parent_id.await_args.args[1] == []
    adapter.handle_msg.assert_awaited_once()
    abm = adapter.handle_msg.await_args.args[0]
    assert abm.type == MessageType.GROUP_MESSAGE
    assert abm.group_id == "chat-group-1"
    assert abm.session_id == "chat-group-1"
    assert abm.self_id == "bot-open"
    assert abm.sender.user_id == "user-open-1"
    assert abm.message_id == "msg-1"
    assert [type(component) for component in abm.message] == [
        Comp.Reply,
        Comp.Mention,
        Comp.Plain,
    ]
    assert abm.message[1].target == "bot-open"
    assert abm.message[1].name == "astrbot"
    assert abm.message_str == "hi"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "not-json",
        "[]",
    ],
)
async def test_lark_convert_msg_rejects_bad_message_content(
    monkeypatch,
    content,
):
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    log_mock = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", log_mock)

    event = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                create_time="1710000000123",
                chat_type="p2p",
                chat_id="chat-1",
                parent_id=None,
                mentions=[],
                content=content,
                message_type="text",
                message_id="msg-1",
            ),
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="user-open-1"),
            ),
        )
    )

    await adapter.convert_msg(event)

    adapter.handle_msg.assert_not_awaited()
    log_mock.assert_called_once()


@pytest.mark.asyncio
async def test_lark_convert_msg_returns_when_sender_or_message_id_missing(monkeypatch):
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    logger_error = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", logger_error)

    event_missing_message_id = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                create_time="1710000000123",
                chat_type="p2p",
                chat_id="chat-1",
                parent_id=None,
                mentions=[],
                content='{"text":"hello"}',
                message_type="text",
                message_id=None,
            ),
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="user-open-1"),
            ),
        )
    )
    event_missing_sender = SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                create_time="1710000000123",
                chat_type="p2p",
                chat_id="chat-1",
                parent_id=None,
                mentions=[],
                content='{"text":"hello"}',
                message_type="text",
                message_id="msg-2",
            ),
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id=None),
            ),
        )
    )

    await adapter.convert_msg(event_missing_message_id)
    await adapter.convert_msg(event_missing_sender)

    adapter.handle_msg.assert_not_awaited()
    assert logger_error.call_count == 2


@pytest.mark.asyncio
async def test_lark_handle_webhook_event_deduplicates_and_dispatches_supported_events(
    monkeypatch,
):
    adapter = _adapter()
    adapter.do_v2_msg_event = MagicMock()

    class FakeProcessor:
        def __init__(self, callback):
            self.callback = callback

        def type(self):
            return lambda payload: {"parsed": payload}

        def do(self, data):
            self.callback(data)

    monkeypatch.setattr(
        lark_adapter_module,
        "P2ImMessageReceiveV1Processor",
        FakeProcessor,
    )

    payload = {
        "header": {
            "event_id": "evt-1",
            "event_type": "im.message.receive_v1",
        }
    }

    await adapter.handle_webhook_event(payload)
    await adapter.handle_webhook_event(payload)

    adapter.do_v2_msg_event.assert_called_once_with({"parsed": payload})


@pytest.mark.asyncio
async def test_lark_handle_webhook_event_swallows_processor_exceptions(monkeypatch):
    adapter = _adapter()

    class BrokenProcessor:
        def __init__(self, callback):
            self.callback = callback

        def type(self):
            raise RuntimeError("bad payload")

    monkeypatch.setattr(
        lark_adapter_module,
        "P2ImMessageReceiveV1Processor",
        BrokenProcessor,
    )

    await adapter.handle_webhook_event(
        {
            "header": {
                "event_id": "evt-2",
                "event_type": "im.message.receive_v1",
            }
        }
    )


@pytest.mark.asyncio
async def test_lark_download_file_resource_to_temp_returns_none_when_resource_missing():
    adapter = _adapter()
    adapter._download_message_resource = AsyncMock(return_value=None)

    result = await adapter._download_file_resource_to_temp(
        message_id="msg-3",
        file_key="file-3",
        message_type="file",
        file_name="report.pdf",
    )

    assert result is None
    adapter._download_message_resource.assert_awaited_once_with(
        message_id="msg-3",
        file_key="file-3",
        resource_type="file",
    )


@pytest.mark.asyncio
async def test_lark_webhook_callback_returns_500_when_server_missing():
    adapter = _adapter()
    adapter.webhook_server = None

    result = await adapter.webhook_callback(SimpleNamespace())

    assert result == ({"error": "Webhook server not initialized"}, 500)


def test_lark_clean_expired_events_drops_old_entries():
    adapter = _adapter()
    adapter.event_id_timestamps = {
        "old": 0.0,
        "fresh": 1_800_000_000.0,
    }

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(lark_adapter_module.time, "time", lambda: 1_800_001_000.0)
        adapter._clean_expired_events()

    assert adapter.event_id_timestamps == {"fresh": 1_800_000_000.0}


def test_lark_is_duplicate_event_records_new_ids_and_rejects_existing():
    adapter = _adapter()

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(lark_adapter_module.time, "time", lambda: 1234.0)
        assert adapter._is_duplicate_event("evt-1") is False
        assert adapter.event_id_timestamps["evt-1"] == 1234.0
        assert adapter._is_duplicate_event("evt-1") is True


@pytest.mark.asyncio
async def test_lark_run_webhook_logs_when_server_missing_or_uuid_missing(monkeypatch):
    adapter = _adapter()
    adapter.connection_mode = "webhook"
    adapter.webhook_server = None
    adapter.config = {}
    adapter._refresh_bot_info = AsyncMock()
    logger_error = MagicMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", logger_error)
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    await adapter.run()

    logger_error.assert_called_once()

    adapter.webhook_server = SimpleNamespace()
    logger_error.reset_mock()
    adapter.config = {}

    await adapter.run()

    logger_warning.assert_called_once()
    logger_error.assert_not_called()


@pytest.mark.asyncio
async def test_lark_run_socket_mode_refresh_failure_does_not_block_connect(monkeypatch):
    adapter = _adapter()
    adapter.connection_mode = "socket"
    adapter.client = SimpleNamespace(
        _connect=AsyncMock(),
        _conn=object(),
        _ping_loop=AsyncMock(),
    )
    adapter._refresh_bot_info = AsyncMock(side_effect=RuntimeError("bot info failed"))
    logger_error = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", logger_error)

    run_task = asyncio.create_task(adapter.run())
    await asyncio.sleep(0)

    adapter.client._connect.assert_awaited_once()
    adapter.client._ping_loop.assert_called_once()
    logger_error.assert_called_once()

    adapter._shutdown_event.set()
    await asyncio.wait_for(run_task, timeout=1)


@pytest.mark.asyncio
async def test_lark_socket_mode_keeps_running_until_terminated():
    adapter = _adapter()
    adapter.connection_mode = "socket"
    adapter.config = {"id": "lark-test", "lark_connection_mode": "socket"}
    adapter.client = SimpleNamespace(
        _connect=AsyncMock(),
        _conn=object(),
        _disconnect=AsyncMock(),
        _ping_loop=AsyncMock(),
    )
    adapter._refresh_bot_info = AsyncMock()

    run_task = asyncio.create_task(adapter.run())
    await asyncio.sleep(0)
    assert adapter.client._connect.await_count == 1
    assert adapter.client._ping_loop.call_count == 1
    assert run_task.done() is False

    await adapter.terminate()
    await asyncio.wait_for(run_task, timeout=1)

    adapter.client._disconnect.assert_awaited_once()
    assert adapter._shutdown_event.is_set()


@pytest.mark.asyncio
async def test_lark_socket_mode_stops_when_connect_leaves_connection_unset(
    monkeypatch,
):
    adapter = _adapter()
    adapter.connection_mode = "socket"
    adapter.config = {"id": "lark-test", "lark_connection_mode": "socket"}
    adapter.client = SimpleNamespace(
        _connect=AsyncMock(),
        _conn=None,
        _disconnect=AsyncMock(),
        _ping_loop=AsyncMock(),
    )
    adapter._refresh_bot_info = AsyncMock()
    logger_error = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "error", logger_error)

    await asyncio.wait_for(adapter.run(), timeout=1)

    adapter.client._connect.assert_awaited_once()
    adapter.client._ping_loop.assert_not_called()
    assert adapter._shutdown_event.is_set() is False
    assert any("长连接建立失败" in call.args[0] for call in logger_error.call_args_list)


@pytest.mark.asyncio
async def test_lark_webhook_mode_keeps_running_until_terminated():
    adapter = _adapter()
    adapter.connection_mode = "webhook"
    adapter.config = {
        "id": "lark-test",
        "lark_connection_mode": "webhook",
        "webhook_uuid": "uuid-1",
    }
    adapter.webhook_server = SimpleNamespace(_callback_tasks=set())
    adapter._refresh_bot_info = AsyncMock()

    run_task = asyncio.create_task(adapter.run())
    await asyncio.sleep(0)
    assert run_task.done() is False

    await adapter.terminate()
    await asyncio.wait_for(run_task, timeout=1)

    assert adapter._shutdown_event.is_set()


def test_lark_unified_webhook_requires_webhook_mode_and_uuid():
    adapter = _adapter()
    adapter.config = {"lark_connection_mode": "webhook", "webhook_uuid": "uuid-1"}
    assert adapter.unified_webhook() is True

    adapter.config = {"lark_connection_mode": "socket", "webhook_uuid": "uuid-1"}
    assert adapter.unified_webhook() is False

    adapter.config = {"lark_connection_mode": "webhook"}
    assert adapter.unified_webhook() is False


def test_lark_create_event_does_not_promote_group_roles():
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember

    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.group_id = "chat-1"
    message.session_id = "chat-1"
    message.sender = MessageMember("ou_1", "tester")
    message.raw_message = SimpleNamespace(sender=SimpleNamespace(role="owner"))
    message.message_str = "hello"
    message.message = []
    event = adapter.create_event(message)
    assert event.platform_member_role == "member"
    assert event.platform_role_source == "none"


def test_lark_temp_file_name_is_sanitized_and_bounded():
    import re
    from pathlib import Path

    from astrbot.core.platform.sources.lark.lark_adapter import _build_temp_file_name

    traversal = _build_temp_file_name("file", "../../evil.txt", ".bin")
    assert Path(traversal).name == traversal
    assert traversal.endswith(".txt")
    assert not traversal.endswith(".txt.txt")

    long_name = _build_temp_file_name("file", "a" * 300 + ".txt", ".bin")
    assert len(Path(long_name).stem) <= 80 + len("lark_file_") + 33
    assert long_name.endswith(".txt")
    assert re.search(r"[0-9a-f]{32}", long_name)

    no_extension = _build_temp_file_name("file", "notes", ".bin")
    assert no_extension.endswith(".bin")

    long_suffix = _build_temp_file_name("file", "clip." + "x" * 300, ".bin")
    assert len(long_suffix) < 200


@pytest.mark.asyncio
async def test_lark_streaming_card_returns_platform_send_result():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.send_result import PlatformSendResult
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    event = object.__new__(LarkMessageEvent)
    event.platform_meta = SimpleNamespace(id="lark", name="lark")
    event.route_identity = SimpleNamespace(target_id="chat-1")
    event.message_obj = SimpleNamespace(message_id="msg-1")
    event._metrics = None
    event._has_send_oper = False
    event._send_locks = None
    event._create_streaming_card = AsyncMock(return_value="card-1")
    event._send_card_message = AsyncMock(return_value=True)
    event._update_streaming_text = AsyncMock(return_value=True)
    event._close_streaming_mode = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Plain("hello")])

    result = await event.send_streaming(generator())

    assert isinstance(result, PlatformSendResult)
    assert result.success
    event._send_card_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_lark_streaming_sends_non_plain_components():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    event = object.__new__(LarkMessageEvent)
    event.platform_meta = SimpleNamespace(id="lark", name="lark")
    event.route_identity = SimpleNamespace(target_id="chat-1")
    event.message_obj = SimpleNamespace(message_id="msg-1")
    event._metrics = None
    event._has_send_oper = False
    event._send_locks = None
    event._send_reply = AsyncMock()

    async def generator():
        yield MessageChain([Comp.Image(file="https://example.com/a.png")])

    result = await event.send_streaming(generator())

    assert result is not None and result.success
    event._send_reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_lark_file_message_resolves_url_sources(monkeypatch):
    from astrbot.core.platform.sources.lark.lark_event import LarkMessageEvent

    file_comp = Comp.File(name="report.pdf", url="https://example.com/report.pdf")
    get_file = AsyncMock(return_value="/tmp/report.pdf")
    upload = AsyncMock(return_value="file-key")
    send_im = AsyncMock()
    monkeypatch.setattr(type(file_comp), "get_file", get_file)
    monkeypatch.setattr(LarkMessageEvent, "_upload_lark_file", upload)
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)

    await LarkMessageEvent._send_file_message(
        file_comp,
        SimpleNamespace(),
        reply_message_id="msg-1",
    )

    get_file.assert_awaited_once_with()
    upload.assert_awaited_once()
    assert upload.await_args.kwargs["path"] == "/tmp/report.pdf"
    send_im.assert_awaited_once()


@pytest.mark.asyncio
async def test_lark_reply_retries_connect_failures_and_reuses_request(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(lark_event_module, "asyncio", SimpleNamespace(sleep=sleep))
    success = SimpleNamespace(success=lambda: True, code=0, msg="success")
    reply = AsyncMock(
        side_effect=[
            httpx.ConnectError("connect failed"),
            httpx.ConnectTimeout("connect timeout"),
            success,
        ]
    )
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(areply=reply)))
    )

    result = await LarkMessageEvent._send_im_message(
        client,
        content='{"text":"hello"}',
        msg_type="text",
        reply_message_id="om_1",
    )

    assert result is True
    assert reply.await_count == 3
    requests = [call.args[0] for call in reply.await_args_list]
    assert len({id(request) for request in requests}) == 1
    assert len({request.request_body.uuid for request in requests}) == 1
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_lark_proactive_send_retries_connect_timeout_and_reuses_request(
    monkeypatch,
):
    sleep = AsyncMock()
    monkeypatch.setattr(lark_event_module, "asyncio", SimpleNamespace(sleep=sleep))
    success = SimpleNamespace(success=lambda: True, code=0, msg="success")
    create = AsyncMock(side_effect=[httpx.ConnectTimeout("timeout"), success])
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(acreate=create)))
    )

    result = await LarkMessageEvent._send_im_message(
        client,
        content='{"text":"hello"}',
        msg_type="text",
        receive_id="ou_user",
        receive_id_type="open_id",
    )

    assert result is True
    assert create.await_count == 2
    requests = [call.args[0] for call in create.await_args_list]
    assert requests[0] is requests[1]
    assert requests[0].request_body.uuid == requests[1].request_body.uuid
    assert sleep.await_count == 1


@pytest.mark.asyncio
async def test_lark_send_stops_after_two_connect_retries(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(lark_event_module, "asyncio", SimpleNamespace(sleep=sleep))
    create = AsyncMock(
        side_effect=[
            httpx.ConnectError("first"),
            httpx.ConnectError("second"),
            httpx.ConnectError("third"),
        ]
    )
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(acreate=create)))
    )

    with pytest.raises(httpx.ConnectError):
        await LarkMessageEvent._send_im_message(
            client,
            content='{"text":"hello"}',
            msg_type="text",
            receive_id="ou_user",
            receive_id_type="open_id",
        )

    assert create.await_count == 3
    assert sleep.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("read timeout"), TimeoutError("builtin timeout")],
)
async def test_lark_send_does_not_retry_non_connect_failures(error, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(lark_event_module, "asyncio", SimpleNamespace(sleep=sleep))
    reply = AsyncMock(side_effect=error)
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(areply=reply)))
    )

    with pytest.raises(type(error)):
        await LarkMessageEvent._send_im_message(
            client,
            content='{"text":"hello"}',
            msg_type="text",
            reply_message_id="om_1",
        )

    assert reply.await_count == 1
    sleep.assert_not_awaited()


def _event_with_send_locks(
    locks: SessionLockManager,
    *,
    group_id: str = "",
    sender_id: str | None = None,
) -> LarkMessageEvent:
    event = LarkMessageEvent.__new__(LarkMessageEvent)
    if sender_id is not None:
        event.message_obj = SimpleNamespace(
            type=MessageType.FRIEND_MESSAGE,
            group_id="",
            sender=SimpleNamespace(user_id=sender_id),
            message_id="om_1",
        )
        event.session = SimpleNamespace(session_id=sender_id)
    else:
        event.message_obj = SimpleNamespace(
            type=MessageType.GROUP_MESSAGE,
            group_id=group_id,
            sender=SimpleNamespace(user_id="ou_sender"),
            message_id="om_1",
        )
        event.session = SimpleNamespace(session_id=group_id)
    event._send_locks = locks
    event._bot = SimpleNamespace()
    return event


@pytest.mark.asyncio
async def test_lark_reply_send_lock_serializes_same_conversation():
    locks = SessionLockManager()
    event = _event_with_send_locks(locks, group_id="chat-1")
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def first() -> None:
        async with event._reply_send_lock():
            order.append("first-enter")
            entered.set()
            await release.wait()
            order.append("first-leave")

    async def second() -> None:
        await entered.wait()
        async with event._reply_send_lock():
            order.append("second-enter")

    first_task = asyncio.create_task(first())
    second_task = asyncio.create_task(second())
    await entered.wait()
    await asyncio.sleep(0)
    assert order == ["first-enter"]
    assert not second_task.done()
    release.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["first-enter", "first-leave", "second-enter"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender_id", "session_id", "expected_key"),
    [
        ("", "oc_chat1", "chat_id:oc_chat1"),
        ("ou_user", "ou_user", "open_id:ou_user"),
    ],
)
async def test_lark_p2p_notification_send_lock_matches_session_key(
    sender_id,
    session_id,
    expected_key,
):
    locks = SessionLockManager()
    event = _event_with_send_locks(locks, sender_id=sender_id)
    event.session.session_id = session_id
    event._extras = {
        "lark_proactive_reply": True,
        "lark_chat_id": "oc_chat1",
    }
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def session_lock_holder() -> None:
        async with locks.acquire_lock(expected_key):
            order.append("session-enter")
            entered.set()
            await release.wait()
            order.append("session-leave")

    async def notification_event() -> None:
        await entered.wait()
        async with event._reply_send_lock():
            order.append("event-enter")

    session_task = asyncio.create_task(session_lock_holder())
    event_task = asyncio.create_task(notification_event())
    await entered.wait()
    await asyncio.sleep(0)
    assert order == ["session-enter"]
    assert not event_task.done()
    release.set()
    await asyncio.gather(session_task, event_task)
    assert order == ["session-enter", "session-leave", "event-enter"]


@pytest.mark.asyncio
async def test_lark_reply_send_lock_allows_different_conversations():
    locks = SessionLockManager()
    first_event = _event_with_send_locks(locks, group_id="chat-1")
    second_event = _event_with_send_locks(locks, group_id="chat-2")
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def first() -> None:
        async with first_event._reply_send_lock():
            order.append("first-enter")
            entered.set()
            await release.wait()
            order.append("first-leave")

    async def second() -> None:
        await entered.wait()
        async with second_event._reply_send_lock():
            order.append("second-enter")

    first_task = asyncio.create_task(first())
    second_task = asyncio.create_task(second())
    await entered.wait()
    await asyncio.sleep(0)
    assert order == ["first-enter", "second-enter"]
    release.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["first-enter", "second-enter", "first-leave"]


@pytest.mark.asyncio
async def test_lark_send_reply_serializes_concurrent_sends(monkeypatch):
    locks = SessionLockManager()
    event = _event_with_send_locks(locks, sender_id="ou_user")
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_send_chain(message, lark_client, **kwargs):
        nonlocal calls
        calls += 1
        order.append(f"enter-{calls}")
        if calls == 1:
            entered.set()
            await release.wait()
        order.append(f"leave-{calls}")

    monkeypatch.setattr(LarkMessageEvent, "send_message_chain", fake_send_chain)

    async def send() -> None:
        from astrbot.core.message.message_event_result import MessageChain

        await event._send_reply(MessageChain([Comp.Plain("hello")]))

    first_task = asyncio.create_task(send())
    second_task = asyncio.create_task(send())
    await entered.wait()
    await asyncio.sleep(0)
    assert order == ["enter-1"]
    release.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["enter-1", "leave-1", "enter-2", "leave-2"]


@pytest.mark.asyncio
async def test_lark_convert_msg_skips_unknown_message_type_without_enqueue(monkeypatch):
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    await adapter.convert_msg(_receive_event(message_type="unsupported", content="{}"))

    adapter.handle_msg.assert_not_awaited()
    assert any(
        "msg-1" in call.args and "unsupported" in call.args
        for call in logger_warning.call_args_list
    )


@pytest.mark.asyncio
async def test_lark_convert_msg_commits_placeholder_for_known_unsupported_type():
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()

    await adapter.convert_msg(
        _receive_event(message_type="merge_forward", content="{}")
    )

    abm = adapter.handle_msg.await_args.args[0]
    assert abm.message_str == "[merged forward]"
    assert [component.text for component in abm.message] == ["[merged forward]"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_type", ["app", "bot", "anonymous"])
async def test_lark_convert_msg_skips_non_user_senders(sender_type, monkeypatch):
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    await adapter.convert_msg(_receive_event(sender_type=sender_type))

    adapter.handle_msg.assert_not_awaited()
    assert any(sender_type in call.args for call in logger_warning.call_args_list)


@pytest.mark.asyncio
async def test_lark_convert_msg_skips_bot_self_message(monkeypatch):
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()
    logger_warning = MagicMock()
    monkeypatch.setattr(lark_adapter_module.logger, "warning", logger_warning)

    await adapter.convert_msg(_receive_event(sender_open_id="bot-open"))

    adapter.handle_msg.assert_not_awaited()
    assert any("bot-open" in call.args for call in logger_warning.call_args_list)


@pytest.mark.asyncio
async def test_lark_convert_msg_defaults_missing_sender_type_to_user():
    adapter = _adapter()
    adapter.handle_msg = AsyncMock()

    await adapter.convert_msg(_receive_event(sender_type=None))

    adapter.handle_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_lark_convert_msg_records_thread_metadata_on_message():
    adapter = _adapter()
    adapter._build_reply_from_parent_id = AsyncMock(return_value=None)
    adapter.handle_msg = AsyncMock()

    await adapter.convert_msg(
        _receive_event(
            chat_type="group",
            chat_id="chat-thread",
            parent_id="parent-1",
            thread_id="thread-1",
            root_id="root-1",
        )
    )

    adapter._build_reply_from_parent_id.assert_awaited_once()
    abm = adapter.handle_msg.await_args.args[0]
    assert abm.lark_thread_id == "thread-1"
    assert abm.lark_root_id == "root-1"
    assert abm.lark_parent_id == "parent-1"
    assert abm.session_id == "chat-thread"


@pytest.mark.asyncio
async def test_lark_handle_msg_attaches_thread_extras_to_event():
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember

    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    abm = AstrBotMessage()
    abm.type = MessageType.FRIEND_MESSAGE
    abm.session_id = "ou_user"
    abm.sender = MessageMember(user_id="ou_user", nickname="User")
    abm.message_str = "hello"
    abm.message = [Comp.Plain("hello")]
    abm.message_id = "om_1"
    setattr(abm, "lark_thread_id", "thread-1")
    setattr(abm, "lark_root_id", "root-1")
    setattr(abm, "lark_parent_id", "parent-1")

    await adapter.handle_msg(abm)

    event = adapter.commit_event.call_args.args[0]
    assert event.get_extra("lark_thread_id") == "thread-1"
    assert event.get_extra("lark_root_id") == "root-1"
    assert event.get_extra("lark_parent_id") == "parent-1"
    assert event.get_extra("lark_is_topic_reply") is True
    assert event.get_session_id() == "ou_user"


@pytest.mark.asyncio
async def test_lark_convert_to_lark_skips_reply_without_warning(monkeypatch):
    from astrbot.core.message.message_event_result import MessageChain

    logger_warning = MagicMock()
    monkeypatch.setattr(lark_event_module.logger, "warning", logger_warning)

    result = await LarkMessageEvent._convert_to_lark(
        MessageChain(chain=[Comp.Reply(id="om_parent"), Comp.Plain("hello")]),
        None,
    )

    assert result == [[{"tag": "md", "text": "hello"}]]
    logger_warning.assert_not_called()


@pytest.mark.asyncio
async def test_lark_send_message_chain_uses_reply_component_as_reply_target():
    from astrbot.core.message.message_event_result import MessageChain

    reply = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, code=0, msg="ok")
    )
    client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(areply=reply)),
        )
    )

    await LarkMessageEvent.send_message_chain(
        MessageChain([Comp.Reply(id="om_parent"), Comp.Plain("hi")]),
        client,
    )

    reply.assert_awaited_once()
    request = reply.await_args.args[0]
    assert request.message_id == "om_parent"
    assert request.request_body.reply_in_thread is False


@pytest.mark.asyncio
async def test_lark_send_by_session_quotes_reply_component_parent_id():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.message_session import MessageSession

    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.appid = "app-id"
    adapter.preferences = None
    reply = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, code=0, msg="ok")
    )
    message_lookup = AsyncMock(
        return_value=SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(items=[SimpleNamespace(chat_id="chat-1")]),
        )
    )
    adapter.lark_api = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(areply=reply, aget=message_lookup)
            ),
        )
    )
    session = MessageSession(
        platform_name="lark",
        message_type=MessageType.GROUP_MESSAGE,
        session_id="chat-1",
    )

    await adapter.send_by_session(
        session,
        MessageChain([Comp.Reply(id="om_parent"), Comp.Plain("hi")]),
    )

    message_lookup.assert_awaited_once()
    reply.assert_awaited_once()
    request = reply.await_args.args[0]
    assert request.message_id == "om_parent"


@pytest.mark.asyncio
async def test_lark_reply_target_lookup_times_out_as_non_match(monkeypatch):
    async def slow_lookup(_request):
        await asyncio.sleep(1)
        return SimpleNamespace(success=lambda: True, data=None)

    client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(message=SimpleNamespace(aget=slow_lookup))
        )
    )
    monkeypatch.setattr(lark_event_module, "_REPLY_TARGET_LOOKUP_TIMEOUT_SECONDS", 0.01)

    matched = await LarkMessageEvent._reply_target_matches_proactive_recipient(
        client,
        "om_parent",
        receive_id="chat-1",
        receive_id_type="chat_id",
        fallback_chat_id=None,
    )

    assert matched is False


@pytest.mark.asyncio
async def test_lark_send_by_session_ignores_reply_from_other_chat():
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.message_session import MessageSession

    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.appid = "app-id"
    adapter.preferences = None
    reply = AsyncMock()
    create = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, code=0, msg="ok")
    )
    message_lookup = AsyncMock(
        return_value=SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(items=[SimpleNamespace(chat_id="chat-2")]),
        )
    )
    adapter.lark_api = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(
                    areply=reply, acreate=create, aget=message_lookup
                )
            ),
        )
    )
    session = MessageSession(
        platform_name="lark",
        message_type=MessageType.GROUP_MESSAGE,
        session_id="chat-1",
    )

    await adapter.send_by_session(
        session,
        MessageChain([Comp.Reply(id="om_foreign"), Comp.Plain("hi")]),
    )

    message_lookup.assert_awaited_once()
    reply.assert_not_awaited()
    create.assert_awaited_once()
    request = create.await_args.args[0]
    assert (request.receive_id_type, request.request_body.receive_id) == (
        "chat_id",
        "chat-1",
    )


@pytest.mark.asyncio
async def test_lark_send_message_chain_sends_generic_json_as_interactive_card(
    monkeypatch,
):
    from astrbot.core.message.message_event_result import MessageChain

    card = AsyncMock(return_value=True)
    send_im = AsyncMock()
    monkeypatch.setattr(LarkMessageEvent, "_send_interactive_card", card)
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)
    client = SimpleNamespace(im=SimpleNamespace())
    payload = {"schema": "2.0", "header": {"title": {"tag": "plain_text"}}}

    await LarkMessageEvent.send_message_chain(
        MessageChain(
            [Comp.Plain("before"), Comp.Json(data=payload), Comp.Plain("after")]
        ),
        client,
    )

    card.assert_awaited_once()
    assert card.await_args.args[0] == payload
    assert send_im.await_count == 2


@pytest.mark.asyncio
async def test_lark_send_message_chain_falls_back_to_text_for_failed_json_card(
    monkeypatch,
):
    import json

    from astrbot.core.message.message_event_result import MessageChain

    card = AsyncMock(return_value=False)
    send_im = AsyncMock()
    monkeypatch.setattr(LarkMessageEvent, "_send_interactive_card", card)
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)
    client = SimpleNamespace(im=SimpleNamespace())
    payload = {"schema": "2.0", "header": {"title": {"tag": "plain_text"}}}

    await LarkMessageEvent.send_message_chain(
        MessageChain([Comp.Json(data=payload)]),
        client,
    )

    card.assert_awaited_once()
    send_im.assert_awaited_once()
    content = json.loads(send_im.await_args.kwargs["content"])
    assert send_im.await_args.kwargs["msg_type"] == "post"
    assert content["zh_cn"]["content"][0][0]["text"] == json.dumps(
        payload, ensure_ascii=False
    )


@pytest.mark.asyncio
async def test_lark_send_message_chain_preserves_json_card_with_reasoning(monkeypatch):
    from astrbot.core.message.message_event_result import MessageChain

    card = AsyncMock(return_value=True)
    monkeypatch.setattr(LarkMessageEvent, "_send_interactive_card", card)
    client = SimpleNamespace(im=SimpleNamespace())
    payload = {"schema": "2.0", "header": {"title": {"tag": "plain_text"}}}
    reasoning = {
        "type": "lark_collapsible_panel_reasoning",
        "content": "thinking",
    }

    await LarkMessageEvent.send_message_chain(
        MessageChain([Comp.Json(data=reasoning), Comp.Json(data=payload)]),
        client,
    )

    assert card.await_count == 2
    assert card.await_args_list[0].args[0]["body"]["elements"][0]["tag"] == (
        "collapsible_panel"
    )
    assert card.await_args_list[1].args[0] == payload


def _client_with_cardkit() -> SimpleNamespace:
    created_card = SimpleNamespace(
        success=lambda: True,
        code=0,
        msg="ok",
        data=SimpleNamespace(card_id="card_1"),
    )
    return SimpleNamespace(
        im=SimpleNamespace(),
        cardkit=SimpleNamespace(
            v1=SimpleNamespace(
                card=SimpleNamespace(acreate=AsyncMock(return_value=created_card))
            )
        ),
    )


@pytest.mark.asyncio
async def test_lark_send_message_chain_proactive_json_card_failure_falls_back_to_text(
    monkeypatch,
):
    from astrbot.core.message.message_event_result import MessageChain

    send_im = AsyncMock(
        side_effect=[RuntimeError("card send failed"), True],
    )
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)
    client = _client_with_cardkit()
    payload = {"schema": "2.0", "header": {"title": {"tag": "plain_text"}}}

    await LarkMessageEvent.send_message_chain(
        MessageChain([Comp.Json(data=payload)]),
        client,
        receive_id="chat-1",
        receive_id_type="chat_id",
    )

    assert [call.kwargs["msg_type"] for call in send_im.await_args_list] == [
        "interactive",
        "post",
    ]


@pytest.mark.asyncio
async def test_lark_send_message_chain_proactive_json_fallback_failure_raises(
    monkeypatch,
):
    from astrbot.core.message.message_event_result import MessageChain

    send_im = AsyncMock(
        side_effect=[
            RuntimeError("card send failed"),
            RuntimeError("text fallback failed"),
        ],
    )
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)
    client = _client_with_cardkit()

    with pytest.raises(RuntimeError, match="text fallback failed"):
        await LarkMessageEvent.send_message_chain(
            MessageChain([Comp.Json(data={"k": "v"})]),
            client,
            receive_id="chat-1",
            receive_id_type="chat_id",
        )

    assert [call.kwargs["msg_type"] for call in send_im.await_args_list] == [
        "interactive",
        "post",
    ]


@pytest.mark.asyncio
async def test_lark_notification_event_replies_proactively_not_to_synthetic_id(
    monkeypatch,
):
    from astrbot.core.message.message_event_result import MessageChain

    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "group")

    await adapter.handle_recalled_event(
        SimpleNamespace(
            event=SimpleNamespace(
                message_id="om_recalled",
                chat_id="chat-1",
                recall_time="1710000000000",
                recall_type="message_owner",
            )
        )
    )

    event = adapter.commit_event.call_args.args[0]
    assert event.message_obj.message_id != "om_recalled"
    assert event._resolve_reply_target() == (None, False)
    assert event._resolve_proactive_target() == ("chat-1", "chat_id")

    captured: dict = {}

    async def fake_send_chain(message, lark_client, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(LarkMessageEvent, "send_message_chain", fake_send_chain)
    await event._send_reply(MessageChain([Comp.Plain("hello")]))

    assert captured["reply_message_id"] is None
    assert captured["receive_id"] == "chat-1"
    assert captured["receive_id_type"] == "chat_id"
    assert captured["reply_in_thread"] is False


def test_lark_event_reply_target_uses_thread_root():
    event = LarkMessageEvent.__new__(LarkMessageEvent)
    event.message_obj = SimpleNamespace(message_id="om_parent")
    event._extras = {"lark_thread_id": "thread_1", "lark_root_id": "om_root"}
    assert event._resolve_reply_target() == ("om_root", True)

    event._extras = {"lark_thread_id": "thread_1"}
    assert event._resolve_reply_target() == ("om_parent", True)

    event._extras = {}
    assert event._resolve_reply_target() == ("om_parent", False)


@pytest.mark.asyncio
async def test_lark_send_im_message_sets_reply_in_thread():
    reply = AsyncMock(
        return_value=SimpleNamespace(success=lambda: True, code=0, msg="ok")
    )
    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(areply=reply)))
    )

    result = await LarkMessageEvent._send_im_message(
        client,
        content='{"text":"hi"}',
        msg_type="text",
        reply_message_id="om_root",
        reply_in_thread=True,
    )

    assert result is True
    request = reply.await_args.args[0]
    assert request.message_id == "om_root"
    assert request.request_body.reply_in_thread is True


@pytest.mark.asyncio
async def test_lark_send_reply_passes_thread_target(monkeypatch):
    from astrbot.core.message.message_event_result import MessageChain

    locks = SessionLockManager()
    event = _event_with_send_locks(locks, sender_id="ou_user")
    event._extras = {"lark_thread_id": "thread_1", "lark_root_id": "om_root"}
    captured: dict = {}

    async def fake_send_chain(message, lark_client, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(LarkMessageEvent, "send_message_chain", fake_send_chain)

    await event._send_reply(MessageChain([Comp.Plain("hello")]))

    assert captured["reply_message_id"] == "om_root"
    assert captured["reply_in_thread"] is True


@pytest.mark.asyncio
async def test_lark_convert_to_lark_rejects_oversized_image_with_placeholder(
    tmp_path,
):
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.sources.lark.lark_event import LARK_IMAGE_MAX_BYTES

    image_path = tmp_path / "big.png"
    with image_path.open("wb") as image_file:
        image_file.truncate(LARK_IMAGE_MAX_BYTES + 1)

    result = await LarkMessageEvent._convert_to_lark(
        MessageChain([Comp.Image(file=str(image_path))]),
        None,
    )

    assert result == [[{"tag": "md", "text": "[image too large (max 10 MB)]"}]]


@pytest.mark.asyncio
async def test_lark_send_file_message_prechecks_size_and_sends_notice(
    tmp_path, monkeypatch
):
    import json

    from astrbot.core.platform.sources.lark.lark_event import LARK_FILE_MAX_BYTES

    file_path = tmp_path / "big.bin"
    with file_path.open("wb") as file_obj:
        file_obj.truncate(LARK_FILE_MAX_BYTES + 1)
    file_comp = Comp.File(name="big.bin")
    upload = AsyncMock()
    send_im = AsyncMock()
    monkeypatch.setattr(
        type(file_comp), "get_file", AsyncMock(return_value=str(file_path))
    )
    monkeypatch.setattr(LarkMessageEvent, "_upload_lark_file", upload)
    monkeypatch.setattr(LarkMessageEvent, "_send_im_message", send_im)

    await LarkMessageEvent._send_file_message(
        file_comp,
        SimpleNamespace(),
        reply_message_id="om_1",
    )

    upload.assert_not_awaited()
    send_im.assert_awaited_once()
    kwargs = send_im.await_args.kwargs
    assert kwargs["msg_type"] == "text"
    assert kwargs["reply_message_id"] == "om_1"
    assert json.loads(kwargs["content"]) == {"text": "[file too large (max 30 MB)]"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_type", "max_bytes"),
    [("image", 10 * 1024 * 1024), ("stream", 30 * 1024 * 1024)],
)
async def test_lark_upload_lark_file_rejects_oversized_file_before_upload(
    tmp_path, file_type, max_bytes
):
    file_path = tmp_path / "big.bin"
    with file_path.open("wb") as file_obj:
        file_obj.truncate(max_bytes + 1)
    file_acreate = AsyncMock()
    image_acreate = AsyncMock()
    client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                file=SimpleNamespace(acreate=file_acreate),
                image=SimpleNamespace(acreate=image_acreate),
            )
        )
    )

    result = await LarkMessageEvent._upload_lark_file(
        client,
        path=str(file_path),
        file_type=file_type,
    )

    assert result is None
    file_acreate.assert_not_awaited()
    image_acreate.assert_not_awaited()


def test_lark_socket_event_handler_registers_extended_subscriptions():
    adapter = _adapter()

    handler = adapter._build_event_handler(lambda event: None)

    assert set(handler._processorMap) == {
        "p2.im.message.receive_v1",
        "p2.im.message.recalled_v1",
        "p2.im.message.reaction.created_v1",
        "p2.im.message.reaction.deleted_v1",
        "p2.im.message.message_read_v1",
        "p2.im.chat.member.user.added_v1",
        "p2.im.chat.member.user.deleted_v1",
        "p2.im.chat.member.user.withdrawn_v1",
        "p2.im.chat.member.bot.added_v1",
        "p2.im.chat.member.bot.deleted_v1",
        "p2.im.chat.updated_v1",
        "p2.im.chat.disbanded_v1",
        "p2.im.chat.access_event.bot_p2p_chat_entered_v1",
    }
    assert set(handler._callback_processor_map) == {"p2.card.action.trigger"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "handler_name"),
    [
        ("im.message.recalled_v1", "handle_recalled_event"),
        ("im.message.reaction.created_v1", "handle_reaction_created_event"),
        ("im.message.reaction.deleted_v1", "handle_reaction_deleted_event"),
        ("im.message.message_read_v1", "handle_message_read_event"),
        ("im.chat.member.user.added_v1", "handle_chat_member_user_added_event"),
        ("im.chat.member.user.deleted_v1", "handle_chat_member_user_deleted_event"),
        (
            "im.chat.member.user.withdrawn_v1",
            "handle_chat_member_user_withdrawn_event",
        ),
        ("im.chat.member.bot.added_v1", "handle_chat_member_bot_added_event"),
        ("im.chat.member.bot.deleted_v1", "handle_chat_member_bot_deleted_event"),
        ("im.chat.updated_v1", "handle_chat_updated_event"),
        ("im.chat.disbanded_v1", "handle_chat_disbanded_event"),
        (
            "im.chat.access_event.bot_p2p_chat_entered_v1",
            "handle_p2p_chat_entered_event",
        ),
        ("card.action.trigger", "handle_card_action_event"),
    ],
)
async def test_lark_handle_webhook_event_dispatches_extended_event_types(
    event_type, handler_name, monkeypatch
):
    adapter = _adapter()
    assert lark_adapter_module._WEBHOOK_EVENT_PROCESSORS[event_type][1] == handler_name
    handler = MagicMock()
    setattr(adapter, handler_name, handler)

    class FakeProcessor:
        def __init__(self, callback):
            self.callback = callback

        def type(self):
            return lambda payload: {"parsed": payload, "event_type": event_type}

        def do(self, data):
            self.callback(data)

    monkeypatch.setitem(
        lark_adapter_module._WEBHOOK_EVENT_PROCESSORS,
        event_type,
        (FakeProcessor, handler_name),
    )
    payload = {"header": {"event_id": f"evt-{event_type}", "event_type": event_type}}

    await adapter.handle_webhook_event(payload)

    handler.assert_called_once_with({"parsed": payload, "event_type": event_type})


@pytest.mark.asyncio
async def test_lark_recalled_and_card_action_events_map_into_astrbot_events():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "group")

    recall = SimpleNamespace(
        event=SimpleNamespace(
            message_id="om_recalled",
            chat_id="chat-1",
            recall_time="1710000000000",
            recall_type="message_owner",
        )
    )
    await adapter.handle_recalled_event(recall)

    event = adapter.commit_event.call_args.args[0]
    assert event.get_extra("lark_event_type") == "im.message.recalled_v1"
    assert event.get_extra("lark_recalled_message_id") == "om_recalled"
    assert event.get_extra("lark_chat_id") == "chat-1"
    assert event.get_extra("platform_notice_event") is True
    assert event.get_extra("lark_proactive_reply") is True
    assert event.get_extra("skip_private_wake") is None
    assert event.message_str == "[recalled]"
    assert event.get_group_id() == "chat-1"
    assert event.message_obj.message_id != "om_recalled"

    adapter.commit_event.reset_mock()
    card_payload = SimpleNamespace(
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_op"),
            token="tok",
            host="im_message",
            delivery_type="card",
            action=SimpleNamespace(
                value={"k": "v"},
                tag="button",
                name="btn",
                option="",
                form_value={},
                input_value="",
                options=[],
                checked=True,
            ),
            context=SimpleNamespace(
                open_chat_id="chat-1",
                open_message_id="om_card",
            ),
        )
    )

    response = adapter.handle_card_action_event(card_payload)
    await _drain_background_tasks(adapter)

    assert response is not None
    event = adapter.commit_event.call_args.args[0]
    assert event.get_extra("lark_event_type") == "card.action.trigger"
    assert event.get_extra("lark_card_action")["value"] == {"k": "v"}
    assert event.get_extra("lark_card_action_token") == "tok"
    assert event.get_extra("lark_operator_id") == "ou_op"
    assert event.get_extra("lark_message_id") == "om_card"
    assert event.get_extra("platform_notice_event") is True
    assert event.get_extra("explicit_surface") is None


@pytest.mark.asyncio
async def test_lark_recall_and_card_action_use_real_p2p_chat_mode():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "p2p")
    _mock_lark_message_chat(adapter, "chat-p2p", sender_open_id="ou_recaller")

    await adapter.handle_recalled_event(
        SimpleNamespace(
            event=SimpleNamespace(
                message_id="om_recalled",
                chat_id="chat-p2p",
                recall_time="1710000000000",
                recall_type="message_owner",
            )
        )
    )

    event = adapter.commit_event.call_args.args[0]
    assert event.message_obj.type == MessageType.FRIEND_MESSAGE
    assert event.get_group_id() == ""
    assert event.get_session_id() == "ou_recaller"
    assert event.get_extra("lark_operator_id") == "ou_recaller"

    adapter.commit_event.reset_mock()
    adapter.handle_card_action_event(
        SimpleNamespace(
            event=SimpleNamespace(
                operator=SimpleNamespace(open_id="ou_user"),
                action=SimpleNamespace(value={}),
                context=SimpleNamespace(
                    open_chat_id="chat-p2p",
                    open_message_id="om_card",
                ),
            )
        )
    )
    await _drain_background_tasks(adapter)

    event = adapter.commit_event.call_args.args[0]
    assert event.message_obj.type == MessageType.FRIEND_MESSAGE
    assert event.get_session_id() == "ou_user"


@pytest.mark.asyncio
async def test_lark_chat_member_event_invalidates_group_cache():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "group")
    cache = OrderedDict({"chat-1": (123.0, object())})
    setattr(adapter.lark_api, "_astrbot_group_info_cache", cache)
    event = SimpleNamespace(
        event=SimpleNamespace(
            chat_id="chat-1",
            operator_id=SimpleNamespace(open_id="ou_op"),
        )
    )

    await adapter.handle_chat_member_user_added_event(event)

    assert "chat-1" in cache
    cached_chat = cache["chat-1"][1]
    assert cached_chat.chat_mode == "group"
    committed = adapter.commit_event.call_args.args[0]
    assert committed.get_extra("lark_event_type") == "im.chat.member.user.added_v1"
    assert committed.get_extra("lark_operator_id") == "ou_op"
    assert committed.get_extra("platform_notice_event") is True


@pytest.mark.asyncio
async def test_lark_reaction_and_read_events_map_fields():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_message_chat(adapter, "chat-1")
    _mock_lark_chat(adapter, "group")

    reaction = SimpleNamespace(
        event=SimpleNamespace(
            message_id="om_reacted",
            reaction_type=SimpleNamespace(emoji_type="THUMBSUP"),
            operator_type="user",
            user_id=SimpleNamespace(open_id="ou_reactor"),
        )
    )
    await adapter.handle_reaction_created_event(reaction)

    event = adapter.commit_event.call_args.args[0]
    assert event.message_str == "[reaction created] THUMBSUP"
    assert event.get_extra("lark_event_type") == "im.message.reaction.created_v1"
    assert event.get_extra("lark_reaction_type") == "THUMBSUP"
    assert event.get_extra("lark_reaction_operator_type") == "user"
    assert event.get_extra("lark_reaction_message_id") == "om_reacted"
    assert event.get_extra("lark_operator_id") == "ou_reactor"
    assert event.get_extra("lark_chat_id") == "chat-1"
    assert event.get_group_id() == "chat-1"
    assert event.get_extra("platform_notice_event") is True

    adapter.commit_event.reset_mock()
    await adapter.handle_reaction_deleted_event(reaction)
    event = adapter.commit_event.call_args.args[0]
    assert event.message_str == "[reaction deleted] THUMBSUP"
    assert event.get_extra("lark_event_type") == "im.message.reaction.deleted_v1"

    adapter.commit_event.reset_mock()
    read = SimpleNamespace(
        event=SimpleNamespace(
            reader=SimpleNamespace(reader_id=SimpleNamespace(open_id="ou_reader")),
            message_id_list=["om_read_1", "om_read_2"],
        )
    )
    await adapter.handle_message_read_event(read)

    event = adapter.commit_event.call_args.args[0]
    assert event.message_str == "[message read]"
    assert event.get_extra("lark_event_type") == "im.message.message_read_v1"
    assert event.get_extra("lark_read_message_ids") == ["om_read_1", "om_read_2"]
    assert event.get_extra("lark_operator_id") == "ou_reader"
    assert event.get_extra("lark_chat_id") == "chat-1"
    assert event.get_group_id() == "chat-1"


@pytest.mark.asyncio
async def test_lark_reaction_event_skips_when_message_chat_cannot_be_resolved():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    adapter.lark_api.im.v1.message.aget = AsyncMock(
        return_value=SimpleNamespace(
            success=lambda: False,
            code=403,
            msg="permission denied",
        )
    )
    reaction = SimpleNamespace(
        event=SimpleNamespace(
            message_id="om_unknown",
            reaction_type=SimpleNamespace(emoji_type="SMILE"),
            user_id=SimpleNamespace(open_id="ou_reactor"),
        )
    )

    await adapter.handle_reaction_created_event(reaction)

    adapter.commit_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "event_type"),
    [
        ("handle_chat_member_user_added_event", "im.chat.member.user.added_v1"),
        ("handle_chat_member_user_deleted_event", "im.chat.member.user.deleted_v1"),
        (
            "handle_chat_member_user_withdrawn_event",
            "im.chat.member.user.withdrawn_v1",
        ),
        ("handle_chat_member_bot_added_event", "im.chat.member.bot.added_v1"),
        ("handle_chat_member_bot_deleted_event", "im.chat.member.bot.deleted_v1"),
    ],
)
async def test_lark_chat_member_events_invalidate_cache(handler_name, event_type):
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "group")
    cache = OrderedDict({"chat-1": (123.0, object())})
    setattr(adapter.lark_api, "_astrbot_group_info_cache", cache)
    event = SimpleNamespace(
        event=SimpleNamespace(
            chat_id="chat-1",
            operator_id=SimpleNamespace(open_id="ou_op"),
        )
    )

    await getattr(adapter, handler_name)(event)

    committed = adapter.commit_event.call_args.args[0]
    assert committed.get_extra("lark_event_type") == event_type
    assert committed.get_extra("lark_chat_id") == "chat-1"
    assert committed.get_extra("lark_operator_id") == "ou_op"
    assert committed.get_group_id() == "chat-1"
    assert committed.get_extra("platform_notice_event") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "event_type", "text"),
    [
        ("handle_chat_updated_event", "im.chat.updated_v1", "[chat updated]"),
        ("handle_chat_disbanded_event", "im.chat.disbanded_v1", "[chat disbanded]"),
    ],
)
async def test_lark_chat_change_events_map_fields(handler_name, event_type, text):
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    _mock_lark_chat(adapter, "group")
    cache = OrderedDict({"chat-1": (123.0, object())})
    setattr(adapter.lark_api, "_astrbot_group_info_cache", cache)
    event = SimpleNamespace(
        event=SimpleNamespace(
            chat_id="chat-1",
            operator_id=SimpleNamespace(open_id="ou_op"),
        )
    )

    await getattr(adapter, handler_name)(event)

    committed = adapter.commit_event.call_args.args[0]
    assert committed.message_str == text
    assert committed.get_extra("lark_event_type") == event_type
    assert committed.get_extra("platform_notice_event") is True


@pytest.mark.asyncio
async def test_lark_p2p_chat_entered_event_maps_fields():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.commit_event = MagicMock()
    event = SimpleNamespace(
        event=SimpleNamespace(
            chat_id="chat-p2p",
            operator_id=SimpleNamespace(open_id="ou_user"),
            last_message_id="om_last",
        )
    )

    await adapter.handle_p2p_chat_entered_event(event)

    committed = adapter.commit_event.call_args.args[0]
    assert committed.message_str == "[p2p chat entered]"
    assert committed.get_extra("lark_event_type") == (
        "im.chat.access_event.bot_p2p_chat_entered_v1"
    )
    assert committed.get_extra("lark_chat_id") == "chat-p2p"
    assert committed.get_extra("lark_message_id") == "om_last"
    assert committed.get_extra("lark_operator_id") == "ou_user"
    assert committed.get_extra("platform_notice_event") is True
    assert committed.message_obj.type == MessageType.FRIEND_MESSAGE
    assert committed.get_session_id() == "ou_user"


@pytest.mark.asyncio
async def test_lark_p2p_chat_entered_event_remembers_private_chat_route():
    adapter = _adapter()
    adapter.config = {"id": "lark-test"}
    adapter.appid = "app-id"
    adapter.commit_event = MagicMock()
    adapter.preferences = MagicMock(put_async=AsyncMock(), get_async=AsyncMock())
    event = SimpleNamespace(
        event=SimpleNamespace(
            chat_id="chat-p2p",
            operator_id=SimpleNamespace(open_id="ou_user"),
            last_message_id="om_last",
        )
    )

    await adapter.handle_p2p_chat_entered_event(event)

    adapter.preferences.put_async.assert_awaited_once_with(
        "lark",
        "lark-test:app-id",
        "private_chat:ou_user",
        "chat-p2p",
    )


@pytest.mark.asyncio
async def test_lark_send_message_chain_missing_im_raises_for_proactive_reply():
    from astrbot.core.message.message_event_result import MessageChain

    with pytest.raises(RuntimeError, match="not initialized"):
        await LarkMessageEvent.send_message_chain(
            MessageChain([Comp.Reply(id="om_parent"), Comp.Plain("hi")]),
            SimpleNamespace(im=None),
            receive_id="chat-1",
            receive_id_type="chat_id",
        )


def test_lark_socket_mode_private_lifecycle_contract():
    """Lock the private async lifecycle hooks used by socket mode.

    ``lark-oapi`` 1.10.0 exposes only a blocking ``start()`` that drives a
    module-level event loop, so AstrBot awaits ``_connect()``/``_disconnect()``
    inside its own loop and runs ``_ping_loop()`` as its own task. This contract
    fails loudly if the SDK renames them.
    """
    import inspect

    import lark_oapi as lark

    assert inspect.iscoroutinefunction(lark.ws.Client._connect)
    assert inspect.iscoroutinefunction(lark.ws.Client._disconnect)
    assert inspect.iscoroutinefunction(lark.ws.Client._ping_loop)


@pytest.mark.asyncio
async def test_lark_terminate_disconnects_socket_client():
    adapter = _adapter()
    adapter.connection_mode = "socket"
    adapter.client = SimpleNamespace(_disconnect=AsyncMock())

    await adapter.terminate()

    adapter.client._disconnect.assert_awaited_once()
