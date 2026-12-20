import pytest

from astrbot.core.knowledge_base.chunking.markdown import MarkdownChunker
from astrbot.core.knowledge_base.chunking.recursive import RecursiveCharacterChunker


@pytest.mark.asyncio
async def test_recursive_character_chunker_falls_back_to_character_chunks():
    chunker = RecursiveCharacterChunker(
        chunk_size=5,
        chunk_overlap=2,
        separators=[""],
    )

    chunks = await chunker.chunk("abcdefghij")

    assert chunks == ["abcde", "defgh", "ghij"]


def test_recursive_character_chunker_rejects_invalid_overlap():
    chunker = RecursiveCharacterChunker(chunk_size=5, chunk_overlap=2)

    with pytest.raises(ValueError, match="chunk_overlap must be less than chunk_size"):
        chunker._split_by_character("abcdef", chunk_size=5, overlap=5)


@pytest.mark.asyncio
async def test_markdown_chunker_skips_headings_inside_fenced_code_blocks():
    chunker = MarkdownChunker(chunk_size=80)
    text = """# Title

Intro

```python
# Not a heading
```

## Section
Body
"""

    chunks = await chunker.chunk(text)

    assert len(chunks) == 2
    assert "# Not a heading" in chunks[0]
    assert "Title" in chunks[1]
    assert "## Section" in chunks[1]


@pytest.mark.asyncio
async def test_markdown_chunker_handles_multiple_fenced_code_blocks():
    chunker = MarkdownChunker(chunk_size=200)
    text = """# Title

```python
# Not a heading
```

## Section

~~~
# Also not a heading
~~~

### Subsection
Body
"""

    chunks = await chunker.chunk(text)

    assert len(chunks) == 3
    assert "# Not a heading" in chunks[0]
    assert "# Also not a heading" in chunks[1]
    assert chunks[2].startswith("Title > Section\n\n### Subsection")


@pytest.mark.asyncio
async def test_recursive_chunker_never_exceeds_chunk_size_with_overlap():
    from astrbot.core.knowledge_base.chunking.recursive import (
        RecursiveCharacterChunker,
    )

    chunks = await RecursiveCharacterChunker().chunk(
        "a" * 25 + " " + "b" * 25,
        chunk_size=10,
        chunk_overlap=9,
    )

    assert all(len(chunk) <= 10 for chunk in chunks)


def test_overlap_state_never_exceeds_chunk_size():
    from astrbot.core.knowledge_base.chunking.recursive import (
        RecursiveCharacterChunker,
    )

    chunker = RecursiveCharacterChunker(chunk_size=10, chunk_overlap=9)
    parts, length = chunker._build_overlap_state(
        combined_text="a" * 7,
        split="b" * 6,
        overlap=9,
        chunk_size=10,
    )

    assert length <= 10
    assert len("".join(parts)) <= 10


@pytest.mark.asyncio
async def test_markdown_heading_context_never_exceeds_chunk_size():
    from astrbot.core.knowledge_base.chunking.markdown import MarkdownChunker

    chunker = MarkdownChunker(
        chunk_size=30,
        chunk_overlap=5,
        include_heading_context=True,
    )
    text = "# " + ("VeryLongHeading" * 4) + "\n\n" + ("body " * 20)

    chunks = await chunker.chunk(text)

    assert chunks
    assert all(len(chunk) <= 30 for chunk in chunks)


@pytest.mark.asyncio
async def test_markdown_chunker_heading_merge_depth_and_overlap():
    # Nested heading-only sections do not duplicate ancestors (#11798)
    assert await MarkdownChunker(chunk_size=1024).chunk(
        "# 配装推荐\n\n## 武器\n\n### 主武器\n\n正文\n"
    ) == ["# 配装推荐\n\n## 武器\n\n### 主武器\n正文"]
    assert await MarkdownChunker(chunk_size=1024).chunk(
        "# A\n\nintro\n\n## A\n\n### C\n\ntext\n"
    ) == ["# A\nintro", "A\n\n## A\n\n### C\ntext"]

    # Headings deeper than max_heading_depth stay in parent body (#10938)
    assert await MarkdownChunker(chunk_size=1024, max_heading_depth=2).chunk(
        "# Top\n\n## Sub\n\n### Deep\n\ndetails\n"
    ) == ["# Top\n\n## Sub\n### Deep\n\ndetails"]

    # Long ancestor heading scales overlap instead of raising ValueError (#9998)
    chunks = await MarkdownChunker(chunk_size=256, chunk_overlap=100).chunk(
        f"# {'A' * 200}\n\n## Child\n" + "B" * 600
    )
    assert chunks


@pytest.mark.asyncio
async def test_markdown_chunker_keeps_fence_with_info_string_inside_code():
    example = "# Example\n```markdown\n```python\n# code comment\nprint(1)\n```"
    following = "# Next section\nMore text"

    chunks = await MarkdownChunker().chunk(f"{example}\n\n{following}")

    assert chunks == [example, following]


@pytest.mark.asyncio
async def test_recursive_chunker_overlap_stays_within_chunk_size():
    text = "\n\n".join(f"p{i}-" + "a" * 35 for i in range(6))
    chunks = await RecursiveCharacterChunker(chunk_size=50, chunk_overlap=20).chunk(
        text
    )

    assert len(chunks) > 1
    assert all(len(c) <= 50 for c in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunker", "kwargs", "message"),
    [
        (MarkdownChunker(chunk_size=100), {"chunk_size": 0}, "greater than 0"),
        (MarkdownChunker(chunk_size=100), {"chunk_overlap": -1}, "non-negative"),
        (MarkdownChunker(chunk_size=100), {"chunk_overlap": 100}, "less than"),
        (RecursiveCharacterChunker(), {"chunk_size": 0}, "greater than 0"),
        (RecursiveCharacterChunker(), {"chunk_overlap": -1}, "non-negative"),
        (
            RecursiveCharacterChunker(),
            {"chunk_size": 100, "chunk_overlap": 100},
            "less than",
        ),
    ],
)
async def test_chunkers_reject_invalid_parameters_before_reading_text(
    chunker, kwargs, message
):
    with pytest.raises(ValueError, match=message):
        await chunker.chunk("text", **kwargs)
