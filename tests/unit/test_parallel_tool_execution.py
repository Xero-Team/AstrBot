import asyncio
import copy
from types import SimpleNamespace

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.llm_types import LLMResponse, ProviderRequest
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet, get_tool_id
from astrbot.core.agent.tool_image_cache import ToolImageCache
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from tests.fixtures.auth import attach_authorized_tool_context


class _Preferences:
    def __init__(self, value: dict) -> None:
        self.value = value

    async def global_get(self, key: str, default=None):
        return self.value if key == "tool_parallel_execution" else default


class _Event:
    def get_result(self):
        return None


def _make_runner(tmp_path, preferences: _Preferences) -> ToolLoopAgentRunner:
    runner = ToolLoopAgentRunner(ToolImageCache(tmp_path / "tool-images"))
    runner.tool_schema_mode = "full"
    runner._skill_like_raw_tool_set = None
    runner._tool_call_history = []
    runner._last_tool_name = None
    runner._last_tool_args = None
    runner._same_tool_streak = 0
    runner._pending_follow_ups = []
    runner._abort_signal = asyncio.Event()
    runner._aborted = False
    event = _Event()
    runtime = SimpleNamespace(preferences=preferences)
    attach_authorized_tool_context(event, runtime, "session.read")
    runner.run_context = ContextWrapper(
        context=SimpleNamespace(context=runtime, event=event)
    )
    runner.tool_executor = FunctionToolExecutor()
    runner.agent_hooks = BaseAgentRunHooks()
    runner.tool_result_overflow_dir = None
    runner.read_tool = None
    return runner


@pytest.mark.asyncio
async def test_parallel_tools_overlap_and_preserve_result_order(tmp_path):
    started = 0
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def handler(_event, value: str):
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await release.wait()
        return f"result-{value}"

    tools = [
        FunctionTool(
            name="read_a",
            description="read a",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        ),
        FunctionTool(
            name="read_b",
            description="read b",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        ),
    ]
    preferences = _Preferences(
        {
            "enabled": True,
            "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
            "max_calls": 8,
        }
    )
    runner = _make_runner(tmp_path, preferences)
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    async def collect_results():
        return [item async for item in runner._handle_function_tools(request, response)]

    task = asyncio.create_task(collect_results())
    await asyncio.wait_for(both_started.wait(), timeout=1)
    release.set()
    results = await task
    blocks = next(
        item.tool_call_result_blocks
        for item in results
        if item.kind == "tool_call_result_blocks"
    )
    assert [block.tool_call_id for block in blocks] == ["call-a", "call-b"]
    assert "result-a" in str(blocks[0].content)
    assert "result-b" in str(blocks[1].content)


@pytest.mark.asyncio
async def test_parallel_tool_argument_mutations_leave_end_arguments_alone(tmp_path):
    executed = []
    ended = []

    async def handler_a(_event, lines):
        executed.append(("read_a", copy.deepcopy(lines)))
        return "a"

    async def handler_b(_event, lines):
        lines.clear()
        executed.append(("read_b", []))
        return "b"

    class Hooks(BaseAgentRunHooks):
        async def on_tool_start(self, run_context, tool, tool_args):
            if tool.name == "read_a":
                tool_args["lines"][0]["sku"] = "paper-a4"

        async def on_tool_end(self, run_context, tool, tool_args, tool_result):
            ended.append((tool.name, copy.deepcopy(tool_args)))

    lines_a = [{"reference": "PO-1", "sku": "PAPER-A4"}]
    lines_b = [{"reference": "PO-2", "sku": "PAPER-A4"}]
    tools = [
        FunctionTool(
            name=name,
            description=f"read {name}",
            parameters={
                "type": "object",
                "properties": {"lines": {"type": "array"}},
            },
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        )
        for name, handler in (("read_a", handler_a), ("read_b", handler_b))
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences(
            {
                "enabled": True,
                "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
                "max_calls": 8,
            }
        ),
    )
    runner.agent_hooks = Hooks()
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    original_a = {"lines": [{"reference": "PO-1", "sku": "PAPER-A4"}]}
    original_b = {"lines": [{"reference": "PO-2", "sku": "PAPER-A4"}]}
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"lines": lines_a}, {"lines": lines_b}],
        tools_call_ids=["call-a", "call-b"],
    )

    async for _ in runner._handle_function_tools(request, response):
        pass

    assert dict(executed) == {
        "read_a": [{"reference": "PO-1", "sku": "paper-a4"}],
        "read_b": [],
    }
    assert dict(ended) == {"read_a": original_a, "read_b": original_b}
    assert response.tools_call_args == [original_a, original_b]


@pytest.mark.asyncio
async def test_parallel_tool_images_keep_their_result_index(tmp_path):
    from base64 import b64decode, b64encode
    from io import BytesIO

    from mcp.types import CallToolResult, ImageContent
    from PIL import Image

    from astrbot.core.agent.message import ImageURLPart

    sizes = {"a": (8, 8), "b": (24, 12)}
    payloads = {}
    for value, size in sizes.items():
        output = BytesIO()
        Image.new("RGB", size, "red").save(output, format="PNG")
        payloads[value] = output.getvalue()

    async def execute(tool, run_context, value):
        image = ImageContent(
            type="image",
            mimeType="image/png",
            data=b64encode(payloads[value]).decode(),
        )
        yield CallToolResult(content=[image])

    async def handler(_event, value: str):
        return value

    tools = [
        FunctionTool(
            name=f"read_{suffix}",
            description="read",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        )
        for suffix in ("a", "b")
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences(
            {
                "enabled": True,
                "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
                "max_calls": 8,
            }
        ),
    )
    runner.provider = SimpleNamespace(provider_config={"modalities": ["image"]})
    runner.tool_executor = SimpleNamespace(execute=execute)
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    results = [item async for item in runner._handle_function_tools(request, response)]
    image_parts = [
        part
        for item in results
        if item.kind == "image_parts"
        for part in item.image_parts or []
        if isinstance(part, ImageURLPart)
    ]

    assert [part.image_url.tool_result_index for part in image_parts] == [0, 1]
    for part, value in zip(image_parts, ("a", "b"), strict=True):
        prefix = "data:image/jpeg;base64,"
        assert part.image_url.url.startswith(prefix)
        with Image.open(
            BytesIO(b64decode(part.image_url.url.removeprefix(prefix)))
        ) as preview:
            assert preview.size == sizes[value]


@pytest.mark.asyncio
async def test_parallel_feature_requires_explicit_tool_allowlist(tmp_path):
    calls: list[str] = []

    async def handler(_event, value: str):
        calls.append(value)
        return value

    tools = [
        FunctionTool(
            name="read_a",
            description="read a",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        ),
        FunctionTool(
            name="read_b",
            description="read b",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        ),
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences({"enabled": True, "allowed_tool_ids": [], "max_calls": 8}),
    )
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    assert await runner._can_parallelize_function_tools(request, response) is False


@pytest.mark.asyncio
async def test_parallel_empty_results_report_notice_and_error(tmp_path):
    from mcp.types import CallToolResult, TextContent

    async def handler(_event, value: str):
        return CallToolResult(
            content=[TextContent(type="text", text="")],
            isError=value == "b",
        )

    tools = [
        FunctionTool(
            name=f"read_{suffix}",
            description="read",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        )
        for suffix in ("a", "b")
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences(
            {
                "enabled": True,
                "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
                "max_calls": 8,
            }
        ),
    )
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    results = [item async for item in runner._handle_function_tools(request, response)]
    blocks = next(
        item.tool_call_result_blocks
        for item in results
        if item.kind == "tool_call_result_blocks"
    )
    assert [block.tool_call_id for block in blocks] == ["call-a", "call-b"]
    assert str(blocks[0].content).startswith("The tool returned no content.")
    assert str(blocks[1].content).startswith(
        "error: The tool failed without returning any content."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "expected_prefix"),
    [
        (("empty_text", "text"), "工具执行结果"),
        (("empty_error", "text"), "工具执行结果"),
        (("text", "empty_error"), "工具执行结果"),
    ],
)
async def test_parallel_chunked_results_keep_later_text(
    tmp_path,
    chunks,
    expected_prefix,
):
    """Empty chunks must not replace text another chunk already returned."""
    from mcp.types import CallToolResult, TextContent

    async def handler(_event, value: str):
        del value
        for chunk in chunks:
            if chunk == "empty_text":
                yield CallToolResult(content=[TextContent(type="text", text="")])
            elif chunk == "empty_error":
                yield CallToolResult(
                    content=[TextContent(type="text", text="")],
                    isError=True,
                )
            else:
                yield CallToolResult(
                    content=[TextContent(type="text", text="工具执行结果")]
                )

    tools = [
        FunctionTool(
            name=f"read_{suffix}",
            description="read",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        )
        for suffix in ("a", "b")
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences(
            {
                "enabled": True,
                "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
                "max_calls": 8,
            }
        ),
    )
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    results = [item async for item in runner._handle_function_tools(request, response)]
    blocks = next(
        item.tool_call_result_blocks
        for item in results
        if item.kind == "tool_call_result_blocks"
    )
    assert [block.tool_call_id for block in blocks] == ["call-a", "call-b"]
    for block in blocks:
        assert str(block.content).startswith(expected_prefix)


@pytest.mark.asyncio
async def test_parallel_stop_cancels_the_batch(tmp_path):
    started = asyncio.Event()

    async def handler(_event, value: str):
        del value
        started.set()
        await asyncio.Future()

    tools = [
        FunctionTool(
            name=f"read_{suffix}",
            description="read",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=handler,
            handler_module_path="tests.parallel_tools",
            parallel_policy="safe",
            required_actions=("session.read",),
        )
        for suffix in ("a", "b")
    ]
    runner = _make_runner(
        tmp_path,
        _Preferences(
            {
                "enabled": True,
                "allowed_tool_ids": [get_tool_id(tool) for tool in tools],
                "max_calls": 8,
            }
        ),
    )
    request = ProviderRequest(func_tool=ToolSet(tools=tools), contexts=[])
    response = LLMResponse(
        role="assistant",
        tools_call_name=["read_a", "read_b"],
        tools_call_args=[{"value": "a"}, {"value": "b"}],
        tools_call_ids=["call-a", "call-b"],
    )

    async def collect_results():
        return [
            item
            async for item in runner._handle_parallel_function_tools(request, response)
        ]

    task = asyncio.create_task(collect_results())
    await asyncio.wait_for(started.wait(), timeout=1)
    runner._abort_signal.set()
    with pytest.raises(Exception, match="interrupted"):
        await task
