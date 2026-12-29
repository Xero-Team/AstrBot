import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from astrbot.core.knowledge_base.kb_helper import DocumentIngestResult
from astrbot.core.knowledge_base.models import KBDocument
from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider
from astrbot.dashboard.services import knowledge_base_service
from astrbot.dashboard.services.knowledge_base_service import (
    KnowledgeBaseService,
    KnowledgeBaseServiceError,
)
from tests.helpers.knowledge_base_tasks import InMemoryKnowledgeBaseTaskStore


def _kb_document(**overrides) -> KBDocument:
    payload = {
        "doc_id": "doc-1",
        "kb_id": "kb-1",
        "doc_name": "ok.txt",
        "file_type": "txt",
        "file_size": 2,
        "file_path": "",
        "chunk_count": 1,
        "media_count": 0,
        "identity_key": "file:ok.txt",
        "content_hash": "",
        "source_kind": "file",
    }
    payload.update(overrides)
    return KBDocument(**payload)


def _ingest(
    document: KBDocument | None = None,
    status: str = "created",
) -> DocumentIngestResult:
    return DocumentIngestResult(
        document=document or _kb_document(),
        ingest_status=status,
    )


def _make_service(*, kb_manager=None, config=None) -> KnowledgeBaseService:
    service = KnowledgeBaseService.__new__(KnowledgeBaseService)
    service.knowledge_base_manager = kb_manager or MagicMock()
    service.task_store = InMemoryKnowledgeBaseTaskStore()
    service.config = config if config is not None else {"knowledge_base": {}}
    service._initialized = True
    service._background_tasks = set()
    return service


@pytest.mark.asyncio
async def test_task_lifecycle_marks_prior_active_tasks_interrupted_on_first_access():
    service = _make_service()
    await service.task_store.create_knowledge_base_task(
        task_id="interrupted-task", operation_kind="upload", kb_id="kb-1"
    )
    service._initialized = False

    result = await service.get_upload_progress("interrupted-task")

    assert result == {
        "task_id": "interrupted-task",
        "status": "interrupted",
        "kb_id": "kb-1",
        "error": "Knowledge base task interrupted",
    }


@pytest.mark.asyncio
async def test_shutdown_marks_owned_active_tasks_interrupted():
    service = _make_service()
    await service.task_store.create_knowledge_base_task(
        task_id="shutdown-task", operation_kind="upload", kb_id="kb-1"
    )

    await service.shutdown()

    task = service.task_store.tasks["shutdown-task"]
    assert task.status == "interrupted"
    assert task.error == "Knowledge base task interrupted"


@pytest.mark.asyncio
async def test_terminal_task_updates_prune_expired_and_excess_records(monkeypatch):
    service = _make_service()
    monkeypatch.setattr(knowledge_base_service, "_MAX_TERMINAL_TASKS", 1)
    now = datetime.now(UTC)
    for task_id, updated_at in (
        ("expired-task", now - timedelta(days=8)),
        ("retained-task", now - timedelta(minutes=1)),
        ("new-task", now),
    ):
        await service.task_store.create_knowledge_base_task(
            task_id=task_id, operation_kind="upload", kb_id="kb-1"
        )
        await service.task_store.update_knowledge_base_task(
            task_id=task_id, status="completed"
        )
        service.task_store.tasks[task_id].updated_at = updated_at

    await service.set_task_result("new-task", "completed", result={"ok": True})

    assert set(service.task_store.tasks) == {"new-task"}


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("nested\\guide.md", "nested/guide.md"),
        ("markdown/operators/阿米娅.md", "markdown/operators/阿米娅.md"),
        ("../etc/passwd", "etc/passwd"),
        ("/etc/passwd", "etc/passwd"),
        ("C:\\docs\\guide.md", "docs/guide.md"),
        ("C:/docs/guide.md", "docs/guide.md"),
        ("..", "document"),
        ("", "document"),
        (None, "document"),
        ("a/" + ("b" * 300) + ".md", ("b" * 300 + ".md")[:255]),
    ],
)
def test_sanitize_upload_filename_keeps_nested_markdown_paths(filename, expected):
    assert KnowledgeBaseService.sanitize_upload_filename(filename) == expected


def test_file_identity_key_uses_untruncated_relative_path():
    path_a = "dir-a/" + ("x" * 300) + "/note.md"
    path_b = "dir-b/" + ("y" * 300) + "/note.md"
    display_a = KnowledgeBaseService.sanitize_upload_filename(path_a)
    display_b = KnowledgeBaseService.sanitize_upload_filename(path_b)
    assert display_a == display_b == "note.md"
    key_a = KnowledgeBaseService.file_identity_key_for(path_a)
    key_b = KnowledgeBaseService.file_identity_key_for(path_b)
    assert key_a != key_b
    assert key_a.startswith("file:")
    assert key_b.startswith("file:")


class _EmbeddingProviderStub(EmbeddingProvider):
    def __init__(self, vectors: list[float], dim: int):
        super().__init__({}, {})
        self._vectors = vectors
        self._dim = dim

    async def get_embedding(self, text: str) -> list[float]:
        return self._vectors

    async def get_embeddings(self, text: list[str]) -> list[list[float]]:
        return [self._vectors for _ in text]

    def get_dim(self) -> int:
        return self._dim


class _RerankProviderStub(RerankProvider):
    def __init__(self, results):
        super().__init__({}, {})
        self._results = results

    async def rerank(self, query: str, documents: list[str], top_n: int | None = None):
        return self._results


@pytest.mark.asyncio
async def test_background_upload_task_aggregates_uploaded_and_failed_documents(
    tmp_path,
):
    uploaded_doc = _ingest(
        _kb_document(doc_id="doc-1", doc_name="ok.txt"),
        status="replaced",
    )
    kb_helper = AsyncMock()
    kb_helper.upload_document = AsyncMock(
        side_effect=[uploaded_doc, RuntimeError("embedding failed")]
    )
    service = _make_service()
    staging_dir = tmp_path / "task-upload"
    staging_dir.mkdir()
    ok_file = staging_dir / "ok.txt"
    bad_file = staging_dir / "bad.md"
    ok_file.write_bytes(b"ok")
    bad_file.write_bytes(b"bad")

    await service.background_upload_task(
        task_id="task-upload",
        kb_helper=kb_helper,
        files_to_upload=[
            {
                "file_name": "ok.txt",
                "temp_file_path": ok_file,
                "file_type": "txt",
            },
            {
                "file_name": "bad.md",
                "temp_file_path": bad_file,
                "file_type": "md",
            },
        ],
        staging_dir=staging_dir,
        chunk_size=256,
        chunk_overlap=32,
        batch_size=8,
        tasks_limit=2,
        max_retries=5,
    )

    assert service.task_store.tasks["task-upload"].status == "completed"
    assert service.task_store.tasks["task-upload"].progress["status"] == "completed"
    assert service.task_store.tasks["task-upload"].result == {
        "task_id": "task-upload",
        "uploaded": [
            {
                **KnowledgeBaseService.document_public_payload(uploaded_doc),
            }
        ],
        "failed": [{"file_name": "bad.md", "error": "bad.md: Document upload failed"}],
        "total": 2,
        "success_count": 1,
        "failed_count": 1,
    }
    assert kb_helper.upload_document.await_count == 2
    first_call = kb_helper.upload_document.await_args_list[0]
    assert first_call.kwargs["file_name"] == "ok.txt"
    assert first_call.kwargs["file_content"] == b"ok"
    assert first_call.kwargs["chunk_size"] == 256
    assert first_call.kwargs["chunk_overlap"] == 32
    assert callable(first_call.kwargs["progress_callback"])
    assert not staging_dir.exists()


@pytest.mark.asyncio
async def test_background_upload_task_marks_failed_when_file_shape_breaks_outer_flow(
    tmp_path,
):
    kb_helper = AsyncMock()
    service = _make_service()
    staging_dir = tmp_path / "task-upload-broken"
    staging_dir.mkdir()

    await service.background_upload_task(
        task_id="task-upload-broken",
        kb_helper=kb_helper,
        files_to_upload=[{"file_name": "broken.txt", "file_type": "txt"}],
        staging_dir=staging_dir,
        chunk_size=256,
        chunk_overlap=32,
        batch_size=8,
        tasks_limit=2,
        max_retries=5,
    )

    assert service.task_store.tasks["task-upload-broken"].status == "failed"
    assert (
        service.task_store.tasks["task-upload-broken"].error
        == "Knowledge base task failed"
    )
    assert service.task_store.tasks["task-upload-broken"].progress["status"] == "failed"
    kb_helper.upload_document.assert_not_awaited()
    assert not staging_dir.exists()


@pytest.mark.asyncio
async def test_background_import_task_aggregates_failures_and_infers_file_types():
    uploaded_doc = _ingest(
        _kb_document(doc_id="doc-1", doc_name="guide.md", file_type="md"),
        status="unchanged",
    )
    kb_helper = AsyncMock()
    kb_helper.upload_document = AsyncMock(
        side_effect=[uploaded_doc, RuntimeError("chunk validation failed")]
    )
    service = _make_service()

    await service.background_import_task(
        task_id="task-import",
        kb_helper=kb_helper,
        documents=[
            {"file_name": "guide.md", "chunks": ["part 1", "part 2"]},
            {"file_name": "plain-text", "chunks": ["bad"]},
        ],
        batch_size=16,
        tasks_limit=4,
        max_retries=6,
    )

    assert service.task_store.tasks["task-import"].status == "completed"
    assert service.task_store.tasks["task-import"].progress["status"] == "completed"
    assert service.task_store.tasks["task-import"].result == {
        "task_id": "task-import",
        "uploaded": [
            {
                **KnowledgeBaseService.document_public_payload(uploaded_doc),
            }
        ],
        "failed": [
            {
                "file_name": "plain-text",
                "error": "plain-text: Document upload failed",
            }
        ],
        "total": 2,
        "success_count": 1,
        "failed_count": 1,
    }
    assert kb_helper.upload_document.await_count == 2
    first_call = kb_helper.upload_document.await_args_list[0]
    second_call = kb_helper.upload_document.await_args_list[1]
    assert first_call.kwargs["file_type"] == "md"
    assert first_call.kwargs["pre_chunked_text"] == ["part 1", "part 2"]
    assert second_call.kwargs["file_type"] == "txt"
    assert second_call.kwargs["pre_chunked_text"] == ["bad"]
    assert callable(second_call.kwargs["progress_callback"])


@pytest.mark.asyncio
async def test_background_import_task_marks_failed_when_document_shape_breaks_outer_flow():
    kb_helper = AsyncMock()
    service = _make_service()

    await service.background_import_task(
        task_id="task-import-broken",
        kb_helper=kb_helper,
        documents=[object()],
        batch_size=16,
        tasks_limit=4,
        max_retries=6,
    )

    assert service.task_store.tasks["task-import-broken"].status == "failed"
    assert (
        service.task_store.tasks["task-import-broken"].error
        == "Knowledge base task failed"
    )
    assert service.task_store.tasks["task-import-broken"].progress["status"] == "failed"
    kb_helper.upload_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_kb_rejects_invalid_rerank_provider():
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(
        side_effect=[_EmbeddingProviderStub([0.1, 0.2], 2), object()]
    )
    kb_manager = MagicMock(provider_manager=provider_manager)
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="重排序模型不存在"):
        await service.create_kb(
            {
                "kb_name": "demo",
                "embedding_provider_id": "embed-1",
                "rerank_provider_id": "rerank-1",
            }
        )


@pytest.mark.asyncio
async def test_create_kb_wraps_empty_rerank_validation_result():
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(
        side_effect=[
            _EmbeddingProviderStub([0.1, 0.2], 2),
            _RerankProviderStub([]),
        ]
    )
    kb_manager = MagicMock(provider_manager=provider_manager)
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="测试重排序模型失败"):
        await service.create_kb(
            {
                "kb_name": "demo",
                "embedding_provider_id": "embed-1",
                "rerank_provider_id": "rerank-1",
            }
        )


@pytest.mark.asyncio
async def test_create_kb_delegates_with_validated_providers():
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(
        side_effect=[
            _EmbeddingProviderStub([0.1, 0.2], 2),
            _RerankProviderStub([{"index": 0, "score": 0.9}]),
        ]
    )
    created_helper = MagicMock()
    created_helper.kb.model_dump.return_value = {"kb_id": "kb-1", "kb_name": "Demo"}
    kb_manager = MagicMock(
        provider_manager=provider_manager,
        create_kb=AsyncMock(return_value=created_helper),
    )
    service = _make_service(kb_manager=kb_manager)

    result, message = await service.create_kb(
        {
            "kb_name": "Demo",
            "description": "desc",
            "emoji": "📚",
            "embedding_provider_id": "embed-1",
            "rerank_provider_id": "rerank-1",
            "chunk_size": 512,
            "chunk_overlap": 64,
            "top_k_dense": 8,
            "top_k_sparse": 6,
            "top_m_final": 4,
        }
    )

    assert result == {"kb_id": "kb-1", "kb_name": "Demo"}
    assert message == "创建知识库成功"
    assert provider_manager.get_provider_by_id.await_args_list == [
        call("embed-1"),
        call("rerank-1"),
    ]
    kb_manager.create_kb.assert_awaited_once_with(
        kb_name="Demo",
        description="desc",
        emoji="📚",
        embedding_provider_id="embed-1",
        rerank_provider_id="rerank-1",
        chunk_size=512,
        chunk_overlap=64,
        top_k_dense=8,
        top_k_sparse=6,
        top_m_final=4,
    )


@pytest.mark.asyncio
async def test_import_documents_schedules_background_task(monkeypatch):
    kb_helper = AsyncMock()
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)
    scheduled_tasks: list[asyncio.Task] = []
    scheduled_calls: list[dict] = []

    async def fake_background_import_task(**kwargs):
        scheduled_calls.append(kwargs)

    def fake_create_task(task_set, coro, *, name=None):
        task = asyncio.get_running_loop().create_task(coro)
        task_set.add(task)
        scheduled_tasks.append(task)
        return task

    monkeypatch.setattr(service, "background_import_task", fake_background_import_task)
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.create_tracked_task",
        fake_create_task,
    )

    result = await service.import_documents(
        {
            "kb_id": "kb-1",
            "documents": [{"file_name": "doc.txt", "chunks": ["part 1"]}],
            "batch_size": 10,
            "tasks_limit": 4,
            "max_retries": 7,
        }
    )
    await asyncio.gather(*scheduled_tasks)

    assert result["doc_count"] == 1
    assert result["task_id"] in service.task_store.tasks
    assert service.task_store.tasks[result["task_id"]].status == "pending"
    assert scheduled_calls == [
        {
            "task_id": result["task_id"],
            "kb_helper": kb_helper,
            "documents": [{"file_name": "doc.txt", "chunks": ["part 1"]}],
            "batch_size": 10,
            "tasks_limit": 4,
            "max_retries": 7,
        }
    ]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"batch_size": 0}, "batch_size"),
        ({"tasks_limit": 9}, "tasks_limit"),
        ({"max_retries": -1}, "max_retries"),
        ({"chunk_size": 0}, "chunk_size"),
        ({"chunk_size": 10, "chunk_overlap": 10}, "chunk_overlap"),
    ],
)
def test_validate_ingest_options_rejects_invalid_numeric_bounds(payload, message):
    with pytest.raises(KnowledgeBaseServiceError, match=message) as exc_info:
        KnowledgeBaseService.validate_ingest_options(payload, include_chunking=True)

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_import_documents_rejects_aggregate_source_before_task_creation(
    monkeypatch,
):
    kb_manager = MagicMock(get_kb=AsyncMock())
    service = _make_service(kb_manager=kb_manager)
    monkeypatch.setattr(knowledge_base_service, "KB_UPLOAD_MAX_BYTES", 8)

    with pytest.raises(KnowledgeBaseServiceError, match="512 MB") as exc_info:
        await service.import_documents(
            {
                "kb_id": "kb-1",
                "documents": [
                    {"file_name": "one.txt", "chunks": ["four"]},
                    {"file_name": "two.txt", "chunks": ["four"]},
                ],
            }
        )

    assert exc_info.value.status_code == 422
    kb_manager.get_kb.assert_not_awaited()
    assert service.task_store.tasks == {}


@pytest.mark.asyncio
async def test_import_documents_rejects_when_service_capacity_is_full(monkeypatch):
    kb_helper = AsyncMock()
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0

    async def blocked_background_import_task(**kwargs):
        nonlocal active
        active += 1
        if active == 2:
            started.set()
        await release.wait()

    monkeypatch.setattr(
        service,
        "background_import_task",
        blocked_background_import_task,
    )
    payload = {
        "kb_id": "kb-1",
        "documents": [{"file_name": "one.txt", "chunks": ["x"]}],
    }

    await service.import_documents(payload)
    await service.import_documents(payload)
    await asyncio.wait_for(started.wait(), timeout=1)

    with pytest.raises(KnowledgeBaseServiceError, match="capacity") as exc_info:
        await service.upload_document_from_url(
            {"kb_id": "kb-1", "url": "https://example.com/document"}
        )

    assert exc_info.value.status_code == 503
    assert len(service.task_store.tasks) == 2
    release.set()
    await asyncio.gather(*list(service._background_tasks))
    assert service._active_jobs == 0


@pytest.mark.asyncio
async def test_import_documents_releases_capacity_when_setup_is_cancelled(monkeypatch):
    kb_helper = AsyncMock()
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)
    setup_started = asyncio.Event()

    async def cancelled_init_task(*args, **kwargs):
        setup_started.set()
        await asyncio.Future()

    monkeypatch.setattr(service, "init_task", cancelled_init_task)
    task = asyncio.create_task(
        service.import_documents(
            {
                "kb_id": "kb-1",
                "documents": [{"file_name": "one.txt", "chunks": ["x"]}],
            }
        )
    )
    await setup_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert service._active_jobs == 0


@pytest.mark.asyncio
async def test_upload_document_from_url_schedules_background_task(monkeypatch):
    kb_helper = AsyncMock()
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)
    scheduled_tasks: list[asyncio.Task] = []
    scheduled_calls: list[dict] = []

    async def fake_background_upload_from_url_task(**kwargs):
        scheduled_calls.append(kwargs)

    def fake_create_task(task_set, coro, *, name=None):
        task = asyncio.get_running_loop().create_task(coro)
        task_set.add(task)
        scheduled_tasks.append(task)
        return task

    monkeypatch.setattr(
        service,
        "background_upload_from_url_task",
        fake_background_upload_from_url_task,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.create_tracked_task",
        fake_create_task,
    )

    result = await service.upload_document_from_url(
        {
            "kb_id": "kb-1",
            "url": "https://example.com/doc",
            "chunk_size": 1024,
            "chunk_overlap": 80,
            "batch_size": 16,
            "tasks_limit": 5,
            "max_retries": 6,
            "enable_cleaning": True,
            "cleaning_provider_id": "cleaner-1",
        }
    )
    await asyncio.gather(*scheduled_tasks)

    assert result["url"] == "https://example.com/doc"
    assert result["task_id"] in service.task_store.tasks
    assert service.task_store.tasks[result["task_id"]].status == "pending"
    assert scheduled_calls == [
        {
            "task_id": result["task_id"],
            "kb_helper": kb_helper,
            "url": "https://example.com/doc",
            "chunk_size": 1024,
            "chunk_overlap": 80,
            "batch_size": 16,
            "tasks_limit": 5,
            "max_retries": 6,
            "enable_cleaning": True,
            "cleaning_provider_id": "cleaner-1",
        }
    ]


@pytest.mark.asyncio
async def test_list_kbs_clamps_pagination_and_includes_init_error():
    first_kb = MagicMock(kb_id="kb-1")
    first_kb.model_dump.return_value = {"kb_id": "kb-1", "kb_name": "First"}
    second_kb = MagicMock(kb_id="kb-2")
    second_kb.model_dump.return_value = {"kb_id": "kb-2", "kb_name": "Second"}
    kb_helper = MagicMock(init_error="index load failed")
    kb_manager = MagicMock(
        list_kbs=AsyncMock(return_value=[first_kb, second_kb]),
        get_kb=AsyncMock(return_value=kb_helper),
    )
    service = _make_service(kb_manager=kb_manager)

    result = await service.list_kbs(page=0, page_size=0)

    assert result == {
        "items": [
            {
                "kb_id": "kb-1",
                "kb_name": "First",
                "init_error": "Knowledge base initialization failed",
            }
        ],
        "page": 1,
        "page_size": 1,
        "total": 2,
    }
    kb_manager.get_kb.assert_awaited_once_with("kb-1")


@pytest.mark.asyncio
async def test_update_kb_rejects_missing_identifier_and_empty_updates():
    service = _make_service()

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.update_kb({"description": "desc"})

    with pytest.raises(KnowledgeBaseServiceError, match="至少需要提供一个更新字段"):
        await service.update_kb({"kb_id": "kb-1"})


@pytest.mark.asyncio
async def test_update_kb_uses_existing_name_when_payload_omits_it():
    current_kb = MagicMock()
    current_kb.kb.kb_name = "Current Name"
    current_kb.kb.description = None
    current_kb.kb.emoji = None
    current_kb.kb.embedding_provider_id = None
    current_kb.kb.rerank_provider_id = None
    current_kb.kb.chunk_size = None
    current_kb.kb.chunk_overlap = None
    current_kb.kb.top_k_dense = None
    current_kb.kb.top_k_sparse = None
    current_kb.kb.top_m_final = None
    updated_kb = MagicMock()
    updated_kb.kb.model_dump.return_value = {"kb_id": "kb-1", "kb_name": "Current Name"}
    kb_manager = MagicMock(
        get_kb=AsyncMock(return_value=current_kb),
        update_kb=AsyncMock(return_value=updated_kb),
    )
    service = _make_service(kb_manager=kb_manager)

    result, message = await service.update_kb(
        {"kb_id": "kb-1", "description": "updated"}
    )

    assert result == {"kb_id": "kb-1", "kb_name": "Current Name"}
    assert message == "更新知识库成功"
    kb_manager.update_kb.assert_awaited_once_with(
        kb_id="kb-1",
        kb_name="Current Name",
        description="updated",
        emoji=None,
        embedding_provider_id=None,
        rerank_provider_id=None,
        chunk_size=None,
        chunk_overlap=None,
        top_k_dense=None,
        top_k_sparse=None,
        top_m_final=None,
    )


@pytest.mark.asyncio
async def test_update_kb_rejects_chunk_size_smaller_than_existing_overlap():
    current_kb = MagicMock()
    current_kb.kb.kb_name = "Current Name"
    current_kb.kb.chunk_size = 512
    current_kb.kb.chunk_overlap = 50
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=current_kb))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="chunk_overlap") as exc_info:
        await service.update_kb({"kb_id": "kb-1", "chunk_size": 50})

    assert exc_info.value.status_code == 422
    kb_manager.update_kb.assert_not_called()


@pytest.mark.asyncio
async def test_update_kb_rejects_missing_current_or_updated_kb():
    missing_current_manager = MagicMock(
        get_kb=AsyncMock(return_value=None),
        update_kb=AsyncMock(),
    )
    service = _make_service(kb_manager=missing_current_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.update_kb({"kb_id": "kb-1", "description": "updated"})

    missing_updated_manager = MagicMock(
        get_kb=AsyncMock(return_value=MagicMock(kb=MagicMock(kb_name="Current Name"))),
        update_kb=AsyncMock(return_value=None),
    )
    service = _make_service(kb_manager=missing_updated_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.update_kb({"kb_id": "kb-1", "kb_name": "Renamed"})


@pytest.mark.asyncio
async def test_list_documents_clamps_pagination_and_trims_search():
    doc = _kb_document(doc_id="doc-1", doc_name="guide.md", file_type="md")
    kb_helper = MagicMock(
        list_documents=AsyncMock(return_value=[doc]),
        count_documents=AsyncMock(return_value=3),
    )
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    result = await service.list_documents(
        kb_id="kb-1",
        page=0,
        page_size=0,
        search="  guide  ",
    )

    assert result == {
        "items": [KnowledgeBaseService.document_public_payload(doc)],
        "page": 1,
        "page_size": 1,
        "total": 3,
    }
    kb_helper.list_documents.assert_awaited_once_with(offset=0, limit=1, search="guide")
    kb_helper.count_documents.assert_awaited_once_with(search="guide")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_id", "tasks", "message"),
    [
        (None, {}, "缺少参数 task_id"),
        ("missing", {}, "找不到该任务"),
    ],
)
async def test_get_upload_progress_rejects_missing_or_unknown_task(
    task_id, tasks, message
):
    service = _make_service()

    with pytest.raises(KnowledgeBaseServiceError, match=message):
        await service.get_upload_progress(task_id)


@pytest.mark.asyncio
async def test_get_upload_progress_returns_state_specific_fields():
    service = _make_service()
    for task_id in ("processing-task", "completed-task", "failed-task"):
        await service.task_store.create_knowledge_base_task(
            task_id=task_id, operation_kind="upload", kb_id="kb-1"
        )
    await service.task_store.update_knowledge_base_task(
        task_id="processing-task",
        status="processing",
        progress={
            "status": "processing",
            "stage": "embedding",
            "current": 2,
            "total": 5,
        },
    )
    await service.task_store.update_knowledge_base_task(
        task_id="completed-task",
        status="completed",
        result={"uploaded": [{"doc_id": "doc-1"}]},
    )
    await service.task_store.update_knowledge_base_task(
        task_id="failed-task", status="failed", error="network error"
    )

    assert await service.get_upload_progress("processing-task") == {
        "task_id": "processing-task",
        "status": "processing",
        "kb_id": "kb-1",
        "progress": {
            "status": "processing",
            "stage": "embedding",
            "current": 2,
            "total": 5,
        },
    }
    assert await service.get_upload_progress("completed-task") == {
        "task_id": "completed-task",
        "status": "completed",
        "kb_id": "kb-1",
        "result": {"uploaded": [{"doc_id": "doc-1"}]},
    }
    assert await service.get_upload_progress("failed-task") == {
        "task_id": "failed-task",
        "status": "failed",
        "kb_id": "kb-1",
        "error": "network error",
    }


@pytest.mark.asyncio
async def test_list_upload_tasks_filters_active_tasks_by_knowledge_base():
    service = _make_service()
    await service.init_task(
        "kb1-active",
        operation_kind="upload",
        kb_id="kb-1",
        files=["a.md", "b.pdf"],
    )
    await service.update_progress(
        "kb1-active",
        status="processing",
        file_index=0,
        file_name="a.md",
        stage="embedding",
        current=3,
        total=6,
    )
    await service.init_task(
        "kb2-active",
        operation_kind="upload",
        kb_id="kb-2",
        files=["other.txt"],
    )
    await service.init_task(
        "kb1-done",
        operation_kind="upload",
        kb_id="kb-1",
        files=["done.txt"],
    )
    await service.set_task_result(
        "kb1-done",
        "completed",
        result={"success_count": 1, "failed_count": 0},
    )

    result = await service.list_upload_tasks("kb-1")

    assert result == {
        "items": [
            {
                "task_id": "kb1-active",
                "status": "processing",
                "kb_id": "kb-1",
                "files": ["a.md", "b.pdf"],
                "progress": {
                    "status": "processing",
                    "file_index": 0,
                    "file_name": "a.md",
                    "stage": "embedding",
                    "current": 3,
                    "total": 6,
                },
            }
        ]
    }
    assert (await service.get_upload_progress("kb1-done"))["status"] == "completed"


@pytest.mark.asyncio
async def test_list_upload_tasks_rejects_missing_knowledge_base_id():
    service = _make_service()

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.list_upload_tasks(None)


@pytest.mark.asyncio
async def test_retrieve_rejects_invalid_request_shapes():
    service = _make_service()

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 query"):
        await service.retrieve({"kb_id": "demo"})

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.retrieve({"query": "astrbot"})


@pytest.mark.asyncio
async def test_retrieve_uses_path_kb_id_and_ignores_body_kb_names():
    kb_manager = MagicMock()
    kb_manager.get_kb = AsyncMock(
        return_value=SimpleNamespace(kb=SimpleNamespace(kb_name="kb-a-name"))
    )
    kb_manager.retrieve = AsyncMock(return_value=None)
    service = _make_service(kb_manager=kb_manager)

    await service.retrieve({"query": "astrbot", "kb_id": "kb-a", "kb_names": ["kb-b"]})

    kb_manager.get_kb.assert_awaited_once_with("kb-a")
    kb_manager.retrieve.assert_awaited_once_with(
        query="astrbot",
        kb_names=["kb-a-name"],
        top_k_fusion=20,
        top_m_final=5,
        dense_weight=0.9,
    )


@pytest.mark.asyncio
async def test_retrieve_clamps_top_k():
    kb_manager = MagicMock()
    kb_manager.get_kb = AsyncMock(
        return_value=SimpleNamespace(kb=SimpleNamespace(kb_name="demo"))
    )
    kb_manager.retrieve = AsyncMock(return_value=None)
    service = _make_service(kb_manager=kb_manager)

    await service.retrieve({"query": "astrbot", "kb_id": "kb-1", "top_k": 999})

    kb_manager.retrieve.assert_awaited_once_with(
        query="astrbot",
        kb_names=["demo"],
        top_k_fusion=20,
        top_m_final=50,
        dense_weight=0.9,
    )


@pytest.mark.asyncio
async def test_retrieve_forwards_configured_dense_weight():
    kb_manager = MagicMock()
    kb_manager.get_kb = AsyncMock(
        return_value=SimpleNamespace(kb=SimpleNamespace(kb_name="demo"))
    )
    kb_manager.retrieve = AsyncMock(return_value=None)
    service = _make_service(
        kb_manager=kb_manager,
        config={"knowledge_base": {"dense_weight": 0.2, "fusion_top_k": 35}},
    )

    await service.retrieve({"query": "astrbot", "kb_id": "kb-1"})

    kb_manager.retrieve.assert_awaited_once_with(
        query="astrbot",
        kb_names=["demo"],
        top_k_fusion=35,
        top_m_final=5,
        dense_weight=0.2,
    )


@pytest.mark.asyncio
async def test_retrieve_redacts_debug_visualization_errors(monkeypatch):
    kb_manager = MagicMock(retrieve=AsyncMock(return_value=None))
    kb_manager.get_kb = AsyncMock(
        return_value=SimpleNamespace(kb=SimpleNamespace(kb_name="demo"))
    )
    service = _make_service(kb_manager=kb_manager)
    sensitive_error = (
        "api_key=top-secret Bearer token-123 password=dashboard-password "
        "https://internal.example/visualization C:\\private\\secret.txt"
    )
    logged_errors: list[tuple[object, ...]] = []

    class RecordingLogger:
        def error(self, *args: object) -> None:
            logged_errors.append(args)

    async def fake_generate_tsne_visualization(query, kb_names, manager):
        assert query == "astrbot"
        assert kb_names == ["demo"]
        assert manager is kb_manager
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.generate_tsne_visualization",
        fake_generate_tsne_visualization,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.logger",
        RecordingLogger(),
    )

    result = await service.retrieve(
        {"query": "astrbot", "kb_id": "kb-1", "top_k": 3, "debug": True}
    )

    assert result == {
        "results": [],
        "total": 0,
        "query": "astrbot",
        "visualization_error": "Visualization generation failed",
    }
    rendered_logs = " ".join(str(args) for args in logged_errors)
    for fragment in (
        "top-secret",
        "token-123",
        "dashboard-password",
        "internal.example",
        "C:\\private\\secret.txt",
    ):
        assert fragment not in rendered_logs
    kb_manager.retrieve.assert_awaited_once_with(
        query="astrbot",
        kb_names=["demo"],
        top_k_fusion=20,
        top_m_final=3,
        dense_weight=0.9,
    )


@pytest.mark.asyncio
async def test_background_upload_from_url_task_records_completed_result():
    uploaded_doc = _ingest(
        _kb_document(doc_id="doc-1", doc_name="page.md", file_type="md"),
        status="replaced",
    )
    kb_helper = MagicMock(upload_from_url=AsyncMock(return_value=uploaded_doc))
    service = _make_service()

    await service.background_upload_from_url_task(
        task_id="url-task",
        kb_helper=kb_helper,
        url="https://example.com/doc",
        chunk_size=512,
        chunk_overlap=32,
        batch_size=8,
        tasks_limit=3,
        max_retries=5,
        enable_cleaning=True,
        cleaning_provider_id="cleaner-1",
    )

    task = service.task_store.tasks["url-task"]
    assert task.status == "completed"
    assert task.result == {
        "task_id": "url-task",
        "uploaded": [
            KnowledgeBaseService.document_public_payload(uploaded_doc),
        ],
        "failed": [],
        "total": 1,
        "success_count": 1,
        "failed_count": 0,
    }
    kb_helper.upload_from_url.assert_awaited_once()
    upload_call = kb_helper.upload_from_url.await_args
    assert upload_call.kwargs["url"] == "https://example.com/doc"
    assert upload_call.kwargs["enable_cleaning"] is True
    assert upload_call.kwargs["cleaning_provider_id"] == "cleaner-1"
    assert callable(upload_call.kwargs["progress_callback"])


@pytest.mark.asyncio
async def test_background_upload_from_url_task_records_failures():
    kb_helper = MagicMock(
        upload_from_url=AsyncMock(side_effect=RuntimeError("download failed"))
    )
    service = _make_service()

    await service.background_upload_from_url_task(
        task_id="url-task-failed",
        kb_helper=kb_helper,
        url="https://example.com/doc",
        chunk_size=512,
        chunk_overlap=32,
        batch_size=8,
        tasks_limit=3,
        max_retries=5,
        enable_cleaning=False,
        cleaning_provider_id=None,
    )

    task = service.task_store.tasks["url-task-failed"]
    assert task.status == "failed"
    assert task.error == "Knowledge base task failed"


@pytest.mark.asyncio
async def test_get_kb_validates_identifier_and_missing_kb():
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=None))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.get_kb(None)

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.get_kb("kb-1")


@pytest.mark.asyncio
async def test_get_kb_stats_returns_serialized_counts_and_timestamps():
    now = datetime(2026, 7, 3, 8, 30, tzinfo=UTC)
    kb = MagicMock(
        kb_id="kb-1",
        kb_name="Demo",
        doc_count=4,
        chunk_count=9,
        created_at=now,
        updated_at=now,
    )
    kb_helper = MagicMock(kb=kb)
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    result = await service.get_kb_stats("kb-1")

    assert result == {
        "kb_id": "kb-1",
        "kb_name": "Demo",
        "doc_count": 4,
        "chunk_count": 9,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }


@pytest.mark.asyncio
async def test_get_kb_stats_rejects_missing_or_unknown_kb():
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=None))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.get_kb_stats(None)

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.get_kb_stats("kb-1")


@pytest.mark.asyncio
async def test_delete_kb_validates_identifier_and_missing_kb():
    kb_manager = MagicMock(delete_kb=AsyncMock(return_value=False))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.delete_kb({})

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.delete_kb({"kb_id": "kb-1"})


@pytest.mark.asyncio
async def test_delete_kb_returns_success_message():
    kb_manager = MagicMock(delete_kb=AsyncMock(return_value=True))
    service = _make_service(kb_manager=kb_manager)

    result, message = await service.delete_kb({"kb_id": "kb-1"})

    assert result is None
    assert message == "删除知识库成功"
    kb_manager.delete_kb.assert_awaited_once_with("kb-1")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({}, "缺少参数 kb_id"),
        ({"kb_id": "kb-1"}, "缺少参数 documents 或格式错误"),
        (
            {"kb_id": "kb-1", "documents": [object()]},
            "文档格式错误，必须包含 file_name 和 chunks",
        ),
        (
            {"kb_id": "kb-1", "documents": [{"file_name": "doc.txt", "chunks": "bad"}]},
            "chunks 必须是列表",
        ),
        (
            {"kb_id": "kb-1", "documents": [{"file_name": "doc.txt", "chunks": []}]},
            "chunks 必须是非空字符串列表",
        ),
        (
            {
                "kb_id": "kb-1",
                "documents": [{"file_name": "doc.txt", "chunks": ["ok", "  "]}],
            },
            "chunks 必须是非空字符串列表",
        ),
    ],
)
def test_validate_import_request_rejects_malformed_payloads(payload, message):
    with pytest.raises(KnowledgeBaseServiceError, match=message):
        KnowledgeBaseService.validate_import_request(payload)


def test_validate_import_request_returns_defaults_and_values():
    result = KnowledgeBaseService.validate_import_request(
        {"kb_id": "kb-1", "documents": [{"file_name": "doc.txt", "chunks": ["one"]}]}
    )

    assert result == (
        "kb-1",
        [{"file_name": "doc.txt", "chunks": ["one"]}],
        32,
        3,
        3,
    )


@pytest.mark.asyncio
async def test_upload_document_rejects_invalid_input_shapes():
    service = _make_service()

    with pytest.raises(
        KnowledgeBaseServiceError, match="Content-Type 须为 multipart/form-data"
    ):
        await service.upload_document(
            content_type="application/json",
            form_data={},
            files=[],
        )

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.upload_document(
            content_type="multipart/form-data",
            form_data={},
            files=[MagicMock(filename="doc.txt")],
        )

    with pytest.raises(KnowledgeBaseServiceError, match="缺少文件"):
        await service.upload_document(
            content_type="multipart/form-data",
            form_data={"kb_id": "kb-1"},
            files=[],
        )


@pytest.mark.asyncio
async def test_upload_document_rejects_missing_kb_after_staging_files(
    monkeypatch, tmp_path
):
    async def fake_save_upload_to_path(file, path, *, max_bytes=None, root=None):
        path.write_bytes(file.content)
        return len(file.content)

    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.save_upload_to_path",
        fake_save_upload_to_path,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.get_astrbot_temp_path",
        lambda: str(tmp_path),
    )

    kb_manager = MagicMock(get_kb=AsyncMock(return_value=None))
    service = _make_service(kb_manager=kb_manager)
    file = MagicMock(filename="guide.md", content=b"content")

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.upload_document(
            content_type="multipart/form-data",
            form_data={"kb_id": "kb-1"},
            files=[file],
        )


@pytest.mark.asyncio
async def test_upload_document_cancellation_releases_capacity_and_staging(
    monkeypatch, tmp_path
):
    save_started = asyncio.Event()

    async def blocked_save_upload_to_path(file, path, *, max_bytes=None, root=None):
        path.write_bytes(b"partial")
        save_started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.save_upload_to_path",
        blocked_save_upload_to_path,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.get_astrbot_temp_path",
        lambda: str(tmp_path),
    )
    service = _make_service()
    task = asyncio.create_task(
        service.upload_document(
            content_type="multipart/form-data",
            form_data={"kb_id": "kb-1"},
            files=[MagicMock(filename="guide.md")],
        )
    )
    await save_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert service._active_jobs == 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_document_schedules_background_task_with_sanitized_files(
    monkeypatch, tmp_path
):
    kb_helper = AsyncMock()
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)
    scheduled_tasks: list[asyncio.Task] = []
    scheduled_calls: list[dict] = []

    async def fake_save_upload_to_path(file, path, *, max_bytes=None, root=None):
        path.write_bytes(file.content)
        return len(file.content)

    async def fake_background_upload_task(**kwargs):
        scheduled_calls.append(kwargs)

    def fake_create_task(task_set, coro, *, name=None):
        task = asyncio.get_running_loop().create_task(coro)
        task_set.add(task)
        scheduled_tasks.append(task)
        return task

    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.save_upload_to_path",
        fake_save_upload_to_path,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.get_astrbot_temp_path",
        lambda: str(tmp_path),
    )
    monkeypatch.setattr(service, "background_upload_task", fake_background_upload_task)
    monkeypatch.setattr(
        "astrbot.dashboard.services.knowledge_base_service.create_tracked_task",
        fake_create_task,
    )

    result = await service.upload_document(
        content_type="multipart/form-data; boundary=test",
        form_data={
            "kb_id": "kb-1",
            "chunk_size": "1024",
            "chunk_overlap": "80",
            "batch_size": "16",
            "tasks_limit": "5",
            "max_retries": "6",
        },
        files=[
            MagicMock(filename="nested\\guide.md", content=b"guide"),
            MagicMock(filename="..", content=b"fallback"),
        ],
    )
    await asyncio.gather(*scheduled_tasks)

    assert result["file_count"] == 2
    assert result["task_id"] in service.task_store.tasks
    assert service.task_store.tasks[result["task_id"]].status == "pending"
    assert len(scheduled_calls) == 1
    scheduled_call = scheduled_calls[0]
    assert scheduled_call["task_id"] == result["task_id"]
    assert scheduled_call["kb_helper"] is kb_helper
    assert scheduled_call["chunk_size"] == 1024
    assert scheduled_call["chunk_overlap"] == 80
    assert scheduled_call["batch_size"] == 16
    assert scheduled_call["tasks_limit"] == 5
    assert scheduled_call["max_retries"] == 6

    staging_dir = scheduled_call["staging_dir"]
    assert staging_dir.parent == tmp_path
    assert staging_dir.name == f"kb_upload_{result['task_id']}"
    assert [
        {key: file_info[key] for key in ("file_name", "file_type")}
        for file_info in scheduled_call["files_to_upload"]
    ] == [
        {"file_name": "nested/guide.md", "file_type": "md"},
        {"file_name": "document", "file_type": ""},
    ]
    assert [
        file_info["temp_file_path"].read_bytes()
        for file_info in scheduled_call["files_to_upload"]
    ] == [b"guide", b"fallback"]


@pytest.mark.asyncio
async def test_get_document_validates_inputs_and_missing_entities():
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=None))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.get_document(kb_id=None, doc_id="doc-1")

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 doc_id"):
        await service.get_document(kb_id="kb-1", doc_id=None)

    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await service.get_document(kb_id="kb-1", doc_id="doc-1")

    kb_helper = MagicMock(get_document=AsyncMock(return_value=None))
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="文档不存在"):
        await service.get_document(kb_id="kb-1", doc_id="doc-1")


@pytest.mark.asyncio
async def test_get_document_returns_public_payload():
    document = _kb_document(doc_id="doc-1", doc_name="guide.md", file_type="md")
    kb_helper = MagicMock(get_document=AsyncMock(return_value=document))
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    result = await service.get_document(kb_id="kb-1", doc_id="doc-1")

    assert result == KnowledgeBaseService.document_public_payload(document)
    assert "file_path" not in result


@pytest.mark.asyncio
async def test_delete_document_and_chunk_validate_inputs_and_delegate():
    kb_helper = MagicMock(
        delete_document=AsyncMock(),
        delete_chunk=AsyncMock(),
    )
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.delete_document({"doc_id": "doc-1"})

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 doc_id"):
        await service.delete_document({"kb_id": "kb-1"})

    missing_service = _make_service(
        kb_manager=MagicMock(get_kb=AsyncMock(return_value=None))
    )
    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await missing_service.delete_document({"kb_id": "kb-1", "doc_id": "doc-1"})

    result, message = await service.delete_document(
        {"kb_id": "kb-1", "doc_id": "doc-1"}
    )
    assert result is None
    assert message == "删除文档成功"
    kb_helper.delete_document.assert_awaited_once_with("doc-1")

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 chunk_id"):
        await service.delete_chunk({"kb_id": "kb-1", "doc_id": "doc-1"})

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 doc_id"):
        await service.delete_chunk({"kb_id": "kb-1", "chunk_id": "chunk-1"})

    result, message = await service.delete_chunk(
        {"kb_id": "kb-1", "chunk_id": "chunk-1", "doc_id": "doc-1"}
    )
    assert result is None
    assert message == "删除文本块成功"
    kb_helper.delete_chunk.assert_awaited_once_with("chunk-1", "doc-1")


@pytest.mark.asyncio
async def test_list_chunks_validates_kb_and_doc_and_delegates():
    kb_helper = MagicMock(
        get_chunks_by_doc_id=AsyncMock(return_value=[{"chunk_id": "chunk-1"}]),
        get_chunk_count_by_doc_id=AsyncMock(return_value=7),
    )
    kb_manager = MagicMock(get_kb=AsyncMock(return_value=kb_helper))
    service = _make_service(kb_manager=kb_manager)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 kb_id"):
        await service.list_chunks(kb_id=None, doc_id="doc-1", page=1, page_size=5)

    with pytest.raises(KnowledgeBaseServiceError, match="缺少参数 doc_id"):
        await service.list_chunks(kb_id="kb-1", doc_id=None, page=1, page_size=5)

    missing_service = _make_service(
        kb_manager=MagicMock(get_kb=AsyncMock(return_value=None))
    )
    with pytest.raises(KnowledgeBaseServiceError, match="知识库不存在"):
        await missing_service.list_chunks(
            kb_id="kb-1", doc_id="doc-1", page=1, page_size=5
        )

    result = await service.list_chunks(
        kb_id="kb-1", doc_id="doc-1", page=2, page_size=5
    )

    assert result == {
        "items": [{"chunk_id": "chunk-1"}],
        "page": 2,
        "page_size": 5,
        "total": 7,
    }
    kb_helper.get_chunks_by_doc_id.assert_awaited_once_with(
        doc_id="doc-1",
        offset=5,
        limit=5,
    )
    kb_helper.get_chunk_count_by_doc_id.assert_awaited_once_with("doc-1")


@pytest.mark.asyncio
async def test_list_chunks_clamps_page_and_page_size():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.dashboard.services.knowledge_base_service import (
        KnowledgeBaseService,
    )

    helper = SimpleNamespace(
        get_chunks_by_doc_id=AsyncMock(return_value=[]),
        get_chunk_count_by_doc_id=AsyncMock(return_value=0),
    )
    service = KnowledgeBaseService.__new__(KnowledgeBaseService)
    service.get_kb_manager = lambda: SimpleNamespace(
        get_kb=AsyncMock(return_value=helper)
    )

    result = await service.list_chunks(
        kb_id="kb",
        doc_id="doc",
        page=0,
        page_size=10**9,
    )

    helper.get_chunks_by_doc_id.assert_awaited_once_with(
        doc_id="doc",
        offset=0,
        limit=1000,
    )
    assert result["page"] == 1
    assert result["page_size"] == 1000
