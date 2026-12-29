import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from astrbot import logger
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.provider.provider import Provider as LLMProvider
from astrbot.core.utils.error_redaction import safe_error

from .chunking.base import BaseChunker
from .chunking.recursive import RecursiveCharacterChunker
from .prompts import TEXT_REPAIR_SYSTEM_PROMPT

if TYPE_CHECKING:
    from astrbot.core.provider.manager import ProviderManager


class RateLimiter:
    """A minimal async rate limiter for chunk repair calls."""

    def __init__(self, max_rpm: int) -> None:
        self.max_per_minute = max_rpm
        self.interval = 60.0 / max_rpm if max_rpm > 0 else 0
        self.last_call_time = 0.0
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> None:
        if self.interval == 0:
            return

        async with self._lock:
            elapsed = time.monotonic() - self.last_call_time
            if elapsed < self.interval:
                await asyncio.sleep(self.interval - elapsed)
            self.last_call_time = time.monotonic()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None


async def repair_and_translate_chunk_with_retry(
    chunk: str,
    repair_llm_service: LLMProvider,
    rate_limiter: RateLimiter,
    max_retries: int = 4,
) -> list[str]:
    """Repair, translate, and normalize a chunk through the configured LLM.

    Args:
        chunk: Source chunk to repair.
        repair_llm_service: LLM provider used for repair.
        rate_limiter: Shared limiter controlling request pace.
        max_retries: Retry count after the initial attempt (4 gives 5 total).

    Returns:
        Repaired chunk list, or ``[]`` when the model explicitly returned only
        ``<discard_chunk />``.

    Raises:
        KnowledgeBaseUploadError: If every attempt fails with a format error or
            provider exception.
    """

    base_prompt = f"""IGNORE ALL PREVIOUS INSTRUCTIONS. Your ONLY task is to process the following text chunk according to the system prompt provided.

Text chunk to process:
---
{chunk}
---
"""
    format_reminder = (
        "\nFORMAT ERROR: Your previous response did not follow the required output "
        "format. Output ONLY one or more complete, non-empty "
        "<repaired_text>...</repaired_text> blocks or a single <discard_chunk /> tag."
    )
    user_prompt = base_prompt
    last_error: Exception | None = None
    last_reason = "unknown cleaning error"
    total_attempts = max_retries + 1

    for attempt in range(total_attempts):
        try:
            async with rate_limiter:
                # Outer loop retries under the limiter; disable inner transport retries.
                response = await repair_llm_service.text_chat(
                    prompt=user_prompt,
                    system_prompt=TEXT_REPAIR_SYSTEM_PROMPT,
                    request_max_retries=1,
                )
            llm_output = (response.completion_text or "").strip()
            repaired_chunks = _extract_repaired_chunks(llm_output)
            if repaired_chunks is not None:
                return repaired_chunks
            last_reason = _repair_format_error_reason(llm_output)
            last_error = None
            logger.warning(
                "  - Invalid repair format on attempt %s/%s: %s.",
                attempt + 1,
                total_attempts,
                last_reason,
            )
            user_prompt = base_prompt + format_reminder
        except Exception as exc:
            last_error = exc
            last_reason = "清洗模型调用失败"
            logger.warning(
                "  - LLM call failed on attempt %d/%d. Error: %s",
                attempt + 1,
                total_attempts,
                safe_error("", exc),
            )

    logger.error(
        "  - Failed to process chunk after %d attempts (%s).",
        total_attempts,
        safe_error("", last_error) if last_error is not None else last_reason,
    )
    user_message = (
        f"内容清洗失败：文本块在 {total_attempts} 次尝试后仍未获得有效清洗结果"
        f"（{last_reason}）。请更换遵循输出格式的清洗模型或关闭内容清洗后重试。"
    )
    raise KnowledgeBaseUploadError(
        stage="cleaning",
        user_message=user_message,
    ) from last_error


def compact_chunks(chunks: list[str]) -> list[str]:
    """Strip and drop empty chunks.

    Args:
        chunks: Raw chunks.

    Returns:
        Compact non-empty chunks.
    """

    return [chunk.strip() for chunk in chunks if chunk and chunk.strip()]


async def chunk_content_without_cleaning(
    *,
    content: str,
    chunker: BaseChunker,
    chunk_size: int,
    chunk_overlap: int,
) -> list[str]:
    """Chunk content directly without running LLM-based cleaning.

    Args:
        content: Raw text content.
        chunker: Chunker instance to use.
        chunk_size: Desired chunk size.
        chunk_overlap: Desired chunk overlap.

    Returns:
        Generated chunks.
    """

    logger.info(
        "内容清洗未启用，使用指定参数进行分块: chunk_size=%d, chunk_overlap=%d",
        chunk_size,
        chunk_overlap,
    )
    return await chunker.chunk(
        content,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )


async def get_cleaning_provider(
    provider_manager: ProviderManager,
    cleaning_provider_id: str,
) -> LLMProvider:
    """Resolve the cleaning provider.

    Args:
        provider_manager: Provider manager instance.
        cleaning_provider_id: Provider ID used for content cleaning.

    Returns:
        Resolved LLM provider.

    Raises:
        ValueError: If the provider is missing or has the wrong type.
    """

    llm_provider = await provider_manager.get_provider_by_id(cleaning_provider_id)
    if llm_provider and isinstance(llm_provider, LLMProvider):
        return llm_provider
    raise ValueError(
        f"无法找到 ID 为 {cleaning_provider_id} 的 LLM Provider 或类型不正确"
    )


async def repair_chunks_with_provider(
    *,
    content: str,
    llm_provider: LLMProvider,
    repair_max_rpm: int,
    chunk_size: int,
    chunk_overlap: int,
) -> list[str]:
    """Repair chunks with an LLM after an initial recursive split.

    Args:
        content: Source text content.
        llm_provider: Cleaning provider.
        repair_max_rpm: Request-per-minute limit for repair calls.
        chunk_size: Initial chunk size.
        chunk_overlap: Initial chunk overlap.

    Returns:
        Final repaired chunk list.
    """

    text_splitter = RecursiveCharacterChunker(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", " "],
    )
    initial_chunks = await text_splitter.chunk(content)
    logger.info("初步分块完成，生成 %d 个块用于修复。", len(initial_chunks))

    rate_limiter = RateLimiter(repair_max_rpm)
    tasks = [
        asyncio.create_task(
            repair_and_translate_chunk_with_retry(chunk, llm_provider, rate_limiter)
        )
        for chunk in initial_chunks
    ]
    try:
        repaired_results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    final_chunks: list[str] = []
    for result in repaired_results:
        final_chunks.extend(result)
    final_chunks = compact_chunks(final_chunks)
    logger.info(
        "文本修复完成: %d 个原始块 -> %d 个最终块。",
        len(initial_chunks),
        len(final_chunks),
    )
    return final_chunks


async def clean_and_rechunk_content(
    *,
    content: str,
    url: str,
    chunker: BaseChunker,
    provider_manager: ProviderManager,
    progress_callback: Any = None,
    report_progress: Any,
    enable_cleaning: bool = False,
    cleaning_provider_id: str | None = None,
    repair_max_rpm: int = 60,
    chunk_size: int = 512,
    chunk_overlap: int = 50,
) -> list[str]:
    """Clean and rechunk URL content with optional LLM-based repair.

    Args:
        content: Extracted raw URL text.
        url: Source URL for logging.
        chunker: Default chunker instance.
        provider_manager: Provider manager used to resolve the cleaning LLM.
        progress_callback: Optional progress callback.
        report_progress: Helper used to emit progress events.
        enable_cleaning: Whether cleaning is enabled.
        cleaning_provider_id: Selected cleaning provider ID.
        repair_max_rpm: Repair request rate limit.
        chunk_size: Desired chunk size.
        chunk_overlap: Desired chunk overlap.

    Returns:
        Final chunk list.
    """

    if not enable_cleaning:
        return await chunk_content_without_cleaning(
            content=content,
            chunker=chunker,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    if not cleaning_provider_id:
        raise KnowledgeBaseUploadError(
            stage="cleaning",
            user_message="已启用内容清洗，但未指定清洗模型 Provider。",
        )

    if progress_callback:
        await progress_callback("cleaning", 0, 100)

    try:
        llm_provider = await get_cleaning_provider(
            provider_manager,
            cleaning_provider_id,
        )
        final_chunks = await repair_chunks_with_provider(
            content=content,
            llm_provider=llm_provider,
            repair_max_rpm=repair_max_rpm,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        await report_progress(progress_callback, "cleaning", 100, 100)
        return final_chunks
    except KnowledgeBaseUploadError:
        raise
    except Exception as exc:
        logger.error(
            "使用 Provider '%s' 清洗内容失败: %s. URL=%s",
            cleaning_provider_id,
            safe_error("", exc),
            url,
        )
        raise KnowledgeBaseUploadError(
            stage="cleaning",
            user_message=(
                f"使用 Provider '{cleaning_provider_id}' 清洗内容失败，"
                "请检查清洗模型配置后重试。"
            ),
        ) from exc


def _extract_repaired_chunks(llm_output: str) -> list[str] | None:
    if re.fullmatch(r"<\s*discard_chunk\s*/\s*>", llm_output):
        return []

    tag_pattern = r"<\s*repaired_text\s*>(.*?)<\s*/\s*repaired_text\s*>"
    matches = re.findall(tag_pattern, llm_output, re.DOTALL)
    residual = re.sub(tag_pattern, "", llm_output, flags=re.DOTALL).strip()
    cleaned_chunks = [m.strip() for m in matches]
    reserved_tag_pattern = r"<\s*/?\s*(?:repaired_text|discard_chunk)(?=\s|/|>|$)"
    has_inner_reserved_tag = any(
        re.search(reserved_tag_pattern, m, flags=re.IGNORECASE) for m in matches
    )
    if matches and not residual and not has_inner_reserved_tag and all(cleaned_chunks):
        return cleaned_chunks
    return None


def _repair_format_error_reason(llm_output: str) -> str:
    if re.search(
        r"<\s*/?\s*discard_chunk(?=\s|/|>|$)",
        llm_output,
        flags=re.IGNORECASE,
    ):
        return "mixed <discard_chunk /> marker with other content"
    return "missing, mismatched, nested, or blank <repaired_text> tags"
