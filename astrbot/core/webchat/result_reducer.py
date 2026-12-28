"""Shared reduction of WebChat queue results into durable bot messages."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from astrbot.core.db.po import PlatformMessageHistory

ATTACHMENT_MARKERS = {
    "image": "[IMAGE]",
    "record": "[RECORD]",
    "file": "[FILE]",
    "video": "[VIDEO]",
}


def collect_plain_text_from_message_parts(message_parts: list[dict]) -> str:
    """Collect plain text from persisted WebChat message parts."""
    return "".join(
        text
        for part in message_parts
        if part.get("type") == "plain"
        and isinstance(text := part.get("text"), str)
        and text
    )


def normalize_reasoning_message_parts(
    message_parts: list[dict] | None,
    reasoning: str = "",
) -> list[dict]:
    """Normalize persisted reasoning parts to the WebChat storage shape."""
    parts: list[dict] = []
    for part in message_parts or []:
        if not isinstance(part, dict):
            continue
        copied = dict(part)
        if copied.get("type") == "reasoning":
            copied = {"type": "think", "think": copied.get("text", "")}
        parts.append(copied)
    if reasoning and not any(part.get("type") == "think" for part in parts):
        parts.insert(0, {"type": "think", "think": reasoning})
    return parts


def extract_reasoning_from_message_parts(message_parts: list[dict]) -> str:
    """Collect persisted reasoning text in transport order."""
    reasoning_parts: list[str] = []
    for part in message_parts:
        if part.get("type") != "think":
            continue
        think = part.get("think")
        if isinstance(think, str) and think:
            reasoning_parts.append(think)
    return "".join(reasoning_parts)


def build_bot_history_content(
    message_parts: list[dict],
    *,
    agent_stats: dict | None = None,
    refs: dict | None = None,
    include_reasoning_field: bool = True,
) -> dict[str, Any]:
    """Build the durable WebChat bot-history payload from queue results."""
    normalized_parts = normalize_reasoning_message_parts(message_parts)
    content: dict[str, Any] = {"type": "bot", "message": normalized_parts}
    reasoning = extract_reasoning_from_message_parts(normalized_parts)
    if reasoning and include_reasoning_field:
        content["reasoning"] = reasoning
    if agent_stats:
        content["agent_stats"] = agent_stats
    if refs:
        content["refs"] = refs
    return content


class BotMessageAccumulator:
    """Collect the bot output of one turn as WebChat history message parts.

    A tool call takes its place in ``parts`` when it starts and is completed in
    place when its result arrives, so later parts (such as an approval card)
    stay after it. ``record`` is the turn's history record once first saved;
    later saves update it, so a turn is one history entry.
    """

    def __init__(self) -> None:
        self.parts: list[dict] = []
        self.pending_text = ""
        self._plain_streaming = True
        self._start_new_plain_part = False
        self._pending_plain_new_part = False
        self.pending_tool_calls: dict[str, dict] = {}
        self.record: PlatformMessageHistory | None = None

    def has_content(self) -> bool:
        return bool(self.parts or self.pending_text or self.pending_tool_calls)

    def end_plain_segment(self) -> None:
        """Finish the current plain segment so later text starts a new part."""
        self._flush_pending_text()
        self._start_new_plain_part = True

    def add_plain(
        self, result_text: str, *, chain_type: str | None, streaming: bool
    ) -> str:
        """Accumulate a plain frame and return the text to send to subscribers.

        Args:
            result_text: Text or serialized tool payload.
            chain_type: Optional reasoning or tool event type.
            streaming: Whether this frame is an incremental text chunk.

        Returns:
            The frame text, including a paragraph break when a stream follows
            standalone text. Subscribers can then render it after reconnecting.
        """
        if chain_type == "tool_call":
            self._flush_pending_text()
            self._store_tool_call(result_text)
            return result_text

        if chain_type == "tool_call_result":
            self._flush_pending_text()
            self._store_tool_call_result(result_text)
            return result_text

        if chain_type == "reasoning":
            self._flush_pending_text()
            self._append_think_part(result_text)
            return result_text

        if not result_text:
            return result_text
        separator = ""
        if self._start_new_plain_part:
            self._start_new_plain_part = False
            self._pending_plain_new_part = True
        if not self._pending_plain_new_part and (
            not streaming or not self._plain_streaming
        ):
            self._flush_pending_text()
            if self.parts and self.parts[-1].get("type") == "plain":
                separator = "\n\n"
        self.pending_text += separator + result_text
        self._plain_streaming = streaming
        return separator + result_text if streaming else result_text

    def add_part(self, part: dict | None) -> None:
        if part:
            self._flush_pending_text()
            self.parts.append(part)

    def add_attachment(self, part: dict | None) -> None:
        self.add_part(part)

    def build_message_parts(self, *, final: bool = False) -> list[dict]:
        """Return the message parts collected so far.

        Args:
            final: Whether the turn is over. Tool calls that never returned are
                then marked ``unknown``: whether their side effects happened
                (stop, timeout, or a failure mid-call) cannot be known.

        Returns:
            The message parts, including running tool calls.
        """
        self._flush_pending_text()
        if final:
            for tool_call in self.pending_tool_calls.values():
                tool_call["phase"] = "unknown"
            self.pending_tool_calls = {}
        return self.parts

    def plain_text(self) -> str:
        return collect_plain_text_from_message_parts(self.build_message_parts())

    def reasoning_text(self) -> str:
        return "".join(
            str(part.get("think") or "")
            for part in self.build_message_parts()
            if part.get("type") == "think"
        )

    def _flush_pending_text(self) -> None:
        if not self.pending_text:
            return
        if (
            self.parts
            and self.parts[-1].get("type") == "plain"
            and not self._pending_plain_new_part
        ):
            self.parts[-1]["text"] = (
                f"{self.parts[-1].get('text') or ''}{self.pending_text}"
            )
        else:
            self.parts.append({"type": "plain", "text": self.pending_text})
        self.pending_text = ""
        self._pending_plain_new_part = False

    def _append_think_part(self, text: str) -> None:
        if not text:
            return
        if self.parts and self.parts[-1].get("type") == "think":
            self.parts[-1]["think"] = f"{self.parts[-1].get('think') or ''}{text}"
        else:
            self.parts.append({"type": "think", "think": text})

    def _store_tool_call(self, result_text: str) -> None:
        tool_call = self._parse_json_object(result_text)
        if not tool_call or not (tool_call_id := str(tool_call.get("id") or "")):
            return
        existing = self.pending_tool_calls.get(tool_call_id)
        if existing is not None:
            existing.update(tool_call)
        else:
            self.pending_tool_calls[tool_call_id] = tool_call
            self.parts.append({"type": "tool_call", "tool_calls": [tool_call]})

    def _store_tool_call_result(self, result_text: str) -> None:
        tool_result = self._parse_json_object(result_text)
        if not tool_result or not (tool_call_id := str(tool_result.get("id") or "")):
            return
        tool_call = self.pending_tool_calls.pop(tool_call_id, None)
        if tool_call is None:
            # A result without a known call is stored on its own.
            tool_call = {
                "id": tool_call_id,
                "result": tool_result.get("result"),
                "finished_ts": tool_result.get("ts"),
            }
            self.parts.append({"type": "tool_call", "tool_calls": [tool_call]})
            return
        tool_call["result"] = tool_result.get("result")
        tool_call["finished_ts"] = tool_result.get("ts")

    @staticmethod
    def _parse_json_object(raw_text: str) -> dict | None:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None


def accumulate_plain_result_data(
    message_accumulator: BotMessageAccumulator,
    result: dict,
    result_text: str,
    *,
    chain_type: str | None,
    streaming: bool,
) -> dict:
    """Accumulate a plain result frame and return the frame to forward."""
    outgoing_text = message_accumulator.add_plain(
        result_text,
        chain_type=chain_type,
        streaming=streaming,
    )
    if outgoing_text == result_text:
        return result
    return {**result, "data": outgoing_text}


def merge_webchat_refs(extracted_refs: dict, native_refs: dict) -> dict:
    """Merge native LLM sources with tool-derived refs, deduplicated by URL."""
    merged = dict(extracted_refs) if isinstance(extracted_refs, dict) else {}
    used = [item for item in merged.get("used", []) if isinstance(item, dict)]
    urls = {item.get("url") for item in used if item.get("url")}
    for item in native_refs.get("used", []) if isinstance(native_refs, dict) else []:
        if not isinstance(item, dict) or not item.get("url") or item["url"] in urls:
            continue
        used.append(item)
        urls.add(item["url"])
    if used:
        merged["used"] = used
    return merged


def parse_webchat_attachment(
    result_type: str | None, data: object
) -> tuple[str, str, str | None] | None:
    """Parse a queued attachment event consistently for all WebChat consumers."""
    marker = ATTACHMENT_MARKERS.get(result_type or "")
    if marker is None or result_type is None:
        return None
    filename = str(data).replace(marker, "", 1)
    display_name = None
    if result_type in {"file", "video"} and "|" in filename:
        filename, display_name = filename.split("|", 1)
    return filename, result_type, display_name
