"""AstrBot 备份模块共享常量

此文件定义了导出器和导入器共享的常量，确保两端配置一致。
"""

import re
from pathlib import Path

from sqlmodel import SQLModel

from astrbot.core.db.po import (
    ApiKey,
    Attachment,
    ButtonCallbackRecord,
    ChatRequestStat,
    ChatUIProject,
    CommandConfig,
    CommandConflict,
    ConversationCompressionSnapshot,
    ConversationV2,
    CronJob,
    DashboardTrustedDevice,
    InteractiveViewActionRecord,
    InteractiveViewRecord,
    PlatformMessageHistory,
    PlatformSession,
    PlatformStat,
    Preference,
    Prompt,
    PromptFolder,
    ProviderStat,
    SessionProjectRelation,
    UmoAlias,
    UmoSender,
    WebChatThread,
)
from astrbot.core.knowledge_base.models import (
    KBDocument,
    KBMedia,
    KnowledgeBase,
)
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_dashboard_path,
    get_astrbot_knowledge_base_path,
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
    get_astrbot_skills_path,
    get_astrbot_t2i_templates_path,
    get_astrbot_temp_path,
    get_astrbot_webchat_path,
)

# ============================================================
# 共享常量 - 确保导出和导入端配置一致
# ============================================================

# 主数据库模型类映射
MAIN_DB_MODELS: dict[str, type[SQLModel]] = {
    "platform_stats": PlatformStat,
    "provider_stats": ProviderStat,
    "chat_request_stats": ChatRequestStat,
    "conversations": ConversationV2,
    "conversation_compression_snapshots": ConversationCompressionSnapshot,
    "cron_jobs": CronJob,
    "prompt_folders": PromptFolder,
    "prompts": Prompt,
    "preferences": Preference,
    "platform_message_history": PlatformMessageHistory,
    "platform_sessions": PlatformSession,
    "webchat_threads": WebChatThread,
    "chatui_projects": ChatUIProject,
    "session_project_relations": SessionProjectRelation,
    "attachments": Attachment,
    "command_configs": CommandConfig,
    "command_conflicts": CommandConflict,
    "umo_aliases": UmoAlias,
    "umo_senders": UmoSender,
    "api_keys": ApiKey,
    "button_callbacks": ButtonCallbackRecord,
    "interactive_views": InteractiveViewRecord,
    "interactive_view_actions": InteractiveViewActionRecord,
}

# Device trust must be re-established after restore, never copied from a backup.
EXCLUDED_MAIN_DB_MODELS: dict[str, type[SQLModel]] = {
    "dashboard_trusted_devices": DashboardTrustedDevice,
}

# 知识库元数据模型类映射
KB_METADATA_MODELS: dict[str, type[SQLModel]] = {
    "knowledge_bases": KnowledgeBase,
    "kb_documents": KBDocument,
    "kb_media": KBMedia,
}

# Vector index files owned by the configured knowledge-base backend.
KB_VECTOR_INDEX_FILENAMES: tuple[str, ...] = ("index.faiss", "index.npz")


def get_backup_directories() -> dict[str, str]:
    """获取需要备份的目录列表

    使用 astrbot_path 模块动态获取路径，支持通过环境变量 ASTRBOT_ROOT 自定义根目录。

    Returns:
        dict: 键为备份文件中的目录名称，值为目录的绝对路径
    """
    return {
        "plugins": get_astrbot_plugin_path(),  # 插件本体
        "plugin_data": get_astrbot_plugin_data_path(),  # 插件数据
        "config": get_astrbot_config_path(),  # 配置目录
        "t2i_templates": get_astrbot_t2i_templates_path(),  # T2I 模板
        "webchat": get_astrbot_webchat_path(),  # WebChat 数据
        "temp": get_astrbot_temp_path(),  # 临时文件
        "skills": get_astrbot_skills_path(),  # Skills
        "dashboard": get_astrbot_dashboard_path(),  # Dashboard appearance assets
    }


# 备份清单版本号
BACKUP_MANIFEST_VERSION = "1.1"

_KB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KB_RESERVED_NAMES = frozenset(
    {".", "..", "kb.db", "kb.db-wal", "kb.db-shm", "kb.db-journal"}
)


def normalize_kb_id(value: object) -> str | None:
    """Return a trimmed, path-safe knowledge-base id or ``None``."""
    if not isinstance(value, str):
        return None
    kb_id = value.strip()
    if not kb_id or kb_id in _KB_RESERVED_NAMES or not _KB_ID_RE.fullmatch(kb_id):
        return None
    return kb_id


def resolve_kb_root(kb_root_dir: str | Path | None, kb_db: object) -> Path:
    """Resolve the knowledge-base storage root from an override or ``kb_db``."""
    if kb_root_dir is not None:
        return Path(kb_root_dir)
    kb_db_path = getattr(kb_db, "db_path", None)
    if isinstance(kb_db_path, (str, Path)):
        return Path(kb_db_path).parent
    return Path(get_astrbot_knowledge_base_path())


def resolve_safe_kb_dir(kb_root: Path, kb_id: object) -> Path | None:
    """Resolve a direct, non-symlink child directory for ``kb_id`` under ``kb_root``."""
    normalized = normalize_kb_id(kb_id)
    if normalized is None:
        return None
    try:
        candidate = kb_root / normalized
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=False)
        if resolved.parent != kb_root.resolve(strict=False):
            return None
        if resolved.exists() and not resolved.is_dir():
            return None
        return resolved
    except OSError, ValueError:
        return None
