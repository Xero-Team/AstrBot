"""AstrBot 数据导出器

负责将所有数据导出为 ZIP 备份文件。
导出格式为 JSON，这是数据库无关的方案，支持未来向 MySQL/PostgreSQL 迁移。
"""

import asyncio
import hashlib
import json
import os
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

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
# Maximum number of skipped-file samples included in the summary warning
SKIPPED_FILE_SAMPLE_LIMIT = 5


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

    async def _report_progress(
        self,
        progress_callback: Any | None,
        stage: str,
        current: int,
        total: int,
        message: str,
    ) -> None:
        if progress_callback:
            await progress_callback(stage, current, total, message)

    def _write_json_entry(
        self,
        zf: zipfile.ZipFile,
        archive_path: str,
        data: dict[str, Any] | dict[str, list[dict]],
    ) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        zf.writestr(archive_path, payload)
        self._add_checksum(archive_path, payload)

    async def _export_main_database_stage(
        self,
        zf: zipfile.ZipFile,
        progress_callback: Any | None,
    ) -> dict[str, list[dict]]:
        await self._report_progress(
            progress_callback, "main_db", 0, 100, "正在导出主数据库..."
        )
        main_data = await self._export_main_database()
        await asyncio.to_thread(
            self._write_json_entry, zf, "databases/main_db.json", main_data
        )
        await self._report_progress(
            progress_callback, "main_db", 100, 100, "主数据库导出完成"
        )
        return main_data

    async def _export_kb_stage(
        self,
        zf: zipfile.ZipFile,
        progress_callback: Any | None,
    ) -> dict[str, Any]:
        kb_meta_data: dict[str, Any] = {
            "knowledge_bases": [],
            "kb_documents": [],
            "kb_media": [],
        }
        if not self.kb_manager:
            return kb_meta_data

        await self._report_progress(
            progress_callback, "kb_metadata", 0, 100, "正在导出知识库元数据..."
        )
        kb_meta_data = await self._export_kb_metadata()
        await asyncio.to_thread(
            self._write_json_entry, zf, "databases/kb_metadata.json", kb_meta_data
        )
        await self._report_progress(
            progress_callback, "kb_metadata", 100, 100, "知识库元数据导出完成"
        )

        kb_insts = self.kb_manager.kb_insts
        total_kbs = len(kb_insts)
        for idx, (kb_id, kb_helper) in enumerate(kb_insts.items()):
            await self._report_progress(
                progress_callback,
                "kb_documents",
                idx,
                total_kbs,
                f"正在导出知识库 {kb_helper.kb.kb_name} 的文档数据...",
            )
            doc_data = await self._export_kb_documents(kb_helper)
            await asyncio.to_thread(
                self._write_json_entry,
                zf,
                f"databases/kb_{kb_id}/documents.json",
                doc_data,
            )
            await self._export_kb_vector_index(zf, kb_helper, kb_id)
            await self._export_kb_media_files(zf, kb_helper, kb_id)
            await self._export_kb_source_files(zf, kb_helper, kb_id)

        await self._report_progress(
            progress_callback,
            "kb_documents",
            total_kbs,
            total_kbs,
            "知识库文档导出完成",
        )
        return kb_meta_data

    async def _export_config_stage(
        self,
        zf: zipfile.ZipFile,
        progress_callback: Any | None,
    ) -> None:
        await self._report_progress(
            progress_callback, "config", 0, 100, "正在导出配置文件..."
        )
        if os.path.exists(self.config_path):
            with open(self.config_path, encoding="utf-8") as f:
                config_content = f.read()
            await asyncio.to_thread(
                zf.writestr, "config/cmd_config.json", config_content
            )
            self._add_checksum("config/cmd_config.json", config_content)
        mcp_config_path = Path(get_astrbot_data_path()) / "mcp_server.json"
        if mcp_config_path.is_file():
            mcp_content = mcp_config_path.read_bytes()
            await asyncio.to_thread(zf.writestr, "config/mcp_server.json", mcp_content)
            self._add_checksum("config/mcp_server.json", mcp_content)
        await self._report_progress(
            progress_callback, "config", 100, 100, "配置文件导出完成"
        )

    async def _export_attachments_stage(
        self,
        zf: zipfile.ZipFile,
        main_data: dict[str, list[dict]],
        progress_callback: Any | None,
    ) -> None:
        await self._report_progress(
            progress_callback, "attachments", 0, 100, "正在导出附件..."
        )
        await self._export_attachments(zf, main_data.get("attachments", []))
        await self._report_progress(
            progress_callback, "attachments", 100, 100, "附件导出完成"
        )

    async def _export_directories_stage(
        self,
        zf: zipfile.ZipFile,
        progress_callback: Any | None,
    ) -> dict[str, dict[str, int]]:
        await self._report_progress(
            progress_callback, "directories", 0, 100, "正在导出插件和数据目录..."
        )
        dir_stats = await self._export_directories(zf)
        await self._report_progress(
            progress_callback, "directories", 100, 100, "目录导出完成"
        )
        return dir_stats

    async def _write_manifest_stage(
        self,
        zf: zipfile.ZipFile,
        main_data: dict[str, list[dict]],
        kb_meta_data: dict[str, Any],
        dir_stats: dict[str, dict[str, int]],
        progress_callback: Any | None,
    ) -> None:
        await self._report_progress(
            progress_callback, "manifest", 0, 100, "正在生成清单..."
        )
        manifest = self._generate_manifest(main_data, kb_meta_data, dir_stats)
        await asyncio.to_thread(
            zf.writestr,
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
        await self._report_progress(
            progress_callback, "manifest", 100, 100, "清单生成完成"
        )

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

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Allocate a unique ZIP per export so failure cleanup cannot remove a concurrent export.
        fd, zip_path = tempfile.mkstemp(
            prefix=f"astrbot_backup_{timestamp}_", suffix=".zip", dir=output_dir
        )
        os.close(fd)

        logger.info("开始导出备份")

        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                main_data = await self._export_main_database_stage(
                    zf, progress_callback
                )
                kb_meta_data = await self._export_kb_stage(zf, progress_callback)
                await self._export_config_stage(zf, progress_callback)
                await self._export_attachments_stage(zf, main_data, progress_callback)
                dir_stats = await self._export_directories_stage(zf, progress_callback)
                await self._write_manifest_stage(
                    zf,
                    main_data,
                    kb_meta_data,
                    dir_stats,
                    progress_callback,
                )

            logger.info("备份导出完成")
            return zip_path

        except asyncio.CancelledError:
            self._remove_partial_backup(zip_path)
            raise
        except Exception as exc:
            logger.error("备份导出失败: %s", safe_error("", exc))
            self._remove_partial_backup(zip_path)
            raise

    @staticmethod
    def _remove_partial_backup(zip_path: str) -> None:
        """Remove an archive that could not be completed without masking the cause."""
        try:
            Path(zip_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理失败的备份文件失败: %s", safe_error("", exc))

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

    async def _export_kb_documents(self, kb_helper: Any) -> dict[str, Any]:
        """导出知识库的文档块数据"""
        try:
            from astrbot.core.db.vec_db.faiss import FaissVecDB

            vec_db: FaissVecDB = kb_helper.vec_db
            if not vec_db or not vec_db.document_storage:
                return {"documents": []}

            # 获取所有文档
            docs = await vec_db.document_storage.get_documents(
                metadata_filters={},
                offset=0,
                limit=None,  # 获取全部
            )

            return {"documents": docs}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库文档失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库文档失败") from exc

    async def _export_kb_vector_index(
        self,
        zf: zipfile.ZipFile,
        kb_helper: Any,
        kb_id: str,
    ) -> None:
        """Export the vector index file of whichever backend is in use."""
        try:
            for filename in KB_VECTOR_INDEX_FILENAMES:
                index_path = kb_helper.kb_dir / filename
                if not index_path.exists():
                    continue
                archive_path = f"databases/kb_{kb_id}/{filename}"
                await asyncio.to_thread(zf.write, str(index_path), archive_path)
                logger.debug("已导出知识库向量索引: %s", filename)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库向量索引失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库向量索引失败") from exc

    async def _export_kb_media_files(
        self, zf: zipfile.ZipFile, kb_helper: Any, kb_id: str
    ) -> None:
        """导出知识库的多媒体文件"""
        try:
            media_dir = kb_helper.kb_medias_dir
            if not media_dir.exists():
                return

            for root, _, files in os.walk(media_dir):
                for file in files:
                    file_path = Path(root) / file
                    # 计算相对路径
                    rel_path = file_path.relative_to(kb_helper.kb_dir)
                    archive_path = f"files/kb_media/{kb_id}/{rel_path}"
                    await asyncio.to_thread(zf.write, str(file_path), archive_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库媒体文件失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库媒体文件失败") from exc

    async def _export_kb_source_files(
        self, zf: zipfile.ZipFile, kb_helper: Any, kb_id: str
    ) -> None:
        """Export stored knowledge-base source blobs."""
        try:
            files_dir = kb_helper.kb_files_dir
            if not files_dir.exists():
                return
            for root, _, files in os.walk(files_dir):
                for file in files:
                    file_path = Path(root) / file
                    rel_path = file_path.relative_to(files_dir)
                    if any(part == ".." for part in rel_path.parts):
                        continue
                    if file_path.suffix in {".staging", ".bak", ".replacing"}:
                        continue
                    if file_path.name.endswith(".replacing.tmp"):
                        continue
                    archive_path = f"files/kb_files/{kb_id}/{rel_path.as_posix()}"
                    await asyncio.to_thread(zf.write, str(file_path), archive_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("导出知识库源文件失败: %s", safe_error("", exc))
            raise RuntimeError("导出知识库源文件失败") from exc

    async def _export_directories(
        self, zf: zipfile.ZipFile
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
                        # Skip .pyc / .pyo bytecode files
                        if file.endswith((".pyc", ".pyo")):
                            continue

                        file_path = root_path / file
                        try:
                            # Compute relative path and stat before writing so stats match archived files on error
                            rel_path = file_path.relative_to(full_path)
                            archive_path = f"directories/{dir_name}/{rel_path}"
                            file_size = file_path.stat().st_size
                            await asyncio.to_thread(
                                zf.write, str(file_path), archive_path
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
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

    async def _export_attachments(
        self, zf: zipfile.ZipFile, attachments: list[dict]
    ) -> None:
        """导出附件文件"""
        for attachment in attachments:
            try:
                file_path = attachment.get("path", "")
                if file_path and os.path.exists(file_path):
                    # 使用 attachment_id 作为文件名
                    attachment_id = attachment.get("attachment_id", "")
                    ext = os.path.splitext(file_path)[1]
                    archive_path = f"files/attachments/{attachment_id}{ext}"
                    await asyncio.to_thread(zf.write, file_path, archive_path)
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
    ) -> dict:
        """生成备份清单"""
        if dir_stats is None:
            dir_stats = {}
        kb_document_tables = self._collect_kb_document_tables()
        attachment_files = self._collect_attachment_files(main_data)
        kb_media_files = self._collect_kb_media_files()

        manifest = {
            "version": BACKUP_MANIFEST_VERSION,
            "astrbot_version": VERSION,
            "exported_at": datetime.now(UTC).isoformat(),
            "origin": "exported",  # 标记备份来源：exported=本实例导出, uploaded=用户上传
            "schema_version": {
                "main_db": "v4",
                "kb_db": "v1",
            },
            "tables": {
                "main_db": list(main_data.keys()),
                "kb_metadata": list(kb_meta_data.keys()),
                "kb_documents": kb_document_tables,
            },
            "files": {
                "attachments": attachment_files,
                "kb_media": kb_media_files,
            },
            "directories": list(dir_stats.keys()),
            "checksums": self._checksums,
            "statistics": {
                "main_db": {
                    table: len(records) for table, records in main_data.items()
                },
                "kb_metadata": {
                    table: len(records) for table, records in kb_meta_data.items()
                },
                "directories": dir_stats,
            },
        }

        return manifest

    def _collect_kb_document_tables(self) -> dict[str, str]:
        if not self.kb_manager:
            return {}
        return dict.fromkeys(self.kb_manager.kb_insts, "documents")

    def _collect_attachment_files(self, main_data: dict[str, list[dict]]) -> list[str]:
        attachment_files: list[str] = []
        for attachment in main_data.get("attachments", []):
            attachment_id = attachment.get("attachment_id", "")
            path = attachment.get("path", "")
            if attachment_id and path:
                attachment_files.append(f"{attachment_id}{os.path.splitext(path)[1]}")
        return attachment_files

    def _collect_kb_media_files(self) -> dict[str, list[str]]:
        if not self.kb_manager:
            return {}

        kb_media_files: dict[str, list[str]] = {}
        for kb_id, kb_helper in self.kb_manager.kb_insts.items():
            media_files: list[str] = []
            media_dir = kb_helper.kb_medias_dir
            if media_dir.exists():
                for _, _, files in os.walk(media_dir):
                    media_files.extend(files)
            if media_files:
                kb_media_files[kb_id] = media_files
        return kb_media_files
