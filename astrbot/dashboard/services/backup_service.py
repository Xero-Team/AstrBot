import asyncio
import json
import os
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot import logger
from astrbot.core.backup.exporter import AstrBotExporter
from astrbot.core.backup.importer import AstrBotImporter
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.db.protocols import DatabaseSessionStore
from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager
from astrbot.core.platform.button_interaction import invalidate_button_callback_cache
from astrbot.core.utils.astrbot_path import (
    get_astrbot_backups_path,
    get_astrbot_data_path,
)
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.shared_preferences import SharedPreferences
from astrbot.core.utils.task_utils import create_tracked_task
from astrbot.dashboard.services.chunked_upload_service import (
    ChunkedUploadError,
    ChunkedUploadService,
)
from astrbot.dashboard.upload_utils import UploadLimitError

CHUNK_SIZE = 1024 * 1024
MAX_BACKUP_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
MAX_DIRECT_UPLOAD_BYTES = 128 * 1024 * 1024
_BACKGROUND_TASK_ERROR = "Backup task failed"
_MAX_TASK_HISTORY = 128
_ACTIVE_TASK_STATUSES = frozenset({"pending", "processing"})


def validate_backup_filename(filename: str | None, *, missing: str) -> str:
    """Return one plain .zip filename inside the configured backup directory."""
    if not filename:
        raise BackupServiceError(missing)
    name = str(filename).strip()
    if (
        not name
        or name in {".", "..", ".zip"}
        or ".." in name
        or "/" in name
        or "\\" in name
        or Path(name).is_absolute()
        or (len(name) >= 2 and name[1] == ":")
        or not name.lower().endswith(".zip")
    ):
        raise BackupServiceError("无效的文件名")
    return name


class BackupServiceError(Exception):
    def __init__(self, message: str, *, status_code: int = 200) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class BackupDownload:
    path: str
    filename: str


def secure_filename(filename: str) -> str:
    filename = filename.replace("\\", "/")
    filename = os.path.basename(filename)
    filename = filename.replace("..", "_")
    filename = re.sub(r"[^\w\-.]", "_", filename)
    filename = filename.strip(".")
    if not filename or filename.replace("_", "") == "":
        filename = "backup"
    return filename


def generate_unique_filename(original_filename: str) -> str:
    name, ext = os.path.splitext(original_filename)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    return f"{name}_{timestamp}_{suffix}{ext}"


class BackupService:
    preferences: SharedPreferences | None = None

    def __init__(
        self,
        db: DatabaseSessionStore,
        config: AstrBotConfig,
        knowledge_base_manager: KnowledgeBaseManager,
        preferences: SharedPreferences | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.knowledge_base_manager = knowledge_base_manager
        self.preferences = preferences
        self.backup_dir = get_astrbot_backups_path()
        self.data_dir = get_astrbot_data_path()
        self.chunks_dir = os.path.join(self.backup_dir, ".chunks")
        self.backup_tasks: dict[str, dict] = {}
        self.backup_progress: dict[str, dict] = {}
        self.chunked_uploads = ChunkedUploadService(self.chunks_dir)
        self._background_tasks: set[asyncio.Task] = set()
        self._active_data_task: str | None = None
        self._active_import_path: str | None = None

    async def shutdown(self) -> None:
        """Stop background cleanup owned by the backup service."""
        await self.chunked_uploads.shutdown()

    @staticmethod
    def _payload(data: object) -> dict[str, Any]:
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _validate_backup_filename(filename: str | None, *, missing: str) -> str:
        return validate_backup_filename(filename, missing=missing)

    def _resolve_backup_path(self, filename: str) -> Path:
        name = validate_backup_filename(filename, missing="缺少参数 filename")
        root = Path(self.backup_dir).resolve(strict=False)
        try:
            entries = list(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if os.path.normcase(entry.name) != os.path.normcase(name):
                continue
            try:
                resolved = entry.resolve(strict=True)
            except OSError:
                break
            if resolved.is_relative_to(root) and resolved.is_file():
                return resolved
            break
        raise BackupServiceError(f"备份文件不存在: {name}")

    def _init_task(self, task_id: str, task_type: str, status: str = "pending") -> None:
        self.backup_tasks[task_id] = {
            "type": task_type,
            "status": status,
            "result": None,
            "error": None,
        }
        self.backup_progress[task_id] = {
            "status": status,
            "stage": "waiting",
            "current": 0,
            "total": 100,
            "message": "",
        }
        self._prune_task_history()

    def _prune_task_history(self) -> None:
        """Retain bounded terminal task history for progress polling."""
        overflow = len(self.backup_tasks) - _MAX_TASK_HISTORY
        if overflow <= 0:
            return
        for task_id, info in list(self.backup_tasks.items()):
            if overflow <= 0:
                break
            if info["status"] in _ACTIVE_TASK_STATUSES:
                continue
            self.backup_tasks.pop(task_id, None)
            self.backup_progress.pop(task_id, None)
            overflow -= 1

    def _set_task_result(
        self,
        task_id: str,
        status: str,
        result: dict | None = None,
        error: str | None = None,
    ) -> None:
        if task_id in self.backup_tasks:
            self.backup_tasks[task_id]["status"] = status
            self.backup_tasks[task_id]["result"] = result
            self.backup_tasks[task_id]["error"] = error
        if task_id in self.backup_progress:
            self.backup_progress[task_id]["status"] = status

    def _update_progress(
        self,
        task_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        current: int | None = None,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        if task_id not in self.backup_progress:
            return
        progress = self.backup_progress[task_id]
        if status is not None:
            progress["status"] = status
            if task_id in self.backup_tasks:
                self.backup_tasks[task_id]["status"] = status
        if stage is not None:
            progress["stage"] = stage
        if current is not None:
            progress["current"] = current
        if total is not None:
            progress["total"] = total
        if message is not None:
            progress["message"] = message

    def _make_progress_callback(self, task_id: str):
        async def _callback(
            stage: str,
            current: int,
            total: int,
            message: str = "",
        ) -> None:
            self._update_progress(
                task_id,
                status="processing",
                stage=stage,
                current=current,
                total=total,
                message=message,
            )

        return _callback

    def get_backup_manifest(self, zip_path: str) -> dict | None:
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                if "manifest.json" in zf.namelist():
                    manifest_data = zf.read("manifest.json")
                    return json.loads(manifest_data.decode("utf-8"))
                return None
        except Exception as exc:
            logger.debug("读取备份 manifest 失败: %s", safe_error("", exc))
        return None

    def list_backups(self, *, page: int, page_size: int) -> dict:
        self.chunked_uploads.ensure_cleanup_task_started()
        Path(self.backup_dir).mkdir(parents=True, exist_ok=True)

        backup_files = []
        for filename in os.listdir(self.backup_dir):
            if not filename.endswith(".zip") or filename.startswith("."):
                continue

            file_path = os.path.join(self.backup_dir, filename)
            if not os.path.isfile(file_path):
                continue

            stat: os.stat_result | None = None
            try:
                with open(file_path, "rb") as archive_file:
                    with zipfile.ZipFile(archive_file, "r") as archive:
                        if "manifest.json" in archive.namelist():
                            manifest = json.loads(
                                archive.read("manifest.json").decode("utf-8")
                            )
                        else:
                            manifest = None

                    # Use metadata from the same open file as the manifest.
                    # A path replacement during the scan must not mix metadata
                    # from a different archive into this row.
                    file_stat = os.fstat(archive_file.fileno())
                    path_stat = os.stat(file_path)
                    if (file_stat.st_dev, file_stat.st_ino) != (
                        path_stat.st_dev,
                        path_stat.st_ino,
                    ):
                        logger.debug(f"Backup file changed while listing: {filename}")
                        continue
                    stat = file_stat
            except FileNotFoundError:
                # The archive disappeared during the scan; skip this row.
                logger.debug(f"Backup file vanished while listing: {filename}")
                continue
            except Exception as exc:
                logger.debug("读取备份 manifest 失败: %s", safe_error("", exc))
                manifest = None

            if manifest is None or stat is None:
                logger.debug(f"跳过无效备份文件: {filename}")
                continue

            backup_files.append(
                {
                    "filename": filename,
                    "size": stat.st_size,
                    "created_at": stat.st_mtime,
                    "type": manifest.get("origin", "exported"),
                    "astrbot_version": manifest.get("astrbot_version", "未知"),
                    "exported_at": manifest.get("exported_at"),
                }
            )

        backup_files.sort(key=lambda x: x["created_at"], reverse=True)
        start = (page - 1) * page_size
        end = start + page_size

        return {
            "items": backup_files[start:end],
            "total": len(backup_files),
            "page": page,
            "page_size": page_size,
        }

    def _claim_data_task(self) -> None:
        if self._active_data_task is not None:
            raise BackupServiceError("已有备份导入或导出任务正在运行")

    def export_backup(self) -> dict:
        self._claim_data_task()
        task_id = str(uuid.uuid4())
        self._active_data_task = task_id
        try:
            self._init_task(task_id, "export", "pending")
            create_tracked_task(
                self._background_tasks,
                self.background_export_task(task_id),
                name=f"backup-export:{task_id}",
            )
        except BaseException:
            self._active_data_task = None
            raise
        return {
            "task_id": task_id,
            "message": "export task created, processing in background",
        }

    async def _flush_preferences(self) -> None:
        """Flush pending preference writes before backup export or import."""
        preferences = self.preferences
        if (
            preferences is not None
            and getattr(preferences, "db_helper", None) is self.db
        ):
            await preferences.flush()

    def _invalidate_restored_caches(self) -> None:
        """Drop database-backed caches after a committed restore."""
        invalidate_button_callback_cache()
        preferences = self.preferences
        if (
            preferences is not None
            and getattr(preferences, "db_helper", None) is self.db
        ):
            preferences.invalidate_cache()

    async def background_export_task(self, task_id: str) -> None:
        try:
            self._update_progress(task_id, status="processing", message="正在初始化...")
            await self._flush_preferences()
            kb_manager = self.knowledge_base_manager
            exporter = AstrBotExporter(
                main_db=self.db,
                kb_manager=kb_manager,
                config_path=os.path.join(self.data_dir, "cmd_config.json"),
            )
            zip_path = await exporter.export_all(
                output_dir=self.backup_dir,
                progress_callback=self._make_progress_callback(task_id),
            )
            self._set_task_result(
                task_id,
                "completed",
                result={
                    "filename": os.path.basename(zip_path),
                    "path": zip_path,
                    "size": os.path.getsize(zip_path),
                },
            )
        except Exception as exc:
            logger.error(
                "后台导出任务 %s 失败: %s",
                task_id,
                safe_error("", exc),
            )
            self._set_task_result(task_id, "failed", error=_BACKGROUND_TASK_ERROR)
        finally:
            if self._active_data_task == task_id:
                self._active_data_task = None

    async def upload_backup(self, file: Any | None) -> dict:
        if not file:
            raise BackupServiceError("缺少备份文件")
        if not file.filename or not file.filename.endswith(".zip"):
            raise BackupServiceError("请上传 ZIP 格式的备份文件")

        safe_filename = secure_filename(file.filename)
        unique_filename = generate_unique_filename(safe_filename)

        Path(self.backup_dir).mkdir(parents=True, exist_ok=True)
        zip_path = os.path.join(self.backup_dir, unique_filename)
        try:
            await file.save(zip_path, max_bytes=MAX_DIRECT_UPLOAD_BYTES)
        except UploadLimitError as exc:
            raise BackupServiceError(
                f"Backup file exceeds the size limit "
                f"({MAX_DIRECT_UPLOAD_BYTES // (1024**2)} MB); "
                "use chunked upload instead."
            ) from exc

        logger.info(
            "上传的备份文件已保存: %s (原始名称: %s)",
            unique_filename,
            file.filename,
        )
        return {
            "filename": unique_filename,
            "original_filename": file.filename,
            "size": os.path.getsize(zip_path),
        }

    def upload_init(self, data: object, *, owner: str = "") -> dict:
        payload = self._payload(data)
        filename = payload.get("filename")
        total_size = payload.get("total_size", 0)

        if not filename:
            raise BackupServiceError("缺少 filename 参数")
        if not filename.endswith(".zip"):
            raise BackupServiceError("请上传 ZIP 格式的备份文件")
        if total_size <= 0:
            raise BackupServiceError("无效的文件大小")
        if total_size > MAX_BACKUP_TOTAL_BYTES:
            raise BackupServiceError(
                f"Backup file exceeds the size limit "
                f"({MAX_BACKUP_TOTAL_BYTES // (1024**3)} GB). "
                "You can copy it into the backups folder of the data directory "
                "via FTP/SFTP and restore it from the backup list."
            )

        unique_filename = generate_unique_filename(secure_filename(filename))
        self.chunked_uploads.ensure_cleanup_task_started()
        try:
            session = self.chunked_uploads.init_session(
                owner=owner,
                purpose="backup",
                filename=unique_filename,
                original_filename=filename,
                total_size=total_size,
            )
        except ChunkedUploadError as exc:
            raise BackupServiceError(str(exc)) from exc

        return {
            "upload_id": session.id,
            "chunk_size": session.chunk_size,
            "total_chunks": session.total_chunks,
            "filename": unique_filename,
        }

    async def upload_chunk(
        self,
        *,
        upload_id: str | None,
        chunk_index_str: str | None,
        chunk_file: Any | None,
        owner: str = "",
    ) -> dict:
        if not upload_id or chunk_index_str is None:
            raise BackupServiceError("缺少必要参数")

        try:
            chunk_index = int(chunk_index_str)
        except ValueError as exc:
            raise BackupServiceError("无效的分片索引") from exc

        if not chunk_file:
            raise BackupServiceError("缺少分片数据")

        try:
            return await self.chunked_uploads.save_chunk(
                upload_id, chunk_index, chunk_file, owner=owner
            )
        except ChunkedUploadError as exc:
            raise BackupServiceError(str(exc)) from exc

    def mark_backup_as_uploaded(self, zip_path: str) -> None:
        try:
            manifest = {"origin": "uploaded", "uploaded_at": datetime.now().isoformat()}
            with zipfile.ZipFile(zip_path, "r") as zf:
                if "manifest.json" in zf.namelist():
                    manifest_data = zf.read("manifest.json")
                    manifest = json.loads(manifest_data.decode("utf-8"))
                    manifest["origin"] = "uploaded"
                    manifest["uploaded_at"] = datetime.now().isoformat()

            with zipfile.ZipFile(zip_path, "a") as zf:
                new_manifest = json.dumps(manifest, ensure_ascii=False, indent=2)
                zf.writestr("manifest.json", new_manifest)

            logger.debug(f"已标记备份为上传来源: {zip_path}")
        except Exception as exc:
            logger.warning("标记备份来源失败: %s", safe_error("", exc))

    async def upload_complete(self, data: object, *, owner: str = "") -> dict:
        payload = self._payload(data)
        upload_id = payload.get("upload_id")

        if not upload_id:
            raise BackupServiceError("缺少 upload_id 参数")

        try:
            session = self.chunked_uploads.get_session(upload_id, owner=owner)
            Path(self.backup_dir).mkdir(parents=True, exist_ok=True)
            output_path = os.path.join(self.backup_dir, session.filename)
            file_size = await self.chunked_uploads.assemble(
                upload_id, output_path, owner=owner
            )
        except ChunkedUploadError as exc:
            raise BackupServiceError(str(exc)) from exc

        self.mark_backup_as_uploaded(output_path)
        logger.info(
            "分片上传完成: %s, size=%s, chunks=%s",
            session.filename,
            file_size,
            session.total_chunks,
        )

        return {
            "filename": session.filename,
            "original_filename": session.original_filename,
            "size": file_size,
        }

    async def upload_abort(
        self, data: object, *, owner: str = ""
    ) -> tuple[dict | None, str | None]:
        payload = self._payload(data)
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise BackupServiceError("缺少 upload_id 参数")

        try:
            if await self.chunked_uploads.abort(upload_id, owner=owner):
                logger.info("取消分片上传: %s", upload_id)
        except ChunkedUploadError as exc:
            raise BackupServiceError(str(exc)) from exc

        return None, "上传已取消"

    def upload_status(self, data: object, *, owner: str = "") -> dict:
        payload = self._payload(data)
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise BackupServiceError("缺少 upload_id 参数")

        try:
            return self.chunked_uploads.session_status(upload_id, owner=owner)
        except ChunkedUploadError as exc:
            raise BackupServiceError(str(exc)) from exc

    def check_backup(self, data: object) -> dict:
        payload = self._payload(data)
        filename = self._validate_backup_filename(
            payload.get("filename"),
            missing="缺少 filename 参数",
        )
        zip_path = str(self._resolve_backup_path(filename))

        kb_manager = self.knowledge_base_manager
        importer = AstrBotImporter(
            main_db=self.db,
            kb_manager=kb_manager,
            config_path=os.path.join(self.data_dir, "cmd_config.json"),
        )
        return importer.pre_check(zip_path).to_dict()

    def import_backup(self, data: object) -> dict:
        payload = self._payload(data)
        filename = self._validate_backup_filename(
            payload.get("filename"),
            missing="缺少 filename 参数",
        )
        confirmed = payload.get("confirmed", False)
        if not confirmed:
            raise BackupServiceError(
                "请先确认导入。导入将会清空并覆盖现有数据，此操作不可撤销。"
            )

        zip_path = str(self._resolve_backup_path(filename))

        self._claim_data_task()
        task_id = str(uuid.uuid4())
        self._active_data_task = task_id
        self._active_import_path = zip_path
        try:
            self._init_task(task_id, "import", "pending")
            create_tracked_task(
                self._background_tasks,
                self.background_import_task(task_id, zip_path),
                name=f"backup-import:{task_id}",
            )
        except BaseException:
            self._active_data_task = None
            self._active_import_path = None
            raise

        return {
            "task_id": task_id,
            "message": "import task created, processing in background",
        }

    async def background_import_task(self, task_id: str, zip_path: str) -> None:
        try:
            self._update_progress(task_id, status="processing", message="正在初始化...")
            await self._flush_preferences()
            kb_manager = self.knowledge_base_manager
            importer = AstrBotImporter(
                main_db=self.db,
                kb_manager=kb_manager,
                config_path=os.path.join(self.data_dir, "cmd_config.json"),
            )
            result = await importer.import_all(
                zip_path=zip_path,
                mode="replace",
                progress_callback=self._make_progress_callback(task_id),
                on_main_db_imported=self._invalidate_restored_caches,
            )

            if result.success:
                self._set_task_result(task_id, "completed", result=result.to_dict())
            else:
                logger.error(
                    "后台导入任务 %s 失败: %s",
                    task_id,
                    safe_error("", "; ".join(result.errors)),
                )
                self._set_task_result(
                    task_id,
                    "failed",
                    error=_BACKGROUND_TASK_ERROR,
                )
        except Exception as exc:
            logger.error(
                "后台导入任务 %s 失败: %s",
                task_id,
                safe_error("", exc),
            )
            self._set_task_result(task_id, "failed", error=_BACKGROUND_TASK_ERROR)
        finally:
            if self._active_data_task == task_id:
                self._active_data_task = None
            self._active_import_path = None

    def get_progress(self, task_id: str | None) -> dict:
        if not task_id:
            raise BackupServiceError("缺少参数 task_id")
        if task_id not in self.backup_tasks:
            raise BackupServiceError("找不到该任务")

        task_info = self.backup_tasks[task_id]
        status = task_info["status"]
        response_data = {
            "task_id": task_id,
            "type": task_info["type"],
            "status": status,
        }

        if status == "processing" and task_id in self.backup_progress:
            response_data["progress"] = self.backup_progress[task_id]
        if status == "completed":
            response_data["result"] = task_info["result"]
        if status == "failed":
            response_data["error"] = task_info["error"]

        return response_data

    def prepare_download(
        self,
        *,
        filename: str | None,
    ) -> BackupDownload:
        if not filename:
            raise BackupServiceError("缺少参数 filename")

        filename = self._validate_backup_filename(filename, missing="缺少参数 filename")
        file_path = self._resolve_backup_path(filename)
        return BackupDownload(path=str(file_path), filename=filename)

    def _is_active_import(self, file_path: str) -> bool:
        active = self._active_import_path
        if not active:
            return False
        try:
            return os.path.samefile(file_path, active)
        except OSError:
            return False

    def delete_backup(self, data: object) -> tuple[dict | None, str | None]:
        payload = self._payload(data)
        filename = self._validate_backup_filename(
            payload.get("filename"),
            missing="缺少参数 filename",
        )
        file_path = self._resolve_backup_path(filename)
        if self._is_active_import(str(file_path)):
            raise BackupServiceError("该备份正在导入，无法删除")

        os.remove(file_path)
        return None, "删除备份成功"

    def rename_backup(self, data: object) -> dict:
        payload = self._payload(data)
        filename = self._validate_backup_filename(
            payload.get("filename"),
            missing="缺少参数 filename",
        )
        new_name = payload.get("new_name")
        if not new_name:
            raise BackupServiceError("缺少参数 new_name")

        new_name = secure_filename(new_name)
        if new_name.endswith(".zip"):
            new_name = new_name[:-4]
        if not new_name or new_name.replace("_", "") == "":
            raise BackupServiceError("新文件名无效")

        new_filename = f"{new_name}.zip"
        old_path = self._resolve_backup_path(filename)

        new_path = os.path.join(self.backup_dir, new_filename)
        if self._is_active_import(str(old_path)):
            raise BackupServiceError("该备份正在导入，无法重命名")
        if os.path.exists(new_path):
            raise BackupServiceError(f"文件名 '{new_filename}' 已存在")

        os.rename(old_path, new_path)
        logger.info(f"备份文件重命名: {filename} -> {new_filename}")
        return {
            "old_filename": filename,
            "new_filename": new_filename,
        }
