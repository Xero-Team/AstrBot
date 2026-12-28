"""Regression coverage for platform acceptance receipts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.llm_types import LLMResponse, ProviderRequest
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.assistant_history import (
    AssistantHistoryCommitter,
    build_pending_assistant_history,
    make_projection,
)
from astrbot.core.astr_agent_runtime.runner import run_agent
from astrbot.core.message.components import (
    Face,
    Image,
    Mention,
    MentionAll,
    Plain,
    Record,
    Reply,
)
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.platform.send_result import (
    DeliveryAttempt,
    DeliveryReceipt,
    PlatformSendResult,
)


class _Event:
    def __init__(self, result: MessageEventResult, send_results) -> None:
        self._result = result
        self._extras = {}
        self._send_results = iter(send_results)
        self.unified_msg_origin = "test:FriendMessage:user"
        self.plugins_name = []
        self.send = AsyncMock(side_effect=self._send)
        self.send_streaming = AsyncMock()
        self.stop_typing = AsyncMock()
        self.stopped = False

    async def _send(self, _chain):
        next_result = next(self._send_results)
        if isinstance(next_result, BaseException):
            raise next_result
        return next_result

    def get_result(self):
        return self._result

    def clear_result(self):
        self._result = None

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_platform_id(self):
        return "test"

    def get_platform_name(self):
        return "test"

    def get_sender_name(self):
        return "tester"

    def get_sender_id(self):
        return "user"

    def _outline_chain(self, _chain):
        return "test"

    def is_stopped(self):
        return self.stopped


def _stage() -> RespondStage:
    stage = RespondStage()
    stage.config = {"provider_settings": {}}
    stage.platform_settings = {"path_mapping": []}
    stage.enable_seg = False
    stage.ctx = SimpleNamespace(
        astrbot_config={},
        file_token_service=MagicMock(),
        handlers=SimpleNamespace(
            get_handlers_by_event_type=lambda *_args, **_kwargs: []
        ),
        plugins=SimpleNamespace(),
        execution_context=SimpleNamespace(
            persist_accepted_group_response=AsyncMock(),
        ),
    )
    return stage


def _success() -> PlatformSendResult:
    return PlatformSendResult(
        platform_id="test",
        success=True,
        target="target",
        message_count=1,
        message_id="platform-message-1",
    )


@pytest.mark.asyncio
async def test_standard_receipt_uses_platform_acceptance_and_excludes_headers():
    event = _Event(
        MessageEventResult(
            chain=[Mention(target="1"), MentionAll(), Reply(id="2"), Plain("hello")],
        ),
        [_success()],
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.message_ids == ("platform-message-1",)
    assert receipt.history_text == "hello"


@pytest.mark.asyncio
async def test_standard_response_persists_after_platform_acceptance():
    stage = _stage()
    event = _Event(MessageEventResult(chain=[Plain("hello")]), [_success()])

    await stage.process(event)

    receipt = event.get_extra("delivery_receipt")
    stage.ctx.execution_context.persist_accepted_group_response.assert_awaited_once_with(
        event,
        receipt,
    )


@pytest.mark.asyncio
async def test_standard_record_and_text_failures_aggregate_to_partial():
    event = _Event(
        MessageEventResult(chain=[Record(file="file:///tmp/audio.wav"), Plain("text")]),
        [
            _success(),
            PlatformSendResult(
                platform_id="test",
                success=False,
                target="target",
                message_count=1,
                error_message="adapter rejected",
            ),
        ],
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "partial"
    assert receipt.history_text == "[Record]"


@pytest.mark.asyncio
async def test_standard_receipt_preserves_media_markers_in_order():
    event = _Event(
        MessageEventResult(
            chain=[
                Plain("hello"),
                Image(file="file:///tmp/image.png"),
                Face(id=1),
            ]
        ),
        [_success()],
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "hello [Image] [Face]"


@pytest.mark.asyncio
async def test_standard_record_failure_keeps_accepted_text_projection():
    event = _Event(
        MessageEventResult(chain=[Record(file="file:///tmp/audio.wav"), Plain("text")]),
        [
            PlatformSendResult(
                platform_id="test",
                success=False,
                target="target",
                message_count=1,
                error_message="adapter rejected",
            ),
            _success(),
        ],
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "partial"
    assert receipt.history_text == "text"


@pytest.mark.asyncio
async def test_respond_stage_skips_duplicate_text_when_chain_has_mention_all():
    event = _Event(
        MessageEventResult(chain=[MentionAll(), Plain("hello")]),
        [_success()],
    )
    event.set_extra("_send_message_to_user_current_session_plain_texts", ["hello"])

    await _stage().process(event)

    event.send.assert_not_awaited()
    assert event.get_extra("delivery_receipt").status == "skipped"


@pytest.mark.asyncio
async def test_segmented_keeps_mention_all_on_first_plain_chunk():
    event = _Event(
        MessageEventResult(chain=[MentionAll(), Plain("hello")]),
        [_success()],
    )
    stage = _stage()
    stage.enable_seg = True
    stage.only_llm_result = False
    stage._calc_comp_interval = AsyncMock(return_value=0)

    await stage.process(event)

    event.send.assert_awaited_once()
    sent_chain = event.send.await_args.args[0]
    assert [type(component) for component in sent_chain.chain] == [MentionAll, Plain]
    assert sent_chain.chain[1].text == "hello"


@pytest.mark.asyncio
async def test_segmented_receipt_keeps_only_accepted_fragment():
    event = _Event(
        MessageEventResult(chain=[Plain("first"), Plain("second")]),
        [
            _success(),
            PlatformSendResult(
                platform_id="test",
                success=False,
                target="target",
                message_count=1,
                error_message="adapter rejected",
            ),
        ],
    )
    stage = _stage()
    stage.enable_seg = True
    stage.only_llm_result = False
    stage._calc_comp_interval = AsyncMock(return_value=0)

    await stage.process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "partial"
    assert receipt.history_text == "first"


@pytest.mark.asyncio
async def test_segmented_reply_stops_after_agent_stop_request():
    event = _Event(
        MessageEventResult(chain=[Plain("first"), Plain("second"), Plain("third")]),
        [_success()],
    )
    event.set_extra("agent_stop_requested", True)
    original_send = event.send.side_effect

    async def stop_after_first(chain):
        result = await original_send(chain)
        event.stopped = True
        return result

    event.send.side_effect = stop_after_first
    stage = _stage()
    stage.enable_seg = True
    stage.only_llm_result = False
    stage._calc_comp_interval = AsyncMock(return_value=0)

    await stage.process(event)

    event.send.assert_awaited_once()
    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "first"


@pytest.mark.asyncio
async def test_send_exception_is_unknown_not_success():
    event = _Event(MessageEventResult().message("hello"), [TimeoutError("timeout")])

    await _stage().process(event)

    assert event.get_extra("delivery_receipt").status == "unknown"


@pytest.mark.asyncio
async def test_after_message_sent_hook_is_skipped_on_total_failure(monkeypatch):
    hook = AsyncMock(return_value=False)
    monkeypatch.setattr("astrbot.core.pipeline.respond.stage.call_event_hook", hook)
    event = _Event(MessageEventResult().message("hello"), [TimeoutError("timeout")])

    await _stage().process(event)

    hook.assert_not_awaited()


@pytest.mark.asyncio
async def test_after_message_sent_hook_runs_after_platform_acceptance(monkeypatch):
    hook = AsyncMock(return_value=False)
    monkeypatch.setattr("astrbot.core.pipeline.respond.stage.call_event_hook", hook)
    event = _Event(MessageEventResult(chain=[Plain("hello")]), [_success()])

    await _stage().process(event)

    hook.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_message_is_skipped():
    event = _Event(MessageEventResult(chain=[]), [])
    stage = _stage()

    await stage.process(event)

    event.send.assert_not_awaited()
    stage.ctx.execution_context.persist_accepted_group_response.assert_not_awaited()
    assert event.get_extra("delivery_receipt") is None
    assert event.get_result() is not None


@pytest.mark.asyncio
async def test_streaming_receipt_captures_accepted_text():
    async def stream():
        yield MessageChain(chain=[Plain("first ")])
        yield MessageChain(chain=[Plain("second")])

    event = _Event(
        MessageEventResult(
            result_content_type=ResultContentType.STREAMING_RESULT,
            async_stream=stream(),
        ),
        [],
    )

    async def send_streaming(generator, _fallback):
        async for _ in generator:
            pass
        return _success()

    event.send_streaming.side_effect = send_streaming
    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "first second"


class _FakeAgentRunner:
    def __init__(self, responses, *, event: _Event) -> None:
        self._responses = responses
        self._done = False
        self.streaming = True
        self.req = SimpleNamespace(func_tool="toolset")
        self.run_context = SimpleNamespace(
            context=SimpleNamespace(event=event),
            messages=[],
        )
        self.provider = SimpleNamespace(get_model=lambda: "fake-model")
        self.stop_requested = False

    def done(self) -> bool:
        return self._done

    def request_stop(self) -> None:
        self.stop_requested = True

    async def step(self):
        for response in self._responses:
            yield response
        self._done = True


def _streaming_event(runner) -> tuple[_Event, list[MessageChain]]:
    event = _Event(
        MessageEventResult(result_content_type=ResultContentType.STREAMING_RESULT),
        [],
    )
    runner.run_context.context.event = event
    delivered: list[MessageChain] = []

    async def stream():
        async for chain in run_agent(runner):
            if chain is None:
                continue
            delivered.append(chain)
            yield chain

    async def send_streaming(generator, _fallback):
        async for _ in generator:
            pass
        return _success()

    event._result.async_stream = stream()
    event.send_streaming.side_effect = send_streaming
    return event, delivered


@pytest.mark.asyncio
async def test_streaming_media_only_acceptance_projects_submitted_markers():
    pending = build_pending_assistant_history(
        unified_msg_origin="test:private:1",
        conversation_id="conversation-1",
        history_snapshot=[{"role": "user", "content": "draw"}],
        token_usage=3,
        assistant_semantic_output="stale snapshot",
        checkpoint_id=None,
        run_id="run-1",
        sequence=1,
    )
    event, delivered = _streaming_event(
        _FakeAgentRunner(
            [
                SimpleNamespace(
                    type="llm_result",
                    data={
                        "chain": MessageChain(
                            chain=[Image(file="file:///tmp/reply.png")],
                        )
                    },
                )
            ],
            event=None,  # type: ignore[arg-type]
        )
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "[Image]"
    assert len(delivered) == 1
    manager = SimpleNamespace(update_conversation=AsyncMock())
    assert await AssistantHistoryCommitter().commit(
        manager,
        pending,
        make_projection(receipt),
    )
    history = manager.update_conversation.await_args.kwargs["history"]
    assert history[-1] == {"role": "assistant", "content": "[Image]"}


@pytest.mark.asyncio
async def test_streaming_mixed_text_media_keeps_ordered_markers_without_duplicate_text():
    event, delivered = _streaming_event(
        _FakeAgentRunner(
            [
                SimpleNamespace(
                    type="streaming_delta",
                    data={"chain": MessageChain(chain=[Plain("look ")])},
                ),
                SimpleNamespace(
                    type="llm_result",
                    data={
                        "chain": MessageChain(
                            chain=[
                                Plain("look "),
                                Image(file="file:///tmp/reply.png"),
                            ]
                        )
                    },
                ),
            ],
            event=None,  # type: ignore[arg-type]
        )
    )

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "look [Image]"
    assert [[type(comp) for comp in chain.chain] for chain in delivered] == [
        [Plain],
        [Image],
    ]


class _SkillsLikeStreamingProvider:
    """Stream a tool selection, then answer the re-query with media and text."""

    def __init__(self, requery_response: LLMResponse) -> None:
        self.provider_config = {"id": "skills-like-stream", "max_context_tokens": 0}
        self.requery_response = requery_response
        self.call_count = 0

    def get_current_key(self) -> str:
        return "test-key"

    def set_key(self, key: str) -> None:
        del key

    def get_model(self) -> str:
        return "fake-model"

    async def get_models(self) -> list[str]:
        return ["fake-model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        del kwargs
        self.call_count += 1
        return self.requery_response

    async def text_chat_stream(self, **kwargs):
        del kwargs
        yield LLMResponse(role="assistant", completion_text="", is_chunk=True)
        yield LLMResponse(
            role="assistant",
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "test"}],
            tools_call_ids=["call_selection"],
        )


@pytest.mark.asyncio
async def test_streaming_skills_like_fallback_delivers_media_once(tmp_path):
    tool = FunctionTool(
        name="test_tool",
        description="test tool",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
        },
        handler=AsyncMock(),
    )
    provider = _SkillsLikeStreamingProvider(
        LLMResponse(
            role="assistant",
            result_chain=MessageChain(
                chain=[Image(file="file:///tmp/reply.png"), Plain("caption")]
            ),
        )
    )
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="请看图",
            func_tool=ToolSet(tools=[tool]),
            contexts=[],
        ),
        run_context=ContextWrapper(context=SimpleNamespace(event=None)),
        tool_executor=SimpleNamespace(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=True,
        tool_schema_mode="skills_like",
    )
    event, delivered = _streaming_event(runner)

    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "accepted"
    assert receipt.history_text == "[Image] caption"
    assert provider.call_count == 1
    assert [[type(comp) for comp in chain.chain] for chain in delivered] == [
        [Image, Plain]
    ]
    assert delivered[0].get_plain_text() == "caption"


@pytest.mark.asyncio
async def test_streaming_rejection_does_not_project_text():
    async def stream():
        yield MessageChain(chain=[Plain("not accepted")])

    event = _Event(
        MessageEventResult(
            result_content_type=ResultContentType.STREAMING_RESULT,
            async_stream=stream(),
        ),
        [],
    )

    async def send_streaming(generator, _fallback):
        async for _ in generator:
            pass
        return PlatformSendResult(
            platform_id="test",
            success=False,
            target="target",
            error_message="adapter rejected",
        )

    event.send_streaming.side_effect = send_streaming
    await _stage().process(event)

    receipt = event.get_extra("delivery_receipt")
    assert receipt.status == "failed"
    assert receipt.history_text == ""


def test_delivery_receipt_preserves_partial_and_failed_semantics():
    partial = DeliveryReceipt.aggregate(
        [
            DeliveryAttempt(status="accepted", semantic_text="first"),
            DeliveryAttempt(status="failed", semantic_text="second"),
        ]
    )
    failed = DeliveryReceipt.aggregate([DeliveryAttempt(status="failed")])

    assert partial.status == "partial"
    assert partial.history_text == "first"
    assert failed.status == "failed"


@pytest.mark.asyncio
async def test_respond_stage_still_sends_empty_streaming_result():
    async def stream():
        if False:
            yield None

    event = _Event(
        MessageEventResult(
            result_content_type=ResultContentType.STREAMING_RESULT,
            async_stream=stream(),
        ),
        [],
    )
    event._result.chain = []

    async def send_streaming(generator, _fallback):
        async for _ in generator:
            pass
        return _success()

    event.send_streaming.side_effect = send_streaming
    await _stage().process(event)

    event.send_streaming.assert_awaited_once()
    assert event.get_extra("delivery_receipt") is not None
