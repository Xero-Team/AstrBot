import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import numpy as np
import pytest

pytest.importorskip("faiss")

from astrbot.core.db.vec_db.document_storage import DocumentStorage
from astrbot.core.db.vec_db.embedding_storage import EmbeddingStorage
from astrbot.core.db.vec_db.exact import ExactEmbeddingStorage
from astrbot.core.db.vec_db.faiss import FaissVecDB
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.provider.provider import EmbeddingProvider


class DelayedEmbeddingProvider(EmbeddingProvider):
    def __init__(self) -> None:
        super().__init__({}, {})

    async def get_embedding(self, text: str) -> list[float]:
        return [float(text.removeprefix("chunk-"))]

    async def get_embeddings(self, text: list[str]) -> list[list[float]]:
        if text[0] == "chunk-0":
            await asyncio.sleep(0.02)
        return [[float(item.removeprefix("chunk-"))] for item in text]

    def get_dim(self) -> int:
        return 1


@pytest.mark.asyncio
async def test_insert_batch_skips_empty_contents() -> None:
    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = AsyncMock()
    vec_db.document_storage = AsyncMock()
    vec_db.embedding_storage = AsyncMock()

    result = await FaissVecDB.insert_batch(vec_db, [])

    assert result == []
    vec_db.embedding_provider.get_embeddings_batch.assert_not_awaited()
    vec_db.document_storage.insert_documents_batch.assert_not_awaited()
    vec_db.embedding_storage.insert_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_insert_batch_raises_friendly_error_for_embedding_count_mismatch() -> (
    None
):
    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = AsyncMock()
    vec_db.embedding_provider.get_embeddings_batch.return_value = [[0.1, 0.2]]
    vec_db.document_storage = AsyncMock()
    vec_db.embedding_storage = AsyncMock()
    vec_db.embedding_storage.dimension = 2

    with pytest.raises(KnowledgeBaseUploadError) as exc_info:
        await FaissVecDB.insert_batch(
            vec_db,
            contents=["chunk-1", "chunk-2"],
            metadatas=[{}, {}],
            ids=["doc-1", "doc-2"],
        )

    assert "向量化失败" in str(exc_info.value)
    assert "期望 2，实际 1" in str(exc_info.value)
    vec_db.document_storage.insert_documents_batch.assert_not_awaited()
    vec_db.embedding_storage.insert_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_retrieve_does_not_truncate_ranked_ids_at_storage_limit() -> None:
    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = AsyncMock()
    vec_db.embedding_provider.get_embedding.return_value = [0.1]
    vec_db.embedding_storage = AsyncMock()

    # The closest document has the highest id, so an unordered limit applied
    # to the id lookup would drop it before the ranked order is restored.
    ranked_ids = [101] + list(range(1, 101))
    vec_db.embedding_storage.search.return_value = (
        np.zeros((1, len(ranked_ids))),
        np.array([ranked_ids]),
    )

    async def get_documents(
        metadata_filters: dict,
        ids: list[int] | None = None,
        offset: int | None = 0,
        limit: int | None = 100,
    ) -> list[dict]:
        docs = [
            {"id": doc_id, "text": f"doc-{doc_id}"}
            for doc_id in sorted(ids if ids is not None else [])
            if doc_id != -1
        ]
        return docs if limit is None else docs[:limit]

    vec_db.document_storage = AsyncMock()
    vec_db.document_storage.get_documents.side_effect = get_documents

    results = await FaissVecDB.retrieve(
        vec_db,
        "query",
        k=1,
        fetch_k=len(ranked_ids),
        metadata_filters={"manual": "sports"},
    )

    vec_db.embedding_storage.search.assert_awaited_once()
    assert vec_db.embedding_storage.search.await_args.kwargs["k"] == len(ranked_ids)
    assert results[0].data["id"] == 101
    call_kwargs = vec_db.document_storage.get_documents.await_args.kwargs
    assert call_kwargs["limit"] is None
    assert list(call_kwargs["ids"]) == ranked_ids


@pytest.mark.parametrize("dimension", [0, -1])
def test_embedding_storage_rejects_non_positive_dimension_for_fresh_index(
    tmp_path,
    dimension: int,
) -> None:
    with pytest.raises(ValueError, match="无效的嵌入向量维度"):
        EmbeddingStorage(dimension, str(tmp_path / "index.faiss"))


def test_embedding_storage_accepts_valid_dimension_for_fresh_index() -> None:
    storage = EmbeddingStorage(4)

    assert storage.index.d == 4


@pytest.mark.asyncio
async def test_insert_batch_validates_dimension_before_writing_documents() -> None:
    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = AsyncMock()
    vec_db.embedding_provider.get_embeddings_batch.return_value = [[0.1, 0.2, 0.3]]
    vec_db.document_storage = AsyncMock()
    vec_db.embedding_storage = AsyncMock()
    vec_db.embedding_storage.dimension = 2

    with pytest.raises(
        KnowledgeBaseUploadError, match="维度与当前知识库索引维度不一致"
    ):
        await FaissVecDB.insert_batch(
            vec_db,
            contents=["chunk-1"],
            metadatas=[{}],
            ids=["doc-1"],
        )

    vec_db.document_storage.insert_documents_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_insert_batch_rolls_back_documents_when_faiss_write_fails() -> None:
    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = AsyncMock()
    vec_db.embedding_provider.get_embeddings_batch.return_value = [[0.1, 0.2]]
    vec_db.document_storage = AsyncMock()
    vec_db.document_storage.insert_documents_batch.return_value = [11]
    vec_db.embedding_storage = AsyncMock()
    vec_db.embedding_storage.dimension = 2
    vec_db.embedding_storage.insert_batch.side_effect = RuntimeError(
        "index write failed"
    )

    with pytest.raises(RuntimeError, match="index write failed"):
        await FaissVecDB.insert_batch(
            vec_db,
            contents=["chunk-1"],
            metadatas=[{}],
            ids=["doc-1"],
        )

    vec_db.embedding_storage.delete.assert_awaited_once_with([11])
    vec_db.document_storage.delete_document_by_doc_id.assert_awaited_once_with("doc-1")


@pytest.mark.asyncio
async def test_embedding_storage_save_index_writes_the_current_index(tmp_path) -> None:
    path = tmp_path / "index.faiss"
    storage = EmbeddingStorage(2, str(path))

    await storage.save_index()

    assert path.is_file()


def test_embedding_storage_write_index_is_atomic_on_failure(
    tmp_path, monkeypatch
) -> None:
    """Failed FAISS index persistence leaves the prior index intact without temp leaks."""
    import faiss

    index_path = tmp_path / "index.faiss"
    storage = EmbeddingStorage(2, str(index_path))
    storage._insert_batch_sync(
        np.array([[1.0, 0.0]], dtype=np.float32),
        [1],
    )
    baseline_bytes = index_path.read_bytes()

    def failing_write(_index, path):
        with open(path, "wb") as f:
            f.write(b"corrupted-partial-bytes")
        raise OSError("disk full")

    monkeypatch.setattr(faiss, "write_index", failing_write)
    with pytest.raises(OSError, match="disk full"):
        EmbeddingStorage._write_index(storage.index, str(index_path))

    assert index_path.read_bytes() == baseline_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["index.faiss"]


def test_embedding_storage_write_index_ignores_bridge_temp_cleanup_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """A committed index replacement survives an undeletable bridge temp file."""
    import faiss

    import astrbot.core.db.vec_db.embedding_storage as embedding_storage

    index_path = tmp_path / "index.faiss"
    bridge_path = tmp_path / "bridge.faiss"
    index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    index.add_with_ids(
        np.array([[1.0, 0.0]], dtype=np.float32),
        np.array([7], dtype=np.int64),
    )

    monkeypatch.setattr(embedding_storage, "_needs_bridge", lambda _path: True)
    monkeypatch.setattr(
        embedding_storage, "_make_temp_file", lambda _prefix: str(bridge_path)
    )
    original_unlink = Path.unlink

    def failing_bridge_unlink(self, missing_ok=False):
        if self == bridge_path:
            raise OSError("bridge temp file is locked")
        return original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_bridge_unlink)

    EmbeddingStorage._write_index(index, index_path)

    assert faiss.read_index(str(index_path)).ntotal == 1
    assert bridge_path.exists()


@pytest.mark.asyncio
async def test_insert_keeps_document_and_vector_when_bridge_cleanup_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """FaissVecDB.insert commits both stores when bridge-temp cleanup fails."""
    import astrbot.core.db.vec_db.embedding_storage as embedding_storage

    vec_db = FaissVecDB(
        doc_store_path=str(tmp_path / "bridge_cleanup.db"),
        index_store_path=str(tmp_path / "bridge_cleanup.faiss"),
        embedding_provider=DelayedEmbeddingProvider(),
    )
    await vec_db.initialize()
    try:
        bridge_path = tmp_path / "bridge.faiss"
        monkeypatch.setattr(embedding_storage, "_needs_bridge", lambda _path: True)
        monkeypatch.setattr(
            embedding_storage, "_make_temp_file", lambda _prefix: str(bridge_path)
        )
        original_unlink = Path.unlink

        def failing_bridge_unlink(self, missing_ok=False):
            if self == bridge_path:
                raise OSError("bridge temp file is locked")
            return original_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", failing_bridge_unlink)

        await vec_db.insert("chunk-1", {"kb_id": "kb1"}, id="bridge-doc-1")

        assert await vec_db.count_documents() == 1
        assert vec_db.embedding_storage.index.ntotal == 1
    finally:
        await vec_db.close()


@pytest.mark.asyncio
async def test_embedding_storage_does_not_block_event_loop_during_slow_faiss_io(
    tmp_path: Path, monkeypatch
) -> None:
    """Slow FAISS persistence lets concurrent event-loop tasks keep making progress."""
    import time

    import faiss

    storage = EmbeddingStorage(2, str(tmp_path / "slow.faiss"))
    original_write = faiss.write_index

    def slow_write(index, path):
        time.sleep(0.15)
        return original_write(index, path)

    monkeypatch.setattr(faiss, "write_index", slow_write)

    done = False
    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.01)

    beat_task = asyncio.create_task(heartbeat())
    try:
        await storage.insert_batch(np.array([[1.0, 2.0]], dtype=np.float32), [7])
    finally:
        done = True
        await beat_task

    assert ticks >= 3


@pytest.mark.asyncio
async def test_document_storage_get_documents_returns_empty_for_invalid_or_empty_ids(
    tmp_path: Path,
) -> None:
    """DocumentStorage returns no rows when filtered by empty or all -1 FAISS IDs."""
    storage = DocumentStorage(str(tmp_path / "docs.db"))
    await storage.initialize()
    try:
        await storage.insert_document("doc-1", "hello", {"kb_id": "kb1"})

        assert await storage.get_documents(metadata_filters={}, ids=[-1, -1]) == []
        assert await storage.get_documents(metadata_filters={}, ids=[]) == []
        assert len(await storage.get_documents(metadata_filters={}, ids=None)) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_concurrent_embedding_storage_instances_preserve_all_writes(
    tmp_path,
) -> None:
    """Two EmbeddingStorage instances targeting the same file coordinate updates."""
    index_path = tmp_path / "shared.faiss"
    storage_a = EmbeddingStorage(2, str(index_path))
    storage_b = EmbeddingStorage(2, str(index_path))

    await asyncio.gather(
        storage_a.insert_batch(np.array([[1.0, 0.0]], dtype=np.float32), [1]),
        storage_b.insert_batch(np.array([[0.0, 1.0]], dtype=np.float32), [2]),
    )

    reloaded = EmbeddingStorage(2, str(index_path))
    assert reloaded.index.ntotal == 2


@pytest.mark.asyncio
async def test_single_insert_rolls_back_doc_and_vector_on_save_failure(
    tmp_path, monkeypatch
) -> None:
    """FaissVecDB.insert rolls back document row and vector when FAISS save fails."""
    import faiss

    provider = DelayedEmbeddingProvider()
    vec_db = FaissVecDB(
        doc_store_path=str(tmp_path / "docs_rollback.db"),
        index_store_path=str(tmp_path / "vec_rollback.faiss"),
        embedding_provider=provider,
    )
    await vec_db.initialize()
    try:

        def failing_write(_index, _path):
            raise OSError("save error")

        monkeypatch.setattr(faiss, "write_index", failing_write)
        with pytest.raises(OSError, match="save error"):
            await vec_db.insert("chunk-1", {"kb_id": "kb1"}, id="single-doc-1")

        assert await vec_db.count_documents() == 0
        assert vec_db.embedding_storage.index.ntotal == 0
    finally:
        await vec_db.close()


@pytest.mark.asyncio
async def test_single_insert_cancellation_rolls_back_document_and_vector(
    tmp_path: Path, monkeypatch
) -> None:
    """Cancelling FaissVecDB.insert mid-persistence removes both stores' rows."""
    import threading

    import faiss

    vec_db = FaissVecDB(
        doc_store_path=str(tmp_path / "cancel_insert.db"),
        index_store_path=str(tmp_path / "cancel_insert.faiss"),
        embedding_provider=DelayedEmbeddingProvider(),
    )
    await vec_db.initialize()
    try:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        original_write = faiss.write_index
        block_next_write = True

        def blocking_write(index, path):
            nonlocal block_next_write
            if block_next_write:
                block_next_write = False
                loop.call_soon_threadsafe(entered.set)
                release.wait(timeout=5.0)
            return original_write(index, path)

        monkeypatch.setattr(faiss, "write_index", blocking_write)

        task = asyncio.create_task(
            vec_db.insert("chunk-1", {"kb_id": "kb1"}, id="cancel-doc-1")
        )
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        task.cancel()
        await asyncio.sleep(0.02)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await vec_db.count_documents() == 0
        assert vec_db.embedding_storage.index.ntotal == 0
    finally:
        await vec_db.close()


def test_embedding_storage_write_index_preserves_mode_and_posix_acl(
    tmp_path: Path, monkeypatch
) -> None:
    """Atomic replacement keeps the destination file's mode and POSIX ACL xattr."""
    import stat

    faiss = pytest.importorskip("faiss")

    index_path = tmp_path / "acl.faiss"
    index = faiss.IndexFlatL2(1)
    EmbeddingStorage._write_index(index, index_path)

    target = index_path.absolute()
    expected_mode = stat.S_IMODE(target.stat().st_mode)
    acl_payload = b"posix-acl-payload"

    modes: dict[Path, int] = {target: expected_mode}
    acls: dict[Path, bytes] = {target: acl_payload}

    orig_chmod = os.chmod
    orig_replace = os.replace

    def fake_chmod(path, mode, *args, **kwargs):
        modes[Path(path)] = mode
        return orig_chmod(path, mode, *args, **kwargs)

    def fake_getxattr(path, attr):
        if attr != "system.posix_acl_access":
            raise OSError(f"unexpected xattr: {attr}")
        return acls[Path(path)]

    def fake_setxattr(path, attr, value):
        if attr != "system.posix_acl_access":
            raise OSError(f"unexpected xattr: {attr}")
        acls[Path(path)] = value

    def fake_replace(src, dst):
        src_path, dst_path = Path(src), Path(dst)
        if src_path in modes:
            modes[dst_path] = modes.pop(src_path)
        if src_path in acls:
            acls[dst_path] = acls.pop(src_path)
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "chmod", fake_chmod)
    monkeypatch.setattr(os, "getxattr", fake_getxattr, raising=False)
    monkeypatch.setattr(os, "setxattr", fake_setxattr, raising=False)
    monkeypatch.setattr(os, "replace", fake_replace)

    EmbeddingStorage._write_index(index, index_path)

    assert modes[target] == expected_mode
    assert acls[target] == acl_payload


@pytest.mark.asyncio
async def test_embedding_storage_normalizes_unnormalized_vectors_for_cosine_ranking() -> (
    None
):
    """Unnormalized vectors with mismatched norms rank strictly by cosine similarity."""
    storage = EmbeddingStorage(2)

    # id=10 is aligned with query [1, 0] (cosine=1.0) with norm 10.0;
    # id=20 is orthogonal (cosine=0.0) with norm 0.2. Raw L2^2 (81.0 vs 1.04) ranks id=20 first.
    await storage.insert_batch(
        np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32),
        [10, 20],
    )

    distances, indices = await storage.search(
        np.array([1.0, 0.0], dtype=np.float32), k=2
    )
    sims = np.clip(1.0 - (distances[0] / 2.0), -1.0, 1.0)

    assert list(indices[0]) == [10, 20]
    assert sims[0] == pytest.approx(1.0, abs=1e-5)
    assert sims[1] == pytest.approx(0.0, abs=1e-5)


@pytest.mark.asyncio
async def test_embedding_storage_migrates_legacy_unnormalized_index_on_load(
    tmp_path: Path,
) -> None:
    """Legacy unnormalized IndexIDMap(IndexFlatL2) migrates in place on load."""
    import faiss

    index_path = tmp_path / "legacy.faiss"
    legacy_index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    legacy_index.add_with_ids(
        np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32),
        np.array([101, 202], dtype=np.int64),
    )
    faiss.write_index(legacy_index, str(index_path))

    migrated = EmbeddingStorage(2, str(index_path))
    assert migrated._index is None
    await migrated.initialize()

    distances, indices = await migrated.search(
        np.array([1.0, 0.0], dtype=np.float32), k=2
    )
    sims = np.clip(1.0 - (distances[0] / 2.0), -1.0, 1.0)

    assert list(indices[0]) == [101, 202]
    assert sims[0] == pytest.approx(1.0, abs=1e-5)
    assert sims[1] == pytest.approx(0.0, abs=1e-5)

    reloaded = faiss.read_index(str(index_path))
    vectors = faiss.downcast_index(reloaded.index).reconstruct_n(0, reloaded.ntotal)
    norms = np.linalg.norm(vectors, axis=1)
    assert np.allclose(norms, 1.0, atol=1e-5)


@pytest.mark.asyncio
async def test_delete_documents_stays_consistent_when_cancelled_mid_faiss_delete(
    tmp_path: Path, monkeypatch
) -> None:
    """Cancelling delete_documents during FAISS persistence still deletes SQLite rows."""
    import threading

    import faiss

    vec_db = FaissVecDB(
        doc_store_path=str(tmp_path / "cancel_del.db"),
        index_store_path=str(tmp_path / "cancel_del.faiss"),
        embedding_provider=DelayedEmbeddingProvider(),
    )
    await vec_db.initialize()
    try:
        await vec_db.insert_batch(
            contents=["chunk-1", "chunk-2", "chunk-3"],
            metadatas=[{"kb_id": "kb1"}] * 3,
            ids=["d1", "d2", "d3"],
            batch_size=3,
        )

        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        original_write = faiss.write_index

        def blocking_write(index, path):
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5.0)
            return original_write(index, path)

        monkeypatch.setattr(faiss, "write_index", blocking_write)

        task = asyncio.create_task(vec_db.delete_documents({"kb_id": "kb1"}))
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        task.cancel()
        await asyncio.sleep(0.02)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert await vec_db.count_documents() == 0
        assert vec_db.embedding_storage.index.ntotal == 0
    finally:
        await vec_db.close()


@pytest.mark.asyncio
async def test_delete_restores_in_memory_index_when_disk_save_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """Failed persistence during delete reloads disk state so search stays accurate."""
    import faiss

    storage = EmbeddingStorage(2, str(tmp_path / "del_fail.faiss"))
    await storage.initialize()
    await storage.insert(np.array([1.0, 0.0], dtype=np.float32), 1)

    def failing_write(_index, _path):
        raise OSError("disk full")

    monkeypatch.setattr(faiss, "write_index", failing_write)
    with pytest.raises(OSError, match="disk full"):
        await storage.delete([1])

    _, indices = await storage.search(np.array([1.0, 0.0], dtype=np.float32), k=1)
    assert int(indices[0][0]) == 1


@pytest.mark.asyncio
async def test_delete_recovery_reload_failure_invalidates_in_memory_index(
    tmp_path: Path, monkeypatch
) -> None:
    """Failed delete save plus failed reload discards the stale in-memory index."""
    import faiss

    storage = EmbeddingStorage(2, str(tmp_path / "del_reload_fail.faiss"))
    await storage.initialize()
    await storage.insert(np.array([1.0, 0.0], dtype=np.float32), 1)

    def failing_write(_index, _path):
        raise OSError("disk full")

    original_load = EmbeddingStorage._load_from_disk_sync
    load_attempts = 0

    def flaky_load(self, path, disk_state):
        nonlocal load_attempts
        load_attempts += 1
        if load_attempts == 1:
            raise OSError("index temporarily unreadable")
        return original_load(self, path, disk_state)

    monkeypatch.setattr(faiss, "write_index", failing_write)
    monkeypatch.setattr(EmbeddingStorage, "_load_from_disk_sync", flaky_load)

    with pytest.raises(OSError, match="disk full"):
        await storage.delete([1])

    assert storage._index is None
    _, indices = await storage.search(np.array([1.0, 0.0], dtype=np.float32), k=1)
    assert load_attempts == 2
    assert int(indices[0][0]) == 1


@pytest.mark.asyncio
async def test_migration_write_runtime_error_keeps_in_memory_normalized_index(
    tmp_path: Path, monkeypatch
) -> None:
    """FAISS serialization RuntimeError during legacy migration does not break load."""
    import faiss

    index_path = tmp_path / "legacy_rt_err.faiss"
    legacy_index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    legacy_index.add_with_ids(
        np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32),
        np.array([101, 202], dtype=np.int64),
    )
    faiss.write_index(legacy_index, str(index_path))

    def failing_write(_index, _path):
        raise RuntimeError("faiss serialize error")

    monkeypatch.setattr(faiss, "write_index", failing_write)

    storage = EmbeddingStorage(2, str(index_path))
    await storage.initialize()

    distances, indices = await storage.search(
        np.array([1.0, 0.0], dtype=np.float32), k=2
    )
    sims = np.clip(1.0 - (distances[0] / 2.0), -1.0, 1.0)
    assert list(indices[0]) == [101, 202]
    assert sims[0] == pytest.approx(1.0, abs=1e-5)
    assert sims[1] == pytest.approx(0.0, abs=1e-5)


@pytest.mark.asyncio
async def test_delete_recovery_after_failed_migration_keeps_normalized_ranking(
    tmp_path: Path, monkeypatch
) -> None:
    """Delete-save recovery reloads and re-normalizes a legacy on-disk index."""
    import faiss

    index_path = tmp_path / "legacy_delete_recovery.faiss"
    legacy_index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
    legacy_index.add_with_ids(
        np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32),
        np.array([101, 202], dtype=np.int64),
    )
    faiss.write_index(legacy_index, str(index_path))

    def failing_write(_index, _path):
        raise OSError("disk full")

    monkeypatch.setattr(faiss, "write_index", failing_write)

    storage = EmbeddingStorage(2, str(index_path))
    await storage.initialize()

    # Persisting the migration already failed, and now the delete save fails too.
    with pytest.raises(OSError, match="disk full"):
        await storage.delete([101])

    distances, indices = await storage.search(
        np.array([1.0, 0.0], dtype=np.float32), k=2
    )
    sims = np.clip(1.0 - (distances[0] / 2.0), -1.0, 1.0)
    assert list(indices[0]) == [101, 202]
    assert sims[0] == pytest.approx(1.0, abs=1e-5)
    assert sims[1] == pytest.approx(0.0, abs=1e-5)


@pytest.mark.asyncio
async def test_exact_backend_matches_faiss_for_unnormalized_vectors(
    tmp_path: Path,
) -> None:
    """Exact and FAISS backends share one normalized retrieval contract."""
    vectors = np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32)
    query = np.array([1.0, 0.0], dtype=np.float32)

    faiss_storage = EmbeddingStorage(2, str(tmp_path / "parity.faiss"))
    exact_storage = ExactEmbeddingStorage(2)
    await faiss_storage.insert_batch(vectors, [10, 20])
    await exact_storage.insert_batch(vectors, [10, 20])

    faiss_d, faiss_i = await faiss_storage.search(query, k=2)
    exact_d, exact_i = await exact_storage.search(query, k=2)
    faiss_sims = np.clip(1.0 - (faiss_d[0] / 2.0), -1.0, 1.0)
    exact_sims = np.clip(1.0 - (exact_d[0] / 2.0), -1.0, 1.0)

    assert list(faiss_i[0]) == [10, 20]
    assert list(exact_i[0]) == [10, 20]
    assert exact_sims == pytest.approx(faiss_sims, abs=1e-5)
    assert faiss_sims[0] == pytest.approx(1.0, abs=1e-5)
    assert faiss_sims[1] == pytest.approx(0.0, abs=1e-5)


def test_exact_backend_migrates_legacy_unnormalized_npz_on_load(tmp_path: Path) -> None:
    """A legacy raw-vector .npz index is normalized and rewritten on load."""
    index_path = tmp_path / "legacy.npz"
    np.savez(
        index_path,
        ids=np.array([10, 20], dtype=np.int64),
        vectors=np.array([[10.0, 0.0], [0.0, 0.2]], dtype=np.float32),
    )

    storage = ExactEmbeddingStorage(2, str(index_path))
    asyncio.run(storage.initialize())

    assert np.allclose(np.linalg.norm(storage._vectors, axis=1), 1.0, atol=1e-5)
    reloaded = ExactEmbeddingStorage(2, str(index_path))
    assert np.allclose(np.linalg.norm(reloaded._vectors, axis=1), 1.0, atol=1e-5)
    distances, indices = asyncio.run(
        reloaded.search(np.array([1.0, 0.0], dtype=np.float32), k=2)
    )
    assert list(indices[0]) == [10, 20]
    assert float(distances[0][0]) == pytest.approx(0.0, abs=1e-5)


@pytest.mark.asyncio
async def test_directory_fsync_failure_after_replace_keeps_stores_consistent(
    tmp_path: Path, monkeypatch
) -> None:
    """A post-replace directory fsync error must not roll back committed state."""
    import stat

    vec_db = FaissVecDB(
        doc_store_path=str(tmp_path / "fsync_docs.db"),
        index_store_path=str(tmp_path / "fsync_vec.faiss"),
        embedding_provider=DelayedEmbeddingProvider(),
    )
    await vec_db.initialize()
    try:
        original_fsync = os.fsync
        dir_fsync_calls = 0

        def failing_dir_fsync(fd: int) -> None:
            nonlocal dir_fsync_calls
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                dir_fsync_calls += 1
                raise OSError("directory fsync failed")
            original_fsync(fd)

        monkeypatch.setattr(os, "fsync", failing_dir_fsync)

        int_id = await vec_db.insert("chunk-1", {"kb_id": "kb1"}, id="fsync-doc-1")

        assert dir_fsync_calls >= 1
        assert await vec_db.count_documents() == 1
        assert vec_db.embedding_storage.index.ntotal == 1
        reloaded = EmbeddingStorage(1, str(tmp_path / "fsync_vec.faiss"))
        await reloaded.initialize()
        assert reloaded.index.ntotal == 1
        _, indices = await reloaded.search(np.array([1.0], dtype=np.float32), k=1)
        assert int(indices[0][0]) == int_id
    finally:
        await vec_db.close()
