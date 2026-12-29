import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.knowledge_base._kb_helper_cleaning import (
    RateLimiter,
    _extract_repaired_chunks,
    clean_and_rechunk_content,
    repair_and_translate_chunk_with_retry,
    repair_chunks_with_provider,
)


def test_malformed_repair_output_is_not_treated_as_discard():
    assert _extract_repaired_chunks("not a valid response") is None
    assert _extract_repaired_chunks("<repaired_text></repaired_text>") is None
    assert _extract_repaired_chunks("<discard_chunk />") == []
    assert _extract_repaired_chunks("<repaired_text>cleaned</repaired_text>") == [
        "cleaned"
    ]


def test_cleaning_tags_reject_residual_and_nested_markers():
    assert (
        _extract_repaired_chunks("prefix <repaired_text>cleaned</repaired_text> suffix")
        is None
    )
    assert (
        _extract_repaired_chunks(
            "<repaired_text>outer <repaired_text>inner</repaired_text></repaired_text>"
        )
        is None
    )
    assert (
        _extract_repaired_chunks(
            "<repaired_text>cleaned</repaired_text> <discard_chunk />"
        )
        is None
    )
    assert _extract_repaired_chunks(
        "<repaired_text>first</repaired_text><repaired_text>second</repaired_text>"
    ) == ["first", "second"]


class _RepairProvider:
    def __init__(self, responses: list[str | None]) -> None:
        self.responses = responses
        self.calls = 0
        self.retry_limits: list[int | None] = []
        self.prompts: list[str] = []

    async def text_chat(self, *, prompt, system_prompt, request_max_retries=None):
        _ = system_prompt
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        self.retry_limits.append(request_max_retries)
        self.prompts.append(prompt)
        return SimpleNamespace(completion_text=response)


@pytest.mark.asyncio
async def test_malformed_reply_retries_then_fails_fast():
    provider = _RepairProvider(["malformed", "still malformed"])

    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await repair_and_translate_chunk_with_retry(
            "original chunk",
            provider,
            RateLimiter(0),
            max_retries=1,
        )

    assert exc_info.value.stage == "cleaning"
    assert "2 次尝试" in str(exc_info.value)
    assert provider.calls == 2
    assert provider.retry_limits == [1, 1]
    assert "FORMAT ERROR" not in provider.prompts[0]
    assert "FORMAT ERROR" in provider.prompts[1]


@pytest.mark.asyncio
async def test_malformed_reply_uses_five_total_attempts_by_default():
    provider = _RepairProvider(["malformed"])

    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await repair_and_translate_chunk_with_retry(
            "original chunk",
            provider,
            RateLimiter(0),
        )

    assert "5 次尝试" in str(exc_info.value)
    assert provider.calls == 5
    assert provider.retry_limits == [1, 1, 1, 1, 1]
    assert "FORMAT ERROR" not in provider.prompts[0]
    assert all("FORMAT ERROR" in prompt for prompt in provider.prompts[1:])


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
async def test_clean_and_rechunk_fails_fast_without_provider_or_on_error():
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
        with pytest.raises(KnowledgeBaseUploadError) as exc_info:
            await clean_and_rechunk_content(**common, cleaning_provider_id="cleaner")
        assert exc_info.value.stage == "cleaning"
        assert "cleaner" in str(exc_info.value)
        assert "provider unavailable" not in str(exc_info.value)

    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await clean_and_rechunk_content(**common, cleaning_provider_id=None)
    assert exc_info.value.stage == "cleaning"
    assert "清洗模型 Provider" in str(exc_info.value)

    chunker.chunk.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_failure_hides_raw_exception_from_user_message():
    class FailingProvider:
        async def text_chat(self, *, prompt, system_prompt, request_max_retries=None):
            _ = prompt, system_prompt, request_max_retries
            raise RuntimeError("secret provider detail")

    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await repair_and_translate_chunk_with_retry(
            "original chunk",
            FailingProvider(),
            RateLimiter(0),
            max_retries=0,
        )

    assert "1 次尝试" in str(exc_info.value)
    assert "secret provider detail" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_failed_repair_cancels_pending_sibling_chunks():
    class HangingProvider:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.cancelled = asyncio.Event()

        async def text_chat(self, *, prompt, system_prompt, request_max_retries=None):
            _ = system_prompt, request_max_retries
            if "slow" in prompt:
                self.started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled.set()
                    raise
                raise AssertionError("unreachable")
            await self.started.wait()
            return SimpleNamespace(completion_text="malformed")

    provider = HangingProvider()
    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await repair_chunks_with_provider(
            content="slow\n\nfail",
            llm_provider=provider,
            repair_max_rpm=0,
            chunk_size=6,
            chunk_overlap=0,
        )

    assert "5 次尝试" in str(exc_info.value)
    assert provider.started.is_set()
    assert provider.cancelled.is_set()
