import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.api.message_components import Face, Image, Json, Mention, Plain, Reply
from astrbot.api.platform import MessageType
from astrbot.api.provider import LLMResponse, Provider, ProviderRequest
from astrbot.builtin_stars.astrbot.group_chat_context import GroupChatContext
from astrbot.builtin_stars.astrbot.i18n import MESSAGES as ASTRBOT_MESSAGES
from astrbot.builtin_stars.astrbot.main import Main
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.utils.session_waiter import SessionWaiterRegistry


def _make_extras_store():
    """Return a mutable dict and get_extra / set_extra side_effects bound to it."""
    store: dict[str, object] = {}
    get_extra = lambda key, default=None: store.get(key, default)  # noqa: E731
    set_extra = store.__setitem__  # type: ignore[assignment]
    return store, get_extra, set_extra


def make_event(
    umo: str = "aiocqhttp:GroupMessage:user_123_group_456",
    *,
    handlers_parsed_params: dict | None = None,
):
    event = MagicMock()
    event.unified_msg_origin = umo
    event.get_platform_id.return_value = "aiocqhttp"
    event.message_obj = SimpleNamespace(message=[Plain("hello")])
    event.message_str = "hello"
    event.session_id = "session-1"

    store, get_extra, set_extra = _make_extras_store()
    # Simulate WakingCheckStage output: an empty dict means no command matched.
    store["handlers_parsed_params"] = (
        {} if handlers_parsed_params is None else handlers_parsed_params
    )
    event.get_extra.side_effect = get_extra
    event.set_extra.side_effect = set_extra
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("group_prompt", "expected_caption"),
    [
        ("  \n", "A blue star on a white background"),
        (True, "A blue star on a white background"),
        ("brief\ncaption", "A blue star"),
    ],
)
async def test_group_image_caption_prompt(
    group_prompt: str | bool, expected_caption: str
) -> None:
    settings = {
        **DEFAULT_CONFIG["provider_ltm_settings"],
        "group_icl_enable": True,
        "image_caption": True,
        "image_caption_provider_id": "vision",
        "image_caption_prompt": group_prompt,
    }

    async def caption_image(prompt: str, **kwargs: object) -> LLMResponse:
        captions = {
            "detailed": "A blue star on a white background",
            "brief\ncaption": "A blue star",
        }
        return LLMResponse(role="assistant", completion_text=captions[prompt])

    provider = MagicMock(spec=Provider)
    provider.text_chat = AsyncMock(side_effect=caption_image)
    config = {
        "provider_ltm_settings": settings,
        "provider_settings": {"image_caption_prompt": "detailed"},
    }
    context = SimpleNamespace(
        config=SimpleNamespace(get=lambda *, umo: config),
        models=SimpleNamespace(get=lambda provider_id: provider),
    )
    event = make_event()
    event.get_message_type.return_value = MessageType.GROUP_MESSAGE
    event.message_obj.sender = SimpleNamespace(nickname="Alice")
    event.get_messages.return_value = [Image.fromURL("https://example.com/image.png")]
    group_chat = GroupChatContext(context)

    await group_chat.handle_message(event)

    (record,) = group_chat.raw_records[event.unified_msg_origin]
    assert f"[Image: {expected_caption}]" in record


@pytest.mark.asyncio
async def test_group_context_image_caption_normalizes_missing_completion_text():
    """A successful provider response without text must not render ``None``."""
    provider = MagicMock(spec=Provider)
    provider.text_chat = AsyncMock(return_value=MagicMock(completion_text=None))
    context = SimpleNamespace(models=SimpleNamespace(using_chat=lambda: provider))

    caption = await GroupChatContext(context).get_image_caption(
        "https://example.com/image.png",
        "",
        "Describe the image.",
    )

    assert caption == ""


@pytest.mark.asyncio
async def test_group_context_renders_qq_face_semantics() -> None:
    context = GroupChatContext(SimpleNamespace())
    event = SimpleNamespace(
        message_obj=SimpleNamespace(sender=SimpleNamespace(nickname="tester")),
        get_messages=lambda: [Plain("hello"), Face(id=111)],
        get_self_id=lambda: "",
    )

    formatted = await context._format_message(event, {})

    assert "[QQ Face: 可怜 (id: 111)]" in formatted


@pytest.mark.asyncio
async def test_group_context_prefers_structured_quoted_face_context() -> None:
    context = GroupChatContext(SimpleNamespace())
    event = SimpleNamespace(
        message_obj=SimpleNamespace(sender=SimpleNamespace(nickname="tester")),
        get_messages=lambda: [
            Reply(
                id="quoted-face",
                message_str="[Face:111]",
                chain=[Face(id=111)],
            )
        ],
        get_self_id=lambda: "",
    )

    formatted = await context._format_message(event, {})

    assert "[QQ Face: 可怜 (id: 111)]" in formatted
    assert "[Face:111]" not in formatted


def _make_main(*, group_icl_enable: bool):
    main = Main.__new__(Main)
    main.context = MagicMock()
    main.context.config.get.return_value = {
        "provider_ltm_settings": {
            "group_icl_enable": group_icl_enable,
        },
    }
    main.group_chat_context = SimpleNamespace(
        handle_message=AsyncMock(),
        remove_session=AsyncMock(),
    )
    return main


@pytest.mark.asyncio
async def test_on_message_does_not_clear_group_context_on_first_enabled_message():
    main = _make_main(group_icl_enable=True)
    event = make_event()

    await main.on_message(event)

    main.group_chat_context.handle_message.assert_awaited_once_with(event)
    main.group_chat_context.remove_session.assert_not_called()
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
async def test_on_message_skips_recording_when_command_handler_matched():
    """A slash-command message (handlers_parsed_params non-empty) must not be
    recorded into the group context buffer."""
    main = _make_main(group_icl_enable=True)
    event = make_event(
        handlers_parsed_params={
            "astrbot.builtin_stars.builtin_commands.main_conversation_reset": {}
        },
    )

    await main.on_message(event)

    main.group_chat_context.handle_message.assert_not_awaited()
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
async def test_on_message_records_json_card_without_requesting_llm():
    main = _make_main(group_icl_enable=True)
    event = make_event()
    event.message_obj.message = [Json(data={"meta": {"news": {"title": "News"}}})]

    await main.on_message(event)

    main.group_chat_context.handle_message.assert_awaited_once_with(event)
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
async def test_on_message_ignores_leftover_active_reply_config():
    main = _make_main(group_icl_enable=False)
    main.context.config.get.return_value = {
        "provider_ltm_settings": {
            "group_icl_enable": False,
            "active_reply": {
                "enable": True,
                "method": "possibility_reply",
                "possibility_reply": 1.0,
                "whitelist": [],
            },
        },
    }
    event = make_event()

    await main.on_message(event)

    main.group_chat_context.handle_message.assert_not_awaited()
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
async def test_on_message_records_history_without_llm_when_active_reply_leftover():
    main = _make_main(group_icl_enable=True)
    main.context.config.get.return_value = {
        "provider_ltm_settings": {
            "group_icl_enable": True,
            "active_reply": {
                "enable": True,
                "method": "possibility_reply",
                "possibility_reply": 1.0,
                "whitelist": [],
            },
        },
    }
    event = make_event()

    await main.on_message(event)

    main.group_chat_context.handle_message.assert_awaited_once_with(event)
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card_data", "expected"),
    [
        (
            {
                "meta": {
                    "detail_1": {
                        "title": "WeChat AI models",
                        "desc": "AI learning\nwith examples",
                        "qqdocurl": "https://example.com/detail",
                    }
                }
            },
            " [Shared Card: Title: WeChat AI models; Description: AI learning "
            "with examples; URL: https://example.com/detail]",
        ),
        (
            {
                "data": json.dumps(
                    {
                        "meta": {
                            "news": {
                                "title": "Wrapped card",
                                "jumpUrl": "https://example.com/news",
                            }
                        }
                    }
                )
            },
            " [Shared Card: Title: Wrapped card; URL: https://example.com/news]",
        ),
        ({"app": "com.example.unknown"}, " [Shared Card]"),
    ],
)
async def test_json_card_rendering(card_data, expected):
    context = GroupChatContext(MagicMock())
    event = MagicMock()
    event.message_obj = SimpleNamespace(sender=SimpleNamespace(nickname="Alice"))
    event.get_messages.return_value = [Json(data=card_data)]

    formatted = await context._format_message(event, {})

    assert formatted.endswith(expected)


@pytest.mark.asyncio
async def test_format_message_truncates_long_json_card_fields():
    context = GroupChatContext(MagicMock())
    event = MagicMock()
    event.message_obj = SimpleNamespace(sender=SimpleNamespace(nickname="Alice"))
    event.get_messages.return_value = [
        Json(data={"meta": {"news": {"desc": "a" * 201}}})
    ]

    formatted = await context._format_message(event, {})

    assert f"Description: {'a' * 200}..." in formatted


class _CompletedAwaitable:
    def __await__(self):
        if False:
            yield None
        return None


class _RaisingAwaitable:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def __await__(self):
        if False:
            yield None
        raise self._error


class _FakeWait:
    def __init__(self, future=None) -> None:
        self.future = future if future is not None else _CompletedAwaitable()
        self.close = MagicMock()


def _make_empty_mention_main():
    main = Main.__new__(Main)
    main.context = MagicMock()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
    }
    main.context.get_locale = AsyncMock(return_value="zh-CN")
    main.context.conversations.current_id = AsyncMock(return_value="cid-1")
    main.context.conversations.get = AsyncMock(return_value=None)
    main.context.messages.start_wait = MagicMock(return_value=_FakeWait())
    main.context.messages.wait_for = AsyncMock()
    main.context.messages.submit = MagicMock()
    main.group_chat_context = None
    return main


@pytest.mark.asyncio
async def test_empty_mention_records_group_context_before_conversation_await():
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
        "provider_ltm_settings": {"group_icl_enable": True},
    }
    calls: list[str] = []

    async def record(event):
        _ = event
        calls.append("record")

    async def current_id(umo):
        _ = umo
        calls.append("conversation")
        return "cid-1"

    on_req_llm = AsyncMock()
    main.group_chat_context = SimpleNamespace(
        handle_message=record,
        on_req_llm=on_req_llm,
    )
    main.context.conversations.current_id = AsyncMock(side_effect=current_id)
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.get_message_type.return_value = MessageType.GROUP_MESSAGE
    event.get_self_id.return_value = "bot"
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == ["llm"]
    assert calls == ["record", "conversation"]
    on_req_llm.assert_awaited_once_with(event, "llm")
    event.set_extra.assert_called_with("_empty_mention_context_prepared", True)


@pytest.mark.asyncio
async def test_empty_mention_prompt_uses_session_locale():
    main = _make_empty_mention_main()
    main.context.get_locale = AsyncMock(return_value="en-US")
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == ["llm"]
    assert (
        event.request_llm.call_args.kwargs["prompt"]
        == (ASTRBOT_MESSAGES["en-US"]["empty_mention_prompt"])
    )
    assert "session_id" not in event.request_llm.call_args.kwargs


@pytest.mark.asyncio
async def test_empty_mention_creates_conversation_and_omits_session_id():
    main = _make_empty_mention_main()
    main.context.conversations.current_id = AsyncMock(return_value=None)
    main.context.conversations.create = AsyncMock(return_value="cid-new")
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.get_platform_id.return_value = "aiocqhttp"

    def request_llm(**kwargs):
        return AstrMessageEvent.request_llm(event, **kwargs)

    event.request_llm = MagicMock(side_effect=request_llm)

    results = [item async for item in main.handle_empty_mention(event)]

    assert len(results) == 1
    assert isinstance(results[0], ProviderRequest)
    assert results[0].session_id == ""
    assert results[0].conversation is None
    main.context.conversations.create.assert_awaited_once_with(
        "aiocqhttp:GroupMessage:group",
        platform_id="aiocqhttp",
    )
    assert "session_id" not in event.request_llm.call_args.kwargs
    assert event.request_llm.call_args.kwargs["conversation"] is None


@pytest.mark.asyncio
async def test_empty_mention_does_not_request_llm_or_resubmit():
    main = _make_empty_mention_main()
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Mention(target="bot")]
    event.get_self_id.return_value = "bot"
    event.request_llm = MagicMock()
    event.message_obj.message = [Mention(target="bot")]

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == []
    event.request_llm.assert_not_called()
    main.context.messages.start_wait.assert_not_called()
    main.context.messages.submit.assert_not_called()


@pytest.mark.asyncio
async def test_empty_mention_waiting_false_skips_prefix_only_wait():
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": False,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
    }
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.request_llm = MagicMock()

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == []
    event.request_llm.assert_not_called()
    main.context.messages.start_wait.assert_not_called()
    main.context.messages.submit.assert_not_called()


@pytest.mark.asyncio
async def test_prefix_only_wait_skips_when_group_llm_off():
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
        "llm_access": {"group": "off", "private": "prefix"},
    }
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.request_llm = MagicMock()

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == []
    event.request_llm.assert_not_called()
    main.context.messages.start_wait.assert_not_called()
    main.context.messages.submit.assert_not_called()


@pytest.mark.asyncio
async def test_prefix_only_wait_skips_when_private_llm_off():
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
        "llm_access": {"group": "prefix", "private": "off"},
    }
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:FriendMessage:user"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = True
    event.request_llm = MagicMock()

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == []
    event.request_llm.assert_not_called()
    main.context.messages.start_wait.assert_not_called()
    main.context.messages.submit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_private", "llm_access", "expected_wait", "expected_request"),
    [
        # Matching LLM prefix greets.
        (False, {"group": "prefix", "prefixes": ["/"]}, True, True),
        # The command prefix is not an LLM prefix: wait, but do not greet.
        (False, {"group": "prefix", "prefixes": ["chat"]}, True, False),
        # Open mode greets regardless of the configured prefixes.
        (False, {"group": "open", "prefixes": ["chat"]}, True, True),
        # Off mode neither waits nor greets.
        (False, {"group": "off", "prefixes": ["/"]}, False, False),
        (True, {"private": "prefix", "prefixes": ["/"]}, True, True),
        (True, {"private": "prefix", "prefixes": ["chat"]}, True, False),
        (True, {"private": "open", "prefixes": ["chat"]}, True, True),
        (True, {"private": "off", "prefixes": ["/"]}, False, False),
    ],
)
async def test_empty_mention_greeting_follows_llm_access_policy(
    is_private,
    llm_access,
    expected_wait,
    expected_request,
):
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
        "llm_access": llm_access,
    }
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = is_private
    event.get_self_id.return_value = "bot"
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")

    results = [item async for item in main.handle_empty_mention(event)]

    if expected_request:
        assert results == ["llm"]
        event.request_llm.assert_called_once()
    else:
        assert results == []
        event.request_llm.assert_not_called()
    if expected_wait:
        main.context.messages.start_wait.assert_called_once()
    else:
        main.context.messages.start_wait.assert_not_called()


@pytest.mark.asyncio
async def test_command_prefix_only_still_waits_without_synthesizing_mention():
    main = _make_empty_mention_main()
    waiter_holder: dict[str, object] = {}

    wait = _FakeWait()

    def capture_start_wait(event, waiter, *, timeout_seconds=60):
        _ = event
        assert timeout_seconds == 60
        waiter_holder["waiter"] = waiter
        return wait

    main.context.messages.start_wait = MagicMock(side_effect=capture_start_wait)
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.get_self_id.return_value = "bot"
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")
    event.plain_result = MagicMock()

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == ["llm"]
    event.request_llm.assert_called_once()
    wait.close.assert_called_once()
    waiter = waiter_holder["waiter"]
    follow_up = MagicMock()
    follow_up.message_str = "hello"
    follow_up.message_obj.message = [Plain("hello")]
    follow_up.get_self_id.return_value = "bot"
    controller = MagicMock()
    await waiter(controller, follow_up)
    assert all(not isinstance(item, Mention) for item in follow_up.message_obj.message)
    follow_up.set_extra.assert_called_once_with("explicit_surface", True)
    main.context.messages.submit.assert_called_once()
    follow_up.stop_event.assert_called_once()
    controller.stop.assert_called_once()


@pytest.mark.asyncio
async def test_empty_mention_replies_localize_to_english():
    main = _make_empty_mention_main()
    main.context.get_locale = AsyncMock(return_value="en-US")
    main.context.messages.start_wait = MagicMock(
        return_value=_FakeWait(_RaisingAwaitable(RuntimeError("boom")))
    )
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.get_self_id.return_value = "bot"
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")
    event.plain_result = lambda text: ("plain", text)

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == [
        "llm",
        ("plain", "An error occurred. Please contact an administrator: boom"),
    ]

    main = _make_empty_mention_main()
    main.context.get_locale = AsyncMock(return_value="en-US")
    main.context.conversations.current_id = AsyncMock(side_effect=RuntimeError("boom"))
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.request_llm = MagicMock()
    event.plain_result = lambda text: ("plain", text)

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == [("plain", "What would you like to ask? 😄")]


@pytest.mark.asyncio
async def test_empty_mention_error_localizes_when_courtesy_reply_disabled():
    main = _make_empty_mention_main()
    main.context.config.get.return_value = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": False,
        },
        "command_prefixes": ["/"],
    }
    main.context.get_locale = AsyncMock(return_value="en-US")
    main.context.messages.start_wait = MagicMock(
        return_value=_FakeWait(_RaisingAwaitable(RuntimeError("boom")))
    )
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.request_llm = MagicMock()
    event.plain_result = lambda text: ("plain", text)

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == [
        ("plain", "An error occurred. Please contact an administrator: boom"),
    ]
    event.request_llm.assert_not_called()


@pytest.mark.asyncio
async def test_empty_mention_start_wait_failure_stops_event():
    main = _make_empty_mention_main()
    main.context.messages.start_wait = MagicMock(
        side_effect=RuntimeError("registry unavailable")
    )
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = [Plain("/")]
    event.is_private_chat.return_value = False
    event.request_llm = MagicMock()
    event.plain_result = lambda text: ("plain", text)

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == [
        ("plain", "发生错误，请联系管理员: registry unavailable"),
    ]
    event.stop_event.assert_called_once()


class _MessagesCapability:
    def __init__(self) -> None:
        self.registry = SessionWaiterRegistry()
        self.submitted: list[AstrMessageEvent] = []

    def start_wait(
        self,
        event: AstrMessageEvent,
        handler,
        *,
        timeout_seconds: int = 30,
        record_history_chains: bool = False,
    ):
        return self.registry.start_wait(
            event,
            handler,
            timeout_seconds=timeout_seconds,
            record_history_chains=record_history_chains,
        )

    def submit(self, event: AstrMessageEvent) -> bool:
        self.submitted.append(event)
        return True


def _group_event(*components, text: str = "") -> AstrMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "bot"
    message.sender = MessageMember(user_id="sender", nickname="Sender")
    message.message = list(components)
    return AstrMessageEvent(
        text,
        message,
        PlatformMetadata(id="test", name="test", description="Test"),
        "group",
    )


@pytest.mark.asyncio
async def test_empty_mention_ignores_blank_plain_segments_without_mutating_event():
    main = _make_empty_mention_main()
    chain = [Plain(" "), Plain("/"), Plain("\t")]
    event = MagicMock()
    event.unified_msg_origin = "aiocqhttp:GroupMessage:group"
    event.get_messages.return_value = chain
    event.is_private_chat.return_value = False
    event.get_self_id.return_value = "bot"
    event.get_platform_id.return_value = "aiocqhttp"
    event.request_llm = MagicMock(return_value="llm")

    results = [item async for item in main.handle_empty_mention(event)]

    assert results == ["llm"]
    assert event.get_messages() is chain
    assert event.get_messages() == [Plain(" "), Plain("/"), Plain("\t")]


@pytest.mark.asyncio
async def test_empty_mention_preserves_follow_up_arriving_during_greeting():
    main = Main.__new__(Main)
    messages = _MessagesCapability()
    config = {
        "platform_settings": {
            "empty_mention_waiting": True,
            "empty_mention_waiting_need_reply": True,
        },
        "command_prefixes": ["/"],
        "provider_ltm_settings": {"group_icl_enable": True},
    }
    main.context = SimpleNamespace(
        config=SimpleNamespace(get=lambda **_: config),
        get_locale=AsyncMock(return_value="en-US"),
        conversations=SimpleNamespace(
            current_id=AsyncMock(return_value="cid-1"),
            get=AsyncMock(return_value=None),
            create=AsyncMock(return_value="cid-2"),
        ),
        messages=messages,
    )
    recorded: list[tuple[str, str]] = []

    async def record(event):
        recorded.append(("record", event.message_str))

    async def snapshot(event, request):
        _ = request
        recorded.append(("snapshot", event.message_str))
        recorded.append(("submitted", str(len(messages.submitted))))

    main.group_chat_context = SimpleNamespace(
        handle_message=AsyncMock(side_effect=record),
        on_req_llm=AsyncMock(side_effect=snapshot),
    )
    mention = _group_event(Plain("/"), text="/")
    follow_up = _group_event(Plain("hello"), text="hello")
    follow_up.set_extra("carried", "value")
    dispatches: list[bool] = []

    async def deliver_follow_up(umo):
        _ = umo
        assert messages.registry.has_active_waiter(mention)
        dispatches.append(await messages.registry.dispatch(follow_up))
        return "cid-1"

    main.context.conversations.current_id = AsyncMock(side_effect=deliver_follow_up)

    handler = main.handle_empty_mention(mention)
    greeting = await anext(handler)

    assert greeting.prompt == ASTRBOT_MESSAGES["en-US"]["empty_mention_prompt"]
    assert dispatches == [True]
    assert follow_up.is_stopped()
    assert messages.registry.has_active_waiter(mention) is False
    assert len(messages.submitted) == 1
    replay = messages.submitted[0]
    assert replay is not follow_up
    assert replay.is_wake is False
    assert replay.get_extra("explicit_surface") is True
    assert replay.get_extra("carried") == "value"
    assert replay.is_stopped() is False
    assert mention.get_extra("_empty_mention_context_prepared") is True
    assert recorded == [
        ("record", "/"),
        ("snapshot", "/"),
        ("submitted", "0"),
    ]
    assert await anext(handler, None) is None
    assert mention.is_stopped()
