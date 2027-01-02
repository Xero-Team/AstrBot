"""Migration sequence for the main SQLite store (``data/astrbot.db``)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncConnection
from sqlmodel import SQLModel

from astrbot.core.db.migrations.runner import Migration
from astrbot.core.db.po.registry import import_all_models


async def _initial_schema(conn: AsyncConnection) -> None:
    """Create the current schema on a fresh store.

    ``create_all`` is idempotent, so this is also the baseline for a store that
    already has the current tables. The reshape from a legacy ``data_v4.db`` is
    handled by the one-time import, not by a step here.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_conversation_shares(conn: AsyncConnection) -> None:
    """Create the conversation share table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_external_identities(conn: AsyncConnection) -> None:
    """Create the external identity table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_umo_senders(conn: AsyncConnection) -> None:
    """Create the UMO sender table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_chat_request_stats(conn: AsyncConnection) -> None:
    """Create the chat request statistics table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_cron_interval_columns(conn: AsyncConnection) -> None:
    """Add fixed-interval scheduling columns to ``cron_jobs``.

    ``create_all`` does not alter existing tables, so a store created before
    this revision keeps its original ``cron_jobs`` columns. The step is
    conditional because a fresh store already has both columns from the
    baseline.
    """
    result = await conn.exec_driver_sql("PRAGMA table_info(cron_jobs)")
    columns = {str(row["name"]) for row in result.mappings()}
    for column, sql_type in (
        ("interval_seconds", "INTEGER"),
        ("interval_anchor_at", "DATETIME"),
    ):
        if column not in columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE cron_jobs ADD COLUMN {column} {sql_type}",
            )


async def _add_knowledge_base_task_files(conn: AsyncConnection) -> None:
    """Add the ordered file list column to ``knowledge_base_tasks``.

    ``create_all`` does not alter existing tables, so a store created before
    this revision keeps its original ``knowledge_base_tasks`` columns. The
    step is conditional because a fresh store already has the column.
    """
    result = await conn.exec_driver_sql("PRAGMA table_info(knowledge_base_tasks)")
    columns = {str(row["name"]) for row in result.mappings()}
    if "files" not in columns:
        await conn.exec_driver_sql(
            "ALTER TABLE knowledge_base_tasks ADD COLUMN files JSON",
        )


async def _add_conversation_compression_snapshots(conn: AsyncConnection) -> None:
    """Create the pre-compression snapshot table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_permission_usage(conn: AsyncConnection) -> None:
    """Create the permission-rule rate-limit usage table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_interactive_views(conn: AsyncConnection) -> None:
    """Create the plugin interactive view tables on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing tables. Fresh
    stores already create them in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


async def _add_button_callbacks(conn: AsyncConnection) -> None:
    """Create the button callback table on an upgraded store.

    ``create_all`` is idempotent, so it adds only the missing table. Fresh
    stores already create it in revision 1.
    """
    import_all_models()
    await conn.run_sync(SQLModel.metadata.create_all)


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "create current schema", _initial_schema),
    Migration(2, "add conversation shares", _add_conversation_shares),
    Migration(3, "add dashboard external identities", _add_external_identities),
    Migration(4, "add UMO sender names", _add_umo_senders),
    Migration(5, "add chat request statistics", _add_chat_request_stats),
    Migration(6, "add cron interval scheduling columns", _add_cron_interval_columns),
    Migration(7, "add knowledge base task file lists", _add_knowledge_base_task_files),
    Migration(
        8,
        "add conversation compression snapshots",
        _add_conversation_compression_snapshots,
    ),
    Migration(9, "add permission usage", _add_permission_usage),
    Migration(10, "add interactive views", _add_interactive_views),
    Migration(11, "add button callbacks", _add_button_callbacks),
)
