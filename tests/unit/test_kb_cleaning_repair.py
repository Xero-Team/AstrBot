from types import SimpleNamespace

import pytest

from astrbot.core.knowledge_base._kb_helper_cleaning import (
    RateLimiter,
    _extract_repaired_chunks,
    repair_and_translate_chunk_with_retry,
)


def test_malformed_repair_output_is_not_treated_as_discard():
    assert _extract_repaired_chunks("not a valid response") is None
    assert _extract_repaired_chunks("<repaired_text></repaired_text>") is None
    assert _extract_repaired_chunks("<discard_chunk />") == []
    assert _extract_repaired_chunks("<repaired_text>cleaned</repaired_text>") == [
        "cleaned"
    ]


class _RepairProvider:
    def __init__(self, responses: list[str | None]) -> None:
        self.responses = responses
        self.calls = 0
        self.retry_limits: list[int | None] = []

    async def text_chat(self, *, prompt, system_prompt, request_max_retries=None):
        _ = prompt, system_prompt
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        self.retry_limits.append(request_max_retries)
        return SimpleNamespace(completion_text=response)


@pytest.mark.asyncio
async def test_malformed_reply_retries_then_returns_the_original_chunk():
    provider = _RepairProvider(["malformed", "still malformed"])

    result = await repair_and_translate_chunk_with_retry(
        "original chunk",
        provider,
        RateLimiter(0),
        max_retries=1,
    )

    assert result == ["original chunk"]
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_malformed_reply_then_valid_reply_uses_the_valid_repair():
    provider = _RepairProvider(["malformed", "<repaired_text>fixed</repaired_text>"])

    result = await repair_and_translate_chunk_with_retry(
        "original chunk",
        provider,
        RateLimiter(0),
        max_retries=1,
    )

    assert result == ["fixed"]
    assert provider.calls == 2
    assert provider.retry_limits == [1, 1]


@pytest.mark.asyncio
async def test_clean_and_rechunk_fallbacks_forward_chunk_parameters():
    from unittest.mock import AsyncMock, MagicMock

    from astrbot.core.knowledge_base._kb_helper_cleaning import (
        clean_and_rechunk_content,
    )

    chunker = MagicMock()
    chunker.chunk = AsyncMock(return_value=["chunk"])

    async def report_progress(*_args, **_kwargs) -> None:
        return None

    common = {
        "content": "raw",
        "url": "https://example.com",
        "chunker": chunker,
        "provider_manager": MagicMock(),
        "report_progress": report_progress,
        "enable_cleaning": True,
        "chunk_size": 128,
        "chunk_overlap": 16,
    }

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "astrbot.core.knowledge_base._kb_helper_cleaning.get_cleaning_provider",
            AsyncMock(side_effect=RuntimeError("provider unavailable")),
        )
        assert await clean_and_rechunk_content(
            **common, cleaning_provider_id="cleaner"
        ) == ["chunk"]

    assert await clean_and_rechunk_content(**common, cleaning_provider_id=None) == [
        "chunk"
    ]

    assert chunker.chunk.await_args_list == [
        (("raw",), {"chunk_size": 128, "chunk_overlap": 16}),
        (("raw",), {"chunk_size": 128, "chunk_overlap": 16}),
    ]
