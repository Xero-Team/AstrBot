"""Regression coverage for shared platform streaming helpers."""

import pytest

from astrbot.core.message.components import Image, Plain, Reply
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.streaming import collect_stream, iter_stream_messages


async def _stream_of(chains):
    for chain in chains:
        yield chain


@pytest.mark.asyncio
async def test_collect_stream_buffers_text_and_owns_components():
    image = Image.fromURL("https://example.test/a.png")
    shared_plain = Plain("hello ")

    async def generator():
        yield MessageChain([shared_plain, image], use_t2i_=True)
        yield MessageChain([Plain("world")])
        yield MessageChain(chain=[], type="break")
        yield None  # type: ignore[misc]

    result = await collect_stream(generator())
    shared_plain.text = "mutated"
    image.file = "https://example.test/changed.png"

    assert result is not None
    assert result.use_t2i_ is True
    assert [type(component) for component in result.chain] == [Plain, Image, Plain]
    assert [
        component.text for component in result.chain if isinstance(component, Plain)
    ] == ["hello ", "world"]
    assert result.chain[1].file == "https://example.test/a.png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chains",
    [
        [],
        [MessageChain(chain=[], type="break")],
        [MessageChain([Plain("   ")])],
    ],
)
async def test_collect_stream_returns_none_without_sendable_content(chains):
    assert await collect_stream(_stream_of(chains)) is None


@pytest.mark.asyncio
async def test_iter_stream_messages_buffers_segments_on_break_and_meta_change():
    async def generator():
        yield MessageChain([Plain("first "), Reply(id="r1")])
        yield MessageChain([Plain("tail")])
        yield MessageChain(chain=[], type="break")
        yield MessageChain([Plain("second")], use_markdown_=True)
        yield MessageChain([Plain(" more")], use_markdown_=True)
        yield MessageChain([Plain("switched")], use_markdown_=False)

    messages = [
        message
        async for message in iter_stream_messages(generator(), split_sentences=False)
    ]

    assert [type(component) for component in messages[0].chain] == [
        Plain,
        Reply,
        Plain,
    ]
    assert messages[0].chain[0].text == "first "
    assert messages[0].chain[2].text == "tail"
    assert messages[0].use_markdown_ is None
    assert messages[1].chain == [Plain("second more")]
    assert messages[1].use_markdown_ is True
    assert messages[2].chain == [Plain("switched")]
    assert messages[2].use_markdown_ is False


@pytest.mark.asyncio
async def test_iter_stream_messages_splits_sentences_and_flushes_before_media():
    async def generator():
        yield MessageChain([Plain("Hello。World")])
        yield MessageChain([Plain("！")])
        yield MessageChain([Image.fromURL("https://example.test/b.png")])
        yield MessageChain([Plain("tail")])

    messages = [
        message
        async for message in iter_stream_messages(generator(), split_sentences=True)
    ]

    assert [message.chain[0].text for message in messages[:2]] == [
        "Hello。",
        "World！",
    ]
    assert len(messages) == 4
    assert isinstance(messages[2].chain[0], Image)
    assert messages[3].chain == [Plain("tail")]


@pytest.mark.asyncio
async def test_iter_stream_messages_keeps_reply_for_following_sentence():
    async def generator():
        yield MessageChain([Plain("intro。")])
        yield MessageChain([Reply(id="r1")])
        yield MessageChain([Plain("body。")])

    messages = [
        message
        async for message in iter_stream_messages(generator(), split_sentences=True)
    ]

    assert messages[0].chain == [Plain("intro。")]
    assert isinstance(messages[1].chain[0], Reply)
    assert messages[1].chain[1] == Plain("body。")


@pytest.mark.asyncio
async def test_iter_stream_messages_closes_source_on_early_stop():
    closed = False

    async def generator():
        nonlocal closed
        try:
            yield MessageChain([Plain("one。")])
            yield MessageChain([Plain("two。")])
        finally:
            closed = True

    stream = iter_stream_messages(generator(), split_sentences=True)
    first = await anext(stream)

    assert first.chain == [Plain("one。")]
    await stream.aclose()
    assert closed
