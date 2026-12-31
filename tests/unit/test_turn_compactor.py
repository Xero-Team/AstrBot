from astrbot.core.agent.context.config import ContextConfig
from astrbot.core.agent.context.manager import ContextManager
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.context.turn_compactor import (
    DEFAULT_OLD_TOOL_CHAIN_PLACEHOLDER,
    compress_old_turns,
)
from astrbot.core.agent.message import (
    CheckpointData,
    Message,
    TextPart,
    ThinkPart,
    ToolCall,
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)


def _user(text: str, *, continuation: bool = False) -> Message:
    message = Message(role="user", content=text)
    message._turn_continuation = continuation
    return message


def _assistant_tool_call(call_id: str) -> Message:
    return Message(
        role="assistant",
        content=[TextPart(text=f"calling for {call_id}")],
        tool_calls=[
            ToolCall(
                id=call_id,
                function=ToolCall.FunctionBody(name="lookup", arguments="{}"),
            )
        ],
    )


def _tool_result(call_id: str, content: str) -> Message:
    return Message(role="tool", tool_call_id=call_id, content=content)


def _round(turn: int, call_id: str) -> list[Message]:
    return [
        _user(f"question {turn}"),
        _assistant_tool_call(call_id),
        _tool_result(call_id, f"result {turn}"),
        Message(role="assistant", content=f"answer {turn}"),
    ]


def _history(rounds: int) -> list[Message]:
    messages = [Message(role="system", content="system")]
    for index in range(rounds):
        messages.extend(_round(index, f"call-{index}"))
    return messages


def test_old_turn_compression_is_disabled_by_default():
    messages = _history(8)
    manager = ContextManager(ContextConfig())
    import asyncio

    processed = asyncio.run(manager.process(messages))
    assert processed == messages


def test_compress_old_turns_drops_chains_and_reasoning_in_old_rounds():
    messages = _history(8)
    messages[2].content = [
        ThinkPart(think="hidden reasoning"),
        TextPart(text="calling for call-0"),
    ]

    projected = compress_old_turns(messages, keep_recent_turns=3, batch_size=5)

    assert len(projected) < len(messages)
    assert projected[0].role == "system"
    # The oldest five rounds keep only their user and visible assistant text.
    old_roles = [message.role for message in projected[:16]]
    assert old_roles == ["system"] + ["user", "assistant", "assistant"] * 5
    assert not any(message.tool_calls for message in projected[:16])
    assert not any(message.role == "tool" for message in projected[:16])
    assert all(
        not any(isinstance(part, ThinkPart) for part in message.content)
        for message in projected[:16]
        if isinstance(message.content, list)
    )
    # Recent rounds keep their full tool chains and thinking parts.
    recent_users = [
        message.content
        for message in projected
        if message.role == "user" and message.content.startswith("question")
    ]
    assert recent_users[-3:] == ["question 5", "question 6", "question 7"]


def test_compress_old_turns_uses_placeholder_for_textless_chain():
    messages = [
        _user("old question"),
        Message(
            role="assistant",
            tool_calls=[
                ToolCall(
                    id="call-0",
                    function=ToolCall.FunctionBody(name="lookup", arguments="{}"),
                )
            ],
        ),
        _tool_result("call-0", "result"),
        Message(role="assistant", content="answer"),
        _user("recent question"),
        Message(role="assistant", content="recent answer"),
    ]

    projected = compress_old_turns(messages, keep_recent_turns=1, batch_size=1)

    assert [message.role for message in projected] == [
        "user",
        "assistant",
        "assistant",
        "user",
        "assistant",
    ]
    assert projected[1].content == DEFAULT_OLD_TOOL_CHAIN_PLACEHOLDER
    assert projected[1].tool_calls is None


def test_compress_old_turns_skips_chain_with_provider_state():
    messages = [
        _user("old question"),
        _assistant_tool_call("call-0"),
        Message(
            role="tool",
            tool_call_id="call-0",
            content="result",
            provider_state={
                "provider_type": "test",
                "provider_id": "test",
                "data": {"id": "item"},
            },
        ),
        Message(role="assistant", content="answer"),
        _user("recent question"),
        Message(role="assistant", content="recent answer"),
    ]

    projected = compress_old_turns(messages, keep_recent_turns=1, batch_size=1)

    assert projected == messages


def test_compress_old_turns_keeps_incomplete_tool_chain_and_recent_round():
    messages = [
        _user("old question"),
        _assistant_tool_call("call-0"),
        Message(role="assistant", content="answer"),
        _user("active question"),
        _assistant_tool_call("call-1"),
        _tool_result("call-1", "result"),
    ]

    projected = compress_old_turns(messages, keep_recent_turns=1, batch_size=1)

    # Old incomplete chain untouched; the active tool loop is never dismantled.
    assert projected == messages


def test_compress_old_turns_staircase_keeps_prefix_stable():
    eleven = _history(11)
    twelve = _history(12)

    projected_eleven = compress_old_turns(eleven, keep_recent_turns=3, batch_size=5)
    projected_twelve = compress_old_turns(twelve, keep_recent_turns=3, batch_size=5)

    # 11 rounds -> 8 compressible -> 5 compressed; 12 -> 9 -> 5 still, so the
    # compressed prefix is identical within the batch.
    compressed_prefix = projected_eleven[:16]
    assert projected_twelve[:16] == compressed_prefix
    assert len(projected_twelve) == len(projected_eleven) + 4


def test_compress_old_turns_preserves_checkpoint_binding_and_continuation():
    messages = _history(7)
    messages[2]._checkpoint_after = CheckpointData(id="cp-1")
    continuation = _user("steering", continuation=True)
    messages.insert(5, continuation)

    projected = compress_old_turns(messages, keep_recent_turns=2, batch_size=5)

    collapsed = next(
        message
        for message in projected
        if message.role == "assistant" and message.content == "calling for call-0"
    )
    assert collapsed.tool_calls is None
    assert collapsed._checkpoint_after == CheckpointData(id="cp-1")
    dumped = dump_messages_with_checkpoints(projected)
    rebound = bind_checkpoint_messages(dumped)
    rebound_collapsed = next(
        message
        for message in rebound
        if message.role == "assistant" and message.content == "calling for call-0"
    )
    assert rebound_collapsed._checkpoint_after == CheckpointData(id="cp-1")
    assert any(
        message.role == "user" and message._turn_continuation for message in rebound
    )


def test_turn_compaction_reduces_estimated_tokens():
    messages = _history(10)
    counter = EstimateTokenCounter()
    before = counter.count_tokens(messages)
    projected = compress_old_turns(messages, keep_recent_turns=3, batch_size=5)
    assert counter.count_tokens(projected) < before
