import json
from types import SimpleNamespace

import httpx
import pytest
from anthropic import _base_client as anthropic_base_client
from anthropic.types import Message, TextBlock, ThinkingBlock, Usage

import astrbot.core.provider.sources.anthropic_source as anthropic_source_module
from astrbot.core.agent.llm_types import TokenUsage
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic

sdk_httpx = getattr(
    anthropic_base_client, "httpx", getattr(anthropic_base_client, "httpx2", None)
)


def _provider() -> ProviderAnthropic:
    return ProviderAnthropic.__new__(ProviderAnthropic)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("custom_headers", "expected_key"),
    [({}, "test-key"), ({"x-api-key": "override-key"}, "override-key")],
)
async def test_anthropic_request_sends_single_api_key_header(
    monkeypatch, custom_headers, expected_key
):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)

    def handle(request):
        assert request.headers.get_list("x-api-key") == [expected_key]
        return sdk_httpx.Response(200, json={})

    async with sdk_httpx.AsyncClient(
        transport=sdk_httpx.MockTransport(handle)
    ) as http_client:
        monkeypatch.setattr(
            ProviderAnthropic,
            "_create_http_client",
            lambda self, config: http_client,
        )
        provider = ProviderAnthropic(
            provider_config={
                "key": ["test-key"],
                "api_base": "https://opencode.ai/zen/go",
                "custom_headers": custom_headers,
            },
            provider_settings={},
        )
        provider.client.max_retries = 0
        await provider.client.messages.with_raw_response.create(
            model="claude-test",
            max_tokens=16,
            messages=[{"role": "user", "content": "hi"}],
        )


def test_anthropic_extract_usage_counts_cache_creation_input():
    provider = _provider()

    usage = provider._extract_usage(
        SimpleNamespace(
            input_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=50,
            output_tokens=20,
        )
    )

    assert usage.input_other == 60
    assert usage.input_cached == 100
    assert usage.input == 160
    assert usage.output == 20


def test_anthropic_extract_usage_without_cache_breakpoints():
    provider = _provider()

    usage = provider._extract_usage(
        SimpleNamespace(
            input_tokens=30,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=None,
            output_tokens=10,
        )
    )

    assert usage.input_other == 30
    assert usage.input_cached == 0
    assert usage.input == 30
    assert usage.output == 10


def test_anthropic_extract_usage_none_returns_empty():
    provider = _provider()

    assert provider._extract_usage(None) == TokenUsage()


def test_anthropic_update_usage_counts_cache_creation_input():
    provider = _provider()
    token_usage = TokenUsage(input_other=5, input_cached=0, output=0)

    provider._update_usage(
        token_usage,
        SimpleNamespace(
            input_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=50,
            output_tokens=20,
        ),
    )

    assert token_usage.input_other == 60
    assert token_usage.input_cached == 100
    assert token_usage.input == 160
    assert token_usage.output == 20


def test_anthropic_update_usage_omitted_fields_are_preserved():
    provider = _provider()
    token_usage = TokenUsage(input_other=5, input_cached=0, output=0)

    provider._update_usage(
        token_usage,
        SimpleNamespace(
            input_tokens=None,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=None,
            output_tokens=7,
        ),
    )

    assert token_usage.input_other == 5
    assert token_usage.input_cached == 0
    assert token_usage.output == 7


def test_anthropic_update_usage_zero_cache_creation_keeps_input_tokens():
    provider = _provider()
    token_usage = TokenUsage()

    provider._update_usage(
        token_usage,
        SimpleNamespace(
            input_tokens=12,
            cache_read_input_tokens=3,
            cache_creation_input_tokens=0,
            output_tokens=4,
        ),
    )

    assert token_usage.input_other == 12
    assert token_usage.input_cached == 3
    assert token_usage.output == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "custom_extra_body",
        "registered_name",
        "expected_names",
        "expected_extra_body",
        "expected_custom_tool",
    ),
    [
        (
            {
                "tools": [{"type": "web_search_20250305", "name": "web_search"}],
                "custom_flag": True,
            },
            "get_time",
            ["get_time", "web_search"],
            {"custom_flag": True},
            {"type": "web_search_20250305", "name": "web_search"},
        ),
        (
            {
                "tools": [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": 3,
                    }
                ]
            },
            "web_search",
            ["web_search"],
            {},
            {
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": 3,
            },
        ),
        (None, "get_time", ["get_time"], {}, None),
    ],
)
async def test_anthropic_query_merges_custom_tools(
    custom_extra_body,
    registered_name,
    expected_names,
    expected_extra_body,
    expected_custom_tool,
):
    provider = ProviderAnthropic(
        provider_config={
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "model": "claude-test",
            "key": ["test-key"],
            "custom_extra_body": custom_extra_body,
        },
        provider_settings={},
    )
    captured: dict[str, object] = {}

    class FakeMessages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return Message(
                id="msg_1",
                content=[TextBlock(text="ok", type="text")],
                model="claude-test",
                role="assistant",
                stop_reason="end_turn",
                stop_sequence=None,
                type="message",
                usage=Usage(input_tokens=1, output_tokens=1),
            )

    provider.client = SimpleNamespace(messages=FakeMessages())
    tools = ToolSet(
        [
            FunctionTool(
                name=registered_name,
                description="Test tool.",
                parameters={"type": "object", "properties": {}},
            )
        ]
    )

    await provider._query({"model": "claude-test", "messages": []}, tools)

    assert [tool["name"] for tool in captured["tools"]] == expected_names
    assert captured["extra_body"] == expected_extra_body
    if expected_custom_tool is not None:
        assert (
            next(tool for tool in captured["tools"] if tool["name"] == "web_search")
            == expected_custom_tool
        )


def _build_anthropic_tool_sse(
    blocks: list[tuple[str | None, bool, dict | None, str, str]],
    stop_reasons: tuple[str | None, ...],
    include_stop: bool,
) -> bytes:
    events: list[dict] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            },
        }
    ]
    for i, (partial_json, closed, start_input, tool_id, tool_name) in enumerate(
        blocks
    ):
        events.append(
            {
                "type": "content_block_start",
                "index": i,
                "content_block": {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": tool_name,
                    "input": start_input or {},
                },
            }
        )
        if partial_json is not None:
            json_chunks = (
                partial_json if isinstance(partial_json, list) else [partial_json]
            )
            for chunk in json_chunks:
                events.append(
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": chunk,
                        },
                    }
                )
        if closed:
            events.append({"type": "content_block_stop", "index": i})
    for i, reason in enumerate(stop_reasons, start=1):
        events.append(
            {
                "type": "message_delta",
                "delta": {"stop_reason": reason, "stop_sequence": None},
                "usage": {"output_tokens": i},
            }
        )
    if include_stop:
        events.append({"type": "message_stop"})
    return "".join(
        f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n" for ev in events
    ).encode()


def _make_sse_anthropic_provider(
    monkeypatch, body: bytes
) -> ProviderAnthropic:
    assert sdk_httpx is not None
    transport = sdk_httpx.MockTransport(
        lambda request: sdk_httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
        )
    )
    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda self, provider_config: sdk_httpx.AsyncClient(transport=transport),
    )
    return ProviderAnthropic(
        {
            "id": "test",
            "type": "anthropic_chat_completion",
            "key": ["sk-test"],
            "model": "claude-test",
            "api_base": "https://api.anthropic.test",
        },
        {},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "start_input", "expected_args"),
    [
        ([""], None, {}),
        ([], None, {}),
        (["", '{"tz": "UTC"}'], None, {"tz": "UTC"}),
        ([], {"tz": "UTC"}, {"tz": "UTC"}),
    ],
)
async def test_anthropic_stream_keeps_tool_call_with_empty_input(
    monkeypatch, chunks, start_input, expected_args
):
    body = _build_anthropic_tool_sse(
        [(chunks or None, True, start_input, "toolu_01", "get_time")],
        ("tool_use",),
        True,
    )
    provider = _make_sse_anthropic_provider(monkeypatch, body)
    tools = ToolSet(
        [
            FunctionTool(
                name="get_time",
                description="Return the current time.",
                parameters={"type": "object", "properties": {}},
            )
        ]
    )
    payloads = {
        "messages": [{"role": "user", "content": "what time is it?"}],
        "model": "claude-test",
    }

    try:
        responses = [
            response async for response in provider._query_stream(payloads, tools)
        ]
    finally:
        await provider.terminate()

    tool_chunks = [response for response in responses if response.role == "tool"]
    assert len(tool_chunks) == 1
    final = responses[-1]
    assert not final.is_chunk
    for response in (tool_chunks[0], final):
        assert response.tools_call_name == ["get_time"]
        assert response.tools_call_args == [expected_args]
        assert response.tools_call_ids == ["toolu_01"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "tool_input", "expected_finish", "error_match"),
    [
        ("max_tokens", {"a": 1}, "length", None),
        ("tool_use", ["bad"], "tool_use", "JSON object"),
        ("tool_use", None, "tool_use", None),
        ("max_tokens", "thinking", "length", None),
    ],
)
async def test_anthropic_query_surfaces_max_tokens_and_invalid_tool_use(
    monkeypatch, stop_reason, tool_input, expected_finish, error_match
):
    from anthropic.types import ToolUseBlock

    block = (
        ThinkingBlock(type="thinking", thinking="still thinking", signature="s1")
        if tool_input == "thinking"
        else ToolUseBlock.model_construct(
            type="tool_use", id="t1", name="fn", input=tool_input
        )
    )
    msg = Message.model_construct(
        id="msg_case",
        content=[block],
        model="claude-test",
        role="assistant",
        stop_reason=stop_reason,
        stop_sequence=None,
        type="message",
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    provider = ProviderAnthropic(
        {
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "model": "claude-test",
            "key": ["sk-test"],
        },
        {},
    )

    async def fake_create(**kwargs):
        return msg

    monkeypatch.setattr(provider.client.messages, "create", fake_create)
    try:
        res = await provider._query({"model": "claude-test", "messages": []}, None)
        assert res.finish_reason == expected_finish
        if tool_input == "thinking":
            assert res.reasoning_content == "still thinking"
            assert res.completion_text == ""
        elif error_match is None:
            expected_args = tool_input if isinstance(tool_input, dict) else {}
            assert res.tools_call_args == [expected_args]
            assert res.tools_call_errors == {}
        else:
            assert res.tools_call_args == [{}]
            assert error_match in res.tools_call_errors["t1"]
    finally:
        await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "blocks",
        "stop_reasons",
        "include_stop",
        "expected_finish",
        "expected_errors",
        "expected_tool_ids",
    ),
    [
        (
            [('{"k":', True, None, "t1", "fn_1")],
            ("tool_use",),
            True,
            "tool_use",
            {"t1": "Invalid JSON arguments"},
            [],
        ),
        (
            [("[1, 2]", True, None, "t1", "fn_1")],
            ("tool_use",),
            True,
            "tool_use",
            {"t1": "JSON object"},
            [],
        ),
        (
            [("null", True, None, "t1", "fn_1")],
            ("tool_use",),
            True,
            "tool_use",
            {},
            ["t1"],
        ),
        (
            [
                ('{"ok": true}', True, None, "t1", "fn_1"),
                ('{"bad":', True, None, "t2", "fn_2"),
            ],
            ("tool_use",),
            True,
            "tool_use",
            {"t2": "Invalid JSON arguments"},
            ["t1"],
        ),
        (
            [('{"k": 1}', True, None, "t1", "fn_1")],
            ("max_tokens", None),
            True,
            "length",
            {},
            [],
        ),
        (
            [('{"k":', False, None, "t1", "fn_1")],
            ("max_tokens",),
            True,
            "length",
            {"t1": "Invalid JSON arguments"},
            [],
        ),
        (
            [('{"k": 1}', True, None, "t1", "fn_1")],
            ("tool_use",),
            False,
            "tool_use",
            {},
            ["t1"],
        ),
    ],
)
async def test_anthropic_stream_surfaces_truncated_and_malformed_tool_calls(
    monkeypatch,
    blocks,
    stop_reasons,
    include_stop,
    expected_finish,
    expected_errors,
    expected_tool_ids,
):
    body = _build_anthropic_tool_sse(blocks, stop_reasons, include_stop)
    provider = _make_sse_anthropic_provider(monkeypatch, body)
    try:
        chunks = [
            chunk
            async for chunk in provider._query_stream(
                {
                    "messages": [{"role": "user", "content": "hi"}],
                    "model": "claude-test",
                },
                None,
            )
        ]
    finally:
        await provider.terminate()

    tool_chunks = [c for c in chunks if c.role == "tool"]
    assert [c.tools_call_ids[0] for c in tool_chunks] == expected_tool_ids
    final = chunks[-1]
    assert final.finish_reason == expected_finish
    assert set(final.tools_call_errors) == set(expected_errors)
    for call_id, fragment in expected_errors.items():
        assert fragment in final.tools_call_errors[call_id]
        assert "raw=" not in final.tools_call_errors[call_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocks", "stop_reasons", "include_stop", "error_match"),
    [
        ([('{"k": 1}', False, None, "t1", "fn_1")], (), False, "incomplete tool call"),
        (
            [(None, True, None, "t1", "fn_1")],
            (),
            False,
            "without message_stop or stop_reason",
        ),
        (
            [
                ('{"ok": true}', True, None, "t1", "fn_1"),
                ('{"bad":', True, None, "t1", "fn_2"),
            ],
            ("tool_use",),
            True,
            "empty or duplicate",
        ),
    ],
)
async def test_anthropic_stream_rejects_dropped_tool_stream(
    monkeypatch, blocks, stop_reasons, include_stop, error_match
):
    from astrbot.core.exceptions import ToolCallArgumentError

    body = _build_anthropic_tool_sse(blocks, stop_reasons, include_stop)
    provider = _make_sse_anthropic_provider(monkeypatch, body)
    emitted_tools = []
    try:
        with pytest.raises(ToolCallArgumentError, match=error_match):
            async for chunk in provider._query_stream(
                {
                    "messages": [{"role": "user", "content": "hi"}],
                    "model": "claude-test",
                },
                None,
            ):
                if chunk.role == "tool":
                    emitted_tools.append(chunk)
    finally:
        await provider.terminate()

    assert emitted_tools == []


@pytest.mark.asyncio
async def test_anthropic_query_accumulates_text_blocks_and_honors_max_tokens():
    provider = ProviderAnthropic(
        provider_config={
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "model": "claude-test",
            "key": ["test-key"],
            "max_tokens": 1234,
        },
        provider_settings={},
    )
    captured: dict[str, object] = {}

    class FakeMessages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return Message(
                id="msg_1",
                content=[
                    TextBlock(text="first", type="text"),
                    TextBlock(text=" second", type="text"),
                ],
                model="claude-test",
                role="assistant",
                stop_reason="end_turn",
                stop_sequence=None,
                type="message",
                usage=Usage(input_tokens=1, output_tokens=1),
            )

    provider.client = SimpleNamespace(messages=FakeMessages())

    response = await provider._query(
        {"model": "claude-test", "messages": []},
        None,
    )

    assert response.completion_text == "first second"
    assert captured["max_tokens"] == 1234


@pytest.mark.asyncio
async def test_anthropic_query_treats_null_content_as_empty_output():
    from astrbot.core.exceptions import EmptyModelOutputError

    provider = ProviderAnthropic(
        provider_config={
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "model": "claude-test",
            "key": ["test-key"],
        },
        provider_settings={},
    )

    class FakeMessages:
        async def create(self, **kwargs):
            return Message.model_construct(
                id="msg_null",
                content=None,
                model="claude-test",
                role="assistant",
                stop_reason="end_turn",
                stop_sequence=None,
                type="message",
                usage=None,
            )

    provider.client = SimpleNamespace(messages=FakeMessages())

    with pytest.raises(EmptyModelOutputError, match="completion_id=msg_null"):
        await provider._query({"model": "claude-test", "messages": []}, None)


@pytest.mark.asyncio
async def test_anthropic_query_logs_configured_proxy_route(monkeypatch):
    provider = ProviderAnthropic.__new__(ProviderAnthropic)
    provider.provider_config = {
        "proxy_mode": "custom",
        "proxy_url": "http://proxy.test",
    }
    provider.model_name = "claude-test"
    provider.thinking_config = {}
    connection_log = []

    class _FailingChatRequest:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            raise httpx.ConnectError("upstream reset")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(
        anthropic_source_module,
        "chat_request",
        lambda *args, **kwargs: _FailingChatRequest(),
    )
    monkeypatch.setattr(
        anthropic_source_module,
        "log_connection_failure",
        lambda provider_name, error, proxy: connection_log.append(
            (provider_name, error, proxy)
        ),
    )

    with pytest.raises(httpx.ConnectError):
        await provider._query({"messages": []}, None)

    assert len(connection_log) == 1
    assert connection_log[0][0] == "Anthropic"
    assert connection_log[0][2] == "http://proxy.test"
    assert isinstance(connection_log[0][1], httpx.ConnectError)


def test_anthropic_replay_origin_isolates_thinking_blocks():
    from astrbot.core.provider.sources.kimi_code_source import ProviderKimiCode

    claude = ProviderAnthropic.__new__(ProviderAnthropic)
    claude.provider_config = {
        "id": "claude-main",
        "type": "anthropic_chat_completion",
    }
    claude.base_url = "https://api.anthropic.com"
    claude.model_name = "claude-sonnet-4-5"

    kimi = ProviderKimiCode.__new__(ProviderKimiCode)
    kimi.provider_config = {
        "id": "kimi-main",
        "type": "kimi_code_chat_completion",
    }
    kimi.base_url = "https://api.kimi.com/coding"
    kimi.model_name = "claude-sonnet-4-5"

    claude_origin = claude.get_replay_origin()
    kimi_origin = kimi.get_replay_origin()
    assert claude_origin != kimi_origin
    assert claude_origin != claude.get_replay_origin(model="claude-opus-4-5")

    text_block = {"type": "text", "text": "answer"}
    history = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "think",
                    "think": "  exact whitespace  ",
                    "encrypted": "sig-claude",
                    "replay_origin": claude_origin,
                },
                text_block,
            ],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "think",
                    "think": "kimi thought",
                    "encrypted": "sig-kimi",
                    "replay_origin": kimi_origin,
                },
                text_block,
            ],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "think",
                    "think": "legacy thought",
                    "encrypted": "sig-legacy",
                },
                text_block,
            ],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "think",
                    "think": "",
                    "encrypted": "sig-omitted",
                    "replay_origin": claude_origin,
                },
                text_block,
            ],
        },
    ]

    _, messages = claude._prepare_payload(history, replay_origin=claude_origin)

    assert messages[0]["content"] == [
        {
            "type": "thinking",
            "thinking": "  exact whitespace  ",
            "signature": "sig-claude",
        },
        text_block,
    ]
    assert messages[1]["content"] == [text_block]
    assert messages[2]["content"] == [text_block]
    assert messages[3]["content"] == [
        {
            "type": "thinking",
            "thinking": "",
            "signature": "sig-omitted",
        },
        text_block,
    ]


@pytest.mark.asyncio
async def test_anthropic_query_preserves_thinking_whitespace_and_extra_body_model():
    provider = ProviderAnthropic(
        provider_config={
            "id": "anthropic-test",
            "type": "anthropic_chat_completion",
            "model": "claude-base",
            "key": ["test-key"],
            "custom_extra_body": {"model": "claude-override"},
        },
        provider_settings={},
    )

    class FakeMessages:
        async def create(self, **kwargs):
            return Message(
                id="msg_think",
                content=[
                    ThinkingBlock(
                        type="thinking",
                        thinking="\n  step 1  \n",
                        signature="sig_123",
                    ),
                    TextBlock(text="ok", type="text"),
                ],
                model="claude-override",
                role="assistant",
                stop_reason="end_turn",
                stop_sequence=None,
                type="message",
                usage=Usage(input_tokens=1, output_tokens=1),
            )

    provider.client = SimpleNamespace(messages=FakeMessages())

    response = await provider._query({"model": "claude-base", "messages": []}, None)

    from astrbot.core.provider.provider import build_replay_origin

    assert response.reasoning_content == "\n  step 1  \n"
    assert response.reasoning_signature == "sig_123"
    assert response.replay_origin == build_replay_origin(
        "anthropic_chat_completion",
        "anthropic-test",
        "https://api.anthropic.com",
        "claude-override",
    )
    assert response.replay_origin != build_replay_origin(
        "anthropic_chat_completion",
        "anthropic-test",
        "https://api.anthropic.com",
        "claude-base",
    )
