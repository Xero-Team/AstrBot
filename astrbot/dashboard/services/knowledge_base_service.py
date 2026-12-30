from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import aiofiles
from starlette.datastructures import UploadFile

from astrbot import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.db.protocols import KnowledgeBaseTaskStore
from astrbot.core.exceptions import KnowledgeBaseUploadError
from astrbot.core.knowledge_base.kb_db_sqlite import (
    file_identity_key,
    import_identity_key,
    posix_identity_input,
)
from astrbot.core.knowledge_base.kb_helper import (
    KB_SOURCE_MAX_BYTES,
    DocumentIngestResult,
)
from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager
from astrbot.core.knowledge_base.models import KBDocument
from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.task_utils import cancel_tracked_tasks, create_tracked_task
from astrbot.dashboard.schemas import KnowledgeBaseRequest
from astrbot.dashboard.upload_utils import UploadLimitError, save_upload_to_path
from astrbot.dashboard.utils import generate_tsne_visualization


class KnowledgeBaseServiceError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


_BACKGROUND_TASK_ERROR = "Knowledge base task failed"
_DOCUMENT_UPLOAD_ERROR = "Document upload failed"
_KB_INITIALIZATION_ERROR = "Knowledge base initialization failed"
_DOC_NAME_MAX_LENGTH = 255
_TASK_RETENTION = timedelta(days=7)
_MAX_TERMINAL_TASKS = 1000
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "interrupted"})
KB_UPLOAD_MAX_FILES = 100
KB_UPLOAD_MAX_BYTES = 512 * 1024 * 1024
KB_UPLOAD_MAX_PART_SIZE = 128 * 1024 * 1024
KB_MAX_ACTIVE_JOBS = 2
KB_CHUNK_SIZE_MIN = 1
KB_CHUNK_SIZE_MAX = 8192
KB_BATCH_SIZE_MIN = 1
KB_BATCH_SIZE_MAX = 128
KB_TASKS_LIMIT_MIN = 1
KB_TASKS_LIMIT_MAX = 8
KB_MAX_RETRIES_MIN = 0
KB_MAX_RETRIES_MAX = 10
_CAPACITY_UNAVAILABLE_ERROR = (
    "Knowledge base ingestion capacity is unavailable; retry later"
)


class _KnowledgeBaseJobLease:
    def __init__(self, service: KnowledgeBaseService) -> None:
        self._service = service
        self._released = False

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._service._release_job_slot()


class KnowledgeBaseService:
    def __init__(
        self,
        knowledge_base_manager: KnowledgeBaseManager,
        task_store: KnowledgeBaseTaskStore,
        config: AstrBotConfig,
    ) -> None:
        self.knowledge_base_manager = knowledge_base_manager
        self.task_store = task_store
        self.config = config
        self._background_tasks: set[asyncio.Task] = set()
        self._initialized = False
        self._initialization_lock = asyncio.Lock()
        self._active_jobs = 0
        self._job_capacity_lock = asyncio.Lock()

    @staticmethod
    def _payload(data: object) -> dict[str, Any]:
        return data if isinstance(data, dict) else {}

    @staticmethod
    def sanitize_upload_filename(filename: str | None, *, truncate: bool = True) -> str:
        """Return a document name that is safe to store as metadata.

        Nested relative paths are kept so a dropped Markdown folder still
        distinguishes ``operators/amiya.md`` from another ``amiya.md``.
        Absolute roots, drive letters, and ``..`` segments are stripped.

        Args:
            filename: Original multipart filename.
            truncate: When true, collapse names longer than 255 characters to
                the basename. Identity keys must be computed before truncation.

        Returns:
            Sanitized document name, or ``document`` when nothing usable remains.
        """
        raw = str(filename or "document").replace("\\", "/")
        parts: list[str] = []
        for part in PurePosixPath(raw).parts:
            if part in {"", ".", "..", "/"}:
                continue
            if len(part) == 2 and part[1] == ":" and part[0].isalpha():
                continue
            parts.append(part)
        if not parts:
            return "document"
        sanitized = "/".join(parts)
        if not truncate or len(sanitized) <= _DOC_NAME_MAX_LENGTH:
            return sanitized
        basename = parts[-1][:_DOC_NAME_MAX_LENGTH]
        return basename or "document"

    @staticmethod
    def file_identity_key_for(filename: str | None) -> str:
        posix = posix_identity_input(filename or "") or "document"
        return file_identity_key(posix)

    @staticmethod
    def import_identity_key_for(filename: str | None) -> str:
        posix = posix_identity_input(filename or "") or "document"
        return import_identity_key(posix)

    @staticmethod
    def document_public_payload(
        result: object,
        *,
        ingest_status: str | None = None,
    ) -> dict[str, Any]:
        """Serialize a document for API and task payloads without ``file_path``."""
        status = ingest_status
        document = result
        if isinstance(result, DocumentIngestResult):
            status = result.ingest_status
            document = result.document
        if not isinstance(document, KBDocument):
            raise TypeError("document payload requires KBDocument")
        payload: dict[str, Any] = {
            "doc_id": document.doc_id,
            "kb_id": document.kb_id,
            "doc_name": document.doc_name,
            "file_type": document.file_type,
            "file_size": document.file_size,
            "chunk_count": document.chunk_count,
            "media_count": document.media_count,
            "identity_key": document.identity_key,
            "content_hash": document.content_hash,
            "source_kind": document.source_kind,
            "source_url": document.source_url,
            "source_stored": bool(document.file_path),
            "created_at": document.created_at,
            "updated_at": document.updated_at,
        }
        if status is not None:
            payload["ingest_status"] = status
        return payload

    @staticmethod
    def _canonical_kb_payload(data: object) -> dict[str, Any]:
        """Normalize knowledge base create/update payloads.

        Uses KnowledgeBaseRequest while preserving operational fields
        like ``kb_id``.
        """
        raw = KnowledgeBaseService._payload(data)
        canonical = KnowledgeBaseRequest(**raw).canonical_payload()
        raw.update(canonical)
        return raw

    def get_kb_manager(self):
        return self.knowledge_base_manager

    def _get_background_tasks(self) -> set[asyncio.Task]:
        task_set = getattr(self, "_background_tasks", None)
        if task_set is None:
            task_set = set()
            self._background_tasks = task_set
        return task_set

    def _get_job_capacity_lock(self) -> asyncio.Lock:
        lock = getattr(self, "_job_capacity_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._job_capacity_lock = lock
        return lock

    async def _try_acquire_job_slot(self) -> _KnowledgeBaseJobLease:
        async with self._get_job_capacity_lock():
            active_jobs = getattr(self, "_active_jobs", 0)
            if active_jobs >= KB_MAX_ACTIVE_JOBS:
                raise KnowledgeBaseServiceError(
                    _CAPACITY_UNAVAILABLE_ERROR,
                    status_code=503,
                )
            self._active_jobs = active_jobs + 1
        return _KnowledgeBaseJobLease(self)

    async def acquire_ingestion_slot(self) -> _KnowledgeBaseJobLease:
        """Reserve service-wide capacity before an ingestion request is read."""
        return await self._try_acquire_job_slot()

    async def _release_job_slot(self) -> None:
        async with self._get_job_capacity_lock():
            self._active_jobs = max(getattr(self, "_active_jobs", 1) - 1, 0)

    def _schedule_background_job(
        self,
        *,
        lease: _KnowledgeBaseJobLease,
        coroutine,
        name: str,
    ) -> None:
        async def _run() -> None:
            try:
                await coroutine
            finally:
                await lease.release()

        runner = _run()
        try:
            create_tracked_task(self._get_background_tasks(), runner, name=name)
        except Exception:
            runner.close()
            close = getattr(coroutine, "close", None)
            if close is not None:
                close()
            raise

    async def shutdown(self) -> None:
        """Cancel owned ingestion work and make unfinished tasks observable."""
        await cancel_tracked_tasks(self._get_background_tasks())
        await self.task_store.interrupt_active_knowledge_base_tasks()
        await self._prune_terminal_tasks()

    @staticmethod
    def _parse_ingest_int(
        value: Any,
        *,
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        if value is None or value == "":
            return default
        if isinstance(value, bool):
            raise KnowledgeBaseServiceError(f"Invalid {name}", status_code=422)
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise KnowledgeBaseServiceError(f"Invalid {name}", status_code=422) from exc
        if not minimum <= parsed <= maximum:
            raise KnowledgeBaseServiceError(f"Invalid {name}", status_code=422)
        return parsed

    @classmethod
    def validate_ingest_options(
        cls,
        data: dict[str, Any],
        *,
        include_chunking: bool,
        defaults: dict[str, int] | None = None,
    ) -> dict[str, int]:
        defaults = defaults or {}
        options = {
            "batch_size": cls._parse_ingest_int(
                data.get("batch_size"),
                name="batch_size",
                default=defaults.get("batch_size", 32),
                minimum=KB_BATCH_SIZE_MIN,
                maximum=KB_BATCH_SIZE_MAX,
            ),
            "tasks_limit": cls._parse_ingest_int(
                data.get("tasks_limit"),
                name="tasks_limit",
                default=defaults.get("tasks_limit", 3),
                minimum=KB_TASKS_LIMIT_MIN,
                maximum=KB_TASKS_LIMIT_MAX,
            ),
            "max_retries": cls._parse_ingest_int(
                data.get("max_retries"),
                name="max_retries",
                default=defaults.get("max_retries", 3),
                minimum=KB_MAX_RETRIES_MIN,
                maximum=KB_MAX_RETRIES_MAX,
            ),
        }
        if not include_chunking:
            return options
        chunk_size = cls._parse_ingest_int(
            data.get("chunk_size"),
            name="chunk_size",
            default=defaults.get("chunk_size", 512),
            minimum=KB_CHUNK_SIZE_MIN,
            maximum=KB_CHUNK_SIZE_MAX,
        )
        chunk_overlap = cls._parse_ingest_int(
            data.get("chunk_overlap"),
            name="chunk_overlap",
            default=defaults.get("chunk_overlap", 50),
            minimum=0,
            maximum=KB_CHUNK_SIZE_MAX - 1,
        )
        if chunk_overlap >= chunk_size:
            raise KnowledgeBaseServiceError("Invalid chunk_overlap", status_code=422)
        return {"chunk_size": chunk_size, "chunk_overlap": chunk_overlap, **options}

    async def _prune_terminal_tasks(self) -> None:
        """Retain only the configured age and count of terminal task records."""
        await self.task_store.prune_knowledge_base_tasks(
            older_than=datetime.now(UTC) - _TASK_RETENTION,
            max_records=_MAX_TERMINAL_TASKS,
        )

    async def _ensure_task_lifecycle(self) -> None:
        if getattr(self, "_initialized", False):
            return
        lock = getattr(self, "_initialization_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._initialization_lock = lock
        async with lock:
            if getattr(self, "_initialized", False):
                return
            await self.task_store.interrupt_active_knowledge_base_tasks()
            await self._prune_terminal_tasks()
            self._initialized = True

    async def init_task(
        self,
        task_id: str,
        *,
        operation_kind: str,
        kb_id: str,
        files: Sequence[str] | None = None,
    ) -> None:
        await self._ensure_task_lifecycle()
        await self.task_store.create_knowledge_base_task(
            task_id=task_id,
            operation_kind=operation_kind,
            kb_id=kb_id,
            files=list(files) if files is not None else None,
        )

    async def set_task_result(
        self,
        task_id: str,
        status: str,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        task = await self.task_store.get_knowledge_base_task(task_id)
        progress = dict(task.progress) if task is not None else None
        if progress is not None:
            progress["status"] = status
        await self.task_store.update_knowledge_base_task(
            task_id=task_id,
            status=status,
            progress=progress,
            result=result,
            error=error,
        )
        if status in _TERMINAL_TASK_STATUSES:
            await self._prune_terminal_tasks()

    async def update_progress(
        self,
        task_id: str,
        *,
        status: str | None = None,
        file_index: int | None = None,
        file_name: str | None = None,
        stage: str | None = None,
        current: int | None = None,
        total: int | None = None,
    ) -> None:
        task = await self.task_store.get_knowledge_base_task(task_id)
        if task is None:
            return
        progress = dict(task.progress)
        if status is not None:
            progress["status"] = status
        if file_index is not None:
            progress["file_index"] = file_index
        if file_name is not None:
            progress["file_name"] = file_name
        if stage is not None:
            progress["stage"] = stage
        if current is not None:
            progress["current"] = current
        if total is not None:
            progress["total"] = total
        await self.task_store.update_knowledge_base_task(
            task_id=task_id,
            status=progress.get("status", task.status),
            progress=progress,
        )

    def make_progress_callback(self, task_id: str, file_idx: int, file_name: str):
        async def _callback(stage: str, current: int, total: int) -> None:
            await self.update_progress(
                task_id,
                status="processing",
                file_index=file_idx,
                file_name=file_name,
                stage=stage,
                current=current,
                total=total,
            )

        return _callback

    @staticmethod
    def format_failed_doc_error(file_name: str, error: Exception) -> str:
        if isinstance(error, KnowledgeBaseUploadError):
            message = error.user_message.strip()
            if message:
                return (
                    message
                    if message.startswith(file_name)
                    else f"{file_name}: {message}"
                )
        message = _DOCUMENT_UPLOAD_ERROR
        return f"{file_name}: {message}"

    @staticmethod
    def _cleanup_upload_staging_dir(staging_dir: Path) -> None:
        """Remove a knowledge base upload staging directory.

        Args:
            staging_dir: Task-specific temporary directory to remove.
        """
        try:
            shutil.rmtree(staging_dir)
        except FileNotFoundError:
            # A missing staging directory is already clean.
            pass
        except OSError as exc:
            logger.warning(
                "Failed to clean knowledge base upload staging directory %s: %s",
                staging_dir,
                safe_error("", exc),
            )

    async def background_upload_task(
        self,
        task_id: str,
        kb_helper,
        files_to_upload: list[dict[str, Any]],
        staging_dir: Path,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
    ) -> None:
        try:
            initial_progress: dict[str, Any] = {
                "status": "processing",
                "file_index": 0,
                "file_total": len(files_to_upload),
                "stage": "waiting",
                "current": 0,
                "total": 100,
            }
            if files_to_upload:
                initial_progress["file_name"] = files_to_upload[0]["file_name"]
            await self.task_store.update_knowledge_base_task(
                task_id=task_id,
                status="processing",
                progress=initial_progress,
            )

            uploaded_docs = []
            failed_docs = []

            for file_idx, file_info in enumerate(files_to_upload):
                file_content = None
                try:
                    temp_file_path = Path(file_info["temp_file_path"])
                    async with aiofiles.open(temp_file_path, "rb") as file_obj:
                        file_content = await file_obj.read()
                    await self.update_progress(
                        task_id,
                        status="processing",
                        file_index=file_idx,
                        file_name=file_info["file_name"],
                        stage="parsing",
                        current=0,
                        total=100,
                    )
                    progress_callback = self.make_progress_callback(
                        task_id, file_idx, file_info["file_name"]
                    )
                    if len(file_content) > KB_SOURCE_MAX_BYTES:
                        raise KnowledgeBaseUploadError(
                            stage="validation",
                            user_message="Document exceeds the 128 MB size limit.",
                        )
                    doc = await kb_helper.upload_document(
                        file_name=file_info["file_name"],
                        file_content=file_content,
                        file_type=file_info["file_type"],
                        chunk_size=chunk_size,
                        chunk_overlap=chunk_overlap,
                        batch_size=batch_size,
                        tasks_limit=tasks_limit,
                        max_retries=max_retries,
                        progress_callback=progress_callback,
                        identity_key=file_info.get("identity_key"),
                        source_kind=file_info.get("source_kind") or "file",
                    )
                    uploaded_docs.append(self.document_public_payload(doc))
                except Exception as exc:
                    logger.error(
                        "上传文档 %s 失败: %s",
                        file_info["file_name"],
                        safe_error("", exc),
                    )
                    failed_docs.append(
                        {
                            "file_name": file_info["file_name"],
                            "error": self.format_failed_doc_error(
                                file_info["file_name"], exc
                            ),
                        },
                    )
                finally:
                    file_content = None
                    Path(file_info["temp_file_path"]).unlink(missing_ok=True)

            await self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": uploaded_docs,
                    "failed": failed_docs,
                    "total": len(files_to_upload),
                    "success_count": len(uploaded_docs),
                    "failed_count": len(failed_docs),
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "后台上传任务 %s 失败: %s",
                task_id,
                safe_error("", exc),
            )
            await self.set_task_result(task_id, "failed", error=_BACKGROUND_TASK_ERROR)
        finally:
            self._cleanup_upload_staging_dir(staging_dir)

    async def background_import_task(
        self,
        task_id: str,
        kb_helper,
        documents: list[dict[str, Any]],
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
    ) -> None:
        try:
            initial_progress: dict[str, Any] = {
                "status": "processing",
                "file_index": 0,
                "file_total": len(documents),
                "stage": "waiting",
                "current": 0,
                "total": 100,
            }
            if documents and isinstance(documents[0], dict):
                initial_progress["file_name"] = documents[0].get(
                    "file_name", "imported_doc_0"
                )
            await self.task_store.update_knowledge_base_task(
                task_id=task_id,
                status="processing",
                progress=initial_progress,
            )

            uploaded_docs = []
            failed_docs = []

            for file_idx, doc_info in enumerate(documents):
                file_name = doc_info.get("file_name", f"imported_doc_{file_idx}")
                chunks = doc_info.get("chunks", [])

                try:
                    await self.update_progress(
                        task_id,
                        status="processing",
                        file_index=file_idx,
                        file_name=file_name,
                        stage="importing",
                        current=0,
                        total=100,
                    )
                    progress_callback = self.make_progress_callback(
                        task_id, file_idx, file_name
                    )
                    identity_name = str(doc_info.get("file_name") or file_name)
                    display_name = self.sanitize_upload_filename(identity_name)
                    joined = "".join(f"{len(chunk)}\n{chunk}" for chunk in chunks)
                    if len(joined.encode("utf-8")) > KB_SOURCE_MAX_BYTES:
                        raise KnowledgeBaseUploadError(
                            stage="validation",
                            user_message="Document exceeds the 128 MB size limit.",
                        )
                    doc = await kb_helper.upload_document(
                        file_name=display_name,
                        file_content=None,
                        file_type=doc_info.get("file_type")
                        or (
                            display_name.rsplit(".", 1)[-1].lower()
                            if "." in display_name
                            else "txt"
                        ),
                        batch_size=batch_size,
                        tasks_limit=tasks_limit,
                        max_retries=max_retries,
                        progress_callback=progress_callback,
                        pre_chunked_text=chunks,
                        identity_key=self.import_identity_key_for(identity_name),
                        source_kind="import",
                    )
                    uploaded_docs.append(self.document_public_payload(doc))
                except Exception as exc:
                    logger.error(
                        "导入文档 %s 失败: %s",
                        file_name,
                        safe_error("", exc),
                    )
                    failed_docs.append(
                        {
                            "file_name": file_name,
                            "error": self.format_failed_doc_error(file_name, exc),
                        },
                    )

            await self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": uploaded_docs,
                    "failed": failed_docs,
                    "total": len(documents),
                    "success_count": len(uploaded_docs),
                    "failed_count": len(failed_docs),
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "后台导入任务 %s 失败: %s",
                task_id,
                safe_error("", exc),
            )
            await self.set_task_result(task_id, "failed", error=_BACKGROUND_TASK_ERROR)

    async def list_kbs(self, *, page: int, page_size: int) -> dict[str, Any]:
        kb_manager = self.get_kb_manager()
        kbs = await kb_manager.list_kbs()
        total = len(kbs)

        # Clamp page and page_size to at least 1 before calculating offsets/slices.
        page = max(page, 1)
        page_size = max(page_size, 1)
        start = (page - 1) * page_size
        end = start + page_size
        paged_kbs = kbs[start:end]

        kb_list = []
        for kb in paged_kbs:
            kb_dict = kb.model_dump()
            kb_helper = await kb_manager.get_kb(kb.kb_id)
            if kb_helper and kb_helper.init_error:
                kb_dict["init_error"] = _KB_INITIALIZATION_ERROR
            kb_list.append(kb_dict)

        return {"items": kb_list, "page": page, "page_size": page_size, "total": total}

    async def create_kb(self, data: object) -> tuple[dict[str, Any], str]:
        kb_manager = self.get_kb_manager()
        payload = self._canonical_kb_payload(data)
        chunking = (
            self.validate_ingest_options(payload, include_chunking=True)
            if {"chunk_size", "chunk_overlap"}.intersection(payload)
            else None
        )
        kb_name = payload.get("kb_name")
        if not kb_name:
            raise KnowledgeBaseServiceError("知识库名称不能为空")

        embedding_provider_id = payload.get("embedding_provider_id")
        rerank_provider_id = payload.get("rerank_provider_id")

        if not embedding_provider_id:
            raise KnowledgeBaseServiceError("缺少参数 embedding_provider_id")
        provider = await kb_manager.provider_manager.get_provider_by_id(
            embedding_provider_id,
        )
        if not provider or not isinstance(provider, EmbeddingProvider):
            raise KnowledgeBaseServiceError(
                f"嵌入模型不存在或类型错误({type(provider)})"
            )
        try:
            vec = await provider.get_embedding("astrbot")
            if len(vec) != provider.get_dim():
                raise ValueError(
                    f"嵌入向量维度不匹配，实际是 {len(vec)}，然而配置是 {provider.get_dim()}",
                )
        except Exception as exc:
            logger.error("知识库嵌入模型验证失败: %s", safe_error("", exc))
            raise KnowledgeBaseServiceError("测试嵌入模型失败") from exc

        if rerank_provider_id:
            rerank_provider = await kb_manager.provider_manager.get_provider_by_id(
                rerank_provider_id,
            )
            if not isinstance(rerank_provider, RerankProvider):
                raise KnowledgeBaseServiceError("重排序模型不存在")
            try:
                result = await rerank_provider.rerank(
                    query="astrbot",
                    documents=["astrbot knowledge base"],
                )
                if not result:
                    raise ValueError("重排序模型返回结果异常")
            except Exception as exc:
                logger.error("知识库重排序模型验证失败: %s", safe_error("", exc))
                raise KnowledgeBaseServiceError("测试重排序模型失败") from exc

        kb_helper = await kb_manager.create_kb(
            kb_name=kb_name,
            description=payload.get("description"),
            emoji=payload.get("emoji"),
            embedding_provider_id=embedding_provider_id,
            rerank_provider_id=rerank_provider_id,
            chunk_size=chunking["chunk_size"]
            if chunking
            else payload.get("chunk_size"),
            chunk_overlap=(
                chunking["chunk_overlap"] if chunking else payload.get("chunk_overlap")
            ),
            top_k_dense=payload.get("top_k_dense"),
            top_k_sparse=payload.get("top_k_sparse"),
            top_m_final=payload.get("top_m_final"),
        )
        return kb_helper.kb.model_dump(), "创建知识库成功"

    async def get_kb(self, kb_id: str | None) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        return kb_helper.kb.model_dump()

    async def update_kb(self, data: object) -> tuple[dict[str, Any], str]:
        payload = self._canonical_kb_payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        update_keys = [
            "kb_name",
            "description",
            "emoji",
            "embedding_provider_id",
            "rerank_provider_id",
            "chunk_size",
            "chunk_overlap",
            "top_k_dense",
            "top_k_sparse",
            "top_m_final",
        ]
        provided_updates = {key: payload[key] for key in update_keys if key in payload}
        if not provided_updates:
            raise KnowledgeBaseServiceError("至少需要提供一个更新字段")

        current_kb = await self.get_kb_manager().get_kb(kb_id)
        if not current_kb:
            raise KnowledgeBaseServiceError("知识库不存在")
        current = current_kb.kb
        chunking = None
        if {"chunk_size", "chunk_overlap"}.intersection(provided_updates):
            chunking = self.validate_ingest_options(
                provided_updates,
                include_chunking=True,
                defaults={
                    "chunk_size": (
                        current.chunk_size
                        if isinstance(current.chunk_size, int)
                        else 512
                    ),
                    "chunk_overlap": (
                        current.chunk_overlap
                        if isinstance(current.chunk_overlap, int)
                        else 50
                    ),
                },
            )
        kb_helper = await self.get_kb_manager().update_kb(
            kb_id=kb_id,
            kb_name=provided_updates.get("kb_name", current.kb_name),
            description=provided_updates.get("description", current.description),
            emoji=provided_updates.get("emoji", current.emoji),
            embedding_provider_id=provided_updates.get(
                "embedding_provider_id",
                current.embedding_provider_id,
            ),
            rerank_provider_id=provided_updates.get(
                "rerank_provider_id",
                current.rerank_provider_id,
            ),
            chunk_size=chunking["chunk_size"] if chunking else current.chunk_size,
            chunk_overlap=(
                chunking["chunk_overlap"] if chunking else current.chunk_overlap
            ),
            top_k_dense=provided_updates.get("top_k_dense", current.top_k_dense),
            top_k_sparse=provided_updates.get("top_k_sparse", current.top_k_sparse),
            top_m_final=provided_updates.get("top_m_final", current.top_m_final),
        )
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        return kb_helper.kb.model_dump(), "更新知识库成功"

    async def delete_kb(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        success = await self.get_kb_manager().delete_kb(kb_id)
        if not success:
            raise KnowledgeBaseServiceError("知识库不存在")
        return None, "删除知识库成功"

    async def get_kb_stats(self, kb_id: str | None) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        kb = kb_helper.kb
        return {
            "kb_id": kb.kb_id,
            "kb_name": kb.kb_name,
            "doc_count": kb.doc_count,
            "chunk_count": kb.chunk_count,
            "created_at": kb.created_at.isoformat(),
            "updated_at": kb.updated_at.isoformat(),
        }

    async def list_documents(
        self,
        *,
        kb_id: str | None,
        page: int,
        page_size: int,
        search: str | None = None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        if search is not None:
            search = search.strip()
            if not search:
                search = None

        page = max(page, 1)
        page_size = max(page_size, 1)
        offset = (page - 1) * page_size
        doc_list = await kb_helper.list_documents(
            offset=offset,
            limit=page_size,
            search=search,
        )
        total = await kb_helper.count_documents(search=search)
        return {
            "items": [self.document_public_payload(doc) for doc in doc_list],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    async def upload_document(
        self,
        *,
        content_type: str | None,
        form_data,
        files: Sequence[UploadFile],
        lease: _KnowledgeBaseJobLease | None = None,
    ) -> dict[str, Any]:
        if content_type and "multipart/form-data" not in content_type:
            raise KnowledgeBaseServiceError("Content-Type 须为 multipart/form-data")

        kb_id = form_data.get("kb_id")
        options = self.validate_ingest_options(form_data, include_chunking=True)
        chunk_size = options["chunk_size"]
        chunk_overlap = options["chunk_overlap"]
        batch_size = options["batch_size"]
        tasks_limit = options["tasks_limit"]
        max_retries = options["max_retries"]
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        if not files:
            raise KnowledgeBaseServiceError("缺少文件")
        if len(files) > KB_UPLOAD_MAX_FILES:
            raise KnowledgeBaseServiceError("Too many files", status_code=422)

        lease = lease or await self._try_acquire_job_slot()
        staging_dir: Path | None = None
        lease_handed_off = False
        try:
            temp_root = Path(get_astrbot_temp_path())
            temp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            task_id = str(uuid.uuid4())
            staging_dir = temp_root / f"kb_upload_{task_id}"
            staging_dir.mkdir(mode=0o700)
            files_to_upload = []
            total_bytes = 0
            for file in files:
                identity_key = self.file_identity_key_for(file.filename)
                file_name = self.sanitize_upload_filename(file.filename)
                stored_name = Path(file_name).name or "document"
                temp_file_path = staging_dir / f"{uuid.uuid4()}_{stored_name}"
                file_type = (
                    stored_name.rsplit(".", 1)[-1].lower() if "." in stored_name else ""
                )
                files_to_upload.append(
                    {
                        "file_name": file_name,
                        "identity_key": identity_key,
                        "source_kind": "file",
                        "temp_file_path": temp_file_path,
                        "file_type": file_type,
                    },
                )
                try:
                    written_bytes = await save_upload_to_path(
                        file,
                        temp_file_path,
                        root=staging_dir,
                        max_bytes=min(
                            KB_UPLOAD_MAX_PART_SIZE,
                            KB_UPLOAD_MAX_BYTES - total_bytes,
                        ),
                    )
                except UploadLimitError as exc:
                    raise KnowledgeBaseServiceError(
                        "Upload exceeds request size limit", status_code=422
                    ) from exc
                total_bytes += written_bytes
            kb_helper = await self.get_kb_manager().get_kb(kb_id)
            if not kb_helper:
                raise KnowledgeBaseServiceError("知识库不存在")
            await self.init_task(
                task_id,
                operation_kind="upload",
                kb_id=kb_id,
                files=[file_info["file_name"] for file_info in files_to_upload],
            )
            self._schedule_background_job(
                lease=lease,
                coroutine=self.background_upload_task(
                    task_id=task_id,
                    kb_helper=kb_helper,
                    files_to_upload=files_to_upload,
                    staging_dir=staging_dir,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    batch_size=batch_size,
                    tasks_limit=tasks_limit,
                    max_retries=max_retries,
                ),
                name=f"kb-upload:{task_id}",
            )
            lease_handed_off = True
        finally:
            if not lease_handed_off:
                if staging_dir is not None:
                    self._cleanup_upload_staging_dir(staging_dir)
                await lease.release()
        return {
            "task_id": task_id,
            "file_count": len(files_to_upload),
            "message": "task created, processing in background",
        }

    @staticmethod
    def validate_import_request(data: dict[str, Any]):
        kb_id = data.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        documents = data.get("documents")
        if not documents or not isinstance(documents, list):
            raise KnowledgeBaseServiceError("缺少参数 documents 或格式错误")

        if len(documents) > KB_UPLOAD_MAX_FILES:
            raise KnowledgeBaseServiceError("Too many documents", status_code=422)

        total_bytes = 0
        for doc in documents:
            if (
                not isinstance(doc, dict)
                or "file_name" not in doc
                or "chunks" not in doc
            ):
                raise KnowledgeBaseServiceError(
                    "文档格式错误，必须包含 file_name 和 chunks"
                )
            if not isinstance(doc["chunks"], list):
                raise KnowledgeBaseServiceError("chunks 必须是列表")
            if not doc["chunks"]:
                raise KnowledgeBaseServiceError(
                    "chunks 必须是非空字符串列表", status_code=422
                )
            if not all(
                isinstance(chunk, str) and chunk.strip() for chunk in doc["chunks"]
            ):
                raise KnowledgeBaseServiceError("chunks 必须是非空字符串列表")
            source_bytes = "".join(
                f"{len(chunk)}\n{chunk}" for chunk in doc["chunks"]
            ).encode("utf-8")
            if len(source_bytes) > KB_SOURCE_MAX_BYTES:
                raise KnowledgeBaseServiceError(
                    "Document exceeds the 128 MB size limit.", status_code=422
                )
            total_bytes += len(source_bytes)
            if total_bytes > KB_UPLOAD_MAX_BYTES:
                raise KnowledgeBaseServiceError(
                    "Knowledge base import exceeds the 512 MB request limit.",
                    status_code=422,
                )

        options = KnowledgeBaseService.validate_ingest_options(
            data,
            include_chunking=False,
        )

        return (
            kb_id,
            documents,
            options["batch_size"],
            options["tasks_limit"],
            options["max_retries"],
        )

    async def import_documents(
        self,
        data: object,
        *,
        lease: _KnowledgeBaseJobLease | None = None,
    ) -> dict[str, Any]:
        payload = self._payload(data)
        kb_id, documents, batch_size, tasks_limit, max_retries = (
            self.validate_import_request(payload)
        )

        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        lease = lease or await self._try_acquire_job_slot()
        task_id = str(uuid.uuid4())
        lease_handed_off = False
        try:
            await self.init_task(
                task_id,
                operation_kind="import",
                kb_id=kb_id,
                files=[
                    doc.get("file_name", f"imported_doc_{idx}")
                    for idx, doc in enumerate(documents)
                ],
            )
            self._schedule_background_job(
                lease=lease,
                coroutine=self.background_import_task(
                    task_id=task_id,
                    kb_helper=kb_helper,
                    documents=documents,
                    batch_size=batch_size,
                    tasks_limit=tasks_limit,
                    max_retries=max_retries,
                ),
                name=f"kb-import:{task_id}",
            )
            lease_handed_off = True
        finally:
            if not lease_handed_off:
                await lease.release()
        return {
            "task_id": task_id,
            "doc_count": len(documents),
            "message": "import task created, processing in background",
        }

    @staticmethod
    def _serialize_task(task_info: Any) -> dict[str, Any]:
        status = task_info.status
        response_data: dict[str, Any] = {
            "task_id": task_info.task_id,
            "status": status,
        }
        if task_info.kb_id:
            response_data["kb_id"] = task_info.kb_id
        if task_info.files:
            response_data["files"] = list(task_info.files)
        if status == "processing":
            response_data["progress"] = task_info.progress
        if status == "completed":
            response_data["result"] = task_info.result
        if status in {"failed", "interrupted"}:
            response_data["error"] = task_info.error
        return response_data

    async def get_upload_progress(self, task_id: str | None) -> dict[str, Any]:
        if not task_id:
            raise KnowledgeBaseServiceError("缺少参数 task_id")
        await self._ensure_task_lifecycle()
        task_info = await self.task_store.get_knowledge_base_task(task_id)
        if task_info is None:
            raise KnowledgeBaseServiceError("找不到该任务")
        return self._serialize_task(task_info)

    async def list_upload_tasks(self, kb_id: str | None) -> dict[str, Any]:
        """List active upload tasks for one knowledge base.

        Args:
            kb_id: Knowledge base ID to filter active tasks by.

        Returns:
            Dictionary with an ``items`` list of active task payloads carrying
            their ordered file lists and latest progress snapshots.

        Raises:
            KnowledgeBaseServiceError: If ``kb_id`` is missing or empty.
        """
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        await self._ensure_task_lifecycle()
        tasks = await self.task_store.list_active_knowledge_base_tasks(kb_id=kb_id)
        return {"items": [self._serialize_task(task) for task in tasks]}

    async def get_document(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        doc = await kb_helper.get_document(doc_id)
        if not doc:
            raise KnowledgeBaseServiceError("文档不存在")
        return self.document_public_payload(doc)

    async def delete_document(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        doc_id = payload.get("doc_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        await kb_helper.delete_document(doc_id)
        return None, "删除文档成功"

    async def reindex_document(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id", status_code=400)
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id", status_code=400)
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在", status_code=400)
        try:
            result = await kb_helper.reindex_document(doc_id)
        except KnowledgeBaseUploadError as exc:
            raise KnowledgeBaseServiceError(
                exc.user_message,
                status_code=400,
            ) from exc
        return self.document_public_payload(result)

    async def delete_chunk(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        chunk_id = payload.get("chunk_id")
        doc_id = payload.get("doc_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not chunk_id:
            raise KnowledgeBaseServiceError("缺少参数 chunk_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        await kb_helper.delete_chunk(chunk_id, doc_id)
        return None, "删除文本块成功"

    async def list_chunks(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        page = max(page, 1)
        page_size = min(max(page_size, 1), 1000)
        offset = (page - 1) * page_size
        return {
            "items": await kb_helper.get_chunks_by_doc_id(
                doc_id=doc_id,
                offset=offset,
                limit=page_size,
            ),
            "page": page,
            "page_size": page_size,
            "total": await kb_helper.get_chunk_count_by_doc_id(doc_id),
        }

    async def retrieve(self, data: object) -> dict[str, Any]:
        payload = self._payload(data)
        query = str(payload.get("query") or "").strip()
        kb_id = str(payload.get("kb_id") or "").strip()
        debug = bool(payload.get("debug", False))

        if not query:
            raise KnowledgeBaseServiceError("缺少参数 query")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        top_k_value = payload.get("top_k", 5)
        if not isinstance(top_k_value, int) or isinstance(top_k_value, bool):
            raise KnowledgeBaseServiceError("参数 top_k 格式错误")
        top_k = max(1, min(top_k_value, 50))

        kb_manager = self.get_kb_manager()
        kb_helper = await kb_manager.get_kb(kb_id)
        if kb_helper is None:
            raise KnowledgeBaseServiceError("知识库不存在", status_code=404)
        kb_name = str(kb_helper.kb.kb_name or "").strip()
        if not kb_name:
            raise KnowledgeBaseServiceError("知识库名称无效")
        kb_names = [kb_name]

        kb_config = self.config.get("knowledge_base") or {}
        results = await kb_manager.retrieve(
            query=query,
            kb_names=kb_names,
            top_k_fusion=kb_config.get("fusion_top_k", 20),
            top_m_final=top_k,
            dense_weight=kb_config.get("dense_weight", 0.9),
        )
        result_list = results["results"] if results else []
        response_data = {
            "results": result_list,
            "total": len(result_list),
            "query": query,
        }

        if debug:
            try:
                img_base64 = await generate_tsne_visualization(
                    query,
                    kb_names,
                    kb_manager,
                )
                if img_base64:
                    response_data["visualization"] = img_base64
            except Exception as exc:
                logger.error("生成 t-SNE 可视化失败: %s", safe_error("", exc))
                response_data["visualization_error"] = "Visualization generation failed"

        return response_data

    async def upload_document_from_url(self, data: object) -> dict[str, Any]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        url = payload.get("url")
        if not url:
            raise KnowledgeBaseServiceError("缺少参数 url")
        options = self.validate_ingest_options(payload, include_chunking=True)

        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        lease = await self._try_acquire_job_slot()
        task_id = str(uuid.uuid4())
        lease_handed_off = False
        try:
            await self.init_task(
                task_id,
                operation_kind="url_import",
                kb_id=kb_id,
                files=[url],
            )
            self._schedule_background_job(
                lease=lease,
                coroutine=self.background_upload_from_url_task(
                    task_id=task_id,
                    kb_helper=kb_helper,
                    url=url,
                    chunk_size=options["chunk_size"],
                    chunk_overlap=options["chunk_overlap"],
                    batch_size=options["batch_size"],
                    tasks_limit=options["tasks_limit"],
                    max_retries=options["max_retries"],
                    enable_cleaning=payload.get("enable_cleaning", False),
                    cleaning_provider_id=payload.get("cleaning_provider_id"),
                ),
                name=f"kb-upload-url:{task_id}",
            )
            lease_handed_off = True
        finally:
            if not lease_handed_off:
                await lease.release()
        return {
            "task_id": task_id,
            "url": url,
            "message": "URL upload task created, processing in background",
        }

    async def background_upload_from_url_task(
        self,
        task_id: str,
        kb_helper,
        url: str,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        enable_cleaning: bool,
        cleaning_provider_id: str | None,
    ) -> None:
        try:
            await self.task_store.update_knowledge_base_task(
                task_id=task_id,
                status="processing",
                progress={
                    "status": "processing",
                    "file_index": 0,
                    "file_total": 1,
                    "file_name": f"URL: {url}",
                    "stage": "extracting",
                    "current": 0,
                    "total": 100,
                },
            )
            progress_callback = self.make_progress_callback(task_id, 0, f"URL: {url}")
            doc = await kb_helper.upload_from_url(
                url=url,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=progress_callback,
                enable_cleaning=enable_cleaning,
                cleaning_provider_id=cleaning_provider_id,
            )
            await self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": [self.document_public_payload(doc)],
                    "failed": [],
                    "total": 1,
                    "success_count": 1,
                    "failed_count": 0,
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "后台上传URL任务 %s 失败: %s",
                task_id,
                safe_error("", exc),
            )
            await self.set_task_result(task_id, "failed", error=_BACKGROUND_TASK_ERROR)


__all__ = ["KnowledgeBaseService", "KnowledgeBaseServiceError"]
