"""AstrBot 数据导出器

负责将所有数据导出为 ZIP 备份文件。
导出格式为 JSON，这是数据库无关的方案，支持未来向 MySQL/PostgreSQL 迁移。
"""

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import threading
import zipfile
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime
from inspect import isawaitable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from astrbot import logger
from astrbot.core.config.default import VERSION
from astrbot.core.db.protocols import DatabaseSessionStore
from astrbot.core.utils.astrbot_path import (
    get_astrbot_backups_path,
    get_astrbot_data_path,
)
from astrbot.core.utils.error_redaction import safe_error

# 从共享常量模块导入
from .constants import (
    BACKUP_MANIFEST_VERSION,
    KB_METADATA_MODELS,
    KB_VECTOR_INDEX_FILENAMES,
    MAIN_DB_MODELS,
    get_backup_directories,
    resolve_kb_root,
    resolve_safe_kb_dir,
)

if TYPE_CHECKING:
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

CMD_CONFIG_FILE_PATH = os.path.join(get_astrbot_data_path(), "cmd_config.json")

# Rebuildable cache directories that can always be skipped during backup
EXCLUDED_CACHE_DIR_NAMES = frozenset(
    {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
)
# Temporary/media cache directory names under plugins and plugin_data
EXCLUDED_PLUGIN_CACHE_DIR_NAMES = frozenset({"cache", ".cache"})
# Bytecode and transient runtime PID files skipped during directory export
EXCLUDED_TRANSIENT_FILE_SUFFIXES = (".pyc", ".pyo", ".pid")
# Maximum number of skipped-file samples included in the summary warning
SKIPPED_FILE_SAMPLE_LIMIT = 5
# Batch size for streaming main SQLite tables into the backup archive
MAIN_DB_STREAM_BATCH_SIZE = 100

type KbExport = tuple[
    str,
    Path,
    Path,
    Path,
    dict[str, Any],
    list[tuple[str, Path]],
]
type KbTarget = tuple[str, Any | None, str, Path, Path, Path]


def _should_skip_backup_dir(dir_name: str, parent_dir: Path, subdir_name: str) -> bool:
    """Determine whether a subdirectory should be skipped during backup traversal.

    Always skips common rebuildable cache directories (``__pycache__``,
    ``.pytest_cache``, ``.ruff_cache``, ``.mypy_cache``), skips ``cache`` and
    ``.cache`` under ``plugin_data``, and skips ``.cache`` under ``plugins`` as well
    as ``cache`` directories under ``plugins`` that do not contain ``__init__.py``
    (to avoid skipping a plugin's Python ``cache`` package).

    Args:
        dir_name: Top-level backup directory key (e.g., ``"plugins"``, ``"plugin_data"``).
        parent_dir: Parent directory currently being traversed.
        subdir_name: Immediate subdirectory name to evaluate.

    Returns:
        True if the subdirectory should be excluded from the backup archive.
    """
    lowered = subdir_name.lower()
    if lowered in EXCLUDED_CACHE_DIR_NAMES:
        return True
    if dir_name == "plugin_data" and lowered in EXCLUDED_PLUGIN_CACHE_DIR_NAMES:
        return True
    if dir_name == "plugins" and lowered in EXCLUDED_PLUGIN_CACHE_DIR_NAMES:
        if lowered == ".cache":
            return True
        return not (parent_dir / subdir_name / "__init__.py").exists()
    return False


class AstrBotExporter:
    """AstrBot 数据导出器

    导出内容：
    - 主数据库所有表（data/astrbot.db）
    - 知识库元数据（data/knowledge_base/kb.db）
    - 每个知识库的向量文档数据
    - 配置文件（data/cmd_config.json）
    - 附件文件
    - 知识库多媒体文件
    - 插件目录（data/plugins）
    - 插件数据目录（data/plugin_data）
    - 配置目录（data/config）
    - T2I 模板目录（data/t2i_templates）
    - WebChat 数据目录（data/webchat）
    - Dashboard 外观素材（data/dashboard）
    - 临时文件目录（data/temp）
    """

    def __init__(
        self,
        main_db: DatabaseSessionStore,
        kb_manager: KnowledgeBaseManager | None = None,
        config_path: str = CMD_CONFIG_FILE_PATH,
    ) -> None:
        self.main_db = main_db
        self.kb_manager = kb_manager
        self.config_path = config_path
        self._checksums: dict[str, str] = {}

    @staticmethod
    def _remove_partial_backup(zip_path: str) -> None:
        """Remove an archive that could not be completed without masking the cause."""
        try:
            Path(zip_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理失败的备份文件失败: %s", safe_error("", exc))

    async def _initialize_main_db(self) -> None:
        """Finish deferred database initialization before reading its file."""
        initialize = getattr(self.main_db, "initialize", None)
        if getattr(self.main_db, "inited", True) is False and callable(initialize):
            initialized = initialize()
            if isawaitable(initialized):
                await initialized

    async def export_all(
        self,
        output_dir: str | None = None,
        progress_callback: Any | None = None,
    ) -> str:
        """导出所有数据到 ZIP 文件

        Args:
            output_dir: 输出目录
            progress_callback: 进度回调函数，接收参数 (stage, current, total, message)

        Returns:
            str: 生成的 ZIP 文件路径
        """
        if output_dir is None:
            output_dir = get_astrbot_backups_path()

        # 确保输出目录存在
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        # Resolve a file-backed SQLite DB and finish async prep BEFORE allocating
        # the archive file so failures never leave an empty .zip behind.
        sqlite_db_path = await self._resolve_export_sqlite_path()

        fallback_main_data: dict[str, list[dict]] | None = None
        if sqlite_db_path is None:
            if progress_callback:
                await progress_callback("main_db", 0, 100, "正在导出主数据库...")
            fallback_main_data = await self._export_main_database()

        kb_meta_data: dict[str, Any] = {
            "knowledge_bases": [],
            "kb_documents": [],
            "kb_media": [],
        }
        kb_exports: list[KbExport] | None = None
        snapshot_dir: tempfile.TemporaryDirectory[str] | None = None
        loop = asyncio.get_running_loop()
        zip_path: str | None = None
        cancel_event = threading.Event()
        worker_fut: asyncio.Future[dict[str, str]] | None = None
        try:
            if self.kb_manager:
                if progress_callback:
                    await progress_callback(
                        "kb_metadata", 0, 100, "正在导出知识库元数据..."
                    )
                kb_meta_data = await self._export_kb_metadata()
                kb_exports, snapshot_dir = await self._export_kb_exports(
                    self.kb_manager,
                    kb_meta_data,
                    progress_callback,
                    loop,
                )

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            # Allocate a unique ZIP per export so failure cleanup cannot remove a concurrent export.
            fd, zip_path = tempfile.mkstemp(
                prefix=f"astrbot_backup_{timestamp}_", suffix=".zip", dir=output_dir
            )
            os.close(fd)

            logger.info("开始导出备份到 %s", zip_path)
            self._checksums = {}

            progress_queue: asyncio.Queue[tuple[str, int, int, str] | None] | None = (
                asyncio.Queue() if progress_callback is not None else None
            )
            worker_fut = loop.run_in_executor(
                None,
                self._export_all_sync,
                zip_path,
                sqlite_db_path,
                fallback_main_data,
                kb_meta_data,
                kb_exports,
                loop,
                progress_queue,
                cancel_event,
            )
            if progress_queue is not None and progress_callback is not None:
                await self._pump_progress_queue(
                    worker_fut, progress_queue, progress_callback
                )
            checksums = await asyncio.shield(worker_fut)
            self._checksums = checksums
            logger.info("备份导出完成: %s", zip_path)
            return zip_path
        except BaseException as exc:
            if worker_fut is not None:
                cancel_event.set()
                await self._settle_worker_failure(worker_fut)
            if zip_path is not None:
                self._remove_partial_backup(zip_path)
            if isinstance(exc, Exception):
                logger.error("备份导出失败: %s", safe_error("", exc))
            raise
        finally:
            if snapshot_dir is not None:
                self._cleanup_snapshot_dir(snapshot_dir)

    async def _resolve_export_sqlite_path(self) -> Path | None:
        """Resolve a streamable main SQLite file and finish deferred async prep.

        Returns:
            The file-backed SQLite path, or ``None`` when the main database must
            be exported through the ORM fallback path instead.
        """
        db_path = getattr(self.main_db, "db_path", None)
        if (
            type(self)._export_main_database is AstrBotExporter._export_main_database
            and "_export_main_database" not in self.__dict__
            and isinstance(db_path, (str, Path))
            and (raw_db_path := str(db_path))
            and raw_db_path != ":memory:"
            and not raw_db_path.startswith("file::memory:")
        ):
            await self._initialize_main_db()
            candidate = Path(raw_db_path)
            if candidate.is_file():
                return candidate
        return None

    def _collect_kb_targets(
        self,
        kb_manager: KnowledgeBaseManager,
        kb_meta_data: dict[str, Any],
    ) -> list[KbTarget]:
        """Snapshot the live KB registry and append metadata-only targets.

        Args:
            kb_manager: Knowledge-base manager owning the loaded helpers.
            kb_meta_data: Exported knowledge-base metadata rows.

        Returns:
            Target tuples ``(kb_id, kb_helper, kb_name, kb_dir, media_dir, files_dir)``.
        """
        kb_targets: list[KbTarget] = []
        seen_kb_ids: set[str] = set()
        for kb_id, kb_helper in list(kb_manager.kb_insts.items()):
            seen_kb_ids.add(kb_id)
            kb_name = getattr(getattr(kb_helper, "kb", None), "kb_name", kb_id)
            kb_targets.append(
                (
                    kb_id,
                    kb_helper,
                    kb_name,
                    Path(kb_helper.kb_dir),
                    Path(kb_helper.kb_medias_dir),
                    Path(kb_helper.kb_files_dir),
                )
            )

        kb_root = resolve_kb_root(None, getattr(kb_manager, "kb_db", None))
        kb_records = kb_meta_data.get("knowledge_bases", [])
        if not isinstance(kb_records, list):
            raise ValueError("Invalid KB metadata: knowledge_bases must be a list")
        for kb_record in kb_records:
            if not isinstance(kb_record, dict):
                raise ValueError("Invalid KB metadata: row must be an object")
            kb_id = kb_record.get("kb_id")
            if not kb_id or kb_id in seen_kb_ids:
                continue
            kb_dir = resolve_safe_kb_dir(kb_root, kb_id)
            if kb_dir is None:
                raise ValueError(f"Unsafe knowledge base ID in metadata: {kb_id!r}")
            seen_kb_ids.add(kb_id)
            kb_name = kb_record.get("kb_name") or kb_id
            kb_targets.append(
                (
                    kb_id,
                    None,
                    kb_name,
                    kb_dir,
                    kb_dir / "medias" / kb_id,
                    kb_dir / "files" / kb_id,
                )
            )
        return kb_targets

    async def _export_kb_exports(
        self,
        kb_manager: KnowledgeBaseManager,
        kb_meta_data: dict[str, Any],
        progress_callback: Any | None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[list[KbExport], tempfile.TemporaryDirectory[str] | None]:
        """Export per-knowledge-base documents and vector-index snapshots.

        Args:
            kb_manager: Loaded knowledge-base manager whose targets are exported.
            kb_meta_data: Exported knowledge-base metadata rows.
            progress_callback: Optional async progress callback.
            loop: Running event loop used to schedule index snapshot copies.

        Returns:
            The exported knowledge-base bundles and the temporary snapshot
            directory holding vector index copies, or ``None`` when none was
            created.
        """
        kb_targets = self._collect_kb_targets(kb_manager, kb_meta_data)
        kb_document_rows = kb_meta_data.get("kb_documents", [])
        kbs_with_chunks = {
            doc.get("kb_id")
            for doc in (kb_document_rows if isinstance(kb_document_rows, list) else [])
            if isinstance(doc, dict) and (doc.get("chunk_count") or 0) > 0
        }

        kb_exports: list[KbExport] = []
        snapshot_dir: tempfile.TemporaryDirectory[str] | None = None
        total_kbs = len(kb_targets)
        try:
            for idx, kb_target in enumerate(kb_targets):
                kb_id, _, kb_name, kb_dir, _, _ = kb_target
                if progress_callback:
                    await progress_callback(
                        "kb_documents",
                        idx,
                        total_kbs,
                        f"正在导出知识库 {kb_name} 的文档数据...",
                    )
                expect_documents = kb_id in kbs_with_chunks or any(
                    (kb_dir / filename).exists()
                    for filename in KB_VECTOR_INDEX_FILENAMES
                )
                kb_export, snapshot_dir = await self._export_kb_bundle(
                    idx,
                    kb_target,
                    expect_documents=expect_documents,
                    snapshot_dir=snapshot_dir,
                    loop=loop,
                )
                kb_exports.append(kb_export)
        except BaseException:
            if snapshot_dir is not None:
                self._cleanup_snapshot_dir(snapshot_dir)
            raise
        return kb_exports, snapshot_dir

    async def _export_kb_bundle(
        self,
        idx: int,
        kb_target: KbTarget,
        *,
        expect_documents: bool,
        snapshot_dir: tempfile.TemporaryDirectory[str] | None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[KbExport, tempfile.TemporaryDirectory[str] | None]:
        """Export one knowledge base bundle while holding its vector DB lock.

        Args:
            idx: Position of the knowledge base in the export batch.
            kb_target: Snapshot of the knowledge base paths and helper.
            expect_documents: Whether documents must exist for this knowledge base.
            snapshot_dir: Shared temporary directory for vector index snapshots.
            loop: Running event loop used to schedule index snapshot copies.

        Returns:
            The exported knowledge-base bundle and the snapshot directory in use.
        """
        kb_id, kb_helper, _kb_name, kb_dir, media_dir, files_dir = kb_target
        vec_db = getattr(kb_helper, "vec_db", None) if kb_helper is not None else None
        io_lock = getattr(vec_db, "io_lock", None)
        index_snapshots: list[tuple[str, Path]] = []
        original_snapshot_dir = snapshot_dir
        # Hold FaissVecDB.io_lock (when loaded) across both document
        # export and index snapshots so documents.json and the vector
        # index stay aligned and the worker never reads a live index
        # path later.
        try:
            async with AsyncExitStack() as kb_stack:
                if isinstance(io_lock, asyncio.Lock):
                    await kb_stack.enter_async_context(io_lock)
                doc_data = await self._export_kb_documents(
                    kb_helper,
                    kb_dir=kb_dir,
                    expect_documents=expect_documents,
                )
                for filename in KB_VECTOR_INDEX_FILENAMES:
                    index_path = kb_dir / filename
                    if not index_path.exists():
                        continue
                    if snapshot_dir is None:
                        snapshot_dir = tempfile.TemporaryDirectory(
                            prefix="astrbot_vector_index_snapshot_"
                        )
                    snapshot_path = Path(snapshot_dir.name) / f"{idx}-{filename}"
                    await self._copy_vector_index(index_path, snapshot_path, loop)
                    index_snapshots.append((filename, snapshot_path))
        except BaseException:
            if snapshot_dir is not None and snapshot_dir is not original_snapshot_dir:
                self._cleanup_snapshot_dir(snapshot_dir)
            raise
        return (
            (
                kb_id,
                kb_dir,
                media_dir,
                files_dir,
                doc_data,
                index_snapshots,
            ),
            snapshot_dir,
        )

    @staticmethod
    async def _copy_vector_index(
        index_path: Path,
        snapshot_path: Path,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Snapshot one vector index file on the executor and settle failures.

        Args:
            index_path: Live vector index file to copy.
            snapshot_path: Destination path inside the snapshot directory.
            loop: Running event loop used to run the blocking copy.

        Returns:
            None.
        """
        copy_fut = loop.run_in_executor(None, shutil.copy2, index_path, snapshot_path)
        try:
            await asyncio.shield(copy_fut)
        except BaseException as copy_exc:
            # Keep the detached copy owned until it finishes so the snapshot is
            # not removed early.
            while not copy_fut.done():
                with suppress(BaseException):
                    await asyncio.shield(copy_fut)
            if isinstance(copy_exc, Exception):
                logger.warning(
                    "导出知识库向量索引失败: %s",
                    safe_error("", copy_exc),
                )
                raise RuntimeError("导出知识库向量索引失败") from copy_exc
            raise

    @staticmethod
    async def _pump_progress_queue(
        worker_fut: asyncio.Future[dict[str, str]],
        queue: asyncio.Queue[tuple[str, int, int, str] | None],
        progress_callback: Any,
    ) -> None:
        """Forward worker progress items until the export worker completes.

        Args:
            worker_fut: Future running the archive worker thread.
            queue: Queue receiving worker progress items, terminated by ``None``.
            progress_callback: Async callback invoked for every progress item.

        Returns:
            None.
        """
        worker_fut.add_done_callback(lambda _fut: queue.put_nowait(None))
        while True:
            item = await queue.get()
            if item is None:
                break
            await progress_callback(*item)

    @staticmethod
    async def _settle_worker_failure(
        worker_fut: asyncio.Future[dict[str, str]],
    ) -> None:
        """Wait for an aborted worker to finish without masking the original error.

        Args:
            worker_fut: Future running the archive worker thread.

        Returns:
            None.
        """
        # Keep the worker owned until it finishes; its failure is carried by
        # the caller's original exception and re-raised there.
        while not worker_fut.done():
            with suppress(BaseException):
                await asyncio.shield(worker_fut)

    @staticmethod
    def _cleanup_snapshot_dir(
        snapshot_dir: tempfile.TemporaryDirectory[str],
    ) -> None:
        """Remove the temporary vector-index snapshot directory.

        Args:
            snapshot_dir: Temporary directory holding vector index copies.

        Returns:
            None.
        """
        try:
            snapshot_dir.cleanup()
        except OSError as cleanup_err:
            logger.warning(
                "清理向量索引临时快照目录失败: %s",
                safe_error("", cleanup_err),
            )

    def _export_all_sync(
        self,
        zip_path: str,
        sqlite_db_path: Path | None,
        fallback_main_data: dict[str, list[dict]] | None,
        kb_meta_data: dict[str, Any],
        kb_exports: list[KbExport] | None,
        loop: asyncio.AbstractEventLoop,
        progress_queue: asyncio.Queue[tuple[str, int, int, str] | None] | None,
        cancel_event: threading.Event,
    ) -> dict[str, str]:
        """Build the backup ZIP archive on a worker thread.

        All blocking SQLite reads, JSON serialization, SHA-256 hashing,
        directory walks, and ZIP compression run here so the asyncio event
        loop stays responsive.
        """
        checksums: dict[str, str] = {}

        def emit_progress(stage: str, current: int, total: int, message: str) -> None:
            if progress_queue is not None:
                try:
                    loop.call_soon_threadsafe(
                        progress_queue.put_nowait, (stage, current, total, message)
                    )
                except RuntimeError:
                    # Progress reporting after event-loop shutdown is dropped.
                    pass

        def write_member(
            zf: zipfile.ZipFile,
            archive_path: str,
            payload: bytes,
            *,
            checksum: bool = True,
        ) -> None:
            zf.writestr(archive_path, payload)
            if checksum:
                checksums[archive_path] = (
                    f"sha256:{hashlib.sha256(payload).hexdigest()}"
                )

        def write_json(
            zf: zipfile.ZipFile,
            archive_path: str,
            data: Any,
            *,
            checksum: bool = True,
        ) -> None:
            write_member(
                zf,
                archive_path,
                json.dumps(data, ensure_ascii=False, indent=2, default=str).encode(
                    "utf-8"
                ),
                checksum=checksum,
            )

        if cancel_event.is_set():
            raise asyncio.CancelledError()

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            # 1. 导出主数据库
            main_table_counts: dict[str, int] | None = None
            if sqlite_db_path is not None:
                emit_progress("main_db", 0, 100, "正在导出主数据库...")
                (
                    main_table_counts,
                    attachments,
                    checksums["databases/main_db.json"],
                ) = self._stream_sqlite_main_db_to_zip(zf, sqlite_db_path, cancel_event)
                main_data: dict[str, list[dict]] = {"attachments": attachments}
            else:
                main_data = fallback_main_data or {}
                write_json(zf, "databases/main_db.json", main_data)
            emit_progress("main_db", 100, 100, "主数据库导出完成")

            # 2. 导出知识库数据
            exported_kb_media_dirs: dict[str, Path] = {}
            if kb_exports is not None:
                write_json(zf, "databases/kb_metadata.json", kb_meta_data)
                emit_progress("kb_metadata", 100, 100, "知识库元数据导出完成")

                for (
                    kb_id,
                    kb_dir,
                    media_dir,
                    files_dir,
                    doc_data,
                    index_snapshots,
                ) in kb_exports:
                    if cancel_event.is_set():
                        raise asyncio.CancelledError()
                    exported_kb_media_dirs[kb_id] = media_dir
                    write_json(zf, f"databases/kb_{kb_id}/documents.json", doc_data)
                    self._export_kb_vector_index(
                        zf, kb_id, index_snapshots, cancel_event=cancel_event
                    )
                    self._export_kb_media_files(
                        zf, kb_id, kb_dir, media_dir, cancel_event=cancel_event
                    )
                    self._export_kb_source_files(
                        zf, kb_id, files_dir, cancel_event=cancel_event
                    )

                total_kbs = len(kb_exports)
                emit_progress(
                    "kb_documents", total_kbs, total_kbs, "知识库文档导出完成"
                )

            # 3. 导出配置文件
            emit_progress("config", 0, 100, "正在导出配置文件...")
            if os.path.exists(self.config_path):
                config_bytes = Path(self.config_path).read_bytes()
                # Preserve original bytes while validating UTF-8 decodability.
                config_bytes.decode("utf-8-sig")
                write_member(zf, "config/cmd_config.json", config_bytes)
            mcp_config_path = Path(get_astrbot_data_path()) / "mcp_server.json"
            if mcp_config_path.is_file():
                write_member(zf, "config/mcp_server.json", mcp_config_path.read_bytes())
            emit_progress("config", 100, 100, "配置文件导出完成")

            # 4. 导出附件文件
            emit_progress("attachments", 0, 100, "正在导出附件...")
            self._export_attachments(
                zf, main_data.get("attachments", []), cancel_event=cancel_event
            )
            emit_progress("attachments", 100, 100, "附件导出完成")

            # 5. 导出插件和其他目录
            emit_progress("directories", 0, 100, "正在导出插件和数据目录...")
            dir_stats = self._export_directories(zf, cancel_event=cancel_event)
            emit_progress("directories", 100, 100, "目录导出完成")

            # 6. 生成 manifest
            emit_progress("manifest", 0, 100, "正在生成清单...")
            manifest = self._generate_manifest(
                main_data,
                kb_meta_data,
                dir_stats,
                exported_kb_media_dirs=exported_kb_media_dirs,
                main_table_counts=main_table_counts,
                checksums=checksums,
            )
            write_json(zf, "manifest.json", manifest, checksum=False)
            emit_progress("manifest", 100, 100, "清单生成完成")

        return checksums

    def _stream_sqlite_main_db_to_zip(
        self,
        zf: zipfile.ZipFile,
        db_path: Path,
        cancel_event: threading.Event,
    ) -> tuple[dict[str, int], list[dict], str]:
        """Stream all main SQLite tables directly into ``databases/main_db.json``.

        Uses a read-only snapshot transaction with ``yield_per`` batching and
        incremental SHA-256 hashing so multi-GB databases export with bounded
        memory and zero event-loop blocking.
        """
        table_counts: dict[str, int] = {}
        attachments: list[dict] = []
        hasher = hashlib.sha256()

        sync_engine = create_engine(
            URL.create("sqlite", database=str(db_path)),
            connect_args={"timeout": 30},
        )
        try:
            with Session(sync_engine) as session:
                session.execute(text("PRAGMA query_only=ON"))
                session.execute(text("BEGIN"))
                with zf.open("databases/main_db.json", "w", force_zip64=True) as entry:

                    def write_bytes(chunk: bytes) -> None:
                        entry.write(chunk)
                        hasher.update(chunk)

                    write_bytes(b"{\n")
                    for table_idx, (table_name, model_class) in enumerate(
                        MAIN_DB_MODELS.items()
                    ):
                        if cancel_event.is_set():
                            raise asyncio.CancelledError()
                        if table_idx > 0:
                            write_bytes(b",\n")
                        write_bytes(f"  {json.dumps(table_name)}: [".encode())
                        row_count = 0
                        try:
                            result = session.execute(
                                select(model_class).execution_options(
                                    yield_per=MAIN_DB_STREAM_BATCH_SIZE
                                )
                            )
                            try:
                                for batch in result.scalars().partitions(
                                    MAIN_DB_STREAM_BATCH_SIZE
                                ):
                                    if cancel_event.is_set():
                                        raise asyncio.CancelledError()
                                    for record in batch:
                                        if row_count > 0:
                                            write_bytes(b",")
                                        row = self._model_to_dict(record)
                                        if table_name == "attachments":
                                            attachments.append(row)
                                        write_bytes(b"\n    ")
                                        write_bytes(
                                            json.dumps(
                                                row, ensure_ascii=False, default=str
                                            ).encode("utf-8")
                                        )
                                        row_count += 1
                            finally:
                                result.close()
                            session.expunge_all()
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.warning(
                                "导出表 %s 失败: %s",
                                table_name,
                                safe_error("", exc),
                            )
                            raise RuntimeError(f"导出表 {table_name} 失败") from exc
                        write_bytes(b"\n  ]" if row_count else b"]")
                        table_counts[table_name] = row_count
                        logger.debug(f"导出表 {table_name}: {row_count} 条记录")
                    write_bytes(b"\n}\n")
        finally:
            sync_engine.dispose()

        return table_counts, attachments, f"sha256:{hasher.hexdigest()}"

    async def _export_main_database(self) -> dict[str, list[dict]]:
        """导出主数据库所有表"""
        export_data: dict[str, list[dict]] = {}

        async with self.main_db.get_db() as session:
            for table_name, model_class in MAIN_DB_MODELS.items():
                try:
                    result = await session.execute(select(model_class))
                    records = result.scalars().all()
                    export_data[table_name] = [
                        self._model_to_dict(record) for record in records
                    ]
                    logger.debug(
                        f"导出表 {table_name}: {len(export_data[table_name])} 条记录"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "导出表 %s 失败: %s",
                        table_name,
                        safe_error("", exc),
                    )
                    raise RuntimeError(f"导出表 {table_name} 失败") from exc

        return export_data

    async def _export_kb_metadata(self) -> dict[str, list[dict]]:
        """导出知识库元数据库"""
        if not self.kb_manager:
            return {"knowledge_bases": [], "kb_documents": [], "kb_media": []}

        export_data: dict[str, list[dict]] = {}

        async with self.kb_manager.kb_db.get_db() as session:
            await session.execute(text("BEGIN"))
            for table_name, model_class in KB_METADATA_MODELS.items():
                try:
                    result = await session.execute(select(model_class))
                    records = result.scalars().all()
                    export_data[table_name] = [
                        self._model_to_dict(record) for record in records
                    ]
                    logger.debug(
                        f"导出知识库表 {table_name}: {len(export_data[table_name])} 条记录"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "导出知识库表 %s 失败: %s",
                        table_name,
                        safe_error("", exc),
                    )
                    raise RuntimeError(f"导出知识库表 {table_name} 失败") from exc

        return export_data

    async def _export_kb_documents(
        self,
        kb_helper: Any | None,
        kb_dir: Path | None = None,
        *,
        expect_documents: bool = False,
    ) -> dict[str, Any]:
        """Export document chunks for a knowledge base.

        Uses the initialized ``vec_db.document_storage`` when available and
        falls back to opening ``doc.db`` directly when a knowledge base failed
        to initialize (for example, when its embedding provider is
        unavailable). Read failures propagate so export does not silently write
        an empty document list alongside an existing vector index.

        Args:
            kb_helper: Loaded ``KBHelper`` instance, or ``None`` if unloaded.
            kb_dir: Optional knowledge base directory override.
            expect_documents: Whether metadata or an existing vector index
                indicates that ``doc.db`` must be present.

        Returns:
            Dictionary containing the exported ``documents`` list.
        """
        vec_db = getattr(kb_helper, "vec_db", None) if kb_helper is not None else None
        document_storage = getattr(vec_db, "document_storage", None)
        if (
            document_storage is not None
            and getattr(document_storage, "engine", True) is not None
        ):
            docs = await document_storage.get_documents(
                metadata_filters={},
                offset=0,
                limit=None,
            )
            return {"documents": docs}

        resolved_kb_dir = kb_dir or (
            Path(kb_helper.kb_dir)
            if kb_helper is not None
            and isinstance(getattr(kb_helper, "kb_dir", None), (str, Path))
            else None
        )
        doc_db_path = resolved_kb_dir / "doc.db" if resolved_kb_dir else None
        if doc_db_path is None or not doc_db_path.is_file():
            if expect_documents:
                raise FileNotFoundError(
                    f"Missing knowledge base document store: {doc_db_path}"
                )
            return {"documents": []}

        from astrbot.core.db.vec_db.document_storage import DocumentStorage

        temp_storage = DocumentStorage(str(doc_db_path))
        try:
            await temp_storage.connect()
            docs = await temp_storage.get_documents(
                metadata_filters={},
                offset=0,
                limit=None,
            )
            return {"documents": docs}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库文档失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库文档失败") from exc
        finally:
            await temp_storage.close()

    def _export_kb_vector_index(
        self,
        zf: zipfile.ZipFile,
        kb_id: str,
        index_snapshots: list[tuple[str, Path]],
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Write snapshotted vector index files for a knowledge base."""
        try:
            for filename, snapshot_path in index_snapshots:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError()
                archive_path = f"databases/kb_{kb_id}/{filename}"
                zf.write(str(snapshot_path), archive_path)
                logger.debug("已导出知识库向量索引: %s", filename)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库向量索引失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库向量索引失败") from exc

    def _export_kb_media_files(
        self,
        zf: zipfile.ZipFile,
        kb_id: str,
        kb_dir: Path,
        media_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """导出知识库的多媒体文件"""
        try:
            if not media_dir.exists():
                return

            for root, _, files in os.walk(media_dir):
                for file in files:
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    file_path = Path(root) / file
                    # 计算相对路径
                    rel_path = file_path.relative_to(kb_dir)
                    archive_path = f"files/kb_media/{kb_id}/{rel_path.as_posix()}"
                    zf.write(str(file_path), archive_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库媒体文件失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库媒体文件失败") from exc

    def _export_kb_source_files(
        self,
        zf: zipfile.ZipFile,
        kb_id: str,
        files_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Export stored knowledge-base source blobs."""
        try:
            if not files_dir.exists():
                return
            for root, _, files in os.walk(files_dir):
                for file in files:
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    file_path = Path(root) / file
                    rel_path = file_path.relative_to(files_dir)
                    if any(part == ".." for part in rel_path.parts):
                        continue
                    if file_path.suffix in {".staging", ".bak", ".replacing"}:
                        continue
                    if file_path.name.endswith(".replacing.tmp"):
                        continue
                    archive_path = f"files/kb_files/{kb_id}/{rel_path.as_posix()}"
                    zf.write(str(file_path), archive_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库源文件失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库源文件失败") from exc

    def _export_directories(
        self,
        zf: zipfile.ZipFile,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, dict[str, int]]:
        """导出插件和其他数据目录

        Returns:
            dict: 每个目录的统计信息 {dir_name: {"files": count, "size": bytes}}
        """
        stats: dict[str, dict[str, int]] = {}
        backup_directories = get_backup_directories()
        skipped_files = 0
        skipped_samples: list[str] = []

        for dir_name, dir_path in backup_directories.items():
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            full_path = Path(dir_path)
            if not full_path.exists():
                logger.debug("备份目录不存在，已跳过: %s", dir_name)
                continue

            file_count = 0
            total_size = 0

            try:
                for root, dirs, files in os.walk(full_path):
                    root_path = Path(root)
                    # Skip bytecode and rebuildable plugin cache directories
                    dirs[:] = [
                        d
                        for d in dirs
                        if not _should_skip_backup_dir(dir_name, root_path, d)
                    ]

                    for file in files:
                        if cancel_event is not None and cancel_event.is_set():
                            raise asyncio.CancelledError()
                        # Skip bytecode and transient runtime PID files
                        if file.endswith(EXCLUDED_TRANSIENT_FILE_SUFFIXES):
                            continue

                        file_path = root_path / file
                        try:
                            # Compute relative path and stat before writing so stats match archived files on error
                            rel_path = file_path.relative_to(full_path)
                            archive_path = f"directories/{dir_name}/{rel_path}"
                            file_size = file_path.stat().st_size
                            zf.write(str(file_path), archive_path)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            if isinstance(exc, PermissionError) and file.endswith(
                                ".lock"
                            ):
                                logger.debug(
                                    f"Skipped locked runtime file during backup export {file_path}: {safe_error('', exc)}"
                                )
                                continue
                            skipped_files += 1
                            if len(skipped_samples) < SKIPPED_FILE_SAMPLE_LIMIT:
                                skipped_samples.append(
                                    f"{file_path} ({safe_error('', exc)})"
                                )
                            logger.debug(
                                f"Skipped unreadable or inaccessible file during backup export {file_path}: {safe_error('', exc)}"
                            )
                            continue
                        file_count += 1
                        total_size += file_size

                stats[dir_name] = {"files": file_count, "size": total_size}
                logger.debug(
                    f"导出目录 {dir_name}: {file_count} 个文件, {total_size} 字节"
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("导出目录失败: %s", safe_error("", exc))
                raise RuntimeError(f"导出目录 {dir_name} 失败") from exc

        if skipped_files:
            samples_str = ", ".join(skipped_samples)
            logger.warning(
                f"Backup export skipped {skipped_files} unreadable or locked file(s); samples: {samples_str}"
            )

        return stats

    def _export_attachments(
        self,
        zf: zipfile.ZipFile,
        attachments: list[dict],
        cancel_event: threading.Event | None = None,
    ) -> None:
        """导出附件文件"""
        for attachment in attachments:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            try:
                file_path = attachment.get("path", "")
                if file_path and os.path.exists(file_path):
                    # 使用 attachment_id 作为文件名
                    attachment_id = attachment.get("attachment_id", "")
                    ext = os.path.splitext(file_path)[1]
                    archive_path = f"files/attachments/{attachment_id}{ext}"
                    zf.write(file_path, archive_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("导出附件失败: %s", safe_error("", exc))
                raise RuntimeError("导出附件失败") from exc

    def _model_to_dict(self, record: Any) -> dict:
        """将 SQLModel 实例转换为字典

        这是数据库无关的序列化方式，支持未来迁移到其他数据库。
        """
        # 使用 SQLModel 内置的 model_dump 方法（如果可用）
        if hasattr(record, "model_dump"):
            data = record.model_dump(mode="python")
            # 处理 datetime 类型
            for key, value in data.items():
                if isinstance(value, datetime):
                    data[key] = value.isoformat()
            return data

        # 回退到手动提取
        data = {}
        # 使用 inspect 获取表信息
        from sqlalchemy import inspect as sa_inspect

        mapper = sa_inspect(record.__class__)
        for column in mapper.columns:
            value = getattr(record, column.name)
            # 处理 datetime 类型 - 统一转为 ISO 格式字符串
            if isinstance(value, datetime):
                value = value.isoformat()
            data[column.name] = value
        return data

    def _add_checksum(self, path: str, content: str | bytes) -> None:
        """计算并添加文件校验和"""
        if isinstance(content, str):
            content = content.encode("utf-8")
        checksum = hashlib.sha256(content).hexdigest()
        self._checksums[path] = f"sha256:{checksum}"

    def _generate_manifest(
        self,
        main_data: dict[str, list[dict]],
        kb_meta_data: dict[str, list[dict]],
        dir_stats: dict[str, dict[str, int]] | None = None,
        *,
        exported_kb_dirs: dict[str, Path] | None = None,
        exported_kb_media_dirs: dict[str, Path] | None = None,
        main_table_counts: dict[str, int] | None = None,
        checksums: dict[str, str] | None = None,
    ) -> dict:
        """生成备份清单"""
        if dir_stats is None:
            dir_stats = {}
        resolved_checksums = self._checksums if checksums is None else checksums
        if exported_kb_media_dirs is not None:
            kb_ids = list(exported_kb_media_dirs.keys())
            kb_media_files: dict[str, list[str]] = {}
            for kb_id in kb_ids:
                media_dir = exported_kb_media_dirs[kb_id]
                if media_dir.exists():
                    media_files = [
                        f for _, _, files in os.walk(media_dir) for f in files
                    ]
                    if media_files:
                        kb_media_files[kb_id] = media_files
        else:
            exported_kb_dirs = exported_kb_dirs or {}
            kb_insts = self.kb_manager.kb_insts if self.kb_manager else {}
            kb_ids = list(dict.fromkeys([*kb_insts.keys(), *exported_kb_dirs]))
            kb_media_files = self._collect_kb_media_files(kb_ids, exported_kb_dirs)
        kb_document_tables = dict.fromkeys(kb_ids, "documents")
        attachment_files = self._collect_attachment_files(main_data)
        kb_records = kb_meta_data.get("knowledge_bases", [])
        has_knowledge_bases = bool(kb_records) or bool(kb_document_tables)
        has_config = (
            "config/cmd_config.json" in resolved_checksums
            or "config/mcp_server.json" in resolved_checksums
        )

        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "exported_at": datetime.now(UTC).isoformat(),
            "origin": "exported",  # 标记备份来源：exported=本实例导出, uploaded=用户上传
            "has_knowledge_bases": has_knowledge_bases,
            "has_config": has_config,
            "schema_version": {
                "main_db": "v4",
                "kb_db": "v1",
            },
            "tables": {
                "main_db": (
                    list(main_table_counts.keys())
                    if main_table_counts is not None
                    else list(main_data.keys())
                ),
                "kb_metadata": list(kb_meta_data.keys()),
                "kb_documents": kb_document_tables,
            },
            "files": {
                "attachments": attachment_files,
                "kb_media": kb_media_files,
            },
            "directories": list(dir_stats.keys()),
            "checksums": resolved_checksums,
            "statistics": {
                "main_db": (
                    dict(main_table_counts)
                    if main_table_counts is not None
                    else {table: len(records) for table, records in main_data.items()}
                ),
                "kb_metadata": {
                    table: len(records) for table, records in kb_meta_data.items()
                },
                "directories": dir_stats,
            },
        }

        return manifest

    def _collect_attachment_files(self, main_data: dict[str, list[dict]]) -> list[str]:
        attachment_files: list[str] = []
        for attachment in main_data.get("attachments", []):
            attachment_id = attachment.get("attachment_id", "")
            path = attachment.get("path", "")
            if attachment_id and path:
                attachment_files.append(f"{attachment_id}{os.path.splitext(path)[1]}")
        return attachment_files

    def _collect_kb_media_files(
        self,
        kb_ids: list[str],
        exported_kb_dirs: dict[str, Path],
    ) -> dict[str, list[str]]:
        if not self.kb_manager:
            return {}

        kb_insts = self.kb_manager.kb_insts
        kb_media_files: dict[str, list[str]] = {}
        for kb_id in kb_ids:
            if kb_id in kb_insts:
                media_dir = Path(kb_insts[kb_id].kb_medias_dir)
            elif kb_id in exported_kb_dirs:
                media_dir = exported_kb_dirs[kb_id] / "medias" / kb_id
            else:
                continue
            media_files: list[str] = []
            if media_dir.exists():
                for _, _, files in os.walk(media_dir):
                    media_files.extend(files)
            if media_files:
                kb_media_files[kb_id] = media_files
        return kb_media_files
