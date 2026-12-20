import asyncio
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select

from astrbot import logger
from astrbot.core.knowledge_base.models import KBDocument
from astrbot.core.utils.error_redaction import safe_error

from .constants import (
    KB_METADATA_MODELS,
    KB_VECTOR_INDEX_FILENAMES,
    normalize_kb_id,
    resolve_kb_root,
    resolve_safe_kb_dir,
)

if TYPE_CHECKING:
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager


def _validate_kb_id(value: object) -> str | None:
    return normalize_kb_id(value)


async def clear_kb_data(
    kb_manager: KnowledgeBaseManager | None,
    kb_root_dir: str | Path | None = None,
) -> None:
    """Clear KB metadata and remove active and stale KB storage directories.

    Preserves ``kb.db`` (and SQLite sidecars) as well as unrelated directories
    under the knowledge-base root that are neither registered in ``kb.db`` nor
    recognizable KB storage directories.

    Args:
        kb_manager: Knowledge base manager instance.
        kb_root_dir: Optional knowledge-base storage root override.
    """

    if kb_manager is None:
        return

    kb_root = resolve_kb_root(kb_root_dir, getattr(kb_manager, "kb_db", None))
    known_kb_ids: set[str] = set()
    kb_model = KB_METADATA_MODELS["knowledge_bases"]

    async with kb_manager.kb_db.get_db() as session:
        async with session.begin():
            result = await session.execute(select(kb_model.kb_id))
            for kb_id in result.scalars().all():
                normalized = normalize_kb_id(kb_id)
                if normalized is not None:
                    known_kb_ids.add(normalized)
            for table_name, model_class in KB_METADATA_MODELS.items():
                await session.execute(delete(model_class))
                logger.debug("已清空知识库表 %s", table_name)

    # Terminate and delete loaded KB instances first so file handles close.
    for kb_id, kb_helper in list(kb_manager.kb_insts.items()):
        normalized = normalize_kb_id(kb_id)
        if normalized is not None:
            known_kb_ids.add(normalized)
        try:
            await kb_helper.terminate()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("终止知识库失败: %s", safe_error("", exc))
        target_dir = resolve_safe_kb_dir(kb_root, kb_id)
        if target_dir is None:
            target_dir = resolve_safe_kb_dir(kb_root, normalized)
        if target_dir is not None and target_dir.exists():
            try:
                shutil.rmtree(target_dir)
            except OSError as exc:
                logger.warning("清理知识库目录失败: %s", safe_error("", exc))

    kb_manager.kb_insts.clear()

    # Remove remaining stale/unloaded KB directories without touching kb.db
    # sidecars or unrelated folders under the knowledge-base root.
    if kb_root.is_dir():
        for entry in kb_root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if normalize_kb_id(entry.name) is None:
                continue
            is_known_kb = entry.name in known_kb_ids
            has_kb_markers = (entry / "doc.db").is_file() or any(
                (entry / filename).is_file() for filename in KB_VECTOR_INDEX_FILENAMES
            )
            if not (is_known_kb or has_kb_markers):
                continue
            try:
                shutil.rmtree(entry)
            except OSError as exc:
                logger.warning("清理知识库目录失败: %s", safe_error("", exc))


def _normalize_kb_document_row(row: dict[str, Any]) -> dict[str, Any]:
    """Fill identity columns so pre-identity backups import with unique keys."""
    normalized = dict(row)
    doc_id = str(normalized.get("doc_id") or "")
    if not normalized.get("identity_key"):
        normalized["identity_key"] = f"legacy:{doc_id}" if doc_id else ""
    normalized.setdefault("content_hash", "")
    normalized.setdefault("source_kind", "file")
    normalized.setdefault("source_url", None)
    return normalized


async def import_kb_metadata_tables(
    kb_manager: KnowledgeBaseManager | None,
    kb_meta_data: dict[str, list[dict[str, Any]]],
    imported_tables: dict[str, int],
    convert_datetime_fields: Any,
) -> None:
    """Import knowledge base metadata tables into the KB database.

    Args:
        kb_manager: Knowledge base manager instance.
        kb_meta_data: Raw metadata table payload from the backup.
        imported_tables: Mutable import statistics map to update in place.
        convert_datetime_fields: Row normalization callback.
    """

    if kb_manager is None:
        return

    async with kb_manager.kb_db.get_db() as session:
        async with session.begin():
            for table_name, rows in kb_meta_data.items():
                model_class = KB_METADATA_MODELS.get(table_name)
                if model_class is None:
                    continue

                count = 0
                for row in rows:
                    try:
                        normalized_row = convert_datetime_fields(row, model_class)
                        if model_class is KBDocument:
                            normalized_row = _normalize_kb_document_row(normalized_row)
                        allowed = set(model_class.model_fields)
                        normalized_row = {
                            key: value
                            for key, value in normalized_row.items()
                            if key in allowed
                        }
                        if "kb_id" in normalized_row:
                            kb_id = _validate_kb_id(normalized_row["kb_id"])
                            if kb_id is None:
                                logger.warning(
                                    "跳过包含无效知识库 ID 的备份记录: %s",
                                    table_name,
                                )
                                continue
                            normalized_row["kb_id"] = kb_id
                        async with session.begin_nested():
                            session.add(model_class(**normalized_row))
                            await session.flush()
                        count += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("导入知识库记录失败: %s", safe_error("", exc))

                imported_tables[f"kb_{table_name}"] = count
