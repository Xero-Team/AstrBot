"""Table models for the main SQLite database.

This package entry point re-exports table=True models. Schema registration is
owned by ``astrbot.core.db.po.registry.import_all_models``.
"""

from astrbot.core.db.po.api_keys import ApiKey
from astrbot.core.db.po.attachments import Attachment
from astrbot.core.db.po.auth import (
    AuthAuditLog,
    AuthCapability,
    AuthPlatformMembershipFact,
    AuthPolicyOverride,
    AuthRoleBinding,
    AuthStepUpCredential,
    DashboardAccount,
    DashboardExternalIdentity,
    DashboardTrustedDevice,
    PermissionUsage,
)
from astrbot.core.db.po.button_callbacks import ButtonCallbackRecord
from astrbot.core.db.po.commands import CommandConfig, CommandConflict
from astrbot.core.db.po.conversations import (
    ConversationCompressionSnapshot,
    ConversationV2,
)
from astrbot.core.db.po.cron import CronJob
from astrbot.core.db.po.interactive_views import (
    InteractiveViewActionRecord,
    InteractiveViewRecord,
)
from astrbot.core.db.po.knowledge_base import KnowledgeBaseTask
from astrbot.core.db.po.memory import (
    MemoryEpisode,
    MemoryFact,
    MemoryOperationLog,
    MemoryProfile,
    MemoryScopePolicyRecord,
    MemoryTuningTask,
)
from astrbot.core.db.po.message_history import PlatformMessageHistory
from astrbot.core.db.po.preferences import Preference
from astrbot.core.db.po.projects import ChatUIProject, SessionProjectRelation
from astrbot.core.db.po.prompts import Prompt, PromptFolder
from astrbot.core.db.po.session_bridge import SessionBridgeDelivery, SessionBridgeRule
from astrbot.core.db.po.sessions import PlatformSession, UmoAlias, UmoSender
from astrbot.core.db.po.shares import ConversationShare
from astrbot.core.db.po.statistics import ChatRequestStat, PlatformStat, ProviderStat
from astrbot.core.db.po.webchat import WebChatThread

__all__ = [
    "ApiKey",
    "Attachment",
    "AuthAuditLog",
    "AuthCapability",
    "AuthPlatformMembershipFact",
    "AuthPolicyOverride",
    "AuthRoleBinding",
    "AuthStepUpCredential",
    "ButtonCallbackRecord",
    "ChatRequestStat",
    "ChatUIProject",
    "CommandConfig",
    "CommandConflict",
    "ConversationCompressionSnapshot",
    "ConversationShare",
    "ConversationV2",
    "CronJob",
    "DashboardAccount",
    "DashboardExternalIdentity",
    "DashboardTrustedDevice",
    "InteractiveViewActionRecord",
    "InteractiveViewRecord",
    "KnowledgeBaseTask",
    "MemoryEpisode",
    "MemoryFact",
    "MemoryOperationLog",
    "MemoryProfile",
    "MemoryScopePolicyRecord",
    "MemoryTuningTask",
    "PermissionUsage",
    "PlatformMessageHistory",
    "PlatformSession",
    "PlatformStat",
    "Preference",
    "Prompt",
    "PromptFolder",
    "ProviderStat",
    "SessionBridgeDelivery",
    "SessionBridgeRule",
    "SessionProjectRelation",
    "UmoAlias",
    "UmoSender",
    "WebChatThread",
]
