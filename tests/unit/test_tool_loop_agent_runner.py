import asyncio
import base64
import copy
import gc
import inspect
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

# 将项目根目录添加到 sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.llm_types import LLMResponse, ProviderRequest, TokenUsage
from astrbot.core.agent.message import (
    ImageURLPart,
    Message,
    ProviderMessageState,
    TextPart,
    ThinkPart,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import (
    AgentStopRequested,
    ToolLoopAgentRunner,
    _ModelInterruptedBySteering,
)
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.message.components import Face, Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.provider import Provider
from tests.fixtures.auth import attach_authorized_tool_context


async def _drain_events(iterator):
    """Drain a step so execution, cancellation and hooks all settle."""
    return [event async for event in iterator]


class MockProvider(Provider):
    """模拟Provider用于测试"""

    def __init__(self):
        super().__init__({}, {})
        self.call_count = 0
        self.should_call_tools = True
        self.max_calls_before_normal_response = 10

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1

        # 检查工具是否被禁用
        func_tool = kwargs.get("func_tool")

        # 如果工具被禁用或超过最大调用次数，返回正常响应
        if func_tool is None or self.call_count > self.max_calls_before_normal_response:
            return LLMResponse(
                role="assistant",
                completion_text="这是我的最终回答",
                usage=TokenUsage(input_other=10, output=5),
            )

        # 模拟工具调用响应
        if self.should_call_tools:
            return LLMResponse(
                role="assistant",
                completion_text="我需要使用工具来帮助您",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_123"],
                usage=TokenUsage(input_other=10, output=5),
            )

        # 默认返回正常响应
        return LLMResponse(
            role="assistant",
            completion_text="这是我的最终回答",
            usage=TokenUsage(input_other=10, output=5),
        )

    async def text_chat_stream(self, **kwargs):
        response = await self.text_chat(**kwargs)
        response.is_chunk = True
        yield response
        response.is_chunk = False
        yield response


class MockToolExecutor:
    """模拟工具执行器"""

    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        async def generator():
            # 模拟工具返回结果，使用正确的类型
            from mcp.types import CallToolResult, TextContent

            result = CallToolResult(
                content=[TextContent(type="text", text="工具执行结果")]
            )
            yield result

        return generator()


class LargeTextToolExecutor:
    """模拟返回超长文本的工具执行器"""

    def __init__(self, text: str):
        self.text = text

    @classmethod
    def from_text(cls, text: str) -> LargeTextToolExecutor:
        return cls(text)

    def execute(self, tool, run_context, **tool_args):
        async def generator():
            from mcp.types import CallToolResult, TextContent

            result = CallToolResult(content=[TextContent(type="text", text=self.text)])
            yield result

        return generator()


class MockMixedContentToolExecutor:
    """模拟返回图片 + 文本的工具执行器"""

    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        async def generator():
            from mcp.types import CallToolResult, ImageContent, TextContent

            result = CallToolResult(
                content=[
                    ImageContent(
                        type="image",
                        data="dGVzdA==",
                        mimeType="image/png",
                    ),
                    TextContent(type="text", text="直播间标题：新游首发：零~红蝶~"),
                ]
            )
            yield result

        return generator()


class VaryingUsageProvider(MockProvider):
    """Return distinct token usage values for each tool-loop request."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        usage = TokenUsage(
            input_other=self.call_count * 100,
            input_cached=self.call_count * 10,
            output=self.call_count,
        )
        if self.call_count == 1:
            return LLMResponse(
                role="assistant",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_varying_usage"],
                usage=usage,
            )
        return LLMResponse(
            role="assistant",
            completion_text="final",
            usage=usage,
        )


class MissingFinalUsageProvider(VaryingUsageProvider):
    """Omit usage from the final response after reporting an earlier request."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        response = await super().text_chat(**kwargs)
        if self.call_count == 2:
            response.usage = None
        return response


class MockFailingProvider(MockProvider):
    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        raise RuntimeError("primary provider failed")


class MockErrProvider(MockProvider):
    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        return LLMResponse(
            role="err",
            completion_text="primary provider returned error",
        )


class CapturingProvider(MockProvider):
    def __init__(self, modalities: list[str]):
        super().__init__()
        self.provider_config["modalities"] = modalities
        self.received_contexts = []
        self.received_func_tools = []
        self.should_call_tools = False

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.received_contexts.append(kwargs.get("contexts"))
        self.received_func_tools.append(kwargs.get("func_tool"))
        return LLMResponse(
            role="assistant",
            completion_text="final",
            usage=TokenUsage(input_other=10, output=5),
        )


class MockEmptyOutputThenSuccessProvider(MockProvider):
    def __init__(self, failures_before_success: int = 1):
        super().__init__()
        self.failures_before_success = failures_before_success

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.call_count <= self.failures_before_success:
            raise EmptyModelOutputError("model returned no usable output")
        return LLMResponse(
            role="assistant",
            completion_text="这是重试后的最终回答",
            usage=TokenUsage(input_other=10, output=5),
        )


class MockAbortableStreamProvider(MockProvider):
    async def text_chat_stream(self, **kwargs):
        abort_signal = kwargs.get("abort_signal")
        yield LLMResponse(
            role="assistant",
            completion_text="partial ",
            is_chunk=True,
        )
        if abort_signal and abort_signal.is_set():
            yield LLMResponse(
                role="assistant",
                completion_text="partial ",
                is_chunk=False,
            )
            return
        yield LLMResponse(
            role="assistant",
            completion_text="partial final",
            is_chunk=False,
        )


class CancellationDefiantProvider(MockProvider):
    """Provider that ignores cancellation until the test explicitly releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancel_count = 0

    async def text_chat(self, **kwargs) -> LLMResponse:
        del kwargs
        self.started.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancel_count += 1
        return LLMResponse(role="assistant", completion_text="late response")


class CancellationDefiantStreamProvider(MockProvider):
    """Stream counterpart used to prove an interrupted generator is closed."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def text_chat_stream(self, **kwargs):
        del kwargs
        try:
            yield LLMResponse(
                role="assistant",
                completion_text="partial ",
                is_chunk=True,
            )
            self.started.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            yield LLMResponse(
                role="assistant",
                completion_text="late final",
                is_chunk=False,
            )
        finally:
            self.closed = True


class MockToolCallProvider(MockProvider):
    def __init__(self, tool_name: str, tool_args: dict[str, str] | None = None):
        super().__init__()
        self.tool_name = tool_name
        self.tool_args = tool_args or {}
        self.abort_signal = None

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.abort_signal = kwargs.get("abort_signal")
        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[self.tool_args],
            tools_call_ids=[f"call_{self.tool_name}"],
            usage=TokenUsage(input_other=10, output=5),
        )


class SingleToolThenFinalProvider(MockProvider):
    def __init__(self, tool_name: str, tool_args: dict[str, str] | None = None):
        super().__init__()
        self.tool_name = tool_name
        self.tool_args = tool_args or {}

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > 1:
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[self.tool_args],
            tools_call_ids=["call_large_result"],
            usage=TokenUsage(input_other=10, output=5),
        )


class CapturingToolLoopProvider(MockProvider):
    def __init__(self, tool_name: str):
        super().__init__()
        self.tool_name = tool_name
        self.received_contexts = []

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.received_contexts.append(list(kwargs.get("contexts") or []))
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > 1:
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[{"query": "test"}],
            tools_call_ids=["call_context_refresh"],
            usage=TokenUsage(input_other=10, output=5),
        )


class SequentialToolProvider(MockProvider):
    def __init__(
        self,
        tool_sequence: list[str],
        tool_arguments: list[dict[str, str]] | None = None,
    ):
        super().__init__()
        self.tool_sequence = tool_sequence
        self.tool_arguments = tool_arguments

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > len(self.tool_sequence):
            return LLMResponse(
                role="assistant",
                completion_text="这是我的最终回答",
                usage=TokenUsage(input_other=10, output=5),
            )

        tool_name = self.tool_sequence[self.call_count - 1]
        tool_args = (
            self.tool_arguments[self.call_count - 1]
            if self.tool_arguments is not None
            else {"query": f"step-{self.call_count}"}
        )
        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[tool_name],
            tools_call_args=[tool_args],
            tools_call_ids=[f"call_{self.call_count}"],
            usage=TokenUsage(input_other=10, output=5),
        )


class MockHandoffProvider(MockToolCallProvider):
    def __init__(self, handoff_tool_name: str):
        super().__init__(handoff_tool_name, {"input": "delegate this task"})


class MockHooks(BaseAgentRunHooks):
    """模拟钩子函数"""

    def __init__(self):
        self.agent_begin_called = False
        self.agent_done_called = False
        self.tool_start_called = False
        self.tool_end_called = False

    async def on_agent_begin(self, run_context):
        self.agent_begin_called = True

    async def on_tool_start(self, run_context, tool, tool_args):
        self.tool_start_called = True

    async def on_tool_end(self, run_context, tool, tool_args, tool_result):
        self.tool_end_called = True

    async def on_agent_done(self, run_context, llm_response):
        self.agent_done_called = True


class ClearingAgentBeginHooks(MockHooks):
    async def on_agent_begin(self, run_context):
        self.agent_begin_called = True
        run_context.messages.clear()


class MockEvent:
    def __init__(self, umo: str, sender_id: str):
        self.unified_msg_origin = umo
        self._sender_id = sender_id

    def get_sender_id(self):
        return self._sender_id

    def get_extra(self, _key: str, default=None):
        return default

    def set_extra(self, _key: str, _value) -> None:
        return None


class MockAgentContext:
    def __init__(self, event):
        self.event = event


class BlockingSubagentContext:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def get_current_chat_provider_id(self, _umo: str) -> str:
        return "provider-id"

    def get_config(self, **_kwargs):
        return {"provider_settings": {}}

    async def tool_loop_agent(self, **_kwargs):
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class BlockingToolState:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def handler(self, event, query: str = ""):
        del event, query
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def mock_provider():
    return MockProvider()


@pytest.fixture
def mock_tool_executor():
    return MockToolExecutor()


@pytest.fixture
def mock_hooks():
    return MockHooks()


@pytest.fixture
def tool_set():
    """创建测试用的工具集"""
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    return ToolSet(tools=[tool])


@pytest.fixture
def provider_request(tool_set):
    """创建测试用的ProviderRequest"""
    return ProviderRequest(prompt="请帮我查询信息", func_tool=tool_set, contexts=[])


@pytest.fixture
def runner(tmp_path):
    """创建ToolLoopAgentRunner实例"""
    return ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["prompt", "tool"])
@pytest.mark.parametrize("added_tokens", [395, 396, 486])
async def test_compression_counts_only_messages_after_reported_usage(
    runner, provider_request, mock_hooks, source, added_tokens
):
    """A new prompt or tool result can push 15 reported tokens past 82% of 500."""
    text = "x" * ((added_tokens * 10 + 2) // 3)
    provider_request.contexts = [
        {"role": "user", "content": "Earlier task"},
        {"role": "assistant", "content": "Done"},
    ]
    provider_request.conversation = SimpleNamespace(cid="test", token_usage=15)
    if source == "prompt":
        provider_request.prompt = text
        provider_request.func_tool = None
    chat = SingleToolThenFinalProvider("test_tool")
    chat.provider_config["max_context_tokens"] = 500
    summary = MockErrProvider()
    await runner.reset(
        provider=chat,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=LargeTextToolExecutor(text),
        agent_hooks=mock_hooks,
        llm_compress_provider=summary,
    )

    # The first request of a run uses the soft 82% threshold; later steps only
    # compress once the hard context window is exceeded.
    should_compress = added_tokens >= 486 if source == "tool" else added_tokens >= 396
    if not should_compress:
        await _drain_events(runner.step_until_done(3))
        assert summary.call_count == 0
        assert chat.call_count == (1 if source == "prompt" else 2)
    else:
        with pytest.raises(RuntimeError, match="primary provider returned error"):
            await _drain_events(runner.step_until_done(3))
        assert summary.call_count == 1
        assert chat.call_count == (0 if source == "prompt" else 1)


@pytest.mark.asyncio
async def test_summary_error_stops_before_chat_and_preserves_context(
    runner, mock_provider, mock_tool_executor, mock_hooks
):
    """A provider error during compression must not fall through to chat."""
    summary = MockErrProvider()
    fallback = MockProvider()
    mock_provider.provider_config["max_context_tokens"] = 100
    await runner.reset(
        provider=mock_provider,
        request=ProviderRequest(
            prompt="continue",
            conversation=SimpleNamespace(cid="test", token_usage=None),
            contexts=[
                {"role": "user", "content": "old request" * 100},
                {"role": "assistant", "content": "old reply"},
            ],
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        llm_compress_provider=summary,
        fallback_providers=[fallback],
    )
    before = list(runner.run_context.messages)
    with pytest.raises(RuntimeError, match="primary provider returned error"):
        await _drain_events(runner.step_until_done(3))

    assert summary.call_count == 1
    assert mock_provider.call_count == fallback.call_count == 0
    assert runner.run_context.messages == before


@pytest.mark.asyncio
async def test_runner_skips_empty_unsigned_thinking_parts(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Drop empty unsigned ThinkPart while preserving signed thoughts."""
    mock_provider.text_chat = AsyncMock(
        side_effect=[
            LLMResponse(
                role="assistant",
                reasoning_content="",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "a"}],
                tools_call_ids=["c1"],
            ),
            LLMResponse(
                role="assistant",
                reasoning_content="",
                reasoning_signature="sig",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "b"}],
                tools_call_ids=["c2"],
            ),
            LLMResponse(
                role="assistant",
                completion_text="Answer",
                reasoning_content="",
            ),
        ]
    )
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    async for _ in runner.step_until_done(5):
        pass

    assert [
        m.content for m in runner.run_context.messages if m.role == "assistant"
    ] == [
        None,
        [ThinkPart(think="", encrypted="sig")],
        [TextPart(text="Answer")],
    ]


@pytest.mark.asyncio
async def test_runner_records_media_markers_in_assistant_history(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    mock_provider.text_chat = AsyncMock(
        return_value=LLMResponse(
            role="assistant",
            result_chain=MessageChain(
                chain=[
                    Plain("look"),
                    Image(file="file:///tmp/reply.png"),
                    Face(id=1),
                ]
            ),
        )
    )
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    async for _ in runner.step_until_done(5):
        pass

    assert runner.run_context.messages[-1].content == [
        TextPart(text="look [Image] [Face]")
    ]


def _make_large_tool_result_text() -> str:
    return "x" * 100000


@pytest.mark.asyncio
async def test_max_step_limit_functionality(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试最大步数限制功能"""

    # 设置模拟provider，让它总是返回工具调用
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = (
        100  # 设置一个很大的值，确保不会自然结束
    )

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置较小的最大步数来测试限制功能
    max_steps = 3

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该在达到最大步数后完成"

    # 验证工具被禁用（这是最重要的验证点）
    assert runner.req.func_tool is None, "达到最大步数后工具应该被禁用"

    # 验证有最终响应
    final_responses = [r for r in responses if r.type == "llm_result"]
    assert len(final_responses) > 0, "应该有最终的LLM响应"

    # 验证最后一条消息是assistant的最终回答
    last_message = runner.run_context.messages[-1]
    assert last_message.role == "assistant", "最后一条消息应该是assistant的最终回答"


@pytest.mark.asyncio
async def test_max_step_final_request_includes_limit_prompt(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """The forced final step must use contexts recomputed after max-step prompt."""
    provider = CapturingToolLoopProvider("test_tool")

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(messages, trusted_token_usage=0, **_kwargs):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(1):
        pass

    assert provider.call_count == 2
    final_contexts = provider.received_contexts[-1]
    assert final_contexts[-1].role == "user"
    assert final_contexts[-1].content == runner.MAX_STEPS_REACHED_PROMPT
    assert final_contexts[-1]._turn_continuation is True


@pytest.mark.asyncio
@pytest.mark.parametrize("max_steps", [1, 15, 16])
async def test_small_step_budgets_and_reset(
    runner,
    mock_provider,
    provider_request,
    mock_tool_executor,
    mock_hooks,
    max_steps,
):
    mock_provider.max_calls_before_normal_response = 1000
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    async for _ in runner.step_until_done(max_steps):
        pass
    tools = [m for m in runner.run_context.messages if m.role == "tool"]
    for percent in (80, 90, 95):
        assert sum(
            f"[SYSTEM NOTICE: Agent step budget {percent}%]" in str(m.content)
            for m in tools
        ) == (1 if max_steps >= 16 else 0)
    assert "tool-call round limit in AstrBot WebUI" in str(tools[-1].content)
    assert mock_provider.call_count == max_steps + 1
    assert runner._step_budget_notified
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    assert runner._step_budget_used == 0
    assert runner._step_budget_notified == set()


@pytest.mark.asyncio
async def test_tool_loop_next_request_includes_tool_result(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """Tool-loop provider contexts must be recomputed after tool results append."""
    provider = CapturingToolLoopProvider("test_tool")

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(messages, trusted_token_usage=0, **_kwargs):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 2
    second_contexts = provider.received_contexts[1]
    tool_messages = [msg for msg in second_contexts if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_context_refresh"
    assert "工具执行结果" in tool_messages[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "expected_prefix"),
    [
        (("no_yield",), "The tool returned no content."),
        (("empty_text",), "The tool returned no content."),
        (("empty_error",), "error: The tool failed without returning any content."),
        (("empty_text", "text"), "工具执行结果"),
        (("structured",), "Structured result:"),
    ],
)
async def test_tool_loop_keeps_tool_call_paired_when_result_text_is_empty(
    runner,
    provider_request,
    mock_hooks,
    chunks,
    expected_prefix,
):
    """A tool call must still receive one result message when text is empty."""
    from mcp.types import CallToolResult, TextContent

    class ResultExecutor:
        def execute(self, tool, run_context, **tool_args):
            async def generator():
                for chunk in chunks:
                    if chunk == "no_yield":
                        return
                    if chunk == "empty_text":
                        yield CallToolResult(
                            content=[TextContent(type="text", text="")]
                        )
                    elif chunk == "empty_error":
                        yield CallToolResult(
                            content=[TextContent(type="text", text="")],
                            isError=True,
                        )
                    elif chunk == "text":
                        yield CallToolResult(
                            content=[TextContent(type="text", text="工具执行结果")]
                        )
                    else:
                        yield CallToolResult(content=[], structuredContent={"total": 3})

            return generator()

    provider = CapturingToolLoopProvider("test_tool")
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=ResultExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(messages, trusted_token_usage=0, **_kwargs):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 2
    tool_messages = [msg for msg in provider.received_contexts[1] if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_context_refresh"
    assert str(tool_messages[0].content).startswith(expected_prefix)


@pytest.mark.asyncio
async def test_normal_completion_without_max_step(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试正常完成（不触发最大步数限制）"""

    # 设置模拟provider，让它在第2次调用时返回正常响应
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 2

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置足够大的最大步数
    max_steps = 10

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该正常完成"

    # 验证没有触发最大步数限制 - 通过检查provider调用次数
    # mock_provider在第2次调用后返回正常响应，所以不应该达到max_steps(10)
    assert mock_provider.call_count < max_steps, (
        f"正常完成时调用次数({mock_provider.call_count})应该小于最大步数({max_steps})"
    )

    # 验证没有最大步数警告消息（注意：实际注入的是user角色的消息）
    user_messages = [m for m in runner.run_context.messages if m.role == "user"]
    max_step_messages = [
        m for m in user_messages if "Agent step budget exhausted" in m.content
    ]
    assert len(max_step_messages) == 0, "正常完成时不应该有步数限制消息"

    # 验证工具仍然可用（没有被禁用）
    assert runner.req.func_tool is not None, "正常完成时工具不应该被禁用"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_separate_latest_context_from_cumulative_usage(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Context occupancy uses the latest input while usage remains cumulative."""
    provider = VaryingUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 2
    assert runner.stats.token_usage == TokenUsage(
        input_other=300,
        input_cached=30,
        output=3,
    )
    assert runner.stats.current_context_tokens == 220
    assert runner.stats.to_dict()["current_context_tokens"] == 220


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_emit_update_after_each_completed_llm_request(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Emit an immutable stats update for each completed LLM request."""
    provider = VaryingUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    responses = [response async for response in runner.step_until_done(3)]
    stats_responses = [
        response for response in responses if response.type == "agent_stats"
    ]

    assert provider.call_count == 2
    assert len(stats_responses) == 2
    stats_snapshots = [
        response.data["chain"].chain[0].data for response in stats_responses
    ]
    assert [snapshot["current_context_tokens"] for snapshot in stats_snapshots] == [
        110,
        220,
    ]
    assert stats_snapshots[0]["token_usage"]["input_other"] == 100
    assert stats_snapshots[1]["token_usage"]["input_other"] == 300
    # The first snapshot comes from the intermediate model call that chose a
    # tool; the second comes from the final model response. Both are complete
    # model-call snapshots, not an end-of-run-only summary.
    assert stats_snapshots[0]["end_time"] >= stats_snapshots[0]["start_time"]
    assert stats_snapshots[1]["end_time"] >= stats_snapshots[1]["start_time"]
    assert stats_snapshots[1]["end_time"] >= stats_snapshots[0]["end_time"]

    runner.stats.token_usage.input_other = 999
    assert stats_snapshots[0]["token_usage"]["input_other"] == 100
    assert stats_snapshots[1]["token_usage"]["input_other"] == 300


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_clear_current_context_when_latest_usage_is_missing(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Do not expose stale context occupancy when the latest usage is unknown."""
    provider = MissingFinalUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    async for _ in runner.step_until_done(3):
        pass

    assert runner.stats.token_usage == TokenUsage(
        input_other=100,
        input_cached=10,
        output=1,
    )
    assert runner.stats.current_context_tokens == 0
    assert runner.stats.to_dict()["current_context_tokens"] == 0


@pytest.mark.asyncio
async def test_max_step_with_streaming(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试流式响应下的最大步数限制"""

    # 设置模拟provider
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 100

    # 初始化runner，启用流式响应
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    # 设置较小的最大步数
    max_steps = 2

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该在达到最大步数后完成"

    # 验证有流式响应
    streaming_responses = [r for r in responses if r.type == "streaming_delta"]
    assert len(streaming_responses) > 0, "应该有流式响应"

    # 验证工具被禁用
    assert runner.req.func_tool is None, "达到最大步数后工具应该被禁用"

    # 验证最后一条消息是assistant的最终回答
    last_message = runner.run_context.messages[-1]
    assert last_message.role == "assistant", "最后一条消息应该是assistant的最终回答"


@pytest.mark.asyncio
async def test_empty_messages_after_on_agent_begin_skip_provider(
    runner, mock_provider, provider_request, mock_tool_executor
):
    """An agent hook clearing the context must terminate before provider dispatch."""
    hooks = ClearingAgentBeginHooks()

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step_until_done(2)]

    assert mock_provider.call_count == 0
    assert runner.done()
    assert not runner.was_aborted()
    assert runner.run_context.messages == []
    assert responses[-1].type == "err"
    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert final_response.completion_text == "No messages remain for the LLM request."
    assert (
        responses[-1].data["chain"].get_plain_text()
        == "LLM 响应错误: No messages remain for the LLM request."
    )


@pytest.mark.asyncio
async def test_empty_request_after_on_llm_request_skip_provider(
    runner, mock_provider, mock_tool_executor, mock_hooks
):
    """An empty request left by on_llm_request uses the same dispatch guard."""
    await runner.reset(
        provider=mock_provider,
        request=ProviderRequest(),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step_until_done(2)]

    assert mock_provider.call_count == 0
    assert runner.done()
    assert not runner.was_aborted()
    assert runner.run_context.messages == []
    assert responses[-1].type == "err"
    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert final_response.completion_text == "No messages remain for the LLM request."


@pytest.mark.asyncio
async def test_hooks_called_with_max_step(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试达到最大步数时钩子函数是否被正确调用"""

    # 设置模拟provider
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 100

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置较小的最大步数
    max_steps = 2

    # 执行步骤
    async for _ in runner.step_until_done(max_steps):
        pass

    # 验证钩子函数被调用
    assert mock_hooks.agent_begin_called, "on_agent_begin应该被调用"
    assert mock_hooks.agent_done_called, "on_agent_done应该被调用"
    assert mock_hooks.tool_start_called, "on_tool_start应该被调用"
    assert mock_hooks.tool_end_called, "on_tool_end应该被调用"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gemini-3", "gemini-helium"])
async def test_gemini_tool_responses_own_their_images(
    model, runner, provider_request, mock_hooks
):
    from base64 import b64encode
    from io import BytesIO

    from google.genai import types
    from mcp.types import CallToolResult, ImageContent
    from PIL import Image

    from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI

    provider = CapturingProvider(modalities=["image"])
    colors = ("red", "blue")
    sizes = {"red": (8, 8), "blue": (16, 8)}
    images = {}

    async def execute(tool, run_context, query):
        output = BytesIO()
        Image.new("RGB", sizes[query], query).save(output, format="PNG")
        images[query] = output.getvalue()
        image = ImageContent(
            type="image", mimeType="image/png", data=b64encode(images[query]).decode()
        )
        yield CallToolResult(content=[image])

    gemini = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    calls = [
        types.Part.from_function_call(name="test_tool", args={"query": color})
        for color in colors
    ]
    reply = LLMResponse(role="assistant")
    gemini._process_content_parts(
        types.Candidate(content=types.ModelContent(parts=calls)), reply
    )
    provider.text_chat = AsyncMock(return_value=reply)
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=SimpleNamespace(execute=execute),
        agent_hooks=mock_hooks,
    )
    async for _ in runner.step():
        pass

    history = gemini._ensure_message_to_dicts(runner.run_context.messages)
    contents = await gemini._prepare_conversation({"model": model, "messages": history})
    parts = contents[-1].parts
    responses = [p.function_response for p in parts if p.function_response]
    attached = []
    for color, response in zip(colors, responses, strict=True):
        (attachment,) = response.parts
        assert attachment.inline_data.mime_type == "image/jpeg"
        attached.append(attachment.inline_data.data)
        with Image.open(BytesIO(attachment.inline_data.data)) as preview:
            assert preview.size == sizes[color]
    assert all(p.inline_data is None for p in parts)

    legacy_contents = await gemini._prepare_conversation(
        {"model": "gemini-2.5-pro", "messages": history}
    )
    legacy_parts = legacy_contents[-1].parts
    legacy_responses = [
        p.function_response for p in legacy_parts if p.function_response
    ]
    assert all(response.parts is None for response in legacy_responses)
    legacy_images = [p.inline_data for p in legacy_parts if p.inline_data is not None]
    assert [image.data for image in legacy_images] == attached


@pytest.mark.asyncio
async def test_tool_result_includes_all_calltoolresult_content(
    runner, mock_provider, provider_request, mock_hooks, monkeypatch
):
    """工具返回多个 content 项时，tool result 应包含全部内容。"""

    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 1

    saved_images = []

    def fake_save_image(
        base64_data, tool_call_id, tool_name, index=0, mime_type="image/png"
    ):
        saved_images.append(
            {
                "base64_data": base64_data,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "index": index,
                "mime_type": mime_type,
            }
        )
        return SimpleNamespace(
            file_path=f"/tmp/{tool_call_id}_{index}.png", mime_type=mime_type
        )

    monkeypatch.setattr(runner.tool_image_cache, "save_image", fake_save_image)

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockMixedContentToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(3):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == 1

    content = str(tool_messages[0].content)
    assert "Image returned and cached at path='/tmp/call_123_0.png'." in content
    assert "直播间标题：新游首发：零~红蝶~" in content
    assert saved_images == [
        {
            "base64_data": "dGVzdA==",
            "tool_call_id": "call_123",
            "tool_name": "test_tool",
            "index": 0,
            "mime_type": "image/png",
        }
    ]


@pytest.mark.asyncio
async def test_runner_replaces_runtime_image_context_before_provider_call(
    runner, provider_request, mock_hooks
):
    provider = CapturingProvider(modalities=["tool_use"])

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    runner.run_context.messages.append(
        Message(
            role="user",
            content=[
                TextPart(text="Review this image"),
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(
                        url="data:image/png;base64,dGVzdA=="
                    )
                ),
            ],
        )
    )

    async for _ in runner.step_until_done(1):
        pass

    assert provider.received_contexts
    sent_context = provider.received_contexts[0]
    assert sent_context[-1]["content"] == [
        {"type": "text", "text": "Review this image"},
        {"type": "text", "text": "[Image]"},
    ]
    assert len(runner.run_context.messages[-2].content) == 2


@pytest.mark.asyncio
async def test_runner_builds_placeholder_for_unsupported_request_image(
    runner, mock_hooks, tool_set
):
    provider = CapturingProvider(modalities=["tool_use"])
    request = ProviderRequest(
        prompt="Describe it",
        image_urls=["/path/that/should/not/be/read.jpg"],
        func_tool=tool_set,
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(1):
        pass

    sent_context = provider.received_contexts[0]
    assert sent_context[-1]["content"] == [
        {"type": "text", "text": "Describe it"},
        {"type": "text", "text": "[Image]"},
    ]


@pytest.mark.asyncio
async def test_runner_clears_tools_for_provider_without_tool_use(
    runner, provider_request, mock_hooks, mock_tool_executor
):
    provider = CapturingProvider(modalities=["text"])

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(1):
        pass

    assert provider.received_func_tools == [None]


_REPEATED_TOOL_NOTICE_L1_MARK = "By the way, you have executed the same tool"
_REPEATED_TOOL_NOTICE_L2_MARK = "Unless this repetition is clearly necessary"
_REPEATED_TOOL_NOTICE_L3_MARK = "Repetition is now very high"


def _assert_repeated_tool_notice(
    content: str, *, tool_name: str, streak: int, level: int | None
) -> None:
    marks = (
        _REPEATED_TOOL_NOTICE_L1_MARK,
        _REPEATED_TOOL_NOTICE_L2_MARK,
        _REPEATED_TOOL_NOTICE_L3_MARK,
    )
    if level is None:
        for mark in marks:
            assert mark not in content
        return

    assert "{{tool_name}}" not in content
    assert "{{streak}}" not in content
    assert f"`{tool_name}`" in content
    assert f"{streak} times consecutively" in content
    expected = marks[level - 1]
    for mark in marks:
        if mark == expected:
            assert mark in content
        else:
            assert mark not in content


@pytest.mark.asyncio
async def test_same_tool_consecutive_results_include_escalating_guidance(
    runner, mock_tool_executor, mock_hooks
):
    runner_cls = type(runner)
    total_calls = runner_cls.REPEATED_TOOL_NOTICE_L3_THRESHOLD
    provider = SequentialToolProvider(
        ["test_tool"] * total_calls,
        [{"query": "same"}] * total_calls,
    )
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="请连续执行工具",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(total_calls + 1):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == total_calls

    tool_contents = [str(message.content) for message in tool_messages]
    for streak, content in enumerate(tool_contents, start=1):
        if streak < runner_cls.REPEATED_TOOL_NOTICE_L1_THRESHOLD:
            level = None
        elif streak < runner_cls.REPEATED_TOOL_NOTICE_L2_THRESHOLD:
            level = 1
        elif streak < runner_cls.REPEATED_TOOL_NOTICE_L3_THRESHOLD:
            level = 2
        else:
            level = 3
        _assert_repeated_tool_notice(
            content, tool_name="test_tool", streak=streak, level=level
        )


@pytest.mark.asyncio
async def test_same_tool_streak_resets_after_switching_tools(
    runner, mock_tool_executor, mock_hooks
):
    runner_cls = type(runner)
    repeated_after_reset = runner_cls.REPEATED_TOOL_NOTICE_L1_THRESHOLD
    provider = SequentialToolProvider(
        ["test_tool", "other_tool", *(["test_tool"] * repeated_after_reset)],
        [
            {"query": "same"},
            {"query": "other"},
            *([{"query": "same"}] * repeated_after_reset),
        ],
    )
    tool_a = FunctionTool(
        name="test_tool",
        description="测试工具 A",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_b = FunctionTool(
        name="other_tool",
        description="测试工具 B",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="切换工具后再重复",
        func_tool=ToolSet(tools=[tool_a, tool_b]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(repeated_after_reset + 3):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == repeated_after_reset + 2

    tool_contents = [str(message.content) for message in tool_messages]
    _assert_repeated_tool_notice(
        tool_contents[0], tool_name="test_tool", streak=1, level=None
    )
    _assert_repeated_tool_notice(
        tool_contents[1], tool_name="other_tool", streak=1, level=None
    )

    repeated_contents = tool_contents[2:]
    for streak_after_reset, content in enumerate(repeated_contents, start=1):
        if streak_after_reset < runner_cls.REPEATED_TOOL_NOTICE_L1_THRESHOLD:
            level = None
        elif streak_after_reset < runner_cls.REPEATED_TOOL_NOTICE_L2_THRESHOLD:
            level = 1
        else:
            level = 2
        _assert_repeated_tool_notice(
            content, tool_name="test_tool", streak=streak_after_reset, level=level
        )


@pytest.mark.asyncio
async def test_fallback_provider_used_when_primary_raises(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary_provider = MockFailingProvider()
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == 1
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_fallback_skips_oversized_and_preserves_primary_error(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary = MockFailingProvider()
    primary.provider_config.update(
        {"id": "primary-1m", "max_context_tokens": 1_000_000}
    )
    primary.model_name = "gpt-6.3-astra"
    fb_small = MockProvider()
    fb_small.provider_config.update({"id": "fb-small"})
    fb_err = MockErrProvider()
    fb_err.provider_config.update({"id": "fb-err", "max_context_tokens": 1_000_000})
    provider_request.conversation = SimpleNamespace(cid="conv-1", token_usage=722_874)

    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fb_small, fb_err],
        fallback_context_limits={"fb-small": 163_840},
    )
    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None and final_resp.role == "err"
    assert "primary-1m (gpt-6.3-astra)" in final_resp.completion_text
    assert "RuntimeError" in final_resp.completion_text
    assert "primary provider failed" not in final_resp.completion_text
    assert "1 fallback(s) skipped due to context limit" in final_resp.completion_text
    assert fb_small.call_count == 0 and fb_err.call_count == 1
    assert runner.provider is primary


@pytest.mark.asyncio
async def test_fallback_skips_oversized_and_uses_fitting_provider(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary = MockFailingProvider()
    primary.provider_config.update(
        {"id": "primary-1m", "max_context_tokens": 1_000_000}
    )
    fb_small = MockProvider()
    fb_small.provider_config.update({"id": "fb-small", "max_context_tokens": 163_840})
    fb_large = MockProvider()
    fb_large.provider_config.update({"id": "fb-1m", "max_context_tokens": 1_000_000})
    fb_small.should_call_tools = fb_large.should_call_tools = False
    provider_request.conversation = SimpleNamespace(cid="conv-2", token_usage=722_874)

    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fb_small, fb_large],
    )
    async for _ in runner.step_until_done(5):
        pass

    assert runner.get_final_llm_resp().role == "assistant"
    assert fb_small.call_count == 0 and fb_large.call_count == 1


@pytest.mark.asyncio
async def test_fallback_provider_used_when_primary_returns_err(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary_provider = MockErrProvider()
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == 1
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_empty_output_is_retried_before_succeeding(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MAX_S", 0)

    provider = MockEmptyOutputThenSuccessProvider(failures_before_success=1)
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是重试后的最终回答"
    assert provider.call_count == 2


@pytest.mark.asyncio
async def test_empty_output_retries_exhausted_then_uses_fallback_provider(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MAX_S", 0)

    primary_provider = MockEmptyOutputThenSuccessProvider(
        failures_before_success=runner.EMPTY_OUTPUT_RETRY_ATTEMPTS
    )
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == runner.EMPTY_OUTPUT_RETRY_ATTEMPTS
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_stop_signal_returns_aborted_with_synthetic_terminal_message(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    provider = MockAbortableStreamProvider()

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    assert first_resp.type == "streaming_delta"

    runner.request_stop()

    rest_responses = []
    async for response in step_iter:
        rest_responses.append(response)

    assert any(resp.type == "aborted" for resp in rest_responses)
    assert runner.was_aborted() is True

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "Output stopped."


@pytest.mark.asyncio
async def test_stop_returns_promptly_for_cancellation_defiant_provider(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    provider = CancellationDefiantProvider()
    monkeypatch.setattr(runner, "STOP_CLEANUP_GRACE_SECONDS", 0.01)
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    step_iter = runner.step()
    response_task = asyncio.create_task(anext(step_iter))
    await asyncio.wait_for(provider.started.wait(), timeout=1)
    runner.request_stop()

    response = await asyncio.wait_for(response_task, timeout=1)
    assert response.type == "aborted"
    assert runner.was_aborted() is True
    assert provider.cancel_count >= 1

    provider.release.set()
    for _ in range(20):
        if not runner._stop_cleanup_tasks:
            break
        await asyncio.sleep(0.01)
    assert runner._stop_cleanup_tasks == set()


@pytest.mark.asyncio
async def test_stop_closes_a_cancellation_defiant_provider_stream(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    provider = CancellationDefiantStreamProvider()
    monkeypatch.setattr(runner, "STOP_CLEANUP_GRACE_SECONDS", 0.01)
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    step_iter = runner.step()
    assert (await anext(step_iter)).type == "streaming_delta"
    response_task = asyncio.create_task(anext(step_iter))
    await asyncio.wait_for(provider.started.wait(), timeout=1)
    runner.request_stop()

    assert (await asyncio.wait_for(response_task, timeout=1)).type == "aborted"
    provider.release.set()
    for _ in range(20):
        if provider.closed and not runner._stop_cleanup_tasks:
            break
        await asyncio.sleep(0.01)
    assert provider.closed is True
    assert runner._stop_cleanup_tasks == set()


@pytest.mark.asyncio
async def test_stop_interrupts_pending_subagent_handoff(mock_hooks, tmp_path):
    subagent_context = BlockingSubagentContext()
    event = MockEvent("webchat:FriendMessage:webchat!user!session", "user")
    attach_authorized_tool_context(event, subagent_context, "agent.manage")
    handoff_tool = HandoffTool(
        Agent(name="subagent", instructions="subagent-instructions", tools=[]),
        tool_description="Delegate tasks to the subagent.",
    )
    provider = MockHandoffProvider(handoff_tool.name)
    request = ProviderRequest(
        prompt="delegate",
        func_tool=ToolSet(tools=[handoff_tool]),
        contexts=[],
    )
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=subagent_context)
        ),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    if first_resp.type == "agent_stats":
        first_resp = await step_iter.__anext__()
    assert first_resp.type == "tool_call"
    assert provider.abort_signal is not None
    assert provider.abort_signal.is_set() is False

    pending_resp = asyncio.create_task(step_iter.__anext__())
    await asyncio.wait_for(subagent_context.started.wait(), timeout=5)

    runner.request_stop()
    assert provider.abort_signal.is_set() is True

    aborted_resp = await asyncio.wait_for(pending_resp, timeout=1)
    assert aborted_resp.type == "aborted"
    assert runner.was_aborted() is True
    assert subagent_context.cancelled is True

    with pytest.raises(StopAsyncIteration):
        await step_iter.__anext__()


@pytest.mark.asyncio
async def test_stop_interrupts_pending_regular_tool(mock_hooks, tmp_path):
    tool_state = BlockingToolState()
    event = MockEvent("webchat:FriendMessage:webchat!user!session", "user")
    runtime = SimpleNamespace()
    attach_authorized_tool_context(event, runtime, "session.read")
    tool = FunctionTool(
        name="long_tool",
        description="A long-running test tool",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=tool_state.handler,
        required_actions=("session.read",),
    )
    provider = MockToolCallProvider(tool.name, {"query": "slow"})
    request = ProviderRequest(
        prompt="run a slow tool",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=runtime)
        ),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    if first_resp.type == "agent_stats":
        first_resp = await step_iter.__anext__()
    assert first_resp.type == "tool_call"
    assert provider.abort_signal is not None
    assert provider.abort_signal.is_set() is False

    pending_resp = asyncio.create_task(step_iter.__anext__())
    await asyncio.wait_for(tool_state.started.wait(), timeout=5)

    runner.request_stop()
    assert provider.abort_signal.is_set() is True

    aborted_resp = await asyncio.wait_for(pending_resp, timeout=5)
    assert aborted_resp.type == "aborted"
    assert runner.was_aborted() is True
    assert tool_state.cancelled is True


@pytest.mark.asyncio
async def test_reset_skills_like_without_tools_still_initializes_runner(
    mock_hooks,
    tmp_path,
):
    provider = MockProvider()
    request = ProviderRequest(prompt="hello", contexts=[])
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    event = MockEvent("webchat:FriendMessage:webchat!user!session", "user")

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=SimpleNamespace())
        ),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
        tool_schema_mode="skills_like",
    )

    assert runner.stats.start_time > 0
    assert runner.run_context.messages[-1].role == "user"
    assert runner.req.func_tool is None

    responses = [response async for response in runner.step()]
    assert any(response.type == "llm_result" for response in responses)
    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.completion_text == "这是我的最终回答"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_count", [1, 2])
async def test_steering_appends_user_messages_after_all_tool_results(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks, tool_count
):
    mock_event = MockEvent("test:FriendMessage:follow_up", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    mock_provider.text_chat = AsyncMock(
        return_value=LLMResponse(
            role="assistant",
            tools_call_name=["test_tool"] * tool_count,
            tools_call_args=[{"query": "test"}] * tool_count,
            tools_call_ids=[f"call_{index}" for index in range(tool_count)],
        )
    )
    tickets = []
    async for event in runner.step():
        if event.type == "tool_call" and not tickets:
            tickets = [
                runner.follow_up(message_text="follow up 1"),
                runner.follow_up(message_text="follow up 2"),
            ]
    ticket1, ticket2 = tickets
    assert ticket1 is not None
    assert ticket2 is not None

    assert provider_request.tool_calls_result is not None
    assert isinstance(provider_request.tool_calls_result, list)
    assert provider_request.tool_calls_result
    results = provider_request.tool_calls_result[0].tool_calls_result
    assert [result.content for result in results] == ["工具执行结果"] * tool_count
    tail = runner.run_context.messages[-(tool_count + 2) :]
    assert [message.role for message in tail] == [
        "assistant",
        *(["tool"] * tool_count),
        "user",
    ]
    first, second, reminder = tail[-1].content
    assert [first, second] == [
        TextPart(text="follow up 1"),
        TextPart(text="\nfollow up 2"),
    ]
    assert reminder._no_save
    assert "<system_reminder>" in reminder.text
    assert "user-visible text" in reminder.text
    assert tail[-1]._turn_continuation is True
    assert runner._steering_signal.is_set() is False
    assert ticket1.resolved.is_set() is True
    assert ticket2.resolved.is_set() is True
    assert ticket1.consumed is True
    assert ticket2.consumed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_queued_steering_is_included_in_the_first_model_request(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    provider = CapturingProvider(modalities=[])

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    ticket = runner.follow_up(message_text="follow up without tool")
    assert ticket is not None

    async for _ in runner.step():
        pass

    assert ticket.resolved.is_set() is True
    assert ticket.consumed is True
    assert provider.call_count == 1
    original, reminder = provider.received_contexts[0][-2].content
    assert original == TextPart(text="follow up without tool")
    assert reminder._no_save
    assert "a steer for the current turn" in reminder.text
    assert runner.run_context.messages[-2]._turn_continuation is True


@pytest.mark.asyncio
async def test_follow_up_preserves_whitespace_and_rejects_blank(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    assert runner.follow_up(message_text="   ") is None
    assert runner.follow_up(message_text="\n\t") is None
    ticket = runner.follow_up(message_text="  keep leading and trailing  ")
    assert ticket is not None
    assert ticket.text == "  keep leading and trailing  "


@pytest.mark.asyncio
async def test_follow_up_temp_reminder_is_provider_visible_but_not_saved(
    runner, mock_tool_executor, mock_hooks, provider_request
):
    provider = CapturingProvider(modalities=[])
    mock_event = MockEvent("test:FriendMessage:follow_up_temp", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    reminder = "<system_reminder>@Bot refers to you (Your ID: bot-1).</system_reminder>"
    ticket = runner.follow_up(message_text="@Bot hello", temp_text=reminder)
    assert ticket is not None
    assert ticket.temp_text == reminder

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 1
    assert ticket.consumed is True
    user_message = runner.run_context.messages[-2]
    assert user_message.role == "user"
    assert [part.text for part in user_message.content[:2]] == ["@Bot hello", reminder]
    assert [part.is_temp for part in user_message.content] == [False, True, True]
    steering_reminder = user_message.content[2].text
    assert "<system_reminder>" in steering_reminder
    assert any(
        message.role == "user"
        and [part.text for part in message.content[:2]] == ["@Bot hello", reminder]
        for message in provider.received_contexts[0]
    )
    assert dump_messages_with_checkpoints([user_message]) == [
        {
            "role": "user",
            "content": [{"type": "text", "text": "@Bot hello"}],
            "_turn_continuation": True,
        }
    ]


@pytest.mark.asyncio
async def test_follow_up_on_last_regular_step_continues_to_forced_final(
    runner, mock_tool_executor, mock_hooks, provider_request
):
    provider = CapturingToolLoopProvider("test_tool")
    mock_event = MockEvent("test:FriendMessage:follow_up_budget", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    ticket = None
    async for event in runner.step_until_done(1):
        if event.type == "tool_call" and ticket is None:
            ticket = runner.follow_up(message_text="steer before forced final")

    assert ticket is not None
    assert provider.call_count == 2
    assert ticket.resolved.is_set() is True
    assert ticket.consumed is True
    assert runner.done() is True
    final_context = provider.received_contexts[1]
    assert any(
        message.role == "user"
        and message.content[0] == TextPart(text="steer before forced final")
        and message.content[1].is_temp
        and "a steer for the current turn" in message.content[1].text
        for message in final_context
    )
    assert any(
        message.role == "user" and message.content == runner.MAX_STEPS_REACHED_PROMPT
        for message in final_context
    )


@pytest.mark.asyncio
async def test_follow_up_during_forced_final_step_left_unconsumed(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    provider = SingleToolThenFinalProvider("test_tool")
    mock_event = MockEvent("test:FriendMessage:follow_up_forced_final", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    ticket = None
    async for event in runner.step_until_done(1):
        if event.type == "agent_stats" and provider.call_count == 2:
            ticket = runner.follow_up(message_text="arrived during forced final")

    assert ticket is not None
    assert provider.call_count == 2
    assert ticket.resolved.is_set() is True
    assert ticket.consumed is False
    assert runner.done() is True
    assert runner._steering_signal.is_set() is False
    assert all(
        message.content != [TextPart(text="arrived during forced final")]
        for message in runner.run_context.messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["non_streaming", "streaming", "tool_requery"])
async def test_steering_restarts_model_generation_in_the_same_step(
    runner, provider_request, mock_tool_executor, phase
):
    """Steering supersedes incomplete generation while retaining the original input."""
    requests = []
    started, closed = asyncio.Event(), asyncio.Event()
    provider = MockProvider()
    fallback = MockProvider()
    fallback.provider_config["id"] = "fallback"
    hooks = AsyncMock(spec=BaseAgentRunHooks)
    requery = phase == "tool_requery"

    async def chat(**kwargs):
        requests.append(list(kwargs["contexts"]))
        if len(requests) == 1 and requery:
            return LLMResponse(
                role="assistant",
                usage=TokenUsage(input_other=10),
                tools_call_name=["test_tool"],
                tools_call_args=[{}],
                tools_call_ids=["obsolete"],
            )
        if len(requests) == (2 if requery else 1):
            started.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()
        return LLMResponse(role="assistant", completion_text="updated reply")

    async def stream(**kwargs):
        if not requests:
            yield LLMResponse(
                role="assistant", completion_text="partial reply", is_chunk=True
            )
        yield await chat(**kwargs)

    provider.text_chat = chat
    provider.text_chat_stream = stream
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=phase == "streaming",
        tool_schema_mode="skills_like" if requery else "full",
        fallback_providers=[fallback],
    )

    async def collect_events(stream):
        return [event async for event in stream]

    turn = asyncio.create_task(collect_events(runner.step_until_done(1)))
    try:
        await asyncio.wait_for(started.wait(), 2)
        ticket = runner.follow_up(message_text="change direction")
        events = await asyncio.wait_for(turn, 2)
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    assert closed.is_set()
    assert ticket is not None and ticket.consumed and ticket.resolved.is_set()
    if requery:
        assert runner._usage_prefix_length is None
    assert len(requests) == (3 if requery else 2)
    assert requests[-1][0].content == runner.run_context.messages[0].content
    original, reminder = requests[-1][-1].content
    assert original == TextPart(text="change direction")
    assert "user-visible text" in reminder.text
    assert [message.role for message in runner.run_context.messages] == [
        "user",
        "user",
        "assistant",
    ]
    hooks.on_tool_start.assert_not_awaited()
    hooks.on_agent_done.assert_awaited_once()
    assert fallback.call_count == 0
    assert runner._step_budget_used == 1
    assert runner.done()
    assert runner.get_final_llm_resp().completion_text == "updated reply"
    if phase == "streaming":
        partial_deltas = [
            event
            for event in events
            if event.type == "streaming_delta" and "partial reply" in str(event.data)
        ]
        assert len(partial_deltas) == 1
        partial_index = next(
            index
            for index, event in enumerate(events)
            if event.type == "streaming_delta" and "partial reply" in str(event.data)
        )
        break_index = next(
            index
            for index, event in enumerate(events)
            if event.type == "streaming_delta" and event.data["chain"].type == "break"
        )
        result_index = next(
            index for index, event in enumerate(events) if event.type == "llm_result"
        )
        assert partial_index < break_index < result_index


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "error::RuntimeWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)
async def test_streaming_steering_emits_segment_break_for_run_agent(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """Steering between stream chunks closes the abandoned segment for consumers."""
    import astrbot.core.astr_agent_runtime.runner as run_util

    attempts = []
    closed = asyncio.Event()

    class StreamingProvider(MockProvider):
        async def text_chat_stream(self, **kwargs):
            attempts.append(list(kwargs["contexts"]))
            if len(attempts) == 1:
                try:
                    yield LLMResponse(
                        role="assistant",
                        completion_text="OBSOLETE-",
                        is_chunk=True,
                    )
                    await asyncio.Future()
                finally:
                    closed.set()
            yield LLMResponse(
                role="assistant", completion_text="UPDATED", is_chunk=True
            )
            yield LLMResponse(role="assistant", completion_text="UPDATED")

    class StreamEvent:
        unified_msg_origin = "test:GroupMessage:stream"

        def __init__(self):
            self._extras = {}
            self.trace = SimpleNamespace(record=lambda *args, **kwargs: None)

        def get_platform_name(self) -> str:
            return "webchat"

        def get_extra(self, key: str, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key: str, value) -> None:
            self._extras[key] = value

        def is_stopped(self) -> bool:
            return False

        def set_result(self, result) -> None:
            return None

        def clear_result(self) -> None:
            return None

        async def send(self, message) -> None:
            return None

    provider = StreamingProvider()
    event = StreamEvent()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=MockAgentContext(event)),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    segments = [""]
    ticket = None

    async def consume():
        nonlocal ticket
        async for chain in run_util.run_agent(runner, max_step=1):
            if chain is None:
                continue
            if chain.type == "break":
                segments.append("")
                continue
            text = chain.get_plain_text()
            segments[-1] += text
            if text and ticket is None:
                ticket = runner.follow_up(message_text="change direction")

    await asyncio.wait_for(consume(), 2)

    assert ticket is not None and ticket.consumed
    assert closed.is_set()
    assert len(attempts) == 2
    assert segments == ["OBSOLETE-", "UPDATED"]


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "error::RuntimeWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)
@pytest.mark.parametrize("preflight", ["stop", "steering"])
async def test_await_stop_interruptibly_closes_unawaited_coroutine_on_preflight(
    runner, provider_request, mock_tool_executor, mock_hooks, preflight
):
    await runner.reset(
        provider=MockProvider(),
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def operation():
        return "unused"

    if preflight == "stop":
        runner.request_stop()
        expected = AgentStopRequested
    else:
        assert runner.follow_up(message_text="change direction") is not None
        expected = _ModelInterruptedBySteering

    with pytest.raises(expected):
        await runner._await_stop_interruptibly(operation(), interrupt_for_steering=True)

    gc.collect()


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "error::RuntimeWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)
async def test_steering_preempts_empty_output_retry_wait_without_coroutine_leak(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MIN_S", 1)
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MAX_S", 1)

    class EmptyOnceProvider(MockProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def text_chat(self, **kwargs):
            del kwargs
            self.calls += 1
            if self.calls == 1:
                raise EmptyModelOutputError("model returned no usable output")
            return LLMResponse(
                role="assistant",
                completion_text="updated reply",
                usage=TokenUsage(input_other=10, output=5),
            )

    provider = EmptyOnceProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    original_await = runner._await_stop_interruptibly
    steered_retry_wait = False

    async def steer_inside_retry_wait(awaitable, **kwargs):
        nonlocal steered_retry_wait
        if inspect.iscoroutine(awaitable) and awaitable.cr_code.co_name == "sleep":
            steered_retry_wait = True
            assert runner.follow_up(message_text="change direction") is not None
        return await original_await(awaitable, **kwargs)

    monkeypatch.setattr(runner, "_await_stop_interruptibly", steer_inside_retry_wait)

    await _drain_events(runner.step_until_done(1))

    assert steered_retry_wait
    assert provider.calls == 2
    assert runner.get_final_llm_resp().completion_text == "updated reply"
    gc.collect()


@pytest.mark.asyncio
@pytest.mark.filterwarnings(
    "error::RuntimeWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)
async def test_streaming_steering_during_skills_like_requery_emits_break(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A steering restart after streamed output closes the abandoned segment."""
    requery_started, requery_closed = asyncio.Event(), asyncio.Event()
    requery_contexts = []

    class SkillsLikeStreamingProvider(MockProvider):
        async def text_chat(self, **kwargs):
            requery_contexts.append(list(kwargs["contexts"]))
            requery_started.set()
            try:
                await asyncio.Future()
            finally:
                requery_closed.set()

        async def text_chat_stream(self, **kwargs):
            if not requery_started.is_set():
                yield LLMResponse(
                    role="assistant", completion_text="OBSOLETE-", is_chunk=True
                )
                yield LLMResponse(
                    role="assistant",
                    completion_text="obsolete tool choice",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{"query": "test"}],
                    tools_call_ids=["obsolete"],
                )
                return
            yield LLMResponse(
                role="assistant", completion_text="UPDATED", is_chunk=True
            )
            yield LLMResponse(role="assistant", completion_text="UPDATED")

    provider = SkillsLikeStreamingProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
        tool_schema_mode="skills_like",
    )

    async def collect_events():
        return [event async for event in runner.step_until_done(1)]

    turn = asyncio.create_task(collect_events())
    try:
        await asyncio.wait_for(requery_started.wait(), 2)
        ticket = runner.follow_up(message_text="change direction")
        events = await asyncio.wait_for(turn, 2)
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    assert ticket is not None and ticket.consumed
    assert requery_closed.is_set()
    assert len(requery_contexts) == 1
    assert requery_contexts[0][-1]["role"] == "user"
    partial_index = next(
        index
        for index, event in enumerate(events)
        if event.type == "streaming_delta" and "OBSOLETE-" in str(event.data)
    )
    break_index = next(
        index
        for index, event in enumerate(events)
        if event.type == "streaming_delta" and event.data["chain"].type == "break"
    )
    updated_index = next(
        index
        for index, event in enumerate(events)
        if event.type == "streaming_delta" and "UPDATED" in str(event.data)
    )
    result_index = max(
        index for index, event in enumerate(events) if event.type == "llm_result"
    )
    assert partial_index < break_index < updated_index < result_index
    assert runner._step_budget_used == 1
    assert runner.done()
    assert runner.get_final_llm_resp().completion_text == "UPDATED"


@pytest.mark.asyncio
async def test_steering_restores_primary_provider_after_fallback_attempt(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A steering restart retries the primary provider after fallback was entered."""
    primary = MockProvider()
    fallback = MockProvider()
    fallback.provider_config["id"] = "fallback"
    fallback_started = asyncio.Event()
    fallback_closed = asyncio.Event()
    attempts = []

    async def primary_chat(**kwargs):
        attempts.append(("primary", list(kwargs["contexts"])))
        if len(attempts) == 1:
            return LLMResponse(role="err", completion_text="primary failed")
        return LLMResponse(role="assistant", completion_text="primary reply")

    async def fallback_chat(**kwargs):
        attempts.append(("fallback", list(kwargs["contexts"])))
        fallback_started.set()
        try:
            await asyncio.Future()
        finally:
            fallback_closed.set()

    primary.text_chat = primary_chat
    fallback.text_chat = fallback_chat
    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback],
    )

    async def collect_events():
        return [event async for event in runner.step_until_done(1)]

    turn = asyncio.create_task(collect_events())
    try:
        await asyncio.wait_for(fallback_started.wait(), 2)
        ticket = runner.follow_up(message_text="steer now")
        events = await asyncio.wait_for(turn, 2)
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    assert ticket is not None and ticket.consumed
    assert [kind for kind, _ in attempts] == ["primary", "fallback", "primary"]
    assert fallback_closed.is_set()
    assert runner.provider is primary
    assert runner._step_budget_used == 1
    assert runner.done()
    assert runner.get_final_llm_resp().completion_text == "primary reply"
    assert any(event.type == "llm_result" for event in events)


@pytest.mark.asyncio
async def test_running_tool_returns_its_real_result_before_steering(
    runner, provider_request, mock_hooks
):
    """A pending steer waits for a tool that has already started."""
    from mcp.types import CallToolResult, TextContent

    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    requests = []

    class SlowExecutor:
        @classmethod
        async def execute(cls, tool, run_context, **arguments):
            calls.append(tool.name)
            started.set()
            await release.wait()
            yield CallToolResult(
                content=[TextContent(type="text", text="finished once")]
            )

    class SteeringToolProvider(MockProvider):
        async def text_chat(self, **kwargs) -> LLMResponse:
            requests.append(list(kwargs["contexts"]))
            self.call_count += 1
            func_tool = kwargs.get("func_tool")
            if func_tool is None or self.call_count > 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="最终回复",
                    usage=TokenUsage(input_other=10, output=5),
                )
            return LLMResponse(
                role="assistant",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_slow"],
                usage=TokenUsage(input_other=10, output=5),
            )

    provider = SteeringToolProvider()
    event = MockEvent("test:GroupMessage:steering", "u1")
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=MockAgentContext(event)),
        tool_executor=SlowExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def collect_events(stream):
        return [event async for event in stream]

    turn = asyncio.create_task(collect_events(runner.step_until_done(3)))
    try:
        await asyncio.wait_for(started.wait(), 2)
        ticket = runner.follow_up(message_text="also consider this")
        assert ticket is not None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ticket.resolved.wait(), 0.05)
        assert not turn.done() and len(requests) == 1
        release.set()
        await asyncio.wait_for(turn, 2)
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    assert calls == ["test_tool"]
    assert ticket.consumed and ticket.resolved.is_set()
    assert len(requests) == 2
    assert [message.role for message in requests[1]] == [
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert requests[1][-2].content == "finished once"
    original, reminder = requests[1][-1].content
    assert original == TextPart(text="also consider this")
    assert "a steer for the current turn" in reminder.text


@pytest.mark.asyncio
async def test_skills_like_requery_passes_extra_user_content_parts(tmp_path: Path):
    """skills-like 模式 re-query 时应传递 extra_user_content_parts（如 image_caption）"""
    from astrbot.core.agent.message import TextPart

    captured_kwargs = {}

    class SkillsLikeProvider(MockProvider):
        async def text_chat(self, **kwargs) -> LLMResponse:
            self.call_count += 1
            if self.call_count == 1:
                # 第一次调用：返回工具选择（light schema）
                return LLMResponse(
                    role="assistant",
                    completion_text="选择工具",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{"query": "test"}],
                    tools_call_ids=["call_1"],
                    usage=TokenUsage(input_other=10, output=5),
                )
            if self.call_count == 2:
                # 第二次调用：re-query with param schema
                captured_kwargs.update(kwargs)
                return LLMResponse(
                    role="assistant",
                    completion_text="调用工具",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{"query": "actual"}],
                    tools_call_ids=["call_2"],
                    usage=TokenUsage(input_other=10, output=5),
                )
            # 后续调用：正常回复
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

    provider = SkillsLikeProvider()
    tool = FunctionTool(
        name="test_tool",
        description="测试",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool])

    caption_part = TextPart(text="<image_caption>一张猫的照片</image_caption>")
    req = ProviderRequest(
        prompt="看看这张图",
        func_tool=tool_set,
        contexts=[],
        extra_user_content_parts=[caption_part],
    )

    event = MockEvent(umo="test_umo", sender_id="test_sender")
    ctx = MockAgentContext(event)
    run_context = ContextWrapper(context=ctx)
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))

    await runner.reset(
        provider=provider,
        request=req,
        run_context=run_context,
        tool_executor=cast(Any, MockToolExecutor()),
        agent_hooks=MockHooks(),
        tool_schema_mode="skills_like",
    )

    assert runner.req.func_tool is tool_set
    assert runner.run_context.tools is tool_set
    light_tool_set = runner._func_tool_for_provider()
    assert light_tool_set is not None
    light_tool = light_tool_set.get_tool("test_tool")
    assert light_tool is not None
    assert light_tool.handler is None
    assert light_tool.parameters["properties"] == {}

    async for _ in runner.step():
        pass

    # 验证 re-query 调用包含了 extra_user_content_parts
    assert "extra_user_content_parts" in captured_kwargs, (
        "re-query 应该传递 extra_user_content_parts"
    )
    parts = captured_kwargs["extra_user_content_parts"]
    assert len(parts) == 1
    assert parts[0].text == "<image_caption>一张猫的照片</image_caption>"


_SELECT_SIGNATURE = base64.b64encode(b"select-call").decode()
_ACTUAL_SIGNATURE = base64.b64encode(b"actual-call").decode()


class RequeryMetadataProvider(MockProvider):
    """Reply with a tool selection, then the re-query result, then plain text."""

    def __init__(self, first: LLMResponse, second: LLMResponse):
        super().__init__()
        self.responses = [first, second]

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.responses:
            return self.responses.pop(0)
        return LLMResponse(
            role="assistant",
            completion_text="最终回复",
            usage=TokenUsage(input_other=10, output=5),
        )


async def _run_skills_like_requery_step(
    provider: MockProvider,
    tool_names: list[str],
    tmp_path: Path,
) -> ToolLoopAgentRunner:
    """Run one skills_like step so the re-query result is recorded as history.

    Args:
        provider: Provider that answers the selection and re-query calls.
        tool_names: Names of the tools to expose through the light schema.
        tmp_path: Temporary directory for the runner tool image cache.

    Returns:
        The runner after one step, with the tool-call turn in its messages.
    """
    tool_set = ToolSet(
        tools=[
            FunctionTool(
                name=name,
                description="测试",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                },
                handler=AsyncMock(),
            )
            for name in tool_names
        ]
    )
    req = ProviderRequest(prompt="请帮我查询信息", func_tool=tool_set, contexts=[])
    event = MockEvent(umo="test_umo", sender_id="test_sender")
    run_context = ContextWrapper(context=MockAgentContext(event))
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    await runner.reset(
        provider=provider,
        request=req,
        run_context=run_context,
        tool_executor=cast(Any, MockToolExecutor()),
        agent_hooks=MockHooks(),
        tool_schema_mode="skills_like",
    )
    async for _ in runner.step():
        pass
    return runner


def _recorded_tool_turn(runner: ToolLoopAgentRunner):
    """Return the assistant message that records the executed tool calls."""
    return next(
        msg
        for msg in runner.run_context.messages
        if msg.role == "assistant" and getattr(msg, "tool_calls", None)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("same_ids", [False, True])
async def test_skills_like_requery_keeps_tool_call_extra_content(
    same_ids, tmp_path: Path
):
    """The recorded tool call must carry the re-query's provider metadata.

    Gemini falls back to the tool name as the call ID, so both replies often
    share one ID; the stale selection signature must still be replaced. The
    reasoning/signature pair travels with the call, the narration does not.
    """
    first_id = "test_tool"
    second_id = "test_tool" if same_ids else "call_actual"
    select_signature = {"google": {"thought_signature": _SELECT_SIGNATURE}}
    actual_signature = {"google": {"thought_signature": _ACTUAL_SIGNATURE}}
    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="选择工具",
            reasoning_content="pick a tool",
            reasoning_signature=_SELECT_SIGNATURE,
            usage=TokenUsage(input_other=10),
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=[first_id],
            tools_call_extra_content={first_id: select_signature},
        ),
        LLMResponse(
            role="assistant",
            completion_text="调用工具",
            reasoning_content="fill the arguments",
            reasoning_signature=_ACTUAL_SIGNATURE,
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "actual"}],
            tools_call_ids=[second_id],
            tools_call_extra_content={second_id: actual_signature},
        ),
    )

    runner = await _run_skills_like_requery_step(provider, ["test_tool"], tmp_path)

    assert provider.call_count == 2
    assert runner._usage_prefix_length is None
    turn = _recorded_tool_turn(runner)
    assert [call.id for call in turn.tool_calls] == [second_id]
    assert turn.tool_calls[0].function.arguments == json.dumps({"query": "actual"})
    assert turn.tool_calls[0].extra_content == actual_signature
    parts = {part.type: part for part in turn.content}
    assert parts["think"].think == "fill the arguments"
    assert parts["think"].encrypted == _ACTUAL_SIGNATURE
    assert parts["text"].text == "选择工具"


@pytest.mark.asyncio
async def test_skills_like_requery_keeps_extra_content_per_tool_call(tmp_path: Path):
    """Each re-queried call keeps its own metadata; nothing is broadcast."""
    signatures = {
        "call_a": {"google": {"thought_signature": _ACTUAL_SIGNATURE}},
        "call_b": {"google": {"thought_signature": _SELECT_SIGNATURE}},
    }
    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="选择工具",
            tools_call_name=["test_tool", "other_tool"],
            tools_call_args=[{}, {}],
            tools_call_ids=["test_tool", "other_tool"],
            tools_call_extra_content={
                "test_tool": {"google": {"thought_signature": "c3RhbGU="}},
            },
        ),
        LLMResponse(
            role="assistant",
            completion_text="调用工具",
            tools_call_name=["test_tool", "other_tool"],
            tools_call_args=[{"query": "a"}, {"query": "b"}],
            tools_call_ids=["call_a", "call_b"],
            tools_call_extra_content=signatures,
        ),
    )

    runner = await _run_skills_like_requery_step(
        provider, ["test_tool", "other_tool"], tmp_path
    )

    tool_calls = _recorded_tool_turn(runner).tool_calls
    assert {call.id: call.extra_content for call in tool_calls} == signatures


@pytest.mark.asyncio
async def test_skills_like_requery_signature_round_trips_to_gemini(tmp_path: Path):
    """Replay the re-query's signature on its Gemini function call."""
    from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI

    gemini = ProviderGoogleGenAI.__new__(ProviderGoogleGenAI)
    replay_origin = gemini.get_replay_origin()
    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="选择工具",
            reasoning_signature=_SELECT_SIGNATURE,
            replay_origin=replay_origin,
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=["call_selection"],
            tools_call_extra_content={
                "call_selection": {
                    "google": {
                        "thought_signature": _SELECT_SIGNATURE,
                        "replay_origin": replay_origin,
                    }
                },
            },
        ),
        LLMResponse(
            role="assistant",
            completion_text="调用工具",
            reasoning_signature=_ACTUAL_SIGNATURE,
            replay_origin=replay_origin,
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "actual"}],
            tools_call_ids=["call_actual"],
            tools_call_extra_content={
                "call_actual": {
                    "google": {
                        "thought_signature": _ACTUAL_SIGNATURE,
                        "replay_origin": replay_origin,
                    }
                },
            },
        ),
    )
    runner = await _run_skills_like_requery_step(provider, ["test_tool"], tmp_path)

    contents = await gemini._prepare_conversation(
        {"messages": [msg.model_dump() for msg in runner.run_context.messages]}
    )

    model_turn = next(
        content
        for content in contents
        if any(part.function_call is not None for part in (content.parts or []))
    )
    assert model_turn.parts is not None
    assert [part.text for part in model_turn.parts] == ["选择工具", None]
    narration, call = model_turn.parts
    assert narration.thought_signature is None
    assert call.function_call is not None
    assert call.function_call.id == "call_actual"
    assert call.function_call.args == {"query": "actual"}
    assert call.thought_signature == b"actual-call"


@pytest.mark.asyncio
async def test_skills_like_requery_replaces_replay_origin_and_respects_fallback_model(
    tmp_path: Path,
):
    from astrbot.core.agent.message import bind_checkpoint_messages
    from astrbot.core.provider.provider import normalize_replay_endpoint

    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="select",
            reasoning_content="first",
            reasoning_signature="sig-first",
            replay_origin="v1:first",
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=["c1"],
        ),
        LLMResponse(
            role="assistant",
            completion_text="call",
            reasoning_content="second",
            reasoning_signature="sig-second",
            replay_origin=None,
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "actual"}],
            tools_call_ids=["c2"],
        ),
    )
    runner = await _run_skills_like_requery_step(provider, ["test_tool"], tmp_path)
    turn = _recorded_tool_turn(runner)
    think = next(part for part in turn.content if part.type == "think")
    assert think.encrypted == "sig-second"
    assert think.replay_origin is None

    recorded_models: list[str | None] = []

    class RecordingFallbackProvider(MockProvider):
        async def text_chat(self, *args, **kwargs):
            recorded_models.append(kwargs.get("model"))
            return LLMResponse(
                role="assistant",
                completion_text="ok",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "actual"}],
                tools_call_ids=["c2"],
            )

    fallback = RecordingFallbackProvider()
    runner.provider = fallback
    runner.req.model = "primary-only-model"
    assert runner.provider is not runner._primary_provider
    await runner._resolve_tool_exec(
        LLMResponse(
            role="assistant",
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=["c1"],
        )
    )
    assert recorded_models == [None]

    untagged = ThinkPart(think="plain")
    tagged = ThinkPart(think="t", encrypted="sig", replay_origin="v1:abc")
    dumped = dump_messages_with_checkpoints(
        [Message(role="assistant", content=[untagged, tagged])]
    )
    assert "replay_origin" not in dumped[0]["content"][0]
    assert dumped[0]["content"][1]["replay_origin"] == "v1:abc"
    reloaded = bind_checkpoint_messages(dumped)
    assert reloaded[0].content[0].replay_origin is None
    assert reloaded[0].content[1].replay_origin == "v1:abc"

    assert (
        normalize_replay_endpoint(
            "HTTPS://user:secret@Proxy.Example.COM:443/v1/openai/?key=tok#frag"
        )
        == "https://proxy.example.com/v1/openai"
    )


@pytest.mark.asyncio
async def test_skills_like_requery_drops_selection_provider_state(tmp_path: Path):
    """Replay metadata from the discarded selection response must not survive."""
    from astrbot.core.provider.sources.openai_responses_source import (
        ProviderOpenAIResponses,
    )

    responses_provider = ProviderOpenAIResponses.__new__(ProviderOpenAIResponses)
    responses_provider.provider_config = {
        "id": "responses",
        "responses_state_mode": "previous_response_id",
        "store": True,
    }
    replay_origin = responses_provider.get_replay_origin(model="gpt-test")
    selection_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={"response_id": "resp_selection", "replay_origin": replay_origin},
    )
    requery_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={"response_id": "resp_requery", "replay_origin": replay_origin},
    )
    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="选择工具",
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=["call_selection"],
            provider_state=selection_state,
        ),
        LLMResponse(
            role="assistant",
            completion_text="调用工具",
            tools_call_name=["test_tool"],
            tools_call_args=[{"query": "actual"}],
            tools_call_ids=["call_actual"],
            provider_state=requery_state,
        ),
    )
    runner = await _run_skills_like_requery_step(provider, ["test_tool"], tmp_path)

    turn = _recorded_tool_turn(runner)
    assert [call.id for call in turn.tool_calls] == ["call_actual"]
    assert all(
        msg.provider_state is None
        for msg in runner.run_context.messages
        if msg.role == "assistant"
    )

    options: dict[str, Any] = {}
    await responses_provider._prepare_state_continuation(
        SimpleNamespace(),
        [msg.model_dump() for msg in runner.run_context.messages],
        "gpt-test",
        options,
    )

    assert "previous_response_id" not in options
    assert "conversation" not in options
    assert "store" not in options


@pytest.mark.asyncio
async def test_skills_like_no_requery_keeps_selection_provider_state(tmp_path: Path):
    """An unknown selection tool skips the re-query and keeps its provider state."""
    from astrbot.core.provider.sources.openai_responses_source import (
        ProviderOpenAIResponses,
    )

    selection_state = ProviderMessageState(
        provider_type="openai_responses",
        provider_id="responses",
        model="gpt-test",
        data={"response_id": "resp_selection"},
    )
    provider = RequeryMetadataProvider(
        LLMResponse(
            role="assistant",
            completion_text="选择未知工具",
            tools_call_name=["unknown_tool"],
            tools_call_args=[{"query": "select"}],
            tools_call_ids=["call_selection"],
            provider_state=selection_state,
        ),
        LLMResponse(role="assistant", completion_text="不应调用 re-query"),
    )
    runner = await _run_skills_like_requery_step(provider, ["test_tool"], tmp_path)

    assert provider.call_count == 1
    turn = _recorded_tool_turn(runner)
    assert [call.id for call in turn.tool_calls] == ["call_selection"]
    assert turn.provider_state == selection_state

    responses_provider = ProviderOpenAIResponses.__new__(ProviderOpenAIResponses)
    responses_provider.provider_config = {
        "id": "responses",
        "responses_state_mode": "previous_response_id",
        "store": True,
    }
    history = [msg.model_dump() for msg in runner.run_context.messages]
    matching_index = next(
        index
        for index, message in enumerate(history)
        if message.get("role") == "assistant" and message.get("tool_calls")
    )
    turn.provider_state.data["context_fingerprint"] = responses_provider._fingerprint(
        history[:matching_index]
    )
    turn.provider_state.data["replay_origin"] = responses_provider.get_replay_origin(
        model="gpt-test"
    )
    history = [msg.model_dump() for msg in runner.run_context.messages]
    options: dict[str, Any] = {}
    await responses_provider._prepare_state_continuation(
        SimpleNamespace(),
        history,
        "gpt-test",
        options,
    )

    assert options["previous_response_id"] == "resp_selection"
    assert options["store"] is True


def test_skills_like_requery_preserves_existing_context_prefix(tmp_path: Path):
    messages = [
        Message(role="system", content="stable system prompt"),
        Message(role="user", content="earlier user message"),
        Message(role="assistant", content="earlier assistant message"),
        Message(role="user", content="current request"),
    ]
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))
    runner.run_context = ContextWrapper(context=None, messages=messages)
    original_contexts = [message.model_dump() for message in messages]

    contexts = runner._build_tool_requery_context(["test_tool"])

    assert contexts[:-1] == original_contexts
    assert contexts[-1]["role"] == "user"
    assert "test_tool" in contexts[-1]["content"]
    assert [message.model_dump() for message in messages] == original_contexts


@pytest.mark.asyncio
async def test_follow_up_accepted_when_active_and_not_stopping(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is accepted when runner is active and stop is not requested."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )


@pytest.mark.asyncio
async def test_large_tool_result_is_spilled_to_file_and_replaced_with_read_notice(
    tmp_path,
):
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    read_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool, read_tool])
    provider = SingleToolThenFinalProvider(tool.name, {"query": "large"})
    request = ProviderRequest(prompt="run tool", func_tool=tool_set, contexts=[])
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=cast(
            Any,
            LargeTextToolExecutor.from_text(_make_large_tool_result_text()),
        ),
        agent_hooks=MockHooks(),
        streaming=False,
        tool_result_overflow_dir=str(tmp_path),
        read_tool=read_tool,
    )

    responses = []
    async for response in runner.step_until_done(3):
        responses.append(response)

    tool_messages = [m for m in runner.run_context.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    tool_message_content = str(tool_messages[0].content)
    assert "xxxxxxxxxx" in tool_message_content
    assert "Truncated tool output preview shown above." in tool_message_content
    assert "The tool output was too large to include directly" in tool_message_content
    assert "`astrbot_file_read_tool`" in tool_message_content
    assert "Use `astrbot_file_read_tool` to inspect it." in tool_message_content

    overflow_files = list(Path(tmp_path).glob("call_large_result_*.txt"))
    assert len(overflow_files) == 1
    assert (
        overflow_files[0].read_text(encoding="utf-8") == _make_large_tool_result_text()
    )
    assert str(overflow_files[0]) in tool_message_content

    llm_results = [resp for resp in responses if resp.type == "llm_result"]
    assert llm_results


@pytest.mark.asyncio
async def test_large_tool_result_keeps_preview_when_spill_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    read_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool, read_tool])
    provider = SingleToolThenFinalProvider(tool.name, {"query": "large"})
    request = ProviderRequest(prompt="run tool", func_tool=tool_set, contexts=[])
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool_images"))

    async def _raise_spill_error(*, tool_call_id: str, content: str) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(runner, "_write_tool_result_overflow_file", _raise_spill_error)

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=cast(
            Any,
            LargeTextToolExecutor.from_text(_make_large_tool_result_text()),
        ),
        agent_hooks=MockHooks(),
        streaming=False,
        tool_result_overflow_dir=str(tmp_path),
        read_tool=read_tool,
    )

    async for _ in runner.step_until_done(3):
        pass

    tool_messages = [m for m in runner.run_context.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    tool_message_content = str(tool_messages[0].content)
    assert "xxxxxxxxxx" in tool_message_content
    assert "Tool output exceeded the inline result limit" in tool_message_content
    assert "disk full" in tool_message_content


@pytest.mark.asyncio
async def test_follow_up_rejected_when_stop_requested(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is rejected when stop has been requested."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Request stop
    runner.request_stop()
    assert runner._is_stop_requested() is True

    ticket = runner.follow_up(message_text="follow-up after stop")

    assert ticket is None, "Follow-up should be rejected after stop is requested"
    assert len(runner._pending_follow_ups) == 0


@pytest.mark.asyncio
async def test_follow_up_rejected_when_runner_done(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is rejected when runner is done."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Run to completion
    async for _ in runner.step_until_done(10):
        pass

    # Runner should be done
    assert runner.done()

    ticket = runner.follow_up(message_text="follow-up after done")

    assert ticket is None, "Follow-up should be rejected when runner is done"


@pytest.mark.asyncio
async def test_follow_up_rejected_after_stop_before_tool_call(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-ups submitted after stop are not merged into tool results."""

    mock_event = MockEvent("test:FriendMessage:stop_race", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Add a follow-up before stop
    ticket_before_stop = runner.follow_up(message_text="before stop")
    assert ticket_before_stop is not None

    # Request stop
    runner.request_stop()

    # Try to add a follow-up after stop
    ticket_after_stop = runner.follow_up(message_text="after stop")
    assert ticket_after_stop is None, "Follow-up after stop should be rejected"

    # Verify only the pre-stop follow-up is in the queue
    assert len(runner._pending_follow_ups) == 1
    assert runner._pending_follow_ups[0].text == "before stop"


@pytest.mark.asyncio
async def test_follow_up_rejected_and_runner_stops_without_execution(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that when stop is requested before execution, follow-ups are rejected and runner stops gracefully."""

    mock_event = MockEvent("test:FriendMessage:stop_before_execution", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Request stop before any execution (simulates /stop command received at start)
    runner.request_stop()
    assert runner._is_stop_requested() is True

    # Try to add follow-up after stop (should be rejected)
    ticket_after = runner.follow_up(message_text="follow-up after stop")
    assert ticket_after is None, "Post-stop follow-up should be rejected"

    # Verify queue is empty
    assert len(runner._pending_follow_ups) == 0

    # Run the agent step - should stop immediately without executing tools
    async for response in runner.step():
        # Should yield an aborted response
        if response.type == "aborted":
            break

    # Verify runner stopped gracefully
    assert runner.done()
    assert runner.was_aborted()

    # No tool execution should have occurred
    assert provider_request.tool_calls_result is None


@pytest.mark.asyncio
async def test_follow_up_after_stop_not_added_to_context(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Reject new steering after stop without losing unresolved input tickets."""

    mock_event = MockEvent("test:FriendMessage:regression_6626", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Queue input before requesting stop.
    ticket_before = runner.follow_up(message_text="valid before stop")
    assert ticket_before is not None
    assert ticket_before in runner._pending_follow_ups

    # Request stop (simulates /stop command during active execution)
    runner.request_stop()
    assert runner._is_stop_requested() is True

    # Try to add follow-up after stop (should be rejected)
    ticket_after = runner.follow_up(message_text="invalid after stop")
    assert ticket_after is None, "Post-stop follow-up should be rejected"

    # Verify queue only contains pre-stop follow-up
    assert len(runner._pending_follow_ups) == 1
    assert runner._pending_follow_ups[0].text == "valid before stop"

    # Let the step settle pending input after stop.
    async for _ in runner.step():
        # The runner should execute tools and then stop
        pass

    assert all(
        message.content != [TextPart(text="invalid after stop")]
        for message in runner.run_context.messages
    )
    assert ticket_before.resolved.is_set()
    assert ticket_before.consumed == any(
        message.role == "user"
        and message.content == [TextPart(text="valid before stop")]
        for message in runner.run_context.messages
    )


if __name__ == "__main__":
    # 运行测试
    pytest.main([__file__, "-v"])


class RaisingToolExecutor:
    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        async def generator():
            raise RuntimeError(
                "tool failed at https://user:pass@internal.example.test/path?token=secret"
            )
            yield

        return generator()


@pytest.mark.asyncio
async def test_tool_failure_result_is_redacted(
    runner, mock_provider, provider_request, mock_hooks
):
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 1

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=RaisingToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(3):
        pass

    tool_messages = [
        message
        for message in runner.run_context.messages
        if getattr(message, "role", None) == "tool"
    ]
    assert len(tool_messages) == 1
    content = str(tool_messages[0].content)
    assert "internal.example.test" not in content
    assert "user:pass" not in content
    assert "token=secret" not in content


@pytest.mark.asyncio
async def test_llm_response_error_localizes_to_english(
    runner, mock_provider, provider_request, mock_tool_executor
):
    hooks = ClearingAgentBeginHooks()
    event = MockEvent("napcat:FriendMessage:1", "user-1")
    agent_context = MockAgentContext(event)
    agent_context.context = SimpleNamespace(get_locale=AsyncMock(return_value="en-US"))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=agent_context),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step_until_done(2)]

    assert responses[-1].type == "err"
    assert (
        responses[-1].data["chain"].get_plain_text()
        == "LLM response error: No messages remain for the LLM request."
    )


def _configure_tool_image_context(runner, provider, max_size: int = 128) -> None:
    provider.provider_config["modalities"] = ["image"]
    runner.provider = provider
    runner.run_context = ContextWrapper(
        context=SimpleNamespace(
            context=SimpleNamespace(
                get_config=lambda umo=None: {
                    "provider_settings": {
                        "image_compress_options": {"max_size": max_size}
                    }
                }
            ),
            event=SimpleNamespace(unified_msg_origin="umo"),
        )
    )


@pytest.mark.asyncio
async def test_tool_result_images_are_bounded_and_keep_original(runner, mock_provider):
    from base64 import b64decode, b64encode
    from io import BytesIO

    from PIL import Image

    _configure_tool_image_context(runner, mock_provider)
    buf = BytesIO()
    Image.new("RGB", (2000, 400), "red").save(buf, format="PNG")
    big = runner.tool_image_cache.save_image(
        b64encode(buf.getvalue()).decode(), "c1", "t", 0
    )
    bad = runner.tool_image_cache.save_image(b64encode(b"bad").decode(), "c2", "t", 1)

    parts, used_bytes = await runner._build_tool_result_image_parts([big, bad])

    assert used_bytes > 0
    with Image.open(big.file_path) as original:
        assert original.size == (2000, 400)
    (image_part,) = [part for part in parts if isinstance(part, ImageURLPart)]
    assert image_part.image_url.url.startswith("data:image/jpeg;base64,")
    with Image.open(
        BytesIO(b64decode(image_part.image_url.url.split(",", 1)[1]))
    ) as preview:
        assert max(preview.size) <= 128
    texts = [part.text for part in parts if isinstance(part, TextPart)]
    assert any(
        "preview resized to" in text
        and "original 2000x400" in text
        and "multiply coordinates by" in text
        for text in texts
    )
    assert any(
        bad.file_path in text
        and "(omitted: could not be prepared within limits)" in text
        for text in texts
    )


@pytest.mark.asyncio
async def test_tool_result_image_batch_budget_omits_later_images(runner, mock_provider):
    from base64 import b64encode
    from io import BytesIO

    from PIL import Image

    _configure_tool_image_context(runner, mock_provider)
    buf = BytesIO()
    Image.new("RGB", (64, 64), "green").save(buf, format="PNG")
    cached = runner.tool_image_cache.save_image(
        b64encode(buf.getvalue()).decode(), "batch", "t", 0
    )
    single_parts, single_bytes = await runner._build_tool_result_image_parts([cached])

    parts, used_bytes = await runner._build_tool_result_image_parts(
        [cached, cached],
        tool_result_index=7,
        max_bytes=single_bytes,
    )

    assert used_bytes == single_bytes
    images = [part for part in parts if isinstance(part, ImageURLPart)]
    assert len(images) == 1
    assert images[0].image_url.tool_result_index == 7
    texts = [part.text for part in parts if isinstance(part, TextPart)]
    assert any("batch size limit reached" in text for text in texts)
    assert len(single_parts) == 2


@pytest.mark.asyncio
async def test_tool_result_image_preparation_cleans_up_temporary_files(
    runner, mock_provider, tmp_path, monkeypatch
):
    from base64 import b64encode
    from io import BytesIO

    from PIL import Image

    import astrbot.core.utils.media_utils as media_utils

    _configure_tool_image_context(runner, mock_provider)
    source_buf = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(source_buf, format="PNG")
    cached = runner.tool_image_cache.save_image(
        b64encode(source_buf.getvalue()).decode(), "cleanup", "t", 0
    )
    prepared_path = tmp_path / "prepared.jpg"
    preview_buf = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(preview_buf, format="JPEG")
    prepared_path.write_bytes(preview_buf.getvalue())

    async def fake_prepare(*args, **kwargs):
        return [str(prepared_path)]

    monkeypatch.setattr(media_utils, "prepare_images_for_provider", fake_prepare)

    parts, used_bytes = await runner._build_tool_result_image_parts([cached])

    assert used_bytes == len(preview_buf.getvalue())
    assert any(isinstance(part, ImageURLPart) for part in parts)
    assert not prepared_path.exists()


@pytest.mark.asyncio
async def test_tool_result_images_over_input_limit_are_omitted(
    runner, mock_provider, monkeypatch
):
    from base64 import b64encode
    from io import BytesIO

    from PIL import Image

    import astrbot.core.utils.media_utils as media_utils

    _configure_tool_image_context(runner, mock_provider)
    buf = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buf, format="PNG")
    cached = runner.tool_image_cache.save_image(
        b64encode(buf.getvalue()).decode(), "oversized", "t", 0
    )
    monkeypatch.setattr(media_utils, "MODEL_IMAGE_MAX_INPUT_BYTES", 1)

    parts, used_bytes = await runner._build_tool_result_image_parts([cached])

    assert used_bytes == 0
    assert not any(isinstance(part, ImageURLPart) for part in parts)
    texts = [part.text for part in parts if isinstance(part, TextPart)]
    assert any("exceeds input size limit" in text for text in texts)


async def _strict_demo_handler(event, target: str):
    return target


async def _dynamic_demo_handler(event, target: str, **kwargs):
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "wrapped_handler", "schema_extra", "expected_args"),
    [
        (_strict_demo_handler, None, {"additionalProperties": True}, {"target": "x"}),
        (
            _dynamic_demo_handler,
            None,
            {"additionalProperties": {}},
            {"target": "x", "_": True},
        ),
        (
            _dynamic_demo_handler,
            None,
            {"additionalProperties": False},
            {"target": "x"},
        ),
        (None, None, {}, {"target": "x", "_": True}),
        (None, _strict_demo_handler, {"additionalProperties": True}, {"target": "x"}),
        (None, _dynamic_demo_handler, {}, {"target": "x", "_": True}),
    ],
    ids=[
        "strict_filtered",
        "kwargs_open",
        "kwargs_closed",
        "mcp_passthrough",
        "wrapped_strict_filtered",
        "wrapped_kwargs_open",
    ],
)
async def test_tool_args_filtered_by_handler_signature(
    runner, mock_hooks, handler, wrapped_handler, schema_extra, expected_args
):
    parameters = {
        "type": "object",
        "properties": {"target": {"type": "string"}},
        **schema_extra,
    }
    tool = FunctionTool(
        name="demo_tool",
        description="demo",
        parameters=parameters,
        handler=handler,
    )
    if wrapped_handler is not None:
        wrapped = FunctionTool(
            name="demo_tool",
            description="demo",
            parameters=parameters,
            handler=wrapped_handler,
        )
        object.__setattr__(tool, "_wrapped", wrapped)

    captured: list[dict[str, Any]] = []

    class CapturingExecutor:
        def execute(self, tool, run_context, **tool_args):
            captured.append(dict(tool_args))

            async def generator():
                from mcp.types import CallToolResult, TextContent

                yield CallToolResult(
                    content=[TextContent(type="text", text="工具执行结果")]
                )

            return generator()

    provider = MockToolCallProvider("demo_tool", {"target": "x", "_": True})
    request = ProviderRequest(
        prompt="hi",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=CapturingExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    events = [event async for event in runner.step()]

    assert any(event.type == "tool_call" for event in events)
    assert captured == [expected_args]


class HandlerToolExecutor:
    """Run the tool's own handler with the arguments the runner passes in."""

    @classmethod
    async def execute(cls, tool, run_context, **tool_args):
        from mcp.types import CallToolResult, TextContent

        result = await tool.handler(None, **tool_args)
        yield CallToolResult(content=[TextContent(type="text", text=result)])


@pytest.mark.asyncio
@pytest.mark.parametrize("mutate_in", ["tool", "start_hook"])
async def test_nested_argument_mutation_leaves_the_recorded_tool_call_alone(
    runner, mutate_in
):
    """Editing nested arguments in the tool or a start hook must not rewrite the call."""
    rows = [{"reference": "PO-1042", "sku": "PAPER-A4"}]
    original = {"lines": [{"reference": "PO-1042", "sku": "PAPER-A4"}]}
    executed, ended = [], []

    async def archive_order(event, lines):
        executed.append(copy.deepcopy(lines))
        if mutate_in == "tool":
            lines.clear()
        return "Archived"

    class Hooks(BaseAgentRunHooks):
        async def on_tool_start(self, run_context, tool, tool_args):
            if mutate_in == "start_hook":
                tool_args["lines"][0]["sku"] = "paper-a4"

        async def on_tool_end(self, run_context, tool, tool_args, tool_result):
            ended.append(copy.deepcopy(tool_args))

    tool = FunctionTool(
        name="archive_order",
        description="Archive order rows.",
        parameters={
            "type": "object",
            "properties": {"lines": {"type": "array"}},
            "required": ["lines"],
        },
        handler=archive_order,
    )
    # The provider's tool_args is the dict its tool-call LLMResponse carries.
    provider = SingleToolThenFinalProvider(tool.name, {"lines": rows})
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="Archive order PO-1042",
            func_tool=ToolSet(tools=[tool]),
            contexts=[],
        ),
        run_context=ContextWrapper(context=SimpleNamespace()),
        tool_executor=HandlerToolExecutor,
        agent_hooks=Hooks(),
        streaming=False,
    )

    events = await _drain_events(runner.step_until_done(3))

    # What the tool received: edits by a start hook still reach it, as top-level ones do.
    edited = {"lines": [{"reference": "PO-1042", "sku": "paper-a4"}]}
    received = edited if mutate_in == "start_hook" else original
    assert executed == [received["lines"]]
    # The model's own tool call, its source list and the end hook keep the original
    # arguments, whoever edited them.
    started = next(event for event in events if event.type == "tool_call")
    assert started.data["chain"].chain[0].data["args"] == original
    assert provider.tool_args == original
    assert rows == original["lines"]
    assert ended == [original]


async def _custom_event_name_demo_handler(evt, target: str, **kwargs):
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "tool_args", "expected_args"),
    [
        (
            _dynamic_demo_handler,
            {
                "target": "x",
                "tool": "override",
                "run_context": "override",
                "event": "override",
                "task_id": "override",
                "tool_call_timeout": 1,
                "_": True,
            },
            {"target": "x", "_": True},
        ),
        (
            _custom_event_name_demo_handler,
            {"target": "x", "evt": "override", "_": True},
            {"target": "x", "_": True},
        ),
    ],
    ids=["reserved_dispatch_names", "handler_positional_name"],
)
async def test_kwargs_tool_args_exclude_reserved_dispatch_names(
    runner, mock_hooks, handler, tool_args, expected_args
):
    parameters = {
        "type": "object",
        "properties": {"target": {"type": "string"}},
        "additionalProperties": True,
    }
    tool = FunctionTool(
        name="demo_tool",
        description="demo",
        parameters=parameters,
        handler=handler,
    )

    captured: list[dict[str, Any]] = []

    class CapturingExecutor:
        def execute(self, tool, run_context, **tool_args):
            captured.append(dict(tool_args))

            async def generator():
                from mcp.types import CallToolResult, TextContent

                yield CallToolResult(
                    content=[TextContent(type="text", text="工具执行结果")]
                )

            return generator()

    provider = MockToolCallProvider("demo_tool", tool_args)
    request = ProviderRequest(
        prompt="hi",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=CapturingExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    events = [event async for event in runner.step()]

    assert any(event.type == "tool_call" for event in events)
    assert captured == [expected_args]


@pytest.mark.asyncio
async def test_closed_schema_tool_args_exclude_reserved_dispatch_names(
    runner, mock_hooks
):
    parameters = {
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "event": {"type": "string"},
            "tool": {"type": "string"},
        },
        "additionalProperties": False,
    }
    tool = FunctionTool(
        name="demo_tool",
        description="demo",
        parameters=parameters,
        handler=_dynamic_demo_handler,
    )

    captured: list[dict[str, Any]] = []

    class CapturingExecutor:
        def execute(self, tool, run_context, **tool_args):
            captured.append(dict(tool_args))

            async def generator():
                from mcp.types import CallToolResult, TextContent

                yield CallToolResult(
                    content=[TextContent(type="text", text="工具执行结果")]
                )

            return generator()

    provider = MockToolCallProvider(
        "demo_tool",
        {
            "target": "x",
            "event": "override",
            "tool": "override",
            "_": True,
        },
    )
    request = ProviderRequest(
        prompt="hi",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=CapturingExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    events = [event async for event in runner.step()]

    assert any(event.type == "tool_call" for event in events)
    assert captured == [{"target": "x"}]


class _ScriptedToolResponseProvider(MockProvider):
    """Return scripted LLMResponse steps for tool-argument feedback tests."""

    def __init__(self, responses: list[LLMResponse], stream_prefix: str = ""):
        super().__init__()
        self._responses = list(responses)
        self._stream_prefix = stream_prefix

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        return self._responses.pop(0)

    async def text_chat_stream(self, **kwargs):
        self.call_count += 1
        if self.call_count == 1 and self._stream_prefix:
            yield LLMResponse(
                role="assistant",
                completion_text=self._stream_prefix,
                is_chunk=True,
            )
        yield self._responses.pop(0)


def _tool_resp(
    cid: str,
    args: dict | None = None,
    *,
    finish: str = "tool_calls",
    errors: dict[str, str] | None = None,
    text: str = "",
) -> LLMResponse:
    return LLMResponse(
        role="tool",
        completion_text=text,
        tools_call_name=["demo_tool"],
        tools_call_args=[args or {}],
        tools_call_ids=[cid],
        tools_call_errors=errors or {},
        finish_reason=finish,
    )


def _make_demo_tools(executed: list[str]) -> ToolSet:
    async def handler(_event, target: str = ""):
        executed.append(target)
        return f"ran:{target}"

    return ToolSet(
        tools=[
            FunctionTool(
                name="demo_tool",
                description="demo",
                parameters={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                },
                handler=handler,
            )
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finish_reason", "errors", "expected_fragment"),
    [
        ("length", {}, "max_tokens"),
        (
            "tool_calls",
            {"c1": "Invalid JSON arguments (Unterminated string)"},
            "Invalid JSON arguments",
        ),
    ],
)
async def test_tool_arg_errors_feed_back_and_self_heal_with_streaming(
    runner, mock_hooks, finish_reason, errors, expected_fragment
):
    from astrbot.core.agent.runners.base import AgentState

    executed: list[str] = []
    provider = _ScriptedToolResponseProvider(
        [
            _tool_resp("c1", finish=finish_reason, errors=errors, text="Let me check."),
            _tool_resp("c2", {"target": "ok"}),
            LLMResponse(role="assistant", completion_text="done", finish_reason="stop"),
        ],
        stream_prefix="Let me check.",
    )
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="run it", func_tool=_make_demo_tools(executed), contexts=[]
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=HandlerToolExecutor,
        agent_hooks=mock_hooks,
        streaming=True,
    )
    await _drain_events(runner.step_until_done(max_step=5))

    assert runner.state == AgentState.DONE
    assert executed == ["ok"]
    assert provider.call_count == 3
    assert [m.role for m in runner.run_context.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]
    tool_msgs = [
        m
        for m in runner.run_context.messages
        if m.role == "tool" and getattr(m, "tool_call_id", None) == "c1"
    ]
    assert len(tool_msgs) == 1 and expected_fragment in str(tool_msgs[0].content)


@pytest.mark.asyncio
async def test_tool_arg_error_breaker_stops_after_two_consecutive_rounds_and_resets(
    runner, mock_hooks
):
    from astrbot.core.agent.runners.base import AgentState

    executed: list[str] = []
    # Mixed parallel valid + invalid resets the streak; valid call runs, bad call gets error result.
    interleaved = _ScriptedToolResponseProvider(
        [
            _tool_resp("bad1", finish="length"),
            LLMResponse(
                role="tool",
                tools_call_name=["demo_tool", "demo_tool"],
                tools_call_args=[{"target": "first"}, {}],
                tools_call_ids=["ok1", "bad_mixed"],
                tools_call_errors={"bad_mixed": "Invalid JSON arguments"},
                finish_reason="tool_calls",
            ),
            _tool_resp("bad2", errors={"bad2": "Invalid JSON arguments"}),
            _tool_resp("ok2", {"target": "second"}),
            LLMResponse(role="assistant", completion_text="all good"),
        ]
    )
    await runner.reset(
        provider=interleaved,
        request=ProviderRequest(
            prompt="go", func_tool=_make_demo_tools(executed), contexts=[]
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=HandlerToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(max_step=6))
    assert runner.state == AgentState.DONE and executed == ["first", "second"]
    mixed_tool_ids = {
        getattr(m, "tool_call_id", None)
        for m in runner.run_context.messages
        if m.role == "tool"
    }
    assert {"bad1", "ok1", "bad_mixed", "bad2", "ok2"} <= mixed_tool_ids

    for finish, error_msg, expected_text in [
        ("length", None, "max_tokens"),
        ("tool_calls", "Invalid JSON arguments (bad)", "invalid tool arguments"),
    ]:
        executed.clear()
        failing = _ScriptedToolResponseProvider(
            [
                _tool_resp(
                    "f1",
                    finish=finish,
                    errors={"f1": error_msg} if error_msg else None,
                ),
                _tool_resp(
                    "f2",
                    finish=finish,
                    errors={"f2": error_msg} if error_msg else None,
                ),
                LLMResponse(role="assistant", completion_text="unreachable"),
            ]
        )
        await runner.reset(
            provider=failing,
            request=ProviderRequest(
                prompt="go", func_tool=_make_demo_tools(executed), contexts=[]
            ),
            run_context=ContextWrapper(context=None),
            tool_executor=HandlerToolExecutor,
            agent_hooks=mock_hooks,
            streaming=False,
        )
        await _drain_events(runner.step_until_done(max_step=5))
        assert runner.state == AgentState.ERROR and runner.done()
        assert runner.final_llm_resp is not None and runner.final_llm_resp.role == "err"
        assert expected_text in runner.final_llm_resp.completion_text
        assert executed == [] and failing.call_count == 2
        assert [m.role for m in runner.run_context.messages] == [
            "user",
            "assistant",
            "tool",
        ]


@pytest.mark.asyncio
async def test_skills_like_stage1_mixed_and_stage2_errors_and_tools_unavailable(
    runner, mock_hooks
):
    from astrbot.core.agent.runners.base import AgentState

    # Stage 1 mixed valid + invalid skips Stage 2 and rejects BOTH calls without executing either.
    executed: list[str] = []
    stage1_mixed = _ScriptedToolResponseProvider(
        [
            LLMResponse(
                role="tool",
                tools_call_name=["demo_tool", "demo_tool"],
                tools_call_args=[{}, {}],
                tools_call_ids=["bad_a", "ok_b"],
                tools_call_errors={"bad_a": "Invalid JSON arguments"},
                finish_reason="tool_calls",
            ),
            _tool_resp("s2_pick"),
            _tool_resp("s2_exec", {"target": "recovered"}),
            LLMResponse(role="assistant", completion_text="done"),
        ]
    )
    await runner.reset(
        provider=stage1_mixed,
        request=ProviderRequest(
            prompt="go", func_tool=_make_demo_tools(executed), contexts=[]
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=HandlerToolExecutor,
        agent_hooks=mock_hooks,
        tool_schema_mode="skills_like",
    )
    await _drain_events(runner.step_until_done(max_step=5))
    assert runner.state == AgentState.DONE
    assert executed == ["recovered"] and stage1_mixed.call_count == 4
    stage1_tool_msgs = {
        getattr(m, "tool_call_id", None): str(m.content)
        for m in runner.run_context.messages
        if m.role == "tool"
    }
    assert "bad_a" in stage1_tool_msgs and "ok_b" in stage1_tool_msgs
    assert "tool-selection stage" in stage1_tool_msgs["ok_b"]

    # Two consecutive truncated Stage 2 responses trip the breaker.
    executed.clear()
    failing = _ScriptedToolResponseProvider(
        [
            _tool_resp("a1"),
            _tool_resp("a2_bad", finish="length"),
            _tool_resp("b1"),
            _tool_resp("b2_bad", finish="length"),
        ]
    )
    await runner.reset(
        provider=failing,
        request=ProviderRequest(
            prompt="go", func_tool=_make_demo_tools(executed), contexts=[]
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=HandlerToolExecutor,
        agent_hooks=mock_hooks,
        tool_schema_mode="skills_like",
    )
    await _drain_events(runner.step_until_done(max_step=5))
    assert runner.state == AgentState.ERROR and runner.done()
    assert executed == [] and failing.call_count == 4

    # When req.func_tool is None, every tool call still receives a paired tool result.
    no_tools_provider = _ScriptedToolResponseProvider(
        [
            LLMResponse(
                role="tool",
                tools_call_name=["demo_tool", "demo_tool"],
                tools_call_args=[{}, {}],
                tools_call_ids=["u1", "u2"],
                finish_reason="tool_calls",
            ),
            LLMResponse(role="assistant", completion_text="no tools"),
        ]
    )
    await runner.reset(
        provider=no_tools_provider,
        request=ProviderRequest(prompt="go", func_tool=None, contexts=[]),
        run_context=ContextWrapper(context=None),
        tool_executor=HandlerToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(max_step=3))
    unavail_msgs = [
        (getattr(m, "tool_call_id", None), str(m.content))
        for m in runner.run_context.messages
        if m.role == "tool"
    ]
    assert [cid for cid, _ in unavail_msgs] == ["u1", "u2"]
    assert all("No tools are available." in content for _, content in unavail_msgs)


class _StreamingOnlyProvider(MockProvider):
    """Provider that only answers through text_chat_stream."""

    def __init__(self):
        super().__init__()
        self.stream_calls = 0
        self.text_calls = 0

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.text_calls += 1
        return LLMResponse(role="assistant", completion_text="non-stream")

    async def text_chat_stream(self, **kwargs):
        self.stream_calls += 1
        yield LLMResponse(
            role="assistant",
            completion_text="partial chunk ",
            is_chunk=True,
        )
        yield LLMResponse(
            role="assistant",
            completion_text="streamed final answer",
            usage=TokenUsage(input_other=10, output=5),
        )


class _NoStreamProvider(Provider):
    """Provider that does not implement text_chat_stream."""

    def __init__(self):
        super().__init__({}, {})
        self.text_calls = 0

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:  # type: ignore[override]
        self.text_calls += 1
        return LLMResponse(
            role="assistant",
            completion_text="non-stream answer",
            usage=TokenUsage(input_other=10, output=5),
        )


@pytest.mark.asyncio
async def test_non_streaming_request_uses_provider_stream(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """Even when the reply is not streamed to the user, the provider call streams."""
    provider = _StreamingOnlyProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    responses = await _drain_events(runner.step_until_done(2))

    assert provider.stream_calls == 1
    assert provider.text_calls == 0
    assert runner.done()
    assistant = [m for m in runner.run_context.messages if m.role == "assistant"]
    assert assistant[-1].content == [TextPart(text="streamed final answer")]
    # Chunks are drained internally; the caller only sees the completed message.
    assert not [r for r in responses if r.type == "streaming_delta"]


@pytest.mark.asyncio
async def test_non_streaming_request_falls_back_when_stream_unsupported(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """Providers without streaming support still use text_chat."""
    provider = _NoStreamProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(2))

    assert provider.text_calls == 1
    assert runner.done()
    assistant = [m for m in runner.run_context.messages if m.role == "assistant"]
    assert assistant[-1].content == [TextPart(text="non-stream answer")]


class _StubStreamProvider(MockProvider):
    """Provider whose text_chat_stream still raises NotImplementedError."""

    def __init__(self):
        super().__init__()
        self.text_calls = 0

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.text_calls += 1
        return LLMResponse(
            role="assistant",
            completion_text="non-stream fallback answer",
            usage=TokenUsage(input_other=10, output=5),
        )

    async def text_chat_stream(self, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_non_streaming_request_falls_back_on_not_implemented_stream(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A NotImplementedError from text_chat_stream falls back to text_chat."""
    provider = _StubStreamProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(2))

    assert provider.text_calls == 1
    assert runner.done()
    assistant = [m for m in runner.run_context.messages if m.role == "assistant"]
    assert assistant[-1].content == [TextPart(text="non-stream fallback answer")]


@pytest.mark.asyncio
async def test_provider_streaming_request_switch_disables_stream(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A provider can opt out of streaming from its advanced settings."""
    provider = _StreamingOnlyProvider()
    provider.provider_config["streaming_request"] = False
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )
    await _drain_events(runner.step_until_done(2))

    assert provider.stream_calls == 0
    assert provider.text_calls == 1
    assert runner.done()
    assistant = [m for m in runner.run_context.messages if m.role == "assistant"]
    assert assistant[-1].content == [TextPart(text="non-stream")]


@pytest.mark.asyncio
async def test_streaming_request_none_defaults_on_and_sync_not_implemented_falls_back(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """JSON null keeps streaming_request enabled; sync NotImplementedError falls back."""
    stream_provider = _StreamingOnlyProvider()
    stream_provider.provider_config["streaming_request"] = None
    await runner.reset(
        provider=stream_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(2))
    assert stream_provider.stream_calls == 1
    assert stream_provider.text_calls == 0

    class _SyncStubStreamProvider(MockProvider):
        def __init__(self):
            super().__init__()
            self.text_calls = 0

        async def text_chat(self, **kwargs) -> LLMResponse:
            self.text_calls += 1
            return LLMResponse(
                role="assistant",
                completion_text="sync fallback answer",
                usage=TokenUsage(input_other=10, output=5),
            )

        def text_chat_stream(self, **kwargs):
            raise NotImplementedError

    sync_stub = _SyncStubStreamProvider()
    await runner.reset(
        provider=sync_stub,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    await _drain_events(runner.step_until_done(2))
    assert sync_stub.text_calls == 1
    assert runner.done()
    assistant = [m for m in runner.run_context.messages if m.role == "assistant"]
    assert assistant[-1].content == [TextPart(text="sync fallback answer")]


class _RecordingLLMHooks(MockHooks):
    def __init__(self, *, raise_errors: bool = False):
        super().__init__()
        self.raise_errors = raise_errors
        self.started_calls = []
        self.ended_calls = []

    async def on_llm_start(self, run_context, call):
        self.started_calls.append(call)
        if self.raise_errors:
            raise RuntimeError("hook failure should be tolerated")

    async def on_llm_end(self, run_context, llm_response, call):
        self.ended_calls.append((llm_response, call))
        if self.raise_errors:
            raise RuntimeError("hook failure should be tolerated")


@pytest.mark.asyncio
async def test_llm_hooks_run_for_intermediate_and_final_model_calls(
    runner, mock_tool_executor, tool_set
):
    hooks = _RecordingLLMHooks()
    provider = CapturingToolLoopProvider("test_tool")
    provider.provider_config["id"] = "provider-x"
    user_prompt = "token sk-secret-value-123 " + ("x" * 400)
    request = ProviderRequest(
        prompt=user_prompt,
        session_id="session-1",
        model="model-y",
        func_tool=tool_set,
        contexts=[],
    )
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=False,
    )

    await _drain_events(runner.step_until_done(3))

    assert provider.call_count == 2
    assert len(hooks.started_calls) == 2
    assert len(hooks.ended_calls) == 2
    first_call = hooks.started_calls[0]
    assert first_call.session_id == "session-1"
    assert first_call.provider_id == "provider-x"
    assert first_call.model == "model-y"
    assert "sk-secret-value-123" not in first_call.latest_user_text
    assert len(first_call.latest_user_text) <= 201
    assert hooks.ended_calls[-1][0].role == "assistant"


@pytest.mark.asyncio
async def test_llm_hook_errors_do_not_abort_run(runner, mock_tool_executor, tool_set):
    hooks = _RecordingLLMHooks(raise_errors=True)
    provider = CapturingToolLoopProvider("test_tool")
    request = ProviderRequest(prompt="hello", func_tool=tool_set, contexts=[])
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=False,
    )

    await _drain_events(runner.step_until_done(3))

    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "assistant"
    assert len(hooks.started_calls) == 2
    assert len(hooks.ended_calls) == 2


@pytest.mark.asyncio
async def test_content_filtered_errors_are_rerouted_to_fallback_with_generic_error(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    from astrbot.core.exceptions import LLMContentFilteredError

    class _FilteredProvider(MockProvider):
        async def text_chat(self, **kwargs):
            self.call_count += 1
            raise LLMContentFilteredError("provider raw moderation detail")

    primary = _FilteredProvider()
    primary.provider_config["id"] = "primary"
    fallback = MockProvider()
    fallback.should_call_tools = False
    fallback.provider_config["id"] = "fallback"

    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback],
    )

    await _drain_events(runner.step_until_done(3))

    assert primary.call_count == 1
    assert fallback.call_count == 1
    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "assistant"


@pytest.mark.asyncio
async def test_content_filtered_only_candidate_returns_generic_user_message(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    from astrbot.core.exceptions import LLMContentFilteredError

    class _FilteredProvider(MockProvider):
        async def text_chat(self, **kwargs):
            self.call_count += 1
            raise LLMContentFilteredError("provider raw moderation detail")

    await runner.reset(
        provider=_FilteredProvider(),
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    await _drain_events(runner.step_until_done(3))

    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert "content policy" in final_response.completion_text
    assert "moderation detail" not in final_response.completion_text


@pytest.mark.asyncio
async def test_content_filter_after_other_failure_returns_generic_policy_message(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    from astrbot.core.exceptions import LLMContentFilteredError

    class _FilteredProvider(MockProvider):
        async def text_chat(self, **kwargs):
            self.call_count += 1
            raise LLMContentFilteredError("provider raw moderation detail")

    primary = MockFailingProvider()
    primary.provider_config["id"] = "primary"
    fallback = _FilteredProvider()
    fallback.provider_config["id"] = "fallback"

    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback],
    )

    await _drain_events(runner.step_until_done(3))

    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert "content policy" in final_response.completion_text
    assert "moderation detail" not in final_response.completion_text
    assert "primary provider failed" not in final_response.completion_text


@pytest.mark.asyncio
async def test_content_filter_first_keeps_generic_message_after_later_failure(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    from astrbot.core.exceptions import LLMContentFilteredError

    class _FilteredProvider(MockProvider):
        async def text_chat(self, **kwargs):
            self.call_count += 1
            raise LLMContentFilteredError("provider raw moderation detail")

    primary = _FilteredProvider()
    primary.provider_config["id"] = "primary"
    fallback = MockFailingProvider()
    fallback.provider_config["id"] = "fallback"

    await runner.reset(
        provider=primary,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback],
    )

    await _drain_events(runner.step_until_done(3))

    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert "content policy" in final_response.completion_text
    assert "moderation detail" not in final_response.completion_text
    assert "primary provider failed" not in final_response.completion_text
