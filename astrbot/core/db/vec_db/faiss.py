import asyncio
import time
import uuid

import numpy as np

from astrbot import logger
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider

from .base import EmbeddingStorageBackend
from .document_storage import DocumentStorage
from .embedding_storage import EmbeddingStorage
from .result import Result


async def _await_uninterruptible(awaitable):
    """Run an awaitable to completion even if the caller is cancelled repeatedly.

    Args:
        awaitable: Coroutine or awaitable whose completion must not be abandoned.

    Returns:
        The result returned by ``awaitable``.

    Raises:
        asyncio.CancelledError: Re-raised after ``awaitable`` completes if the
            caller was cancelled while waiting.
    """
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                break
    if cancelled:
        raise asyncio.CancelledError
    return result


class FaissVecDB:
    def __init__(
        self,
        doc_store_path: str,
        index_store_path: str,
        embedding_provider: EmbeddingProvider,
        rerank_provider: RerankProvider | None = None,
    ) -> None:
        self.doc_store_path = doc_store_path
        self.index_store_path = index_store_path
        self.embedding_provider = embedding_provider
        self.document_storage = DocumentStorage(doc_store_path)
        self.embedding_storage = self._create_embedding_storage(
            embedding_provider.get_dim(),
            index_store_path,
        )
        self.rerank_provider = rerank_provider
        self._io_lock: asyncio.Lock | None = asyncio.Lock()

    @property
    def io_lock(self) -> asyncio.Lock:
        """Lock serializing local DocumentStorage and vector index mutations/snapshots."""
        lock = self.__dict__.get("_io_lock")
        if lock is None:
            lock = asyncio.Lock()
            self.__dict__["_io_lock"] = lock
        return lock

    def _create_embedding_storage(
        self,
        dimension: int,
        index_store_path: str,
    ) -> EmbeddingStorageBackend:
        """Build the vector index storage for this backend.

        Subclasses override this to swap the index implementation while reusing
        the shared document storage and orchestration.
        """
        return EmbeddingStorage(dimension, index_store_path)

    async def initialize(self) -> None:
        await self.document_storage.initialize()
        await self.embedding_storage.initialize()

    async def insert(
        self,
        content: str,
        metadata: dict | None = None,
        id: str | None = None,
    ) -> int:
        """插入一条文本和其对应向量，自动生成 ID 并保持一致性。"""
        metadata = metadata or {}
        str_id = id or str(uuid.uuid4())  # 使用 UUID 作为原始 ID

        vector = await self.embedding_provider.get_embedding(content)
        vector = np.array(vector, dtype=np.float32)

        async with self.io_lock:
            # 使用 DocumentStorage 的方法插入文档
            int_id = await self.document_storage.insert_document(
                str_id, content, metadata
            )

            # 插入向量到 FAISS；失败时撤销文档行，避免留下无向量文档。
            try:
                await self.embedding_storage.insert(vector, int_id)
            except BaseException:
                try:
                    await _await_uninterruptible(
                        self.document_storage.delete_document_by_doc_id(str_id)
                    )
                except asyncio.CancelledError:
                    pass
                except Exception as rollback_exc:
                    logger.warning(
                        "Failed to roll back document storage entry %s: %s",
                        str_id,
                        rollback_exc,
                    )
                raise
            return int_id

    async def insert_batch(
        self,
        contents: list[str],
        metadatas: list[dict] | None = None,
        ids: list[str] | None = None,
        batch_size: int = 32,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
    ) -> list[int]:
        """批量插入文本和其对应向量，自动生成 ID 并保持一致性。

        Args:
            progress_callback: 进度回调函数，接收参数 (current, total)

        """
        metadatas = metadatas or [{} for _ in contents]
        ids = ids or [str(uuid.uuid4()) for _ in contents]

        if not contents:
            logger.debug(
                "No contents provided for batch insert; skipping embedding generation."
            )
            return []

        content_count = len(contents)
        if len(metadatas) != content_count:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=(
                    f"存储失败：文本分块数量与元数据数量不一致（期望 {content_count}，"
                    f"实际 {len(metadatas)}）。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_metadatas": len(metadatas),
                },
            )
        if len(ids) != content_count:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=(
                    f"存储失败：文本分块数量与文档 ID 数量不一致（期望 {content_count}，"
                    f"实际 {len(ids)}）。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_ids": len(ids),
                },
            )

        start = time.time()
        logger.debug(f"Generating embeddings for {len(contents)} contents...")
        vectors = await self.embedding_provider.get_embeddings_batch(
            contents,
            batch_size=batch_size,
            tasks_limit=tasks_limit,
            max_retries=max_retries,
            progress_callback=progress_callback,
        )
        end = time.time()
        logger.debug(
            f"Generated embeddings for {len(contents)} contents in {end - start:.2f} seconds.",
        )
        if len(vectors) != content_count:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量数量与文本分块数量不一致"
                    f"（期望 {content_count}，实际 {len(vectors)}）。"
                    "这通常说明当前 Embedding 接口未完整返回批量结果，"
                    "或该服务不兼容当前批量请求格式。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_vectors": len(vectors),
                },
            )

        # Validate vector shape and dimension before local writes so validation
        # failures cannot leave document storage partially populated.
        try:
            vectors_array = np.asarray(vectors, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量格式不正确，"
                    "无法转换为统一的浮点向量矩阵。"
                ),
                details={"vector_count": len(vectors)},
            ) from exc
        if vectors_array.ndim != 2:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量格式不正确，无法构造成二维向量矩阵。"
                ),
                details={"actual_ndim": int(vectors_array.ndim)},
            )
        if vectors_array.shape[1] != self.embedding_storage.dimension:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：返回向量维度与当前知识库索引维度不一致"
                    f"（期望 {self.embedding_storage.dimension}，"
                    f"实际 {vectors_array.shape[1]}）。"
                ),
                details={
                    "expected_dimension": self.embedding_storage.dimension,
                    "actual_dimension": int(vectors_array.shape[1]),
                },
            )
        # DocumentStorage 与向量索引无法共享事务，持有 io_lock 覆盖双写与回滚，
        # 使备份导出等并发读取看到一致的文档/向量配对。
        async with self.io_lock:
            int_ids = await self.document_storage.insert_documents_batch(
                ids,
                contents,
                metadatas,
            )
            try:
                if len(int_ids) != content_count:
                    raise KnowledgeBaseUploadError(
                        stage="storage",
                        user_message=(
                            f"存储失败：写入文档索引后返回的内部 ID 数量与文本分块数量不一致"
                            f"（期望 {content_count}，实际 {len(int_ids)}）。"
                        ),
                        details={
                            "expected_contents": content_count,
                            "actual_int_ids": len(int_ids),
                        },
                    )
                await self.embedding_storage.insert_batch(vectors_array, int_ids)
            except BaseException:
                try:
                    await _await_uninterruptible(
                        self._rollback_partial_insert(ids=ids, int_ids=int_ids)
                    )
                except asyncio.CancelledError:
                    pass
                raise
            return int_ids

    async def _rollback_partial_insert(
        self,
        *,
        ids: list[str],
        int_ids: list[int],
    ) -> None:
        """Best-effort cleanup after an incomplete batch insertion."""
        if int_ids:
            try:
                await self.embedding_storage.delete(int_ids)
            except Exception as exc:
                logger.warning("Failed to roll back FAISS vectors: %s", exc)

        for doc_id in ids:
            try:
                await self.document_storage.delete_document_by_doc_id(doc_id)
            except Exception as exc:
                logger.warning(
                    "Failed to roll back document storage entry %s: %s",
                    doc_id,
                    exc,
                )

    async def retrieve(
        self,
        query: str,
        k: int = 5,
        fetch_k: int = 20,
        rerank: bool = False,
        metadata_filters: dict | None = None,
    ) -> list[Result]:
        """搜索最相似的文档。

        Args:
            query (str): 查询文本
            k (int): 返回的最相似文档的数量
            fetch_k (int): 在根据 metadata 过滤前从 FAISS 中获取的数量
            rerank (bool): 是否使用重排序。这需要在实例化时提供 rerank_provider, 如果未提供并且 rerank 为 True, 不会抛出异常。
            metadata_filters (dict): 元数据过滤器

        Returns:
            List[Result]: 查询结果

        """
        embedding = await self.embedding_provider.get_embedding(query)
        scores, indices = await self.embedding_storage.search(
            vector=np.array(embedding).astype("float32"),
            k=fetch_k if metadata_filters else k,
        )
        if len(indices[0]) == 0 or indices[0][0] == -1:
            return []
        # Convert squared L2 distance of unit vectors to cosine similarity,
        # clamping float32 rounding noise to [-1.0, 1.0].
        scores[0] = np.clip(1.0 - (scores[0] / 2.0), -1.0, 1.0)
        # NOTE: maybe the size is less than k.
        fetched_docs = await self.document_storage.get_documents(
            metadata_filters=metadata_filters or {},
            ids=indices[0],
            offset=None,
            # The ids already bound the result set. Without this, the storage
            # default limit silently drops ranked candidates when fetch_k > 100.
            limit=None,
        )
        if not fetched_docs:
            return []
        result_docs: list[Result] = []

        idx_pos = {fetch_doc["id"]: idx for idx, fetch_doc in enumerate(fetched_docs)}
        for i, indice_idx in enumerate(indices[0]):
            pos = idx_pos.get(indice_idx)
            if pos is None:
                continue
            fetch_doc = fetched_docs[pos]
            score = scores[0][i]
            result_docs.append(Result(similarity=float(score), data=fetch_doc))

        top_k_results = result_docs[:k]

        if rerank and self.rerank_provider:
            documents = [doc.data["text"] for doc in top_k_results]
            reranked_results = await self.rerank_provider.rerank(query, documents)
            reranked_results = sorted(
                reranked_results,
                key=lambda x: x.relevance_score,
                reverse=True,
            )
            top_k_results = [
                top_k_results[reranked_result.index]
                for reranked_result in reranked_results
            ]

        return top_k_results

    async def delete(self, doc_id: str) -> None:
        """删除一条文档块（chunk）"""
        async with self.io_lock:
            # 获得对应的 int id
            result = await self.document_storage.get_document_by_doc_id(doc_id)
            int_id = result["id"] if result else None
            if int_id is None:
                return

            async def _commit_delete() -> None:
                await self.embedding_storage.delete([int_id])
                await self.document_storage.delete_document_by_doc_id(doc_id)

            await _await_uninterruptible(_commit_delete())

    async def close(self) -> None:
        await self.document_storage.close()

    async def count_documents(self, metadata_filter: dict | None = None) -> int:
        """计算文档数量

        Args:
            metadata_filter (dict | None): 元数据过滤器

        """
        count = await self.document_storage.count_documents(
            metadata_filters=metadata_filter or {},
        )
        return count

    async def delete_documents(self, metadata_filters: dict) -> None:
        """根据元数据过滤器删除文档"""
        async with self.io_lock:
            docs = await self.document_storage.get_documents(
                metadata_filters=metadata_filters,
                offset=None,
                limit=None,
            )
            doc_ids: list[int] = [doc["id"] for doc in docs]

            async def _commit_delete() -> None:
                await self.embedding_storage.delete(doc_ids)
                await self.document_storage.delete_documents(
                    metadata_filters=metadata_filters
                )

            await _await_uninterruptible(_commit_delete())

    @property
    def dimension(self) -> int:
        """Embedding dimension of this index."""
        return self.embedding_storage.dimension

    async def get_documents(
        self,
        metadata_filters: dict | None = None,
        ids: list | None = None,
        offset: int | None = 0,
        limit: int | None = 100,
    ) -> list[dict]:
        """Return stored chunk documents matching a metadata filter."""
        return await self.document_storage.get_documents(
            metadata_filters=metadata_filters or {},
            ids=ids,
            offset=offset,
            limit=limit,
        )

    async def list_kb_doc_ids(self) -> set[str]:
        """Return the distinct knowledge-base document IDs referenced by chunks."""
        return await self.document_storage.list_kb_doc_ids()

    async def relabel_kb_doc_id(self, from_doc_id: str, to_doc_id: str) -> None:
        """Rewrite chunk metadata ``kb_doc_id`` from staging to live."""
        await self.document_storage.relabel_kb_doc_id(from_doc_id, to_doc_id)
