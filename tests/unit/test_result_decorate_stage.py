from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from astrbot.core.message.components import Image, Mention, Plain, Record, Reply
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage


def _make_stage(
    *, use_file_service: bool, callback_api_base: str
) -> ResultDecorateStage:
    stage = ResultDecorateStage()
    stage.reply_prefix = ""
    stage.content_safe_check_reply = False
    stage.enable_segmented_reply = False
    stage.only_llm_result = False
    stage.words_count_threshold = 100
    stage.split_mode = "words"
    stage.split_words = ["。"]
    stage.split_words_pattern = None
    stage.content_cleanup_rule = ""
    stage.show_reasoning = False
    stage.tts_trigger_probability = 0
    stage.reply_with_mention = False
    stage.reply_with_quote = False
    stage.forward_threshold = 1000
    stage.t2i_word_threshold = 10
    stage.t2i_active_template = "base"
    stage.t2i_use_file_service = use_file_service
    stage.ctx = SimpleNamespace(
        execution_context=SimpleNamespace(
            get_using_tts_provider=lambda _umo: None,
        ),
        handlers=SimpleNamespace(
            get_handlers_by_event_type=lambda *_args, **_kwargs: [],
        ),
        plugins=SimpleNamespace(get_by_module=lambda _module_path: None),
        astrbot_config={
            "provider_tts_settings": {
                "enable": False,
                "use_file_service": False,
                "dual_output": False,
            },
            "callback_api_base": callback_api_base,
            "t2i": {"enable": True},
        },
        html_renderer=SimpleNamespace(render_t2i=AsyncMock()),
        file_token_service=SimpleNamespace(register_file=AsyncMock()),
    )
    stage.session_services = SimpleNamespace(
        should_process_tts_request=AsyncMock(return_value=True),
    )
    return stage


async def _consume(stage: ResultDecorateStage, event: object) -> None:
    async for _ in stage.process(cast(Any, event)):
        pass


def _make_event(result: MessageEventResult, **overrides: Any) -> SimpleNamespace:
    values = {
        "plugins_name": None,
        "unified_msg_origin": "napcat:FriendMessage:42",
        "get_result": lambda: result,
        "get_platform_name": lambda: "napcat",
        "get_message_type": lambda: "group",
        "get_sender_id": lambda: "42",
        "get_sender_name": lambda: "tester",
        "get_self_id": lambda: "bot",
        "message_obj": SimpleNamespace(message_id="message-id"),
        "is_stopped": lambda: False,
        "get_extra": lambda *_args, **_kwargs: None,
        "track_temporary_local_file": lambda *_args, **_kwargs: None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_result_decorate_uses_local_t2i_and_file_token_url(monkeypatch):
    stage = _make_stage(
        use_file_service=False,
        callback_api_base="http://127.0.0.1:6185/",
    )
    result = MessageEventResult(chain=[Plain("0123456789abcde")])
    tracked_files: list[str] = []

    async def fake_render_t2i(text: str, template_name: str | None = None) -> str:
        assert text == "\n\n0123456789abcde"
        assert template_name == "base"
        return "D:/temp/rendered.png"

    async def fake_register_file(path: str) -> str:
        assert path == "D:/temp/rendered.png"
        return "token-123"

    monkeypatch.setattr(stage.ctx.html_renderer, "render_t2i", fake_render_t2i)
    monkeypatch.setattr(
        stage.ctx.file_token_service, "register_file", fake_register_file
    )

    event = SimpleNamespace(
        plugins_name=None,
        unified_msg_origin="napcat:FriendMessage:42",
        get_result=lambda: result,
        get_platform_name=lambda: "napcat",
        is_stopped=lambda: False,
        get_extra=lambda *_args, **_kwargs: None,
        track_temporary_local_file=tracked_files.append,
    )

    await _consume(stage, event)

    image = result.chain[0]
    assert image.file == "http://127.0.0.1:6185/api/v1/files/tokens/token-123"
    assert tracked_files == ["D:/temp/rendered.png"]


@pytest.mark.asyncio
async def test_result_decorate_keeps_local_file_when_no_callback_url(
    monkeypatch, tmp_path
):
    stage = _make_stage(use_file_service=False, callback_api_base="")
    result = MessageEventResult(chain=[Plain("0123456789abcde")])
    image_path = tmp_path / "rendered.png"

    monkeypatch.setattr(
        stage.ctx.html_renderer,
        "render_t2i",
        AsyncMock(return_value=str(image_path)),
    )

    event = SimpleNamespace(
        plugins_name=None,
        unified_msg_origin="qq_official:GroupMessage:group-1",
        get_result=lambda: result,
        get_platform_name=lambda: "qq_official",
        is_stopped=lambda: False,
        get_extra=lambda *_args, **_kwargs: None,
        track_temporary_local_file=lambda *_args, **_kwargs: None,
    )

    await _consume(stage, event)

    image = result.chain[0]
    assert image.file == image_path.resolve().as_uri()
    assert image.path == str(image_path.resolve())


@pytest.mark.asyncio
async def test_result_decorate_warns_when_tts_is_enabled_without_provider(caplog):
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.astrbot_config["provider_tts_settings"]["enable"] = True
    stage.tts_trigger_probability = 1
    result = MessageEventResult(
        chain=[Plain("hello")], result_content_type=ResultContentType.LLM_RESULT
    )

    await _consume(stage, _make_event(result))

    assert "未配置文本转语音模型" in caplog.text
    assert isinstance(result.chain[0], Plain)


@pytest.mark.asyncio
async def test_result_decorate_tts_output_skips_t2i():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.astrbot_config["provider_tts_settings"].update(
        {"enable": True, "dual_output": False}
    )
    stage.tts_trigger_probability = 1
    stage.ctx.astrbot_config["t2i"] = {"enable": True}
    provider = SimpleNamespace(get_audio=AsyncMock(return_value="D:/temp/a.mp3"))
    stage.ctx.execution_context.get_using_tts_provider = lambda _umo: provider
    result = MessageEventResult(
        chain=[Plain("A" * 60)], result_content_type=ResultContentType.LLM_RESULT
    )

    await _consume(stage, _make_event(result))

    assert [type(component) for component in result.chain] == [Record]
    stage.ctx.html_renderer.render_t2i.assert_not_awaited()


@pytest.mark.asyncio
async def test_result_decorate_invalid_segment_regex_falls_back():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.enable_segmented_reply = True
    stage.split_mode = "regex"
    stage.regex = "["
    stage.words_count_threshold = 100
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain("one。two。")])

    await _consume(stage, _make_event(result))

    assert [component.text for component in result.chain] == ["one。", "two。"]


@pytest.mark.asyncio
async def test_result_decorate_invalid_segment_regex_uses_current_grouped_default():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.enable_segmented_reply = True
    stage.split_mode = "regex"
    stage.regex = "["
    stage.words_count_threshold = 100
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain("她说“等一下。再确认。”。我在这里。")])

    await _consume(stage, _make_event(result))

    assert [component.text for component in result.chain] == [
        "她说“等一下。再确认。”。",
        "我在这里。",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["...", "。。。", "。"])
async def test_result_decorate_preserves_punctuation_only_reply(reply: str):
    from astrbot.core.config.default import DEFAULT_CONFIG

    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.enable_segmented_reply = True
    stage.split_mode = "regex"
    stage.regex = str(DEFAULT_CONFIG["platform_settings"]["segmented_reply"]["regex"])
    stage.content_cleanup_rule = str(
        DEFAULT_CONFIG["platform_settings"]["segmented_reply"]["content_cleanup_rule"]
    )
    stage.words_count_threshold = 100
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain(reply)])

    await _consume(stage, _make_event(result))

    assert result.chain == [Plain(reply)]


@pytest.mark.asyncio
async def test_result_decorate_custom_cleanup_rule_can_empty_reply():
    from astrbot.core.config.default import DEFAULT_CONFIG

    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.enable_segmented_reply = True
    stage.split_mode = "regex"
    stage.regex = str(DEFAULT_CONFIG["platform_settings"]["segmented_reply"]["regex"])
    stage.content_cleanup_rule = r"^secret$"
    stage.words_count_threshold = 100
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain("secret")])

    await _consume(stage, _make_event(result))

    assert result.chain == []


@pytest.mark.asyncio
async def test_result_decorate_file_service_failure_falls_back_to_local_image(tmp_path):
    stage = _make_stage(use_file_service=True, callback_api_base="https://example.com")
    image_path = tmp_path / "rendered.png"
    stage.ctx.html_renderer.render_t2i = AsyncMock(return_value=str(image_path))
    stage.ctx.file_token_service.register_file = AsyncMock(side_effect=RuntimeError())
    result = MessageEventResult(chain=[Plain("0123456789abcde")])

    await _consume(stage, _make_event(result))

    assert result.chain[0].path == str(image_path.resolve())


@pytest.mark.asyncio
async def test_result_decorate_streaming_result_short_circuits():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    result = MessageEventResult(
        chain=[Plain("hello")], result_content_type=ResultContentType.STREAMING_RESULT
    )

    await _consume(stage, _make_event(result))

    assert result.chain[0].text == "hello"


@pytest.mark.asyncio
async def test_result_decorate_adds_mention_then_quote():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    stage.reply_with_mention = True
    stage.reply_with_quote = True
    result = MessageEventResult(chain=[Plain("hello")])

    await _consume(stage, _make_event(result))

    assert isinstance(result.chain[0], Reply)
    assert isinstance(result.chain[1], Mention)
    assert result.chain[2].text == "\nhello"


@pytest.mark.asyncio
async def test_result_decorate_skips_mention_and_quote_for_platform_notice_event():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    stage.reply_with_mention = True
    stage.reply_with_quote = True
    result = MessageEventResult(chain=[Plain("hello")])
    event = _make_event(
        result,
        get_extra=lambda key, default=None: (
            True if key == "platform_notice_event" else default
        ),
    )

    await _consume(stage, event)

    assert [type(component) for component in result.chain] == [Plain]
    assert result.chain[0].text == "hello"


@pytest.mark.asyncio
async def test_result_decorate_regex_with_capture_groups_uses_string_parts():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.enable_segmented_reply = True
    stage.split_mode = "regex"
    stage.regex = r"(.*?[。？！])"
    stage.words_count_threshold = 100
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain("one。two。")])

    await _consume(stage, _make_event(result))

    assert [component.text for component in result.chain] == ["one。", "two。"]


@pytest.mark.asyncio
async def test_result_decorate_decorates_stopped_pending_result():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.reply_prefix = "[P] "
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    result = MessageEventResult(chain=[Plain("hello")]).stop_event()

    await _consume(stage, _make_event(result, is_stopped=lambda: True))

    assert result.chain[0].text == "[P] hello"
    stage.ctx.html_renderer.render_t2i.assert_not_awaited()


@pytest.mark.asyncio
async def test_result_decorate_runs_hooks_for_stopped_pending_result():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.reply_prefix = "[P] "
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    calls: list[str] = []

    async def hook(_event) -> None:
        calls.append("hook")

    stage.ctx.handlers = SimpleNamespace(
        get_handlers_by_event_type=lambda *_args, **_kwargs: [
            SimpleNamespace(
                handler=hook,
                handler_module_path="plugin.demo",
                handler_name="decorate",
            ),
        ],
    )
    result = MessageEventResult(chain=[Plain("hello")]).stop_event()

    await _consume(stage, _make_event(result, is_stopped=lambda: True))

    assert calls == ["hook"]
    assert result.chain[0].text == "[P] hello"


@pytest.mark.asyncio
async def test_result_decorate_aborts_when_hook_stops_a_running_event():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.reply_prefix = "[P] "
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    calls: list[str] = []
    stopped = {"value": False}

    async def stop_hook(_event) -> None:
        calls.append("stop")
        stopped["value"] = True

    async def later_hook(_event) -> None:
        calls.append("later")

    stage.ctx.handlers = SimpleNamespace(
        get_handlers_by_event_type=lambda *_args, **_kwargs: [
            SimpleNamespace(
                handler=stop_hook,
                handler_module_path="plugin.demo",
                handler_name="stop",
            ),
            SimpleNamespace(
                handler=later_hook,
                handler_module_path="plugin.demo",
                handler_name="later",
            ),
        ],
    )
    result = MessageEventResult(chain=[Plain("hello")])

    await _consume(stage, _make_event(result, is_stopped=lambda: stopped["value"]))

    assert calls == ["stop"]
    assert result.chain[0].text == "hello"


@pytest.mark.asyncio
async def test_result_decorate_suppresses_pending_result_on_hook_stop():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.reply_prefix = "[P] "
    stage.ctx.astrbot_config["t2i"] = {"enable": False}
    calls: list[str] = []

    async def stop_hook(event) -> None:
        calls.append("stop")
        event.stop_event()

    async def later_hook(_event) -> None:
        calls.append("later")

    stage.ctx.handlers = SimpleNamespace(
        get_handlers_by_event_type=lambda *_args, **_kwargs: [
            SimpleNamespace(
                handler=stop_hook,
                handler_module_path="plugin.demo",
                handler_name="stop",
            ),
            SimpleNamespace(
                handler=later_hook,
                handler_module_path="plugin.demo",
                handler_name="later",
            ),
        ],
    )
    result = MessageEventResult(chain=[Plain("hello")]).stop_event()
    state = {"result": result}
    event = _make_event(result, is_stopped=lambda: True)
    event.get_result = lambda: state["result"]
    event.clear_result = lambda: state.__setitem__("result", None)
    event._force_stopped = False
    event.stop_event = lambda: setattr(event, "_force_stopped", True)

    await _consume(stage, event)

    assert calls == ["stop"]
    assert state["result"] is None


def test_result_decorate_localizes_reasoning_prefix():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.show_reasoning = True
    stage.ctx.astrbot_config["platform_settings"] = {"locale": "en-US"}
    result = MessageEventResult(chain=[Plain("answer")])
    event = SimpleNamespace(
        get_extra=lambda key, default=None: (
            "reasoning steps" if key == "_llm_reasoning_content" else default
        ),
        get_platform_name=lambda: "napcat",
    )

    stage._add_reasoning(event, result)

    assert result.chain[0].text == "🤔 Thinking: reasoning steps\n\n────\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["long", "short", "leading-attachment"])
async def test_result_decorate_t2i_without_tts(tmp_path, case):
    stage = _make_stage(use_file_service=False, callback_api_base="")
    rendered_path = tmp_path / "rendered.png"
    stage.ctx.html_renderer.render_t2i = AsyncMock(return_value=str(rendered_path))
    chain = [Plain("short" if case == "short" else "A" * 60)]
    if case == "leading-attachment":
        chain.insert(0, Image.fromURL("https://example.com/attachment.png"))
    result = MessageEventResult(
        chain=chain, result_content_type=ResultContentType.LLM_RESULT
    )

    await _consume(stage, _make_event(result))

    if case == "long":
        assert result.chain == [Image.fromFileSystem(str(rendered_path))]
    else:
        assert result.chain == chain
    if case == "short":
        stage.ctx.html_renderer.render_t2i.assert_not_awaited()


@pytest.mark.asyncio
async def test_result_decorate_t2i_render_failure_keeps_text():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.html_renderer.render_t2i = AsyncMock(side_effect=RuntimeError("boom"))
    result = MessageEventResult(
        chain=[Plain("A" * 60)], result_content_type=ResultContentType.LLM_RESULT
    )

    await _consume(stage, _make_event(result))

    assert [component.text for component in result.chain] == ["A" * 60]


async def _run_tts_dual_output(
    stage: ResultDecorateStage,
    event,
    result: MessageEventResult,
    platform: str = "webchat",
) -> None:
    stage.ctx.astrbot_config["provider_tts_settings"].update(
        {"enable": True, "dual_output": True}
    )
    stage.tts_trigger_probability = 1
    event.get_platform_name = lambda: platform
    await _consume(stage, event)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "kook_captions"),
    [
        pytest.param("webchat", False, id="webchat"),
        pytest.param("kook", True, id="kook"),
    ],
)
async def test_result_decorate_tts_dual_output_renders_long_text_runs(
    tmp_path, platform, kook_captions
):
    stage = _make_stage(use_file_service=False, callback_api_base="")
    images = [str(tmp_path / f"render-{index}.png") for index in range(2)]
    rendered_text: list[str] = []

    async def fake_render_t2i(text: str, template_name: str | None = None) -> str:
        rendered_text.append(text)
        return images[len(rendered_text) - 1]

    stage.ctx.html_renderer.render_t2i = fake_render_t2i
    provider = SimpleNamespace(
        get_audio=AsyncMock(side_effect=["first.wav", "second.wav", "third.wav"])
    )
    stage.ctx.execution_context.get_using_tts_provider = lambda _umo: provider
    first, second, third = "A" * 30, "B" * 30, "C" * 60
    existing = Record(file="existing.wav", text="original caption")
    attachment = Image.fromURL("https://example.com/attachment.png")
    result = MessageEventResult(
        chain=[attachment, Plain(first), Plain(second), existing, Plain(third)],
        result_content_type=ResultContentType.LLM_RESULT,
    )

    await _run_tts_dual_output(stage, _make_event(result), result, platform)

    assert rendered_text == [
        f"\n\n{first}\n\n{second}",
        f"\n\n{third}",
    ]
    leading, *middle, original, audio3, tail = result.chain
    assert leading == attachment
    assert original == existing and original.text == "original caption"
    audio1, audio2, image1 = middle
    assert isinstance(audio1, Record) and audio1.file == "first.wav"
    assert isinstance(audio2, Record) and audio2.file == "second.wav"
    assert isinstance(audio3, Record) and audio3.file == "third.wav"
    assert image1 == Image.fromFileSystem(images[0])
    assert tail == Image.fromFileSystem(images[1])
    assert [audio1.text, audio2.text, audio3.text] == (
        ["Voice"] * 3 if kook_captions else [first, second, third]
    )


@pytest.mark.asyncio
async def test_result_decorate_tts_dual_output_keeps_text_on_tts_failure():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    provider = SimpleNamespace(
        get_audio=AsyncMock(side_effect=["first.wav", RuntimeError("tts failed")])
    )
    stage.ctx.execution_context.get_using_tts_provider = lambda _umo: provider
    first, second = "A" * 30, "B" * 30
    result = MessageEventResult(
        chain=[Plain(first), Plain(second)],
        result_content_type=ResultContentType.LLM_RESULT,
    )

    await _run_tts_dual_output(stage, _make_event(result), result)

    stage.ctx.html_renderer.render_t2i.assert_not_awaited()
    assert [type(component) for component in result.chain] == [
        Record,
        Plain,
        Plain,
    ]
    assert result.chain[1].text == first
    assert result.chain[2].text == second


@pytest.mark.asyncio
async def test_result_decorate_tts_dual_output_keeps_audio_on_render_failure():
    stage = _make_stage(use_file_service=False, callback_api_base="")
    stage.ctx.html_renderer.render_t2i = AsyncMock(side_effect=RuntimeError("boom"))
    provider = SimpleNamespace(
        get_audio=AsyncMock(side_effect=["first.wav", "second.wav"])
    )
    stage.ctx.execution_context.get_using_tts_provider = lambda _umo: provider
    first, second = "A" * 30, "B" * 30
    result = MessageEventResult(
        chain=[Plain(first), Plain(second)],
        result_content_type=ResultContentType.LLM_RESULT,
    )

    await _run_tts_dual_output(stage, _make_event(result), result)

    assert [type(component) for component in result.chain] == [
        Record,
        Plain,
        Record,
        Plain,
    ]
    assert [result.chain[0].file, result.chain[2].file] == ["first.wav", "second.wav"]
    assert [result.chain[1].text, result.chain[3].text] == [first, second]
