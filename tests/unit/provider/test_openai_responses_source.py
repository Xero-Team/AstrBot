import asyncio
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import BadRequestError

import astrbot.core.provider.sources.openai_responses_source as openai_responses_module
from astrbot.core.agent.history_sanitizer import IMAGE_HISTORY_PLACEHOLDER
from astrbot.core.agent.message import ProviderMessageState
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.exceptions import ProviderResponseError
from astrbot.core.provider.sources.openai_responses_source import (
    ProviderOpenAIResponses,
)


def _provider() -> ProviderOpenAIResponses:
    provider = ProviderOpenAIResponses.__new__(ProviderOpenAIResponses)
    provider.provider_config = {
        "id": "responses",
        "responses_state_mode": "stateless",
        "store": False,
    }
    provider.model_name = "gpt-test"
    return provider


def test_responses_provider_is_direct_provider_subclass():
    from astrbot.core.provider.provider import Provider

    assert ProviderOpenAIResponses.__bases__ == (Provider,)


@pytest.mark.asyncio
async def test_responses_history_keeps_omitted_images_as_text() -> None:
    provider = _provider()

    items, instructions = await provider._input_items_from_history(
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": IMAGE_HISTORY_PLACEHOLDER},
                    },
                ],
            },
        ],
        "gpt-test",
    )

    assert instructions == ""
    assert items == [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": IMAGE_HISTORY_PLACEHOLDER}],
        },
    ]


@pytest.mark.asyncio
async def test_responses_history_uses_output_text_for_assistant_messages() -> None:
    provider = _provider()

    items, instructions = await provider._input_items_from_history(
        [
            {"role": "assistant", "content": "previous answer"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "another answer"}],
            },
        ],
        "gpt-test",
    )

    assert instructions == ""
    assert items == [
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "previous answer"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "another answer"}],
        },
    ]


def test_null_api_version_uses_regular_openai_client(monkeypatch):
    created = []

    def regular_client(**kwargs):
        created.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(openai_responses_module, "AsyncOpenAI", regular_client)
    monkeypatch.setattr(
        openai_responses_module,
        "AsyncAzureOpenAI",
        lambda **_kwargs: pytest.fail("null api_version must not select Azure"),
    )
    monkeypatch.setattr(
        openai_responses_module,
        "create_proxy_client",
        lambda *_args, **_kwargs: SimpleNamespace(),
    )

    ProviderOpenAIResponses(
        {
            "id": "responses",
            "type": "openai_responses",
            "model": "gpt-test",
            "key": ["test-key"],
            "api_version": None,
        },
        {},
    )

    assert created[0]["base_url"] is None
    assert created[0]["max_retries"] == 0


def test_responses_tools_preserve_plugin_schema():
    tool = FunctionTool(
        name="weather",
        description="Weather",
        parameters={"type": "object", "properties": {"city": {"type": "string"}}},
        handler=None,
    )
    schema = ToolSet([tool]).openai_responses_schema()
    assert schema == [
        {
            "type": "function",
            "name": "weather",
            "description": "Weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
            },
        }
    ]


def test_responses_schema_preserves_nested_optional_fields():
    tool = FunctionTool(
        name="send_message_to_user",
        description="Send messages",
        parameters={
            "type": "object",
            "properties": {
                "messages": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "channel": {"type": "string"},
                        },
                    },
                }
            },
        },
        handler=None,
    )

    schema = ToolSet([tool]).openai_responses_schema()[0]

    assert schema["parameters"] == {
        "type": "object",
        "properties": {
            "messages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "channel": {"type": "string"},
                    },
                },
            }
        },
    }


def test_responses_schema_keeps_free_form_object_schema():
    tool = FunctionTool(
        name="shell",
        description="Run shell",
        parameters={
            "type": "object",
            "properties": {
                "environment": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                }
            },
        },
        handler=None,
    )

    schema = ToolSet([tool]).openai_responses_schema()[0]

    assert "strict" not in schema
    assert "required" not in schema["parameters"]
    assert schema["parameters"]["properties"]["environment"][
        "additionalProperties"
    ] == {"type": "string"}


def test_native_web_search_uses_only_current_responses_tool_fields():
    provider = _provider()
    provider.provider_config["web_search"] = {
        "enable": True,
        "search_context_size": "high",
        "allowed_domains": ["example.com"],
        "user_location": {"type": "approximate", "country": "US"},
        "include_sources": True,
        "include_raw_results": True,
    }

    tools = provider._tools(None)
    options = provider._request_options(
        model="gpt-test",
        items=[],
        instructions="",
        func_tool=None,
        tool_choice="auto",
        extra={},
    )

    assert tools == [
        {
            "type": "web_search",
            "search_context_size": "high",
            "filters": {"allowed_domains": ["example.com"]},
            "user_location": {"type": "approximate", "country": "US"},
        }
    ]
    assert options["include"] == [
        "reasoning.encrypted_content",
        "web_search_call.action.sources",
        "web_search_call.results",
    ]


def test_responses_omits_boolean_reasoning_capability_but_keeps_reasoning_object():
    provider = _provider()
    provider.provider_config["reasoning"] = True

    options = provider._request_options(
        model="gpt-test",
        items=[],
        instructions="",
        func_tool=None,
        tool_choice="auto",
        extra={},
    )

    assert "reasoning" not in options

    provider.provider_config["reasoning"] = {"effort": "medium"}
    options = provider._request_options(
        model="gpt-test",
        items=[],
        instructions="",
        func_tool=None,
        tool_choice="auto",
        extra={},
    )

    assert options["reasoning"] == {"effort": "medium"}


def test_parse_responses_output_tools_usage_and_citations():
    provider = _provider()
    response = SimpleNamespace(
        id="resp_1",
        model="gpt-test",
        status="completed",
        incomplete_details=None,
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=4,
            input_tokens_details=SimpleNamespace(cached_tokens=3),
        ),
        output=[
            SimpleNamespace(
                type="message",
                content=[
                    SimpleNamespace(
                        type="output_text",
                        text="hello",
                        annotations=[
                            SimpleNamespace(
                                type="url_citation",
                                url="https://example.com",
                                title="Example",
                                start_index=0,
                                end_index=5,
                            )
                        ],
                    )
                ],
            ),
            SimpleNamespace(
                type="function_call",
                call_id="call_1",
                name="weather",
                arguments='{"city":"Paris"}',
                content=[],
            ),
            SimpleNamespace(
                type="web_search_call",
                action=SimpleNamespace(
                    sources=[
                        SimpleNamespace(
                            url="https://source.example",
                            title="Source",
                            snippet="Source snippet",
                        )
                    ]
                ),
                content=[],
            ),
        ],
    )

    result = provider._parse(response)

    assert result.completion_text == "hello"
    assert result.tools_call_args == [{"city": "Paris"}]
    assert result.usage.input_other == 7
    assert result.citations[0].url == "https://example.com"
    assert result.sources[0].url == "https://source.example"
    assert result.provider_state.data["response_id"] == "resp_1"
    assert result.provider_state.data["replay_origin"] == provider.get_replay_origin()
    assert result.replay_origin == provider.get_replay_origin()


@pytest.mark.asyncio
async def test_responses_reject_audio_input():
    provider = _provider()
    with pytest.raises(Exception, match="audio input"):
        await provider.text_chat(audio_urls=["x.wav"])


def _completed_response(*, response_id: str = "resp_1"):
    return SimpleNamespace(
        id=response_id,
        model="gpt-test",
        status="completed",
        incomplete_details=None,
        usage=SimpleNamespace(
            input_tokens=2,
            output_tokens=1,
            input_tokens_details=SimpleNamespace(cached_tokens=0),
        ),
        output=[
            SimpleNamespace(
                type="message",
                content=[
                    SimpleNamespace(type="output_text", text="done", annotations=[])
                ],
            )
        ],
    )


class _ResponsesClient:
    def __init__(self, response):
        self.response = response
        self.create_calls = []
        self.retrieve_calls = []
        self.cancel_calls = []
        self.conversation_creations = 0
        self.created_conversation_id = "conv_1"

    async def create(self, **options):
        self.create_calls.append(options)
        return self.response

    async def retrieve(self, response_id, **options):
        self.retrieve_calls.append((response_id, options))
        return self.response

    async def cancel(self, response_id):
        self.cancel_calls.append(response_id)
        return self.response


def _configured_provider(config: dict, client: _ResponsesClient):
    provider = _provider()
    provider.provider_config = {"id": "responses", **config}
    provider.api_keys = ["key"]
    provider._client_for = lambda _key: SimpleNamespace(
        responses=client,
        conversations=SimpleNamespace(create=provider_conversation_create(client)),
    )
    return provider


def provider_conversation_create(client: _ResponsesClient):
    async def create():
        client.conversation_creations += 1
        return SimpleNamespace(id=client.created_conversation_id)

    return create


@pytest.mark.asyncio
async def test_stateless_state_replays_input_safe_output_items():
    provider = _provider()
    replayed = [
        {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "ciphertext",
            "summary": [],
            "status": "completed",
        },
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "content": [],
            "status": "completed",
        },
    ]
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "output_items": replayed,
            "replay_origin": provider.get_replay_origin(),
        },
    )

    items, _ = await provider._input_items(
        [{"role": "assistant", "content": "ignored", "provider_state": state}],
        "next",
        None,
        None,
        "gpt-test",
    )

    assert items[:2] == [
        {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "ciphertext",
            "summary": [],
        },
        {"type": "message", "id": "msg_1", "role": "assistant", "content": []},
    ]
    assert replayed[0]["status"] == "completed"
    assert items[2] == {
        "role": "user",
        "content": [{"type": "input_text", "text": "next"}],
    }


@pytest.mark.asyncio
async def test_previous_response_id_sends_only_incremental_input():
    client = _ResponsesClient(_completed_response(response_id="resp_2"))
    provider = _configured_provider(
        {"responses_state_mode": "previous_response_id", "store": True}, client
    )
    previous_user = {"role": "user", "content": "first"}
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "response_id": "resp_1",
            "context_fingerprint": provider._fingerprint([previous_user]),
            "replay_origin": provider.get_replay_origin(),
        },
    )

    await provider.text_chat(
        prompt="second",
        contexts=[
            previous_user,
            {"role": "assistant", "content": "first answer", "provider_state": state},
        ],
    )

    options = client.create_calls[0]
    assert options["previous_response_id"] == "resp_1"
    assert options["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "second"}]}
    ]
    assert options["store"] is True


@pytest.mark.asyncio
async def test_conversation_state_creates_and_attaches_conversation():
    client = _ResponsesClient(_completed_response())
    provider = _configured_provider(
        {"responses_state_mode": "conversation", "store": True}, client
    )

    result = await provider.text_chat(prompt="hello")

    assert client.conversation_creations == 1
    assert client.create_calls[0]["conversation"] == "conv_1"
    assert result.provider_state.data["conversation_id"] == "conv_1"


@pytest.mark.asyncio
async def test_background_polling_is_abortable_and_cancels_remote_response():
    queued = SimpleNamespace(id="resp_background", status="queued")
    client = _ResponsesClient(queued)
    provider = _provider()
    provider.provider_config.update(
        {
            "responses_background_timeout": 60,
            "responses_background_poll_interval": 60,
        }
    )
    signal = asyncio.Event()
    task = asyncio.create_task(
        provider._poll_background(SimpleNamespace(responses=client), queued, signal)
    )
    await asyncio.sleep(0)
    signal.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.cancel_calls == ["resp_background"]


@pytest.mark.asyncio
async def test_background_timeout_cancels_remote_response():
    queued = SimpleNamespace(id="resp_background", status="queued")
    client = _ResponsesClient(queued)
    provider = _provider()
    provider.provider_config.update(
        {
            "responses_background_timeout": 0,
            "responses_background_poll_interval": 1,
        }
    )

    with pytest.raises(ProviderResponseError, match="timed out"):
        await provider._poll_background(SimpleNamespace(responses=client), queued, None)
    assert client.cancel_calls == ["resp_background"]


class _EventStream:
    def __init__(self, events):
        self.events = iter(events)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            event = next(self.events)
        except StopIteration as exc:
            raise StopAsyncIteration from exc
        if isinstance(event, BaseException):
            raise event
        return event


class _BlockingEventStream:
    def __init__(self, first_event):
        self.first_event = first_event
        self.first_sent = False
        self.waiting = asyncio.Event()
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.first_sent:
            self.first_sent = True
            return self.first_event
        self.waiting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_stream_uses_call_id_for_function_argument_deltas_and_final_response():
    final = _completed_response()
    final.output.append(
        SimpleNamespace(
            type="function_call",
            id="item_1",
            call_id="call_1",
            name="weather",
            arguments='{"city":"Paris"}',
            content=[],
        )
    )
    stream = _EventStream(
        [
            SimpleNamespace(
                type="response.output_item.added",
                response_id="resp_1",
                sequence_number=1,
                item=SimpleNamespace(
                    type="function_call",
                    id="item_1",
                    call_id="call_1",
                    name="weather",
                ),
            ),
            SimpleNamespace(
                type="response.function_call_arguments.delta",
                response_id="resp_1",
                sequence_number=2,
                item_id="item_1",
                delta='{"city":',
            ),
            SimpleNamespace(
                type="response.function_call_arguments.done",
                response_id="resp_1",
                sequence_number=3,
                item_id="item_1",
                output_index=0,
                name="weather",
                arguments='{"city":"Paris"}',
            ),
            SimpleNamespace(
                type="response.completed",
                response=final,
                sequence_number=4,
            ),
        ]
    )
    client = _ResponsesClient(stream)
    provider = _configured_provider({}, client)

    responses = [item async for item in provider.text_chat_stream(prompt="weather")]

    assert responses[0].tools_call_ids == ["call_1"]
    assert responses[0].tools_call_name == ["weather"]
    assert responses[0].tools_call_extra_content == {
        "call_1": {"arguments_delta": '{"city":'}
    }
    assert responses[-1].tools_call_ids == ["call_1"]
    assert responses[-1].tools_call_args == [{"city": "Paris"}]


@pytest.mark.asyncio
async def test_stream_abort_waiting_for_event_cancels_response_and_closes_stream():
    signal = asyncio.Event()
    stream = _BlockingEventStream(
        SimpleNamespace(
            type="response.output_text.delta",
            response_id="resp_abort",
            sequence_number=1,
            delta="visible",
        )
    )
    client = _ResponsesClient(stream)
    provider = _configured_provider({"responses_background": True}, client)
    responses = provider.text_chat_stream(prompt="hello", abort_signal=signal)

    first = await anext(responses)
    assert first.completion_text == "visible"
    waiting = asyncio.create_task(anext(responses))
    await stream.waiting.wait()
    signal.set()

    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert client.cancel_calls == ["resp_abort"]
    assert stream.closed is True


@pytest.mark.asyncio
async def test_background_stream_recovers_from_last_sequence_without_replaying_delta():
    final = _completed_response(response_id="resp_recover")
    initial = _EventStream(
        [
            SimpleNamespace(
                type="response.output_text.delta",
                response_id="resp_recover",
                sequence_number=7,
                delta="once",
            ),
            RuntimeError("connection lost"),
        ]
    )
    recovered = _EventStream(
        [SimpleNamespace(type="response.completed", response=final, sequence_number=8)]
    )

    class Client(_ResponsesClient):
        async def retrieve(self, response_id, **options):
            self.retrieve_calls.append((response_id, options))
            return recovered

    client = Client(initial)
    provider = _configured_provider({"responses_background": True}, client)

    responses = [item async for item in provider.text_chat_stream(prompt="hello")]

    assert [item.completion_text for item in responses[:-1]] == ["once"]
    assert client.retrieve_calls == [
        ("resp_recover", {"stream": True, "starting_after": 7})
    ]


@pytest.mark.asyncio
async def test_non_background_interruption_is_not_replayed():
    stream = _EventStream(
        [
            SimpleNamespace(
                type="response.output_text.delta",
                response_id="resp_no_replay",
                sequence_number=1,
                delta="once",
            ),
            RuntimeError("connection lost"),
        ]
    )
    client = _ResponsesClient(stream)
    provider = _configured_provider({}, client)

    with pytest.raises(ProviderResponseError, match="not replayed"):
        _ = [item async for item in provider.text_chat_stream(prompt="hello")]
    assert client.retrieve_calls == []


@pytest.mark.asyncio
async def test_stream_context_fingerprint_mismatch_uses_full_history():
    final = _completed_response()
    stream = _EventStream([SimpleNamespace(type="response.completed", response=final)])
    client = _ResponsesClient(stream)
    provider = _configured_provider(
        {"responses_state_mode": "previous_response_id", "store": True}, client
    )
    previous_user = {"role": "user", "content": "original"}
    stale_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "response_id": "resp_stale",
            "context_fingerprint": "mismatch",
            "replay_origin": provider.get_replay_origin(),
        },
    )

    _ = [
        item
        async for item in provider.text_chat_stream(
            prompt="next",
            contexts=[
                previous_user,
                {"role": "assistant", "content": "old", "provider_state": stale_state},
            ],
        )
    ]

    options = client.create_calls[0]
    assert "previous_response_id" not in options
    assert len(options["input"]) == 3


@pytest.mark.asyncio
async def test_stream_conversation_creates_then_reuses_and_persists_state():
    first = _completed_response(response_id="resp_first")
    second = _completed_response(response_id="resp_second")
    client = _ResponsesClient(
        _EventStream([SimpleNamespace(type="response.completed", response=first)])
    )
    provider = _configured_provider(
        {"responses_state_mode": "conversation", "store": True}, client
    )

    first_result = [item async for item in provider.text_chat_stream(prompt="first")][
        -1
    ]
    client.response = _EventStream(
        [SimpleNamespace(type="response.completed", response=second)]
    )
    second_result = [
        item
        async for item in provider.text_chat_stream(
            prompt="second",
            contexts=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "first"}],
                },
                {
                    "role": "assistant",
                    "content": "first",
                    "provider_state": first_result.provider_state,
                },
            ],
        )
    ][-1]

    assert client.conversation_creations == 1
    assert (
        client.create_calls[0]["conversation"] == client.create_calls[1]["conversation"]
    )
    assert second_result.provider_state.data["conversation_id"] == "conv_1"


@pytest.mark.asyncio
async def test_stream_requires_completed_event_and_preserves_cancellation():
    client = _ResponsesClient(_EventStream([]))
    provider = _configured_provider({}, client)

    with pytest.raises(ProviderResponseError, match="without response.completed"):
        _ = [item async for item in provider.text_chat_stream(prompt="hello")]

    signal = asyncio.Event()
    signal.set()
    provider = _configured_provider({}, _ResponsesClient(_EventStream([])))
    with pytest.raises(asyncio.CancelledError):
        _ = [
            item
            async for item in provider.text_chat_stream(
                prompt="hello", abort_signal=signal
            )
        ]


@pytest.mark.asyncio
async def test_input_items_sanitize_legacy_tool_call_history():
    provider = _provider()
    contexts = [
        {"role": "user", "content": "turn 1"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "search",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q":"a"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "search", "content": "first"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                "malformed",
                {
                    "id": "unanswered",
                    "type": "function",
                    "function": {"name": "skip", "arguments": "{}"},
                },
                {
                    "id": "search",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q":"b"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "search", "content": "second"},
        {"role": "tool", "tool_call_id": "orphan_call", "content": "stale"},
    ]

    items, _ = await provider._input_items(
        contexts=contexts,
        prompt="follow up",
        image_urls=None,
        tool_calls_result=None,
        model="gpt-test",
    )

    function_calls = [item for item in items if item.get("type") == "function_call"]
    function_outputs = [
        item for item in items if item.get("type") == "function_call_output"
    ]
    assert len(function_calls) == 2
    assert len(function_outputs) == 2
    assert function_calls[0]["call_id"] == "search"
    assert function_calls[1]["call_id"] != "search"
    assert [item["call_id"] for item in function_outputs] == [
        function_calls[0]["call_id"],
        function_calls[1]["call_id"],
    ]
    assert [item["output"] for item in function_outputs] == ["first", "second"]
    # Caller-owned context list must remain untouched.
    assert contexts[3]["tool_calls"][2]["id"] == "search"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["previous_response_id", "conversation"])
async def test_state_continuation_keeps_sanitized_tool_result_in_incremental_input(
    mode: str,
):
    client = _ResponsesClient(_completed_response(response_id="resp_next"))
    provider = _configured_provider(
        {"responses_state_mode": mode, "store": True}, client
    )
    previous_user = {"role": "user", "content": "first"}
    state_data: dict[str, str] = {
        "context_fingerprint": provider._fingerprint([previous_user]),
        "replay_origin": provider.get_replay_origin(),
    }
    if mode == "previous_response_id":
        state_data["response_id"] = "resp_prev"
    else:
        state_data["conversation_id"] = "conv_1"
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data=state_data,
    )
    tool_call = {
        "id": "search",
        "type": "function",
        "function": {"name": "search", "arguments": '{"q":"a"}'},
    }

    await provider.text_chat(
        prompt="next",
        contexts=[
            previous_user,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [tool_call],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "result"},
        ],
    )

    options = client.create_calls[0]
    if mode == "previous_response_id":
        assert options["previous_response_id"] == "resp_prev"
    else:
        assert options["conversation"] == "conv_1"
        assert client.conversation_creations == 0
    assert options["input"] == [
        {"type": "function_call_output", "call_id": "search", "output": "result"},
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "next"}],
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["previous_response_id", "conversation"])
async def test_state_continuation_restores_stored_call_ids_for_duplicate_history(
    mode: str,
):
    client = _ResponsesClient(_completed_response(response_id="resp_next"))
    provider = _configured_provider(
        {"responses_state_mode": mode, "store": True}, client
    )
    history_prefix = [
        {"role": "user", "content": "first"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "search",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q":"a"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "search", "content": "old result"},
    ]
    state_data = {
        "context_fingerprint": provider._fingerprint(history_prefix),
        "replay_origin": provider.get_replay_origin(),
        "output_items": [
            {
                "type": "function_call",
                "call_id": "search",
                "name": "search",
                "arguments": '{"q":"b"}',
            },
        ],
    }
    if mode == "previous_response_id":
        state_data["response_id"] = "resp_prev"
    else:
        state_data["conversation_id"] = "conv_1"
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data=state_data,
    )

    await provider.text_chat(
        prompt="next",
        contexts=[
            *history_prefix,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "search",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"b"}'},
                    },
                ],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "new result"},
        ],
    )

    options = client.create_calls[0]
    if mode == "previous_response_id":
        assert options["previous_response_id"] == "resp_prev"
    else:
        assert options["conversation"] == "conv_1"
        assert client.conversation_creations == 0
    assert options["input"] == [
        {"type": "function_call_output", "call_id": "search", "output": "new result"},
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "next"}],
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["previous_response_id", "conversation"])
async def test_state_continuation_falls_back_when_matching_calls_are_ambiguous(
    mode: str,
):
    client = _ResponsesClient(_completed_response(response_id="resp_next"))
    client.created_conversation_id = "conv_2"
    provider = _configured_provider(
        {"responses_state_mode": mode, "store": True}, client
    )
    history_prefix = [{"role": "user", "content": "first"}]
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "context_fingerprint": provider._fingerprint(history_prefix),
            "replay_origin": provider.get_replay_origin(),
            "response_id": "resp_prev",
            "conversation_id": "conv_1",
            "output_items": [
                {
                    "type": "function_call",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"a"}',
                },
                {
                    "type": "function_call",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"b"}',
                },
            ],
        },
    )
    duplicate_calls = [
        {
            "id": "search",
            "type": "function",
            "function": {"name": "search", "arguments": '{"q":"a"}'},
        },
        {
            "id": "search",
            "type": "function",
            "function": {"name": "search", "arguments": '{"q":"b"}'},
        },
    ]

    await provider.text_chat(
        prompt="next",
        contexts=[
            *history_prefix,
            {
                "role": "assistant",
                "content": "pending",
                "tool_calls": duplicate_calls,
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "first"},
            {"role": "tool", "tool_call_id": "search", "content": "second"},
        ],
    )

    options = client.create_calls[0]
    if mode == "previous_response_id":
        assert options.get("previous_response_id") is None
    else:
        assert client.conversation_creations == 1
        assert options["conversation"] == "conv_2"
    assert not any(
        item.get("type") == "function_call_output" for item in options["input"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["previous_response_id", "conversation"])
async def test_state_continuation_falls_back_when_edited_call_no_longer_matches_state(
    mode: str,
):
    client = _ResponsesClient(_completed_response(response_id="resp_next"))
    client.created_conversation_id = "conv_2"
    provider = _configured_provider(
        {"responses_state_mode": mode, "store": True}, client
    )
    history_prefix = [{"role": "user", "content": "first"}]
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "context_fingerprint": provider._fingerprint(history_prefix),
            "replay_origin": provider.get_replay_origin(),
            "response_id": "resp_prev",
            "conversation_id": "conv_1",
            "output_items": [
                {
                    "type": "function_call",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"a"}',
                },
            ],
        },
    )

    await provider.text_chat(
        prompt="next",
        contexts=[
            *history_prefix,
            {
                "role": "assistant",
                "content": "pending",
                "tool_calls": [
                    {
                        "id": "search",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"b"}'},
                    },
                ],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "result"},
        ],
    )

    options = client.create_calls[0]
    if mode == "previous_response_id":
        assert options.get("previous_response_id") is None
    else:
        assert client.conversation_creations == 1
        assert options["conversation"] == "conv_2"
    assert options["input"][0] == {
        "role": "user",
        "content": [{"type": "input_text", "text": "first"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["previous_response_id", "conversation"])
async def test_state_continuation_falls_back_when_stored_call_ids_are_duplicated(
    mode: str,
):
    client = _ResponsesClient(_completed_response(response_id="resp_next"))
    client.created_conversation_id = "conv_2"
    provider = _configured_provider(
        {"responses_state_mode": mode, "store": True}, client
    )
    history_prefix = [{"role": "user", "content": "first"}]
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "context_fingerprint": provider._fingerprint(history_prefix),
            "replay_origin": provider.get_replay_origin(),
            "response_id": "resp_prev",
            "conversation_id": "conv_1",
            "output_items": [
                {
                    "type": "function_call",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"a"}',
                },
                {
                    "type": "function_call",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"b"}',
                },
            ],
        },
    )

    await provider.text_chat(
        prompt="next",
        contexts=[
            *history_prefix,
            {
                "role": "assistant",
                "content": "pending",
                "tool_calls": [
                    {
                        "id": "search",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"a"}'},
                    },
                ],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "result"},
        ],
    )

    options = client.create_calls[0]
    if mode == "previous_response_id":
        assert options.get("previous_response_id") is None
    else:
        assert client.conversation_creations == 1
        assert options["conversation"] == "conv_2"
    assert options["input"][0] == {
        "role": "user",
        "content": [{"type": "input_text", "text": "first"}],
    }


@pytest.mark.asyncio
async def test_stateless_state_replay_reconciles_renamed_tool_call_ids():
    provider = _provider()
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "output_items": [
                {
                    "type": "function_call",
                    "id": "fc_2",
                    "call_id": "search",
                    "name": "search",
                    "arguments": '{"q":"b"}',
                }
            ],
            "replay_origin": provider.get_replay_origin(),
        },
    )

    def call(arguments: str) -> dict:
        return {
            "id": "search",
            "type": "function",
            "function": {"name": "search", "arguments": arguments},
        }

    items, _ = await provider._input_items(
        contexts=[
            {"role": "user", "content": "turn 1"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call('{"q":"a"}')],
            },
            {"role": "tool", "tool_call_id": "search", "content": "first"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call('{"q":"b"}')],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "search", "content": "second"},
        ],
        prompt=None,
        image_urls=None,
        tool_calls_result=None,
        model="gpt-test",
    )

    function_calls = [item for item in items if item.get("type") == "function_call"]
    function_outputs = [
        item for item in items if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in function_calls] == [
        "search",
        "call_astrbot_3_0",
    ]
    assert [item["call_id"] for item in function_outputs] == [
        "search",
        "call_astrbot_3_0",
    ]
    assert [item["output"] for item in function_outputs] == ["first", "second"]
    assert function_calls[1]["id"] == "fc_2"


@pytest.mark.asyncio
async def test_stateless_state_replay_drops_unanswered_tool_call():
    provider = _provider()

    def call(call_id: str, name: str) -> dict:
        return {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": "{}"},
        }

    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "output_items": [
                {
                    "type": "function_call",
                    "call_id": "unanswered",
                    "name": "skip",
                    "arguments": "{}",
                },
                {
                    "type": "function_call",
                    "call_id": "lookup",
                    "name": "lookup",
                    "arguments": "{}",
                },
            ],
            "replay_origin": provider.get_replay_origin(),
        },
    )

    items, _ = await provider._input_items(
        contexts=[
            {"role": "user", "content": "check"},
            {
                "role": "assistant",
                "content": "checking",
                "tool_calls": [call("unanswered", "skip"), call("lookup", "lookup")],
                "provider_state": state,
            },
            {"role": "tool", "tool_call_id": "lookup", "content": "fresh"},
        ],
        prompt=None,
        image_urls=None,
        tool_calls_result=None,
        model="gpt-test",
    )

    function_calls = [item for item in items if item.get("type") == "function_call"]
    function_outputs = [
        item for item in items if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in function_calls] == ["lookup"]
    assert [item["call_id"] for item in function_outputs] == ["lookup"]
    assert function_calls[0]["name"] == "lookup"


@pytest.mark.asyncio
async def test_stateless_replay_state_requires_matching_replay_origin():
    provider = _provider()
    other_origin = provider.get_replay_origin(model="gpt-other")
    replayed = [
        {
            "type": "reasoning",
            "id": "rs_other",
            "encrypted_content": "ciphertext",
            "summary": [],
            "status": "completed",
        }
    ]
    legacy_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={"output_items": replayed},
    )
    cross_origin_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "output_items": replayed,
            "replay_origin": other_origin,
        },
    )

    for state in (legacy_state, cross_origin_state):
        items, _ = await provider._input_items(
            [
                {
                    "role": "assistant",
                    "content": "fallback answer",
                    "provider_state": state,
                },
                {"role": "user", "content": "next"},
            ],
            None,
            None,
            None,
            "gpt-test",
        )
        assert items == [
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "fallback answer"}],
            },
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "next"}],
            },
        ]


@pytest.mark.asyncio
async def test_previous_response_id_state_dropped_when_replay_origin_changes():
    client = _ResponsesClient(_completed_response(response_id="resp_2"))
    provider = _configured_provider(
        {"responses_state_mode": "previous_response_id", "store": True}, client
    )
    previous_user = {"role": "user", "content": "first"}
    other_endpoint_provider = _provider()
    other_endpoint_provider.provider_config = {
        "id": "responses",
        "api_base": "https://proxy.example.com/v1",
        "responses_state_mode": "stateless",
        "store": False,
    }
    state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={
            "response_id": "resp_stale_endpoint",
            "context_fingerprint": provider._fingerprint([previous_user]),
            "replay_origin": other_endpoint_provider.get_replay_origin(),
        },
    )

    await provider.text_chat(
        prompt="second",
        contexts=[
            previous_user,
            {"role": "assistant", "content": "first answer", "provider_state": state},
        ],
    )

    options = client.create_calls[0]
    assert "previous_response_id" not in options
    assert len(options["input"]) == 3


@pytest.mark.asyncio
async def test_responses_origin_gates_stateless_replay_and_retry_model():
    provider = _provider()
    origin = provider.get_replay_origin()
    other_model_origin = provider.get_replay_origin(model="gpt-other")
    other_endpoint = _provider()
    other_endpoint.provider_config = {
        "id": "responses",
        "api_base": "https://proxy.example.com/v1",
        "responses_state_mode": "stateless",
        "store": False,
    }
    other_endpoint_origin = other_endpoint.get_replay_origin()
    replayed = [
        {
            "type": "reasoning",
            "id": "rs_ok",
            "encrypted_content": "ciphertext",
            "summary": [],
            "status": "completed",
        }
    ]

    def state_for(replay_origin: str | None, *, model: str = "gpt-test"):
        data: dict[str, object] = {"output_items": replayed}
        if replay_origin is not None:
            data["replay_origin"] = replay_origin
        return ProviderMessageState(
            provider_type="openai_responses",
            provider_id="responses",
            model=model,
            data=data,
        )

    history = [
        {
            "role": "assistant",
            "content": "fallback answer",
            "provider_state": state_for(origin),
        },
        {"role": "user", "content": "next"},
    ]
    items, _ = await provider._input_items_from_history(history, "gpt-test")
    assert items[0] == {
        "type": "reasoning",
        "id": "rs_ok",
        "encrypted_content": "ciphertext",
        "summary": [],
    }

    # A retry with a different wire model no longer matches the stored origin.
    retry_items, _ = await provider._input_items_from_history(history, "gpt-other")
    assert all(item.get("type") != "reasoning" for item in retry_items)
    assert retry_items[0] == {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "fallback answer"}],
    }
    for rejected in (
        state_for(None),
        state_for(other_model_origin),
        state_for(other_endpoint_origin),
    ):
        rejected_items, _ = await provider._input_items_from_history(
            [
                {
                    "role": "assistant",
                    "content": "fallback answer",
                    "provider_state": rejected,
                },
                {"role": "user", "content": "next"},
            ],
            "gpt-test",
        )
        assert all(item.get("type") != "reasoning" for item in rejected_items)
        assert rejected_items[0] == {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "fallback answer"}],
        }

    # A spoofed think part in a user message is dropped, not replayed.
    user_items, _ = await provider._input_items_from_history(
        [
            {
                "role": "user",
                "content": [
                    {"type": "think", "think": "user spoofed thought"},
                    {"type": "text", "text": "hello"},
                ],
            }
        ],
        "gpt-test",
    )
    assert user_items == [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
        }
    ]


def _function_call_response(
    output: list[SimpleNamespace],
    *,
    status: str = "completed",
    incomplete_details: SimpleNamespace | None = None,
):
    return SimpleNamespace(
        id="resp_args",
        model="gpt-test",
        status=status,
        incomplete_details=incomplete_details,
        usage=None,
        output=output,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "item_status", "incomplete_reason", "expected_finish", "error_match"),
    [
        (
            '{"id":',
            "completed",
            "max_output_tokens",
            "length",
            "Invalid JSON arguments",
        ),
        ("{}", "completed", "max_output_tokens", "length", None),
        ("{}", "incomplete", None, "completed", "unfinished"),
        ("{}", "in_progress", None, "completed", "unfinished"),
        ('{"id":', "completed", None, "completed", "Invalid JSON arguments"),
        ("[1]", "completed", None, "completed", "JSON object"),
        ("", "completed", None, "completed", None),
    ],
)
async def test_responses_surfaces_incomplete_and_malformed_function_calls(
    arguments, item_status, incomplete_reason, expected_finish, error_match
):
    provider = _provider()
    output = [
        SimpleNamespace(
            id="fc_1",
            type="function_call",
            call_id="call_1",
            name="customer_support_lookup",
            arguments=arguments,
            status=item_status,
        )
    ]
    overrides = {}
    if incomplete_reason:
        overrides = {
            "status": "incomplete",
            "incomplete_details": SimpleNamespace(reason=incomplete_reason),
        }
    resp = provider._parse(_function_call_response(output, **overrides))
    assert resp.finish_reason == expected_finish
    assert resp.tools_call_args == [{}]
    if error_match is None:
        assert resp.tools_call_errors == {}
    else:
        assert error_match in resp.tools_call_errors["call_1"]
        assert "raw=" not in resp.tools_call_errors["call_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calls",
    [
        [(None, '{"bad":')],
        [("", '{"bad":')],
        [("call_1", '{"ok": true}'), ("call_1", '{"bad":')],
    ],
)
async def test_responses_rejects_ambiguous_ids_with_invalid_function_calls(calls):
    from astrbot.core.exceptions import ToolCallArgumentError

    provider = _provider()
    output = [
        SimpleNamespace(
            id=f"fc_{idx}",
            type="function_call",
            call_id=call_id,
            name="customer_support_lookup",
            arguments=args,
            status="completed",
        )
        for idx, (call_id, args) in enumerate(calls, start=1)
    ]
    with pytest.raises(ToolCallArgumentError, match="empty or duplicate"):
        provider._parse(_function_call_response(output))


@pytest.mark.asyncio
async def test_responses_content_filter_and_stream_max_output_tokens():
    from astrbot.core.agent.tool import FunctionTool, ToolSet

    provider = _configured_provider({}, _ResponsesClient(_EventStream([])))
    tools = ToolSet(
        [
            FunctionTool(
                name="customer_support_lookup",
                description="Lookup.",
                parameters={"type": "object", "properties": {}},
            )
        ]
    )
    with pytest.raises(ProviderResponseError, match="content filter"):
        provider._parse(
            _function_call_response(
                [],
                status="incomplete",
                incomplete_details=SimpleNamespace(reason="content_filter"),
            )
        )

    incomplete_response = _function_call_response(
        [
            SimpleNamespace(
                id="fc_1",
                type="function_call",
                call_id="call_1",
                name="customer_support_lookup",
                arguments='{"id":',
                status="incomplete",
            )
        ],
        status="incomplete",
        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
    )
    client = _ResponsesClient(
        _EventStream(
            [SimpleNamespace(type="response.incomplete", response=incomplete_response)]
        )
    )
    provider = _configured_provider({}, client)
    responses = [
        item async for item in provider.text_chat_stream(prompt="hi", func_tool=tools)
    ]
    assert responses[-1].finish_reason == "length"
    assert responses[-1].tools_call_args == [{}]
    assert "Invalid JSON arguments" in responses[-1].tools_call_errors["call_1"]


def _bad_request(
    status_code: int,
    body: dict | None = None,
    message: str = "bad request",
) -> BadRequestError:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx.Response(status_code, json=body, request=request)
    return BadRequestError(message, response=response, body=body)


class _ScriptedResponsesClient(_ResponsesClient):
    def __init__(self, actions):
        super().__init__(None)
        self.actions = list(actions)
        self.sent = []
        self.on_create = None

    async def create(self, **options):
        self.create_calls.append(options)
        merged = dict(options)
        extra_body = merged.pop("extra_body", None)
        if isinstance(extra_body, dict):
            merged.update(extra_body)
        self.sent.append(merged)
        if self.on_create is not None:
            self.on_create()
        action = self.actions.pop(0)
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            return action(options)
        return action


class _StreamFactoryClient(_ResponsesClient):
    def __init__(self, factory):
        super().__init__(None)
        self.factory = factory

    async def create(self, **options):
        self.create_calls.append(options)
        return self.factory()


def _key(seed: str) -> str:
    return hashlib.sha256(f"astrbot-responses:{seed}".encode()).hexdigest()[:32]


@pytest.mark.asyncio
async def test_stateless_prompt_cache_key_routes_by_conversation_and_prefix():
    from astrbot.core.platform.current_event import current_message_event

    client = _ResponsesClient(_completed_response())
    provider = _configured_provider({"responses_state_mode": "stateless"}, client)

    async def key_for(conversation_id, prompt, system_prompt=None):
        await provider.text_chat(
            prompt=prompt,
            conversation_id=conversation_id,
            system_prompt=system_prompt,
        )
        options = client.create_calls[-1]
        assert "prompt_cache_key" not in options.get("extra_body", {})
        return options

    first_options = await key_for(" first ", "a", "same prefix")
    assert first_options["extra_headers"]["x-astrbot-conversation-id"] == "first"
    first = first_options["prompt_cache_key"]
    assert first == _key("conv:first")
    assert "first" not in first
    assert first == (await key_for("first", "b", "same prefix"))["prompt_cache_key"]
    assert first != (await key_for("second", "a", "same prefix"))["prompt_cache_key"]

    prefix = (await key_for(None, "a", "same prefix"))["prompt_cache_key"]
    assert prefix == _key("provider:responses:same prefix")
    assert prefix == (await key_for(None, "b", "same prefix"))["prompt_cache_key"]
    assert prefix != (await key_for(None, "a", "other prefix"))["prompt_cache_key"]

    token = current_message_event.set(
        SimpleNamespace(agent_session=SimpleNamespace(session_id="event-session"))
    )
    try:
        session_options = await key_for("   ", "x", "same prefix")
        assert "x-astrbot-conversation-id" not in session_options.get(
            "extra_headers", {}
        )
        session = session_options["prompt_cache_key"]
        assert session == _key("conv:event-session")
        assert session == (await key_for("event-session", "y"))["prompt_cache_key"]
    finally:
        current_message_event.reset(token)


@pytest.mark.asyncio
async def test_prompt_cache_key_call_values_override_configured_key():
    client = _ResponsesClient(_completed_response())
    provider = _configured_provider({"responses_state_mode": "stateless"}, client)
    provider.provider_config["custom_extra_body"] = {"prompt_cache_key": "configured"}
    provider.provider_config["prompt_cache_key"] = "top-level"

    await provider.text_chat(prompt="hi")
    configured = client.create_calls[-1]
    assert "prompt_cache_key" not in configured
    assert configured["extra_body"]["prompt_cache_key"] == "configured"

    await provider.text_chat(prompt="hi", prompt_cache_key="caller-key")
    caller = client.create_calls[-1]
    assert "prompt_cache_key" not in caller
    assert caller["extra_body"]["prompt_cache_key"] == "caller-key"

    await provider.text_chat(prompt="hi", prompt_cache_key=None)
    opt_out = client.create_calls[-1]
    assert "prompt_cache_key" not in opt_out
    assert "prompt_cache_key" not in opt_out.get("extra_body", {})

    provider.provider_config["custom_extra_body"] = {}
    await provider.text_chat(prompt="hi")
    assert client.create_calls[-1]["prompt_cache_key"] == "top-level"

    provider.provider_config["prompt_cache_key"] = None
    await provider.text_chat(prompt="hi")
    disabled = client.create_calls[-1]
    assert "prompt_cache_key" not in disabled


@pytest.mark.asyncio
async def test_generated_cache_key_falls_back_once_and_pins_headers():
    rejection = _bad_request(
        422,
        {"detail": [{"type": "extra_forbidden", "loc": ["body", "prompt_cache_key"]}]},
    )
    client = _ScriptedResponsesClient(
        [rejection, _completed_response(), _completed_response()]
    )
    provider = _configured_provider({"responses_state_mode": "stateless"}, client)
    fake_client = SimpleNamespace(api_key="key", responses=client)
    provider.api_keys = ["key"]
    provider._client_for = lambda _key: fake_client
    client.on_create = lambda: setattr(fake_client, "api_key", "concurrent-other-key")

    result = await provider.text_chat(prompt="hi", conversation_id="conv-1")

    assert result.completion_text == "done"
    assert len(client.sent) == 2
    assert client.sent[0]["prompt_cache_key"] == _key("conv:conv-1")
    assert "prompt_cache_key" not in client.sent[1]
    assert provider._unsupported_cache_key_models == {"gpt-test"}
    for sent in client.sent:
        assert sent["extra_headers"]["Authorization"] == "Bearer key"
        assert sent["extra_headers"]["x-astrbot-conversation-id"] == "conv-1"

    await provider.text_chat(prompt="again", conversation_id="conv-1")
    assert len(client.sent) == 3
    assert "prompt_cache_key" not in client.sent[2]


@pytest.mark.asyncio
async def test_unrelated_400_does_not_retry_echoed_cache_key():
    client = _ScriptedResponsesClient([])

    def reject(options):
        message = f"Unknown parameter: foo. Request: {json.dumps(options)}"
        raise _bad_request(400, message=message)

    client.actions.append(reject)
    provider = _configured_provider({"responses_state_mode": "stateless"}, client)

    with pytest.raises(BadRequestError, match="Unknown parameter: foo"):
        await provider.text_chat(prompt="hi")

    assert len(client.sent) == 1
    assert "prompt_cache_key" in client.sent[0]


def test_prompt_cache_key_error_detection_and_headers(monkeypatch):
    from astrbot.core.provider.sources.openai_responses_source import (
        ProviderOpenAIResponses,
    )

    assert ProviderOpenAIResponses._is_unsupported_prompt_cache_key_error(
        _bad_request(
            400,
            {"error": {"message": "Unsupported parameter: prompt_cache_key"}},
        )
    )
    assert not ProviderOpenAIResponses._is_unsupported_prompt_cache_key_error(
        _bad_request(400, {"error": {"message": "Unknown parameter: foo"}})
    )
    assert not ProviderOpenAIResponses._is_unsupported_prompt_cache_key_error(
        _bad_request(500, {"error": {"message": "Unsupported prompt_cache_key"}})
    )

    class _FakeAzureOpenAI:
        def __init__(self, api_key: str):
            self.api_key = api_key

    monkeypatch.setattr(openai_responses_module, "AsyncAzureOpenAI", _FakeAzureOpenAI)
    provider = _provider()
    provider.custom_headers = {}
    azure = _FakeAzureOpenAI("key-1")
    assert provider._response_request_headers(azure, "conv") == {
        "x-astrbot-conversation-id": "conv",
        "api-key": "key-1",
        "Authorization": "Bearer key-1",
    }
    provider.custom_headers = {"api-key": "configured"}
    assert provider._response_request_headers(azure, None) == {
        "api-key": "configured",
        "Authorization": "Bearer key-1",
    }
    provider.custom_headers = {"Authorization": "Bearer custom"}
    assert provider._response_request_headers(azure, None) == {
        "api-key": "key-1",
    }
    regular = SimpleNamespace(api_key="key-1")
    provider.custom_headers = {"User-Agent": "astrbot/test"}
    assert provider._response_request_headers(regular, "conv") == {
        "x-astrbot-conversation-id": "conv",
        "Authorization": "Bearer key-1",
    }


@pytest.mark.asyncio
async def test_stateless_stream_uses_stable_prompt_cache_key():
    client = _StreamFactoryClient(
        lambda: _EventStream(
            [SimpleNamespace(type="response.completed", response=_completed_response())]
        )
    )
    provider = _configured_provider({"responses_state_mode": "stateless"}, client)

    async for _ in provider.text_chat_stream(
        prompt="one", conversation_id="stable-stream-session"
    ):
        pass
    async for _ in provider.text_chat_stream(
        prompt="two", conversation_id="stable-stream-session"
    ):
        pass

    keys = [options["prompt_cache_key"] for options in client.create_calls]
    assert keys[0] == _key("conv:stable-stream-session")
    assert keys[0] == keys[1]


@pytest.mark.asyncio
async def test_stored_state_mode_skips_generated_cache_key():
    client = _ResponsesClient(_completed_response())
    provider = _configured_provider(
        {"responses_state_mode": "previous_response_id", "store": True}, client
    )

    await provider.text_chat(prompt="hi", conversation_id="conv-1")
    options = client.create_calls[-1]
    assert "prompt_cache_key" not in options
    assert "prompt_cache_key" not in options.get("extra_body", {})

    provider.provider_config["prompt_cache_key"] = "configured"
    await provider.text_chat(prompt="hi", conversation_id="conv-1")
    assert client.create_calls[-1]["prompt_cache_key"] == "configured"


@pytest.mark.asyncio
async def test_responses_text_chat_maps_structured_output_format():
    from astrbot.core.provider.entities import StructuredOutputSpec

    client = _ResponsesClient(_completed_response())
    provider = _configured_provider({}, client)
    spec = StructuredOutputSpec(
        name="answer",
        schema={
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        },
        strict=True,
    )

    await provider.text_chat(prompt="hello", response_format=spec)

    assert client.create_calls[0]["text"] == {
        "format": {
            "type": "json_schema",
            "name": "answer",
            "schema": dict(spec.schema),
            "strict": True,
        }
    }
