"""Shared stream buffering and sentence-splitting helpers for platform events."""

import copy
import re
from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import dataclass, field

from astrbot.core.message.components import (
    BaseMessageComponent,
    Plain,
    Reply,
)
from astrbot.core.message.message_event_result import MessageChain

_SENTENCE_END = re.compile(r"[。？！~…]+")
_ATTACHED = (Reply,)


def _same_meta(a: MessageChain, b: MessageChain) -> bool:
    return (a.use_t2i_, a.use_markdown_, a.type) == (
        b.use_t2i_,
        b.use_markdown_,
        b.type,
    )


@dataclass
class _StreamBuffer:
    components: list[BaseMessageComponent] = field(default_factory=list)
    text_parts: list[str] = field(default_factory=list)
    has_body: bool = False
    template: MessageChain | None = None

    def flush(self, *, clear_replies: bool = True) -> MessageChain | None:
        if self.text_parts:
            text = "".join(self.text_parts)
            self.text_parts.clear()
            self.has_body = False
            if text.strip() or (
                self.components
                and not all(
                    isinstance(c, Reply)
                    or (isinstance(c, Plain) and not c.text.strip())
                    for c in self.components
                )
            ):
                self.components.append(Plain(text))
        no_payload = all(
            isinstance(c, Reply) or (isinstance(c, Plain) and not c.text.strip())
            for c in self.components
        )
        if not self.components or self.template is None or no_payload:
            has_replies = any(isinstance(c, Reply) for c in self.components)
            if clear_replies or not has_replies:
                self.components.clear()
                self.template = None
            return None
        out = self.template.derive(list(self.components))
        self.components.clear()
        self.template = None
        return out

    def append_owned(self, chain_items: list[BaseMessageComponent]) -> None:
        for comp in chain_items:
            if isinstance(comp, Plain):
                if comp.text:
                    self.text_parts.append(comp.text)
            else:
                if self.text_parts:
                    self.components.append(Plain("".join(self.text_parts)))
                    self.text_parts.clear()
                self.components.append(copy.deepcopy(comp))


async def _iter_stream(
    chunks: AsyncIterable[MessageChain],
    *,
    split_sentences: bool,
    split_segments: bool,
) -> AsyncGenerator[MessageChain]:
    buffer = _StreamBuffer()
    iterator = chunks.__aiter__()

    try:
        async for chain in iterator:
            if not isinstance(chain, MessageChain):
                continue
            if chain.type == "break":
                if split_segments and (out := buffer.flush()) is not None:
                    yield out
                continue
            if not any(not isinstance(c, Plain) or c.text for c in chain.chain):
                continue

            meta = chain.derive()
            if (
                split_segments
                and buffer.template is not None
                and not _same_meta(meta, buffer.template)
            ):
                if (out := buffer.flush(clear_replies=not split_sentences)) is not None:
                    yield out
                if buffer.components:
                    buffer.template = meta

            if not split_sentences:
                if buffer.template is None:
                    buffer.template = meta
                buffer.append_owned(chain.chain)
                continue

            if any(isinstance(c, Reply) for c in chain.chain) and all(
                isinstance(c, Reply) or (isinstance(c, Plain) and not c.text.strip())
                for c in chain.chain
            ):
                if (out := buffer.flush(clear_replies=False)) is not None:
                    yield out
                buffer.components[:] = [
                    copy.deepcopy(c) for c in chain.chain if isinstance(c, Reply)
                ]
                buffer.template = meta
                continue

            if any(isinstance(c, _ATTACHED) for c in chain.chain):
                if (out := buffer.flush(clear_replies=False)) is not None:
                    yield out
                if any(isinstance(c, Reply) for c in chain.chain):
                    buffer.components.clear()
                buffer.template = meta
                buffer.append_owned(chain.chain)
                if (out := buffer.flush()) is not None:
                    yield out
                continue

            for comp in chain.chain:
                if not isinstance(comp, Plain):
                    if (out := buffer.flush(clear_replies=False)) is not None:
                        yield out
                    buffer.template = meta
                    buffer.components.append(copy.deepcopy(comp))
                    if (out := buffer.flush()) is not None:
                        yield out
                    continue
                text = comp.text
                if not text:
                    continue
                start = 0
                for match in _SENTENCE_END.finditer(text):
                    if match.start() > start:
                        buffer.text_parts.append(text[start : match.start()])
                        buffer.has_body = True
                    buffer.text_parts.append(match.group())
                    if buffer.template is None:
                        buffer.template = meta
                    if buffer.has_body and (out := buffer.flush()) is not None:
                        yield out
                    start = match.end()
                if start < len(text):
                    if buffer.template is None:
                        buffer.template = meta
                    buffer.text_parts.append(text[start:])
                    buffer.has_body = True

        if (out := buffer.flush()) is not None:
            yield out
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()


def iter_stream_messages(
    chunks: AsyncIterable[MessageChain],
    *,
    split_sentences: bool,
) -> AsyncGenerator[MessageChain]:
    """Yield owned, ordered MessageChain objects from a stream of deltas.

    Args:
        chunks: Incoming async iterable of message deltas.
        split_sentences: When True, emit completed sentences incrementally and
            flush preceding text before non-text components. When False, buffer
            each segment until a ``break`` frame or metadata change.

    Returns:
        Async iterator yielding owned MessageChain objects for ``event.send()``.
    """
    return _iter_stream(chunks, split_sentences=split_sentences, split_segments=True)


async def collect_stream(
    chunks: AsyncIterable[MessageChain],
) -> MessageChain | None:
    """Collect a stream into a single owned MessageChain for single-message transports.

    Args:
        chunks: Incoming async iterable of message deltas.

    Returns:
        A single owned MessageChain, or None when the stream has no sendable content.
    """
    stream = _iter_stream(chunks, split_sentences=False, split_segments=False)
    try:
        async for message in stream:
            return message
        return None
    finally:
        await stream.aclose()
