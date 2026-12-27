import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakValueDictionary

import aiofiles

from astrbot import logger
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.provider.manager import ProviderManager
from astrbot.core.provider.provider import (
    EmbeddingProvider,
    RerankProvider,
)
from astrbot.core.provider.provider import (
    Provider as LLMProvider,
)

from ._kb_helper_cleaning import (
    RateLimiter as _CleaningRateLimiter,
)
from ._kb_helper_cleaning import (
    chunk_content_without_cleaning,
    clean_and_rechunk_content,
    compact_chunks,
    get_cleaning_provider,
    repair_chunks_with_provider,
)
from ._kb_helper_url_import import (
    build_url_document_name,
    canonical_url,
    extract_url_content,
    get_tavily_keys,
    hash_extracted_text,
    url_identity_key,
)
from .chunking.base import BaseChunker
from .chunking.markdown import MarkdownChunker
from .kb_db_sqlite import (
    KBSQLiteDatabase,
    file_identity_key,
    import_identity_key,
    posix_identity_input,
)
from .models import KBDocument, KBMedia, KnowledgeBase
from .parsers.ocr import OCREngineUnavailable
from .parsers.util import IMAGE_EXTENSIONS, select_parser

if TYPE_CHECKING:
    from astrbot.core.db.vec_db.base import VectorStore

KB_SOURCE_MAX_BYTES = 128 * 1024 * 1024
KB_URL_RESPONSE_MAX_BYTES = KB_SOURCE_MAX_BYTES + 8 * 1024 * 1024
IngestStatus = Literal["created", "replaced", "unchanged"]


@dataclass(frozen=True)
class DocumentIngestResult:
    """Result of creating, replacing, or skipping a knowledge-base document."""

    document: KBDocument
    ingest_status: IngestStatus


class RateLimiter:
    """一个简单的速率限制器"""

    def __init__(self, max_rpm: int) -> None:
        self._inner = _CleaningRateLimiter(max_rpm)

    async def __aenter__(self):
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return await self._inner.__aexit__(exc_type, exc_val, exc_tb)


def _compact_chunks(chunks: list[str]) -> list[str]:
    return compact_chunks(chunks)


class KBHelper:
    vec_db: VectorStore
    kb: KnowledgeBase
    init_error: str | None

    def __init__(
        self,
        kb_db: KBSQLiteDatabase,
        kb: KnowledgeBase,
        provider_manager: ProviderManager,
        kb_root_dir: str,
        chunker: BaseChunker,
        extraction_config: dict | None = None,
        vector_store: str = "faiss",
    ) -> None:
        self.kb_db = kb_db
        self.kb = kb
        self.prov_mgr = provider_manager
        self.kb_root_dir = kb_root_dir
        self.chunker = chunker
        self.extraction_config = extraction_config or {}
        self.vector_store = vector_store
        self.init_error = None
        self._vec_db_lock = asyncio.Lock()

        self.kb_dir = Path(self.kb_root_dir) / self.kb.kb_id
        self.kb_medias_dir = Path(self.kb_dir) / "medias" / self.kb.kb_id
        self.kb_files_dir = Path(self.kb_dir) / "files" / self.kb.kb_id

        self.kb_medias_dir.mkdir(parents=True, exist_ok=True)
        self.kb_files_dir.mkdir(parents=True, exist_ok=True)
        self.sparse_retriever = None
        self._identity_locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._identity_locks_mutex = asyncio.Lock()

    def _invalidate_bm25_cache(self) -> None:
        retriever = self.sparse_retriever
        if retriever is not None:
            retriever.invalidate(self.kb.kb_id)

    async def initialize(self) -> None:
        await self._ensure_vec_db()
        try:
            await self._recover_interrupted_replace()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Failed to recover interrupted document replace for %s: %s",
                self.kb.kb_id,
                exc,
            )

    async def get_ep(self) -> EmbeddingProvider:
        if not self.kb.embedding_provider_id:
            raise ValueError(f"知识库 {self.kb.kb_name} 未配置 Embedding Provider")
        ep: EmbeddingProvider = await self.prov_mgr.get_provider_by_id(
            self.kb.embedding_provider_id,
        )  # type: ignore
        if not ep:
            raise ValueError(
                f"无法找到 ID 为 {self.kb.embedding_provider_id} 的 Embedding Provider",
            )
        return ep

    async def get_rp(self) -> RerankProvider | None:
        if not self.kb.rerank_provider_id:
            return None
        rp: RerankProvider | None = await self.prov_mgr.get_provider_by_id(
            self.kb.rerank_provider_id,
        )  # type: ignore
        if not rp:
            logger.warning(
                f"知识库 {self.kb.kb_name}({self.kb.kb_id}) 的 Rerank Provider({self.kb.rerank_provider_id}) 不可用，将跳过重排序。",
            )
            return None
        return rp

    async def _ensure_vec_db(self) -> VectorStore:
        from astrbot.core.db.vec_db import (
            create_vector_store,
            normalize_vector_store,
            vector_index_filename,
        )
        from astrbot.core.db.vec_db.base import VectorStore

        async with self._vec_db_lock:
            if not self.kb.embedding_provider_id:
                raise ValueError(f"知识库 {self.kb.kb_name} 未配置 Embedding Provider")

            ep = await self.get_ep()
            rp: RerankProvider | None = None
            try:
                rp = await self.get_rp()
            except Exception as e:
                logger.warning(
                    f"Failed to initialize reranking for knowledge base "
                    f"{self.kb.kb_id}: {type(e).__name__}",
                )

            current = getattr(self, "vec_db", None)
            if current is not None:
                if not isinstance(current, VectorStore):
                    raise TypeError(
                        "knowledge base vector store does not satisfy VectorStore"
                    )
                if current.embedding_provider is ep and current.rerank_provider is rp:
                    self.init_error = None
                    return current

            vector_store = getattr(self, "vector_store", "faiss")
            if (
                normalize_vector_store(vector_store) == "faiss"
                and importlib.util.find_spec("faiss") is None
            ):
                if (self.kb_dir / "index.faiss").is_file() and not (
                    self.kb_dir / "index.npz"
                ).is_file():
                    logger.warning(
                        "FAISS is not installed; the existing FAISS index for knowledge "
                        "base %s cannot be read. Using a new exact NumPy index instead; "
                        "re-index the documents to restore vector search.",
                        self.kb.kb_name,
                    )
                else:
                    logger.warning(
                        "FAISS is not installed; using the exact NumPy vector backend for "
                        "knowledge base %s.",
                        self.kb.kb_name,
                    )
                vector_store = "exact"
            vec_db = create_vector_store(
                vector_store,
                doc_store_path=str(self.kb_dir / "doc.db"),
                index_store_path=str(self.kb_dir / vector_index_filename(vector_store)),
                embedding_provider=ep,
                rerank_provider=rp,
            )
            try:
                await vec_db.initialize()
            except BaseException:
                await vec_db.close()
                raise
            self.vec_db = vec_db
            # Clear stale init_error once initialization succeeds.
            self.init_error = None
            if current is not None:
                await asyncio.shield(current.close())
            return vec_db

    async def delete_vec_db(self) -> None:
        """删除知识库的向量数据库和所有相关文件"""
        await self.terminate()
        if self.kb_dir.exists():
            shutil.rmtree(self.kb_dir)

    async def stage_vec_db_deletion(self) -> Path | None:
        """Detach the KB directory so metadata deletion can roll back.

        Returns:
            The hidden tombstone path, or ``None`` when no directory existed.
        """
        await self.terminate()
        if not self.kb_dir.exists():
            return None
        tombstone = self.kb_dir.with_name(
            f".{self.kb_dir.name}.deleting-{uuid.uuid4().hex}"
        )
        self.kb_dir.rename(tombstone)
        return tombstone

    @staticmethod
    def restore_staged_vec_db(tombstone: Path | None, kb_dir: Path) -> None:
        """Restore a tombstoned KB directory after metadata deletion failed."""
        if tombstone is not None and tombstone.exists() and not kb_dir.exists():
            tombstone.rename(kb_dir)

    @staticmethod
    def finalize_staged_vec_db(tombstone: Path | None) -> None:
        """Best-effort removal of a tombstoned KB directory."""
        if tombstone is None or not tombstone.exists():
            return
        try:
            shutil.rmtree(tombstone)
        except OSError as exc:
            logger.warning(
                "Failed to remove deleted knowledge base files %s: %s",
                tombstone,
                exc,
            )

    async def terminate(self) -> None:
        async with self._vec_db_lock:
            if hasattr(self, "vec_db") and self.vec_db:
                await self.vec_db.close()
                # Drop the closed store so a later _ensure_vec_db() re-opens the
                # directory instead of returning the unusable instance.
                del self.vec_db

    async def _report_upload_progress(
        self,
        progress_callback,
        stage: str,
        current: int,
        total: int,
    ) -> None:
        if progress_callback:
            await progress_callback(stage, current, total)

    async def _prepare_document_chunks(
        self,
        *,
        doc_id: str,
        file_name: str,
        file_content: bytes | None,
        file_type: str,
        media_paths: list[Path],
        chunk_size: int,
        chunk_overlap: int,
        progress_callback,
        pre_chunked_text: list[str] | None,
    ) -> tuple[list[str], list[KBMedia], int]:
        if pre_chunked_text is not None:
            chunks_text = _compact_chunks(pre_chunked_text)
            file_size = sum(len(chunk) for chunk in chunks_text)
            logger.info(f"使用预分块文本进行上传，共 {len(chunks_text)} 个块。")
            return chunks_text, [], file_size

        if file_content is None:
            raise ValueError("当未提供 pre_chunked_text 时，file_content 不能为空。")

        file_size = len(file_content)
        parse_result = await self._parse_document_content(
            file_name=file_name,
            file_content=file_content,
            file_type=file_type,
            progress_callback=progress_callback,
        )
        saved_media = await self._save_media_items(
            doc_id=doc_id,
            media_items=parse_result.media,
            media_paths=media_paths,
        )
        chunks_text = await self._chunk_document_content(
            file_name=file_name,
            text_content=parse_result.text,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            progress_callback=progress_callback,
        )
        return chunks_text, saved_media, file_size

    async def _parse_document_content(
        self,
        *,
        file_name: str,
        file_content: bytes,
        file_type: str,
        progress_callback,
    ):
        await self._report_upload_progress(progress_callback, "parsing", 0, 100)
        try:
            parser = await select_parser(
                f".{file_type}",
                extraction_config=self.extraction_config,
            )
            parse_result = await parser.parse(file_content, file_name)
        except KnowledgeBaseUploadError:
            raise
        except OCREngineUnavailable as exc:
            raise KnowledgeBaseUploadError(
                stage="parsing",
                user_message=(
                    "文档解析失败：已启用 OCR，但未安装或无法运行 OCR 引擎。"
                    "请安装 pytesseract 与 Tesseract，或关闭 OCR 后重试。"
                ),
                details={"file_name": file_name},
            ) from exc
        except Exception as exc:
            raise KnowledgeBaseUploadError(
                stage="parsing",
                user_message=(
                    "文档解析失败：无法读取或解析上传文件。"
                    "请确认文件格式受支持且文件内容未损坏。"
                ),
                details={"file_name": file_name},
            ) from exc

        text_content = parse_result.text
        # Image uploads are already OCR'd by their parser; only fall back for
        # documents whose embedded images were not text-extracted.
        image_extension = f".{file_type}" in IMAGE_EXTENSIONS
        tika_configured = bool(
            str(self.extraction_config.get("tika_url") or "").strip()
        )
        if (
            (not text_content or not text_content.strip())
            and self.extraction_config.get("ocr_enable")
            and not (image_extension and not tika_configured)
        ):
            try:
                parse_result = await self._ocr_fallback(parse_result)
            except OCREngineUnavailable as exc:
                raise KnowledgeBaseUploadError(
                    stage="parsing",
                    user_message=(
                        "文档解析失败：已启用 OCR，但未安装或无法运行 OCR 引擎。"
                        "请安装 pytesseract 与 Tesseract，或关闭 OCR 后重试。"
                    ),
                    details={"file_name": file_name},
                ) from exc
            text_content = parse_result.text

        if not text_content or not text_content.strip():
            raise KnowledgeBaseUploadError(
                stage="parsing",
                user_message=(
                    "文档解析失败：未能从文件中提取可索引文本。"
                    "该文件可能是扫描件、纯图片 PDF，或格式暂不受支持。"
                ),
                details={"file_name": file_name},
            )

        await self._report_upload_progress(progress_callback, "parsing", 100, 100)
        return parse_result

    async def _ocr_fallback(self, parse_result):
        """OCR embedded images when text extraction produced nothing."""
        from astrbot.core.knowledge_base.parsers.base import ParseResult
        from astrbot.core.knowledge_base.parsers.ocr import ocr_image_bytes

        languages = str(self.extraction_config.get("ocr_languages") or "eng")
        texts: list[str] = []
        for item in parse_result.media:
            if item.media_type != "image":
                continue
            text = await ocr_image_bytes(item.content, languages)
            if text and text.strip():
                texts.append(text)
        if texts:
            return ParseResult(text="\n\n".join(texts), media=parse_result.media)
        return parse_result

    async def _save_media_items(
        self,
        *,
        doc_id: str,
        media_items: list[Any],
        media_paths: list[Path],
    ) -> list[KBMedia]:
        saved_media: list[KBMedia] = []
        for media_item in media_items:
            media = await self._save_media(
                doc_id=doc_id,
                media_type=media_item.media_type,
                file_name=media_item.file_name,
                content=media_item.content,
                mime_type=media_item.mime_type,
            )
            saved_media.append(media)
            media_paths.append(Path(media.file_path))
        return saved_media

    async def _chunk_document_content(
        self,
        *,
        file_name: str,
        text_content: str,
        chunk_size: int,
        chunk_overlap: int,
        progress_callback,
    ) -> list[str]:
        await self._report_upload_progress(progress_callback, "chunking", 0, 100)
        try:
            effective_chunker = self._select_chunker_for_file(
                file_name=file_name,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
            chunks_text = await effective_chunker.chunk(
                text_content,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        except KnowledgeBaseUploadError:
            raise
        except Exception as exc:
            raise KnowledgeBaseUploadError(
                stage="chunking",
                user_message=(
                    "分块失败：文档内容在切分文本块时发生错误。"
                    "请稍后重试，或调整分块参数后再次上传。"
                ),
                details={"file_name": file_name},
            ) from exc

        return _compact_chunks(chunks_text)

    def _select_chunker_for_file(
        self,
        *,
        file_name: str,
        chunk_size: int,
        chunk_overlap: int,
    ) -> BaseChunker:
        file_ext = Path(file_name).suffix.lower() if file_name else ""
        if file_ext not in (".md", ".markdown", ".mkd", ".mdx"):
            return self.chunker

        logger.info(
            f"检测到 Markdown 文件 '{file_name}'，使用 MarkdownChunker 进行结构化分块"
        )
        return MarkdownChunker(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    def _validate_chunks_text(
        self,
        *,
        chunks_text: list[str],
        file_name: str,
        pre_chunked_text: list[str] | None,
    ) -> None:
        if chunks_text and any(chunk.strip() for chunk in chunks_text):
            return
        if pre_chunked_text is not None:
            raise KnowledgeBaseUploadError(
                stage="validation",
                user_message=("预分块文本为空，未提供任何可索引文本块。"),
                details={"file_name": file_name},
            )
        raise KnowledgeBaseUploadError(
            stage="chunking",
            user_message=("分块失败：文档内容为空，未生成任何可索引文本块。"),
            details={"file_name": file_name},
        )

    def _build_embedding_payload(
        self,
        *,
        doc_id: str,
        chunks_text: list[str],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        contents: list[str] = []
        metadatas: list[dict[str, Any]] = []
        for idx, chunk_text in enumerate(chunks_text):
            contents.append(chunk_text)
            metadatas.append(
                {
                    "kb_id": self.kb.kb_id,
                    "kb_doc_id": doc_id,
                    "chunk_index": idx,
                },
            )
        return contents, metadatas

    async def _insert_document_embeddings(
        self,
        *,
        file_name: str,
        contents: list[str],
        metadatas: list[dict[str, Any]],
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        progress_callback,
    ) -> None:
        async def embedding_progress_callback(current, total) -> None:
            await self._report_upload_progress(
                progress_callback, "embedding", current, total
            )

        try:
            await self.vec_db.insert_batch(
                contents=contents,
                metadatas=metadatas,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=embedding_progress_callback,
            )
            self._invalidate_bm25_cache()
        except KnowledgeBaseUploadError:
            raise
        except Exception as exc:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=("存储失败：文本块已生成，但写入知识库索引时出错。"),
                details={"file_name": file_name},
            ) from exc

    async def _save_document_metadata(
        self,
        *,
        doc_id: str,
        file_name: str,
        file_type: str,
        file_size: int,
        chunks_text: list[str],
        saved_media: list[KBMedia],
        identity_key: str,
        content_hash: str,
        source_kind: str,
        source_url: str | None,
    ) -> KBDocument:
        doc = KBDocument(
            doc_id=doc_id,
            kb_id=self.kb.kb_id,
            doc_name=file_name,
            file_type=file_type,
            file_size=file_size,
            file_path=doc_id,
            chunk_count=len(chunks_text),
            media_count=len(saved_media),
            identity_key=identity_key,
            content_hash=content_hash,
            source_kind=source_kind,
            source_url=source_url,
        )
        try:
            async with self.kb_db.get_db() as session:
                async with session.begin():
                    session.add(doc)
                    for media in saved_media:
                        session.add(media)
                    await session.commit()
        except KnowledgeBaseUploadError:
            raise
        except Exception as exc:
            raise KnowledgeBaseUploadError(
                stage="metadata",
                user_message=(
                    "元数据保存失败：文本块已写入知识库，但文档记录保存失败。"
                ),
                details={"file_name": file_name, "doc_id": doc_id},
            ) from exc
        return doc

    async def _refresh_uploaded_document_state(
        self,
        *,
        doc_id: str,
        file_name: str,
    ) -> None:
        vec_db: VectorStore = self.vec_db
        try:
            await self.kb_db.update_kb_stats(kb_id=self.kb.kb_id, vec_db=vec_db)
            await self.refresh_kb()
            await self.refresh_document(doc_id)
        except KnowledgeBaseUploadError:
            raise
        except Exception as exc:
            raise KnowledgeBaseUploadError(
                stage="metadata",
                user_message=("元数据更新失败：文档已上传，但知识库统计信息刷新失败。"),
                details={"file_name": file_name, "doc_id": doc_id},
            ) from exc

    async def _cleanup_failed_upload(
        self,
        *,
        doc_id: str,
        media_paths: list[Path],
    ) -> None:
        """Best-effort cleanup after an upload fails before metadata commits."""
        from sqlalchemy import delete
        from sqlmodel import col

        try:
            await self.vec_db.delete_documents(metadata_filters={"kb_doc_id": doc_id})
            self._invalidate_bm25_cache()
        except Exception as exc:
            logger.warning(
                "Failed to roll back chunks and vectors for document %s: %s",
                doc_id,
                exc,
            )

        try:
            async with self.kb_db.get_db() as session, session.begin():
                await session.execute(
                    delete(KBMedia).where(col(KBMedia.doc_id) == doc_id),
                )
                await session.execute(
                    delete(KBDocument).where(col(KBDocument.doc_id) == doc_id),
                )
        except Exception as exc:
            logger.warning(
                "Failed to roll back metadata for document %s: %s",
                doc_id,
                exc,
            )

        for media_path in media_paths:
            try:
                if media_path.exists():
                    media_path.unlink()
            except Exception as media_error:
                logger.warning(
                    "Failed to remove media file %s: %s", media_path, media_error
                )

        try:
            media_dir = self.kb_medias_dir / doc_id
            if media_dir.is_dir():
                shutil.rmtree(media_dir)
        except Exception as exc:
            logger.warning(
                "Failed to remove media directory for document %s: %s",
                doc_id,
                exc,
            )

        self._unlink_doc_blobs(doc_id)

    async def upload_document(
        self,
        file_name: str,
        file_content: bytes | None,
        file_type: str,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
        batch_size: int = 32,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
        pre_chunked_text: list[str] | None = None,
        identity_key: str | None = None,
        source_kind: str | None = None,
        source_url: str | None = None,
        content_hash: str | None = None,
        source_bytes: bytes | None = None,
        force_replace: bool = False,
    ) -> DocumentIngestResult:
        """Upload or replace a document with compensating cleanup on failure.

        Args:
            progress_callback: Progress callback ``(stage, current, total)``.
            identity_key: Stable identity; computed from ``file_name`` when omitted.
            source_kind: ``file``, ``import``, or ``url``.
            source_url: Canonical URL for URL imports.
            content_hash: SHA-256 of the source; computed when omitted.
            source_bytes: Original bytes to persist; derived when omitted.
        """
        await self._ensure_vec_db()
        kind = self._infer_source_kind(source_kind, file_type, pre_chunked_text)
        key = identity_key or self._identity_key_for(kind, file_name)
        blob_bytes = self._source_blob_bytes(
            source_bytes=source_bytes,
            file_content=file_content,
            pre_chunked_text=pre_chunked_text,
        )
        if len(blob_bytes) > KB_SOURCE_MAX_BYTES:
            raise KnowledgeBaseUploadError(
                stage="validation",
                user_message="Document exceeds the 128 MB size limit.",
            )
        digest = content_hash or self._hash_source(
            source_kind=kind,
            file_content=file_content,
            pre_chunked_text=pre_chunked_text,
            source_bytes=source_bytes if source_bytes is not None else blob_bytes,
        )
        lock = await self._lock_for_identity(key)
        async with lock:
            existing = await self.kb_db.get_document_by_identity(self.kb.kb_id, key)
            if (
                existing is not None
                and existing.content_hash == digest
                and not force_replace
            ):
                return DocumentIngestResult(
                    document=existing,
                    ingest_status="unchanged",
                )
            if existing is not None:
                return await self._replace_existing_document(
                    existing=existing,
                    file_name=file_name,
                    file_content=file_content,
                    file_type=file_type,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    batch_size=batch_size,
                    tasks_limit=tasks_limit,
                    max_retries=max_retries,
                    progress_callback=progress_callback,
                    pre_chunked_text=pre_chunked_text,
                    identity_key=key,
                    source_kind=kind,
                    source_url=source_url,
                    content_hash=digest,
                    blob_bytes=blob_bytes,
                )
            return await self._create_new_document(
                file_name=file_name,
                file_content=file_content,
                file_type=file_type,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=progress_callback,
                pre_chunked_text=pre_chunked_text,
                identity_key=key,
                source_kind=kind,
                source_url=source_url,
                content_hash=digest,
                blob_bytes=blob_bytes,
            )

    async def _lock_for_identity(self, identity_key: str) -> asyncio.Lock:
        async with self._identity_locks_mutex:
            lock = self._identity_locks.get(identity_key)
            if lock is None:
                lock = asyncio.Lock()
                self._identity_locks[identity_key] = lock
            return lock

    @staticmethod
    def _infer_source_kind(
        source_kind: str | None,
        file_type: str,
        pre_chunked_text: list[str] | None,
    ) -> str:
        if source_kind:
            return source_kind
        if file_type == "url":
            return "url"
        if pre_chunked_text is not None:
            return "import"
        return "file"

    @staticmethod
    def _identity_key_for(source_kind: str, file_name: str) -> str:
        posix = posix_identity_input(file_name) or "document"
        if source_kind == "import":
            return import_identity_key(posix)
        if source_kind == "url":
            raise ValueError("URL ingest requires identity_key")
        return file_identity_key(posix)

    @staticmethod
    def _source_blob_bytes(
        *,
        source_bytes: bytes | None,
        file_content: bytes | None,
        pre_chunked_text: list[str] | None,
    ) -> bytes:
        if source_bytes is not None:
            return source_bytes
        if file_content is not None:
            return file_content
        if pre_chunked_text is not None:
            return "\n".join(pre_chunked_text).encode("utf-8")
        return b""

    @staticmethod
    def hash_import_chunks(chunks: list[str]) -> str:
        payload = "".join(f"{len(chunk)}\n{chunk}" for chunk in chunks)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _hash_source(
        *,
        source_kind: str,
        file_content: bytes | None,
        pre_chunked_text: list[str] | None,
        source_bytes: bytes,
    ) -> str:
        if source_kind == "import" and pre_chunked_text is not None:
            return KBHelper.hash_import_chunks(pre_chunked_text)
        if file_content is not None and pre_chunked_text is None:
            return hashlib.sha256(file_content).hexdigest()
        return hashlib.sha256(source_bytes).hexdigest()

    def _resolve_doc_blob_path(self, relative_name: str) -> Path:
        relative = Path(relative_name)
        if relative.is_absolute() or any(part == ".." for part in relative.parts):
            raise ValueError("invalid document source path")
        path = (self.kb_files_dir / relative).resolve()
        if not path.is_relative_to(self.kb_files_dir.resolve()):
            raise ValueError("invalid document source path")
        return path

    def _doc_blob_path(self, doc_id: str, suffix: str = "") -> Path:
        return self._resolve_doc_blob_path(f"{doc_id}{suffix}")

    def _unlink_doc_blobs(self, doc_id: str) -> None:
        self.kb_db.unlink_document_source_blobs(self.kb_files_dir, doc_id)

    async def _write_blob(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        async with aiofiles.open(path, "wb") as handle:
            await handle.write(data)

    def _replacement_marker_path(self, doc_id: str) -> Path:
        return self._doc_blob_path(doc_id, ".replacing")

    async def _write_replacement_marker(
        self,
        doc_id: str,
        metadata: dict[str, Any],
        *,
        phase: str = "swapped",
    ) -> None:
        """Atomically persist the incoming generation and its swap phase."""
        path = self._replacement_marker_path(doc_id)
        temporary = path.with_name(f"{path.name}.tmp")
        payload = dict(metadata)
        payload["phase"] = phase
        try:
            await self._write_blob(
                temporary,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            await asyncio.to_thread(os.replace, temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _read_replacement_marker(self, doc_id: str) -> dict[str, Any] | None:
        path = self._replacement_marker_path(doc_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            logger.warning(
                "Unreadable replacement marker for document %s; ignoring it",
                doc_id,
                exc_info=True,
            )
            return None
        return data if isinstance(data, dict) else None

    def _clear_replacement_marker(self, doc_id: str) -> None:
        self._replacement_marker_path(doc_id).unlink(missing_ok=True)

    @staticmethod
    def _replacement_metadata_from_marker(
        marker: dict[str, Any],
        doc: KBDocument,
        live_blob: Path,
    ) -> dict[str, Any]:
        """Rebuild roll-forward metadata from a marker and the live record."""
        file_size = marker.get("file_size")
        if not isinstance(file_size, int) or file_size < 0:
            file_size = live_blob.stat().st_size
        return {
            "file_name": marker.get("file_name") or doc.doc_name,
            "file_type": marker.get("file_type") or doc.file_type,
            "file_size": file_size,
            "chunk_count": 0,
            "media_count": 0,
            "identity_key": marker.get("identity_key") or doc.identity_key,
            "content_hash": marker.get("content_hash") or doc.content_hash,
            "source_kind": marker.get("source_kind") or doc.source_kind,
            "source_url": marker.get("source_url", doc.source_url),
        }

    @staticmethod
    def _hash_blob(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    async def _ingest_chunks_for_doc_id(
        self,
        *,
        doc_id: str,
        file_name: str,
        file_content: bytes | None,
        file_type: str,
        media_paths: list[Path],
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        progress_callback,
        pre_chunked_text: list[str] | None,
    ) -> tuple[list[str], list[KBMedia], int]:
        chunks_text, saved_media, file_size = await self._prepare_document_chunks(
            doc_id=doc_id,
            file_name=file_name,
            file_content=file_content,
            file_type=file_type,
            media_paths=media_paths,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            progress_callback=progress_callback,
            pre_chunked_text=pre_chunked_text,
        )
        self._validate_chunks_text(
            chunks_text=chunks_text,
            file_name=file_name,
            pre_chunked_text=pre_chunked_text,
        )
        contents, metadatas = self._build_embedding_payload(
            doc_id=doc_id,
            chunks_text=chunks_text,
        )
        await self._report_upload_progress(progress_callback, "chunking", 100, 100)
        await self._insert_document_embeddings(
            file_name=file_name,
            contents=contents,
            metadatas=metadatas,
            batch_size=batch_size,
            tasks_limit=tasks_limit,
            max_retries=max_retries,
            progress_callback=progress_callback,
        )
        return chunks_text, saved_media, file_size

    async def _create_new_document(
        self,
        *,
        file_name: str,
        file_content: bytes | None,
        file_type: str,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        progress_callback,
        pre_chunked_text: list[str] | None,
        identity_key: str,
        source_kind: str,
        source_url: str | None,
        content_hash: str,
        blob_bytes: bytes,
    ) -> DocumentIngestResult:
        doc_id = str(uuid.uuid4())
        media_paths: list[Path] = []
        metadata_committed = False
        try:
            chunks_text, saved_media, _file_size = await self._ingest_chunks_for_doc_id(
                doc_id=doc_id,
                file_name=file_name,
                file_content=file_content,
                file_type=file_type,
                media_paths=media_paths,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=progress_callback,
                pre_chunked_text=pre_chunked_text,
            )
            await self._write_blob(self._doc_blob_path(doc_id), blob_bytes)
            doc = await self._save_document_metadata(
                doc_id=doc_id,
                file_name=file_name,
                file_type=file_type,
                file_size=len(blob_bytes),
                chunks_text=chunks_text,
                saved_media=saved_media,
                identity_key=identity_key,
                content_hash=content_hash,
                source_kind=source_kind,
                source_url=source_url,
            )
            metadata_committed = True
            await self._refresh_uploaded_document_state(
                doc_id=doc_id,
                file_name=file_name,
            )
            return DocumentIngestResult(document=doc, ingest_status="created")
        except Exception as exc:
            if isinstance(exc, KnowledgeBaseUploadError):
                logger.warning(
                    "Document upload failed: %s",
                    exc,
                    extra={"details": exc.details},
                )
            else:
                logger.error("Document upload failed", exc_info=True)
            if not metadata_committed:
                await self._cleanup_failed_upload(
                    doc_id=doc_id,
                    media_paths=media_paths,
                )
            raise

    async def _replace_existing_document(
        self,
        *,
        existing: KBDocument,
        file_name: str,
        file_content: bytes | None,
        file_type: str,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        progress_callback,
        pre_chunked_text: list[str] | None,
        identity_key: str,
        source_kind: str,
        source_url: str | None,
        content_hash: str,
        blob_bytes: bytes,
    ) -> DocumentIngestResult:
        live_doc_id = existing.doc_id
        staging_id = str(uuid.uuid4())
        live_blob = self._doc_blob_path(live_doc_id)
        staging_blob = self._doc_blob_path(live_doc_id, ".staging")
        bak_blob = self._doc_blob_path(live_doc_id, ".bak")
        if live_blob.exists() and staging_blob.exists():
            staging_blob.unlink()

        media_paths: list[Path] = []
        chunks_text: list[str] = []
        saved_media: list[KBMedia] = []
        swapped_blob = False
        retired_live = False
        relabeled = False
        finalized = False
        replacement_metadata: dict[str, Any] = {
            "file_name": file_name,
            "file_type": file_type,
            "file_size": len(blob_bytes),
            "chunk_count": 0,
            "media_count": 0,
            "identity_key": identity_key,
            "content_hash": content_hash,
            "source_kind": source_kind,
            "source_url": source_url,
            "blob_sha256": hashlib.sha256(blob_bytes).hexdigest(),
        }
        try:
            await self._write_blob(staging_blob, blob_bytes)
            chunks_text, saved_media, _file_size = await self._ingest_chunks_for_doc_id(
                doc_id=staging_id,
                file_name=file_name,
                file_content=file_content,
                file_type=file_type,
                media_paths=media_paths,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=progress_callback,
                pre_chunked_text=pre_chunked_text,
            )
            replacement_metadata["chunk_count"] = len(chunks_text)
            replacement_metadata["media_count"] = len(saved_media)
            # Persist the replacement intent before the first rename. A crash
            # during the two renames must be recoverable from the marker plus
            # the actual blob layout.
            await self._write_replacement_marker(
                live_doc_id,
                replacement_metadata,
                phase="prepared",
            )
            swapped_blob = self._swap_live_blob(live_blob, staging_blob, bak_blob)
            await self._write_replacement_marker(
                live_doc_id,
                replacement_metadata,
                phase="swapped",
            )
            # Mark the generation retired before the call: a partially
            # completed delete must still take the rollback path.
            retired_live = True
            await self._retire_live_chunks(live_doc_id)
            await self._relabel_staging_generation(
                staging_id=staging_id,
                live_doc_id=live_doc_id,
                saved_media=saved_media,
            )
            relabeled = True
            await self._commit_replaced_media(saved_media)
            doc = await self._update_live_document_metadata(
                live_doc_id=live_doc_id,
                file_name=file_name,
                file_type=file_type,
                file_size=len(blob_bytes),
                chunk_count=len(chunks_text),
                media_count=len(saved_media),
                identity_key=identity_key,
                content_hash=content_hash,
                source_kind=source_kind,
                source_url=source_url,
            )
            finalized = True
            # Metadata is committed, so the marker is no longer needed even if
            # cleanup below or the process fails.
            self._clear_replacement_marker(live_doc_id)
            bak_blob.unlink(missing_ok=True)
            await self._refresh_uploaded_document_state(
                doc_id=live_doc_id,
                file_name=file_name,
            )
            return DocumentIngestResult(document=doc, ingest_status="replaced")
        except Exception as exc:
            if isinstance(exc, KnowledgeBaseUploadError):
                logger.warning(
                    "Document replace failed: %s",
                    exc,
                    extra={"details": exc.details},
                )
            else:
                logger.error("Document replace failed", exc_info=True)
            await self._recover_failed_replace(
                live_doc_id=live_doc_id,
                staging_id=staging_id,
                media_paths=media_paths,
                swapped_blob=swapped_blob,
                retired_live=retired_live,
                relabeled=relabeled,
                finalized=finalized,
                saved_media=saved_media,
                replacement_metadata=replacement_metadata,
                live_blob=live_blob,
                staging_blob=staging_blob,
                bak_blob=bak_blob,
            )
            self._clear_replacement_marker(live_doc_id)
            raise

    def _swap_live_blob(
        self,
        live_blob: Path,
        staging_blob: Path,
        bak_blob: Path,
    ) -> bool:
        if live_blob.exists():
            live_blob.replace(bak_blob)
        staging_blob.replace(live_blob)
        return True

    async def _retire_live_chunks(self, doc_id: str) -> None:
        from sqlalchemy import delete
        from sqlmodel import col

        await self.vec_db.delete_documents(metadata_filters={"kb_doc_id": doc_id})
        self._invalidate_bm25_cache()
        async with self.kb_db.get_db() as session, session.begin():
            await session.execute(delete(KBMedia).where(col(KBMedia.doc_id) == doc_id))
        media_dir = self.kb_medias_dir / doc_id
        if media_dir.is_dir():
            shutil.rmtree(media_dir)

    async def _relabel_staging_generation(
        self,
        *,
        staging_id: str,
        live_doc_id: str,
        saved_media: list[KBMedia],
    ) -> None:
        vec_db = await self._ensure_vec_db()
        await vec_db.relabel_kb_doc_id(staging_id, live_doc_id)
        staging_dir = self.kb_medias_dir / staging_id
        live_dir = self.kb_medias_dir / live_doc_id
        if staging_dir.exists():
            if live_dir.exists():
                shutil.rmtree(live_dir)
            staging_dir.rename(live_dir)
        for media in saved_media:
            media.doc_id = live_doc_id
            media.file_path = str(live_dir / Path(media.file_path).name)

    async def _update_live_document_metadata(
        self,
        *,
        live_doc_id: str,
        file_name: str,
        file_type: str,
        file_size: int,
        chunk_count: int,
        media_count: int,
        identity_key: str,
        content_hash: str,
        source_kind: str,
        source_url: str | None,
    ) -> KBDocument:
        from sqlalchemy import update
        from sqlmodel import col

        async with self.kb_db.get_db() as session, session.begin():
            await session.execute(
                update(KBDocument)
                .where(col(KBDocument.doc_id) == live_doc_id)
                .values(
                    doc_name=file_name,
                    file_type=file_type,
                    file_size=file_size,
                    file_path=live_doc_id,
                    chunk_count=chunk_count,
                    media_count=media_count,
                    identity_key=identity_key,
                    content_hash=content_hash,
                    source_kind=source_kind,
                    source_url=source_url,
                    updated_at=datetime.now(UTC),
                ),
            )
        doc = await self.kb_db.get_document_by_id(live_doc_id)
        if doc is None:
            raise KnowledgeBaseUploadError(
                stage="metadata",
                user_message="元数据保存失败：文本块已写入知识库，但文档记录保存失败。",
                details={"file_name": file_name, "doc_id": live_doc_id},
            )
        return doc

    async def _commit_replaced_media(self, saved_media: list[KBMedia]) -> None:
        if not saved_media:
            return
        async with self.kb_db.get_db() as session, session.begin():
            for media in saved_media:
                session.add(media)

    async def _recover_failed_replace(
        self,
        *,
        live_doc_id: str,
        staging_id: str,
        media_paths: list[Path],
        swapped_blob: bool,
        retired_live: bool,
        relabeled: bool,
        finalized: bool,
        saved_media: list[KBMedia],
        replacement_metadata: dict[str, Any],
        live_blob: Path,
        staging_blob: Path,
        bak_blob: Path,
    ) -> None:
        if not retired_live:
            await self._cleanup_failed_upload(
                doc_id=staging_id,
                media_paths=media_paths,
            )
            if bak_blob.exists() and (swapped_blob or not live_blob.exists()):
                live_blob.unlink(missing_ok=True)
                bak_blob.replace(live_blob)
            staging_blob.unlink(missing_ok=True)
            return

        if relabeled and not finalized:
            await self._rollback_relabeled_replace(
                live_doc_id=live_doc_id,
                live_blob=live_blob,
                staging_blob=staging_blob,
                bak_blob=bak_blob,
                replacement_metadata=replacement_metadata,
            )
            return

        if not relabeled:
            restored = await self._try_relabel_staging(staging_id, live_doc_id)
            if restored:
                await self._rollback_relabeled_replace(
                    live_doc_id=live_doc_id,
                    live_blob=live_blob,
                    staging_blob=staging_blob,
                    bak_blob=bak_blob,
                    replacement_metadata=replacement_metadata,
                )
                return
            await self._cleanup_failed_upload(
                doc_id=staging_id,
                media_paths=media_paths,
            )
            if bak_blob.exists():
                await self._retire_live_chunks(live_doc_id)
                restored = await self._reembed_from_stored_blob(live_doc_id, bak_blob)
                if restored is None:
                    logger.warning(
                        "Failed to reindex the previous source for document %s; "
                        "keeping it for startup recovery",
                        live_doc_id,
                    )
                    await asyncio.to_thread(shutil.copy2, bak_blob, live_blob)
                    staging_blob.unlink(missing_ok=True)
                    return
                live_blob.unlink(missing_ok=True)
                bak_blob.replace(live_blob)
            else:
                await self._roll_forward_replacement(
                    live_doc_id=live_doc_id,
                    live_blob=live_blob,
                    replacement_metadata=replacement_metadata,
                )
        staging_blob.unlink(missing_ok=True)

    async def _rollback_relabeled_replace(
        self,
        *,
        live_doc_id: str,
        live_blob: Path,
        staging_blob: Path,
        bak_blob: Path,
        replacement_metadata: dict[str, Any],
    ) -> None:
        """Remove a half-committed replacement and restore a consistent generation."""
        if not bak_blob.exists():
            # The previous generation had no stored source. Rolling back would
            # re-embed the incoming body under stale metadata, so finish the
            # incoming generation instead.
            await self._roll_forward_replacement(
                live_doc_id=live_doc_id,
                live_blob=live_blob,
                replacement_metadata=replacement_metadata,
            )
            staging_blob.unlink(missing_ok=True)
            return
        await self._retire_live_chunks(live_doc_id)
        restored = await self._reembed_from_stored_blob(live_doc_id, bak_blob)
        if restored is None:
            logger.warning(
                "Failed to reindex the previous source for document %s; "
                "keeping it for startup recovery",
                live_doc_id,
            )
            await asyncio.to_thread(shutil.copy2, bak_blob, live_blob)
            staging_blob.unlink(missing_ok=True)
            return
        live_blob.unlink(missing_ok=True)
        bak_blob.replace(live_blob)
        staging_blob.unlink(missing_ok=True)

    async def _roll_forward_replacement(
        self,
        *,
        live_doc_id: str,
        live_blob: Path,
        replacement_metadata: dict[str, Any],
    ) -> None:
        """Finalize the incoming generation when the previous source is gone."""
        await self._retire_live_chunks(live_doc_id)
        restored = await self._reembed_from_stored_blob(live_doc_id, live_blob)
        metadata = dict(replacement_metadata)
        metadata.pop("blob_sha256", None)
        metadata.pop("phase", None)
        if restored is not None:
            chunks_text, saved_media = restored
            metadata["chunk_count"] = len(chunks_text)
            metadata["media_count"] = len(saved_media)
        else:
            # The rebuild failed after the incoming chunks were retired, so no
            # indexed generation exists. Do not claim chunks that are absent;
            # startup recovery rebuilds this document from the stored blob.
            metadata["chunk_count"] = 0
            metadata["media_count"] = 0
        await self._update_live_document_metadata(
            live_doc_id=live_doc_id,
            **metadata,
        )

    async def _try_relabel_staging(self, staging_id: str, live_doc_id: str) -> bool:
        try:
            vec_db = await self._ensure_vec_db()
            staged_count = await vec_db.count_documents(
                metadata_filter={"kb_doc_id": staging_id}
            )
        except Exception:
            staged_count = 1
        if staged_count == 0:
            # A previous attempt already moved the vectors; re-running relabel
            # would be a no-op and hide an incomplete media/metadata commit.
            return False
        try:
            await self._relabel_staging_generation(
                staging_id=staging_id,
                live_doc_id=live_doc_id,
                saved_media=[],
            )
            return True
        except Exception as exc:
            logger.warning(
                "Failed to relabel staging document %s onto live document: %s",
                staging_id,
                exc,
            )
            return False

    def _effective_chunk_settings(self) -> tuple[int, int]:
        """Return configured chunk size and overlap, preserving an explicit zero."""
        chunk_size = self.kb.chunk_size if self.kb.chunk_size is not None else 512
        chunk_overlap = (
            self.kb.chunk_overlap if self.kb.chunk_overlap is not None else 50
        )
        return chunk_size, chunk_overlap

    async def _reembed_from_stored_blob(
        self, live_doc_id: str, blob_path: Path
    ) -> tuple[list[str], list[KBMedia]] | None:
        if not blob_path.is_file():
            logger.warning(
                "Cannot restore document %s; stored source is missing", live_doc_id
            )
            return None
        doc = await self.get_document(live_doc_id)
        file_name = doc.doc_name if doc is not None else "restored"
        file_type = doc.file_type if doc is not None else "txt"
        source_kind = doc.source_kind if doc is not None else "file"
        chunk_size, chunk_overlap = self._effective_chunk_settings()
        try:
            async with aiofiles.open(blob_path, "rb") as handle:
                blob_bytes = await handle.read()
            media_paths: list[Path] = []
            file_content: bytes | None = blob_bytes
            pre_chunked_text: list[str] | None = None
            if source_kind in {"url", "import"}:
                text = blob_bytes.decode("utf-8")
                pre_chunked_text = _compact_chunks(
                    await self.chunker.chunk(
                        text,
                        chunk_size=chunk_size,
                        chunk_overlap=chunk_overlap,
                    ),
                )
                file_content = None
            # Rebuilding replaces the indexed generation. Clear any stale rows
            # and media left by an interrupted retirement so the new generation
            # is the only one attached to the document.
            await self._retire_live_chunks(live_doc_id)
            chunks_text, saved_media, _file_size = await self._ingest_chunks_for_doc_id(
                doc_id=live_doc_id,
                file_name=file_name,
                file_content=file_content,
                file_type=file_type,
                media_paths=media_paths,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=32,
                tasks_limit=3,
                max_retries=3,
                progress_callback=None,
                pre_chunked_text=pre_chunked_text,
            )
            await self._commit_replaced_media(saved_media)
            from sqlalchemy import update
            from sqlmodel import col

            async with self.kb_db.get_db() as session, session.begin():
                await session.execute(
                    update(KBDocument)
                    .where(col(KBDocument.doc_id) == live_doc_id)
                    .values(
                        chunk_count=len(chunks_text),
                        media_count=len(saved_media),
                    )
                )
            return chunks_text, saved_media
        except Exception as exc:
            logger.warning(
                "Failed to restore document %s from stored source: %s",
                live_doc_id,
                exc,
            )
            try:
                await self._retire_live_chunks(live_doc_id)
            except Exception:
                logger.warning(
                    "Failed to discard the partial generation for %s",
                    live_doc_id,
                    exc_info=True,
                )
            return None

    async def _recover_interrupted_replace(self) -> None:
        """Drop orphan staging vectors and rebuild live docs that lost chunks."""
        vec_db = await self._ensure_vec_db()
        live_ids = await self.kb_db.list_document_ids_by_kb(self.kb.kb_id)
        stored_ids = await vec_db.list_kb_doc_ids()
        orphans = stored_ids - live_ids
        for orphan_id in orphans:
            await vec_db.delete_documents(metadata_filters={"kb_doc_id": orphan_id})
        if orphans:
            self._invalidate_bm25_cache()
        for doc_id in live_ids:
            chunk_count = await vec_db.count_documents(
                metadata_filter={"kb_doc_id": doc_id},
            )
            bak_blob = self._doc_blob_path(doc_id, ".bak")
            live_blob = self._doc_blob_path(doc_id)
            staging_blob = self._doc_blob_path(doc_id, ".staging")
            marker_path = self._replacement_marker_path(doc_id)
            marker = self._read_replacement_marker(doc_id)
            if marker is not None:
                try:
                    handled = await self._recover_interrupted_marker(
                        doc_id=doc_id,
                        marker=marker,
                        live_blob=live_blob,
                        bak_blob=bak_blob,
                        chunk_count=chunk_count,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Failed to recover interrupted replacement for document %s; "
                        "keeping the marker for the next start",
                        doc_id,
                        exc_info=True,
                    )
                    continue
                if handled:
                    staging_blob.unlink(missing_ok=True)
                    continue
            elif marker_path.exists():
                # The marker cannot be trusted, so do not let the live vector
                # count decide whether the backup may be discarded. Restore the
                # backup source and reindex it when one exists.
                logger.warning(
                    "Discarding an unreadable replacement marker for document %s",
                    doc_id,
                )
                marker_path.unlink(missing_ok=True)
                staging_blob.unlink(missing_ok=True)
                if bak_blob.is_file():
                    await self._retire_live_chunks(doc_id)
                    await self._reembed_from_stored_blob(doc_id, bak_blob)
                    live_blob.unlink(missing_ok=True)
                    bak_blob.replace(live_blob)
                elif chunk_count == 0 and live_blob.is_file():
                    await self._reembed_from_stored_blob(doc_id, live_blob)
                continue
            staging_blob.unlink(missing_ok=True)
            if chunk_count:
                if not live_blob.is_file() and bak_blob.is_file():
                    bak_blob.replace(live_blob)
                else:
                    bak_blob.unlink(missing_ok=True)
                continue
            restore_blob = live_blob if live_blob.is_file() else bak_blob
            if not restore_blob.is_file():
                continue
            await self._reembed_from_stored_blob(doc_id, restore_blob)
            if restore_blob.resolve() != live_blob.resolve() and restore_blob.is_file():
                restore_blob.replace(live_blob)
            bak_blob.unlink(missing_ok=True)

    async def _recover_interrupted_marker(
        self,
        *,
        doc_id: str,
        marker: dict[str, Any],
        live_blob: Path,
        bak_blob: Path,
        chunk_count: int,
    ) -> bool:
        """Finish or undo a replacement that stopped before metadata commit.

        Returns:
            True when the document is consistent and generic recovery must be
            skipped; False when the marker is unusable and should be ignored.
        """
        doc = await self.get_document(doc_id)
        incoming_hash = marker.get("content_hash")
        if doc is None or not isinstance(incoming_hash, str) or not incoming_hash:
            logger.warning(
                "Replacement marker for document %s is incomplete; ignoring it",
                doc_id,
            )
            self._clear_replacement_marker(doc_id)
            return False
        phase = marker.get("phase")
        staging_blob = self._doc_blob_path(doc_id, ".staging")
        if phase == "prepared" and staging_blob.is_file():
            # The staging blob still exists, so the live->bak rename may or may
            # not have happened but the incoming blob was never published.
            if not live_blob.is_file() and bak_blob.is_file():
                bak_blob.replace(live_blob)
            elif live_blob.is_file():
                bak_blob.unlink(missing_ok=True)
            self._clear_replacement_marker(doc_id)
            return True
        incoming_blob_hash = marker.get("blob_sha256")
        live_is_incoming = True
        if isinstance(incoming_blob_hash, str) and live_blob.is_file():
            try:
                live_is_incoming = (
                    await asyncio.to_thread(self._hash_blob, live_blob)
                    == incoming_blob_hash
                )
            except OSError:
                live_is_incoming = False
        if doc.content_hash == incoming_hash:
            # Metadata was already committed, so the incoming generation is the
            # authoritative one even if cleanup did not finish.
            if chunk_count > 0:
                bak_blob.unlink(missing_ok=True)
                self._clear_replacement_marker(doc_id)
                return True
            if live_blob.is_file():
                await self._roll_forward_replacement(
                    live_doc_id=doc_id,
                    live_blob=live_blob,
                    replacement_metadata=self._replacement_metadata_from_marker(
                        marker,
                        doc,
                        live_blob,
                    ),
                )
            self._clear_replacement_marker(doc_id)
            return True
        if not live_is_incoming:
            # A rollback restored the previous generation but the marker was
            # not cleared. The live blob, chunks and metadata are consistent.
            self._clear_replacement_marker(doc_id)
            return True
        if bak_blob.is_file():
            # The previous generation still has its stored source, so restore it
            # instead of exposing incoming content under the previous metadata.
            await self._retire_live_chunks(doc_id)
            await self._reembed_from_stored_blob(doc_id, bak_blob)
            live_blob.unlink(missing_ok=True)
            bak_blob.replace(live_blob)
            self._clear_replacement_marker(doc_id)
            return True
        if live_blob.is_file():
            # No previous source exists; finish the incoming generation.
            await self._roll_forward_replacement(
                live_doc_id=doc_id,
                live_blob=live_blob,
                replacement_metadata=self._replacement_metadata_from_marker(
                    marker,
                    doc,
                    live_blob,
                ),
            )
        self._clear_replacement_marker(doc_id)
        return True

    async def list_documents(
        self,
        offset: int = 0,
        limit: int = 100,
        search: str | None = None,
    ) -> list[KBDocument]:
        """List documents in the knowledge base.

        Args:
            offset: Number of documents to skip.
            limit: Maximum number of documents to return.
            search: Optional partial match on document name; disabled when None or empty.

        Returns:
            List of matching KBDocument rows.
        """
        docs = await self.kb_db.list_documents_by_kb(
            self.kb.kb_id,
            offset,
            limit,
            search=search,
        )
        return docs

    async def count_documents(self, search: str | None = None) -> int:
        """Count documents in the knowledge base.

        Args:
            search: Optional partial match on document name; disabled when None or empty.

        Returns:
            Total number of matching documents.
        """
        return await self.kb_db.count_documents_by_kb(self.kb.kb_id, search=search)

    async def get_document(self, doc_id: str) -> KBDocument | None:
        """获取单个文档"""
        doc = await self.kb_db.get_document_by_id(doc_id)
        return doc

    async def delete_document(self, doc_id: str) -> None:
        """删除单个文档及其相关数据"""
        await self.kb_db.delete_document_by_id(
            doc_id=doc_id,
            vec_db=self.vec_db,  # type: ignore
            kb_files_dir=self.kb_files_dir,
        )
        self._invalidate_bm25_cache()
        await self.kb_db.update_kb_stats(
            kb_id=self.kb.kb_id,
            vec_db=self.vec_db,  # type: ignore
        )
        await self.refresh_kb()

    async def delete_chunk(self, chunk_id: str, doc_id: str) -> None:
        """删除单个文本块及其相关数据"""
        vec_db: VectorStore = self.vec_db
        await vec_db.delete(chunk_id)
        self._invalidate_bm25_cache()
        await self.kb_db.update_kb_stats(
            kb_id=self.kb.kb_id,
            vec_db=self.vec_db,  # type: ignore
        )
        await self.refresh_kb()
        await self.refresh_document(doc_id)

    async def refresh_kb(self) -> None:
        if self.kb:
            kb = await self.kb_db.get_kb_by_id(self.kb.kb_id)
            if kb:
                self.kb = kb

    async def refresh_document(self, doc_id: str) -> None:
        """更新文档的元数据"""
        doc = await self.get_document(doc_id)
        if not doc:
            raise ValueError(f"无法找到 ID 为 {doc_id} 的文档")
        chunk_count = await self.get_chunk_count_by_doc_id(doc_id)
        doc.chunk_count = chunk_count
        async with self.kb_db.get_db() as session:
            async with session.begin():
                session.add(doc)
                await session.commit()
            await session.refresh(doc)

    async def get_chunks_by_doc_id(
        self,
        doc_id: str,
        offset: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """获取文档的所有块及其元数据"""
        vec_db: VectorStore = self.vec_db
        chunks = await vec_db.get_documents(
            metadata_filters={"kb_doc_id": doc_id},
            offset=offset,
            limit=limit,
        )
        result = []
        for chunk in chunks:
            chunk_md = json.loads(chunk["metadata"])
            result.append(
                {
                    "chunk_id": chunk["doc_id"],
                    "doc_id": chunk_md["kb_doc_id"],
                    "kb_id": chunk_md["kb_id"],
                    "chunk_index": chunk_md["chunk_index"],
                    "content": chunk["text"],
                    "char_count": len(chunk["text"]),
                },
            )
        return result

    async def get_chunk_count_by_doc_id(self, doc_id: str) -> int:
        """获取文档的块数量"""
        vec_db: VectorStore = self.vec_db
        count = await vec_db.count_documents(metadata_filter={"kb_doc_id": doc_id})
        return count

    async def _save_media(
        self,
        doc_id: str,
        media_type: str,
        file_name: str,
        content: bytes,
        mime_type: str,
    ) -> KBMedia:
        """保存多媒体资源"""
        media_id = str(uuid.uuid4())
        ext = Path(file_name).suffix

        # 保存文件
        file_path = self.kb_medias_dir / doc_id / f"{media_id}{ext}"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiofiles.open(file_path, "wb") as f:
            await f.write(content)

        media = KBMedia(
            media_id=media_id,
            doc_id=doc_id,
            kb_id=self.kb.kb_id,
            media_type=media_type,
            file_name=file_name,
            file_path=str(file_path),
            file_size=len(content),
            mime_type=mime_type,
        )

        return media

    async def upload_from_url(
        self,
        url: str,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
        batch_size: int = 32,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
        enable_cleaning: bool = False,
        cleaning_provider_id: str | None = None,
    ) -> DocumentIngestResult:
        """从 URL 上传并处理文档（带原子性保证和失败清理）
        Args:
            url: 要提取内容的网页 URL
            chunk_size: 文本块大小
            chunk_overlap: 文本块重叠大小
            batch_size: 批处理大小
            tasks_limit: 并发任务限制
            max_retries: 最大重试次数
            progress_callback: 进度回调函数，接收参数 (stage, current, total)
                - stage: 当前阶段 ('extracting', 'cleaning', 'parsing', 'chunking', 'embedding')
                - current: 当前进度
                - total: 总数
        Returns:
            DocumentIngestResult: 上传或替换后的文档结果
        Raises:
            ValueError: 如果 URL 为空或无法提取内容
            IOError: 如果网络请求失败
        """
        canonical = canonical_url(url)
        identity_key = url_identity_key(canonical)
        tavily_keys = get_tavily_keys(self.prov_mgr.acm.default_conf)
        text_content = await extract_url_content(
            url=url,
            tavily_keys=tavily_keys,
            progress_callback=progress_callback,
            max_response_bytes=KB_URL_RESPONSE_MAX_BYTES,
        )
        source_bytes = text_content.encode("utf-8")
        if len(source_bytes) > KB_SOURCE_MAX_BYTES:
            raise KnowledgeBaseUploadError(
                stage="validation",
                user_message="Document exceeds the 128 MB size limit.",
            )
        content_hash = hash_extracted_text(text_content)
        final_chunks = await self._clean_and_rechunk_content(
            content=text_content,
            url="url-import",
            progress_callback=progress_callback,
            enable_cleaning=enable_cleaning,
            cleaning_provider_id=cleaning_provider_id,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

        if enable_cleaning and not final_chunks:
            raise ValueError(
                "内容清洗后未提取到有效文本。请尝试关闭内容清洗功能，或更换更高性能的LLM模型后重试。"
            )

        return await self.upload_document(
            file_name=build_url_document_name(url),
            file_content=None,
            file_type="url",
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            batch_size=batch_size,
            tasks_limit=tasks_limit,
            max_retries=max_retries,
            progress_callback=progress_callback,
            pre_chunked_text=final_chunks,
            identity_key=identity_key,
            source_kind="url",
            source_url=canonical,
            content_hash=content_hash,
            source_bytes=source_bytes,
        )

    async def reindex_document(self, doc_id: str) -> DocumentIngestResult:
        """Rebuild chunks from the stored source using current KB settings.

        Args:
            doc_id: Live document ID.

        Returns:
            Ingest result for the rebuilt document.

        Raises:
            KnowledgeBaseUploadError: If the source is missing or the embedding
                dimension does not match the on-disk index.
        """
        embedding_provider = await self.get_ep()
        current_vec_db = getattr(self, "vec_db", None)
        if (
            current_vec_db is not None
            and embedding_provider.get_dim() != current_vec_db.dimension
        ):
            raise KnowledgeBaseUploadError(
                stage="reindex",
                user_message=(
                    "embedding settings are incompatible with this knowledge base index"
                ),
            )
        vec_db = await self._ensure_vec_db()
        doc = await self.get_document(doc_id)
        if doc is None:
            raise KnowledgeBaseUploadError(
                stage="reindex",
                user_message="文档不存在",
            )
        index_dimension = vec_db.dimension
        if embedding_provider.get_dim() != index_dimension:
            raise KnowledgeBaseUploadError(
                stage="reindex",
                user_message=(
                    "embedding settings are incompatible with this knowledge base index"
                ),
            )
        missing = KnowledgeBaseUploadError(
            stage="reindex",
            user_message="source file is not stored; upload again",
        )
        if not doc.file_path:
            raise missing
        try:
            blob_path = self._resolve_doc_blob_path(doc.file_path)
        except ValueError as exc:
            raise missing from exc
        if not blob_path.is_file():
            raise missing
        async with aiofiles.open(blob_path, "rb") as handle:
            blob_bytes = await handle.read()
        chunk_size, chunk_overlap = self._effective_chunk_settings()
        if doc.source_kind in {"url", "import"}:
            text = blob_bytes.decode("utf-8")
            chunks = _compact_chunks(
                await self.chunker.chunk(
                    text,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                ),
            )
            return await self.upload_document(
                file_name=doc.doc_name,
                file_content=None,
                file_type=doc.file_type,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                pre_chunked_text=chunks,
                identity_key=doc.identity_key,
                source_kind=doc.source_kind,
                source_url=doc.source_url,
                content_hash=doc.content_hash,
                source_bytes=blob_bytes,
                force_replace=True,
            )
        return await self.upload_document(
            file_name=doc.doc_name,
            file_content=blob_bytes,
            file_type=doc.file_type,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            identity_key=doc.identity_key,
            source_kind=doc.source_kind or "file",
            source_url=doc.source_url,
            content_hash=doc.content_hash,
            source_bytes=blob_bytes,
            force_replace=True,
        )

    async def _chunk_content_without_cleaning(
        self,
        *,
        content: str,
        chunk_size: int,
        chunk_overlap: int,
    ) -> list[str]:
        return await chunk_content_without_cleaning(
            content=content,
            chunker=self.chunker,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    async def _get_cleaning_provider(self, cleaning_provider_id: str) -> LLMProvider:
        return await get_cleaning_provider(self.prov_mgr, cleaning_provider_id)

    async def _repair_chunks_with_provider(
        self,
        *,
        content: str,
        llm_provider: LLMProvider,
        repair_max_rpm: int,
        chunk_size: int,
        chunk_overlap: int,
    ) -> list[str]:
        return await repair_chunks_with_provider(
            content=content,
            llm_provider=llm_provider,
            repair_max_rpm=repair_max_rpm,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )

    async def _clean_and_rechunk_content(
        self,
        content: str,
        url: str,
        progress_callback=None,
        enable_cleaning: bool = False,
        cleaning_provider_id: str | None = None,
        repair_max_rpm: int = 60,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
    ) -> list[str]:
        return await clean_and_rechunk_content(
            content=content,
            url=url,
            chunker=self.chunker,
            provider_manager=self.prov_mgr,
            progress_callback=progress_callback,
            report_progress=self._report_upload_progress,
            enable_cleaning=enable_cleaning,
            cleaning_provider_id=cleaning_provider_id,
            repair_max_rpm=repair_max_rpm,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
