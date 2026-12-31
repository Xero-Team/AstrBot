"""Provider-facing projection for old turns.

Old turns keep only their visible narrative.  Tool-call chains and reasoning
parts are dropped so a long conversation does not resend every historical tool
transaction and thinking block on each step.  The projection is deterministic
and advances through a staircase boundary so the already-compressed prefix stays
identical for ``batch_size`` turns, which keeps provider prefix caches warm.
"""

from ..message import CheckpointData, ContentPart, Message, TextPart, ThinkPart
from .round_utils import split_into_rounds

DEFAULT_OLD_TOOL_CHAIN_PLACEHOLDER = "[earlier tool calls omitted]"


def _strip_think_content(
    content: str | list[ContentPart] | CheckpointData | None,
) -> tuple[str | list[ContentPart] | CheckpointData | None, bool]:
    """Return content without thinking parts and whether it changed."""
    if not isinstance(content, list):
        return content, False
    kept: list[ContentPart] = []
    removed = False
    for part in content:
        if isinstance(part, ThinkPart) or (
            isinstance(part, dict) and part.get("type") == "think"
        ):
            removed = True
            continue
        kept.append(part)
    if not removed:
        return content, False
    if not kept:
        return "", True
    if len(kept) == 1 and isinstance(kept[0], TextPart):
        return kept[0].text, True
    return kept, True


def _strip_reasoning(message: Message) -> Message:
    """Return the message without historical thinking content."""
    if message.provider_state is not None:
        return message
    content, changed = _strip_think_content(message.content)
    if not changed:
        return message
    return message.model_copy(update={"content": content})


def _collapse_tool_chain(
    chain: list[Message],
    placeholder: str,
) -> Message | None:
    """Collapse one complete tool chain into its visible assistant message.

    Args:
        chain: Leading assistant(tool_calls) message followed by its tool
            result messages.
        placeholder: Text used when the chain has no visible assistant text.

    Returns:
        The replacement message, or ``None`` when the chain must be preserved
        (missing tool results, provider replay state, or no tool-call ids).
    """
    assistant = chain[0]
    tools = chain[1:]
    if assistant.provider_state is not None or any(
        tool.provider_state is not None for tool in tools
    ):
        return None
    expected_ids: set[str] = set()
    for call in assistant.tool_calls or []:
        call_id = (
            call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
        )
        if isinstance(call_id, str):
            expected_ids.add(call_id)
    if not expected_ids:
        return None
    result_ids = {tool.tool_call_id for tool in tools if tool.tool_call_id}
    if not expected_ids.issubset(result_ids):
        return None

    content, _ = _strip_think_content(assistant.content)
    if (
        isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], TextPart)
    ):
        content = content[0].text
    if content is None or content == "" or content == []:
        content = placeholder
    checkpoint = assistant._checkpoint_after
    for tool in tools:
        if tool._checkpoint_after is not None:
            checkpoint = tool._checkpoint_after
    replacement = assistant.model_copy(
        update={"content": content, "tool_calls": None, "provider_state": None}
    )
    replacement._checkpoint_after = checkpoint
    return replacement


def compress_old_turns(
    messages: list[Message],
    *,
    keep_recent_turns: int = 3,
    batch_size: int = 5,
    placeholder: str = DEFAULT_OLD_TOOL_CHAIN_PLACEHOLDER,
) -> list[Message]:
    """Drop old-turn tool chains and historical reasoning.

    The newest ``keep_recent_turns`` rounds are returned unchanged, and the
    newest round is always preserved so an in-flight tool loop is never
    dismantled.  Older rounds advance in staircase steps of ``batch_size``, so
    the compressed prefix stays stable between jumps.

    Args:
        messages: Runtime messages including any leading system messages.
        keep_recent_turns: Rounds kept untouched; values below one are treated
            as one so the active round is never compressed.
        batch_size: Staircase step size; values below one are treated as one.
        placeholder: Text used when a collapsed chain has no visible text.

    Returns:
        A new list whose old rounds contain only visible text content.
    """
    keep_recent = max(1, keep_recent_turns)
    batch = max(1, batch_size)

    system_prefix: list[Message] = []
    rest_start = 0
    while rest_start < len(messages) and messages[rest_start].role == "system":
        system_prefix.append(messages[rest_start])
        rest_start += 1
    rest = messages[rest_start:]
    if not rest:
        return list(messages)

    rounds = split_into_rounds(rest)
    pinned: list[Message] = []
    first_segments = rounds[0] if rounds else []
    if first_segments and getattr(first_segments[0], "role", None) != "user":
        pinned = [seg for seg in first_segments if isinstance(seg, Message)]
        rounds = rounds[1:]

    compressible = len(rounds) - keep_recent
    if compressible <= 0:
        return list(messages)
    compressed_rounds = (compressible // batch) * batch
    if compressed_rounds <= 0:
        return list(messages)

    result: list[Message] = [*system_prefix, *pinned]
    for round_index, round_segments in enumerate(rounds):
        if round_index >= compressed_rounds:
            result.extend(seg for seg in round_segments if isinstance(seg, Message))
            continue
        result.extend(
            _compress_round(
                [seg for seg in round_segments if isinstance(seg, Message)],
                placeholder,
            )
        )
    return result


def _compress_round(messages: list[Message], placeholder: str) -> list[Message]:
    """Project one old round into its visible, reasoning-free messages."""
    result: list[Message] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role == "assistant" and message.tool_calls:
            end = index + 1
            while end < len(messages) and messages[end].role == "tool":
                end += 1
            chain = messages[index:end]
            collapsed = _collapse_tool_chain(chain, placeholder)
            if collapsed is not None:
                result.append(collapsed)
                index = end
                continue
            # Chains that must keep their provider replay state are preserved
            # whole; stripping reasoning would break the paired tool state.
            result.extend(chain)
            index = end
            continue
        result.append(_strip_reasoning(message))
        index += 1
    return result
