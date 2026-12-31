from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _plain_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return None


def _serialize_request(
    payload: Any,
    *,
    exclude_unset: bool,
    exclude_none: bool,
) -> dict[str, Any]:
    if payload is None:
        return {}
    if hasattr(payload, "model_dump"):
        return payload.model_dump(
            exclude_unset=exclude_unset,
            exclude_none=exclude_none,
        )
    return _plain_dict(payload) or {}


def model_dict(payload: Any) -> dict[str, Any]:
    """Serialize a full request model, dropping ``None`` fields."""
    return _serialize_request(payload, exclude_unset=False, exclude_none=True)


def model_patch_dict(payload: Any) -> dict[str, Any]:
    """Serialize a PATCH request model, keeping explicit ``None`` updates."""
    return _serialize_request(payload, exclude_unset=True, exclude_none=False)


def reject_forbidden_keys(
    mapping: Mapping[str, Any],
    forbidden: Iterable[str],
    *,
    label: str,
    error: type[Exception] = ValueError,
) -> None:
    """Raise ``error`` when ``mapping`` carries any removed key.

    Args:
        mapping: Request payload or query parameters to inspect.
        forbidden: Removed key names that must be absent.
        label: Message prefix describing the rejected field set.
        error: Exception class raised for the first forbidden key.

    Raises:
        error: When at least one forbidden key is present.
    """
    present = [key for key in forbidden if key in mapping]
    if present:
        raise error(f"{label}: {', '.join(sorted(present))}")


BotCleanupTarget = Literal[
    "custom_rules",
    "preferences",
    "routing",
    "cron_jobs",
    "conversations",
    "message_history",
    "traces",
    "stats",
]


class OpenModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class AppearanceSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    landscape_wallpaper_id: str = Field(default="", max_length=32)
    portrait_wallpaper_id: str = Field(default="", max_length=32)
    fit: Literal["cover", "contain"] = "cover"
    position: Literal[
        "center center",
        "center top",
        "center bottom",
        "left center",
        "right center",
    ] = "center center"
    blur: int = Field(default=0, ge=0, le=40)
    brightness: float = Field(default=1.0, ge=0.5, le=1.5)
    dim: float = Field(default=0.5, ge=0.0, le=0.9)
    surface_opacity: float = Field(default=0.35, ge=0.0, le=1.0)
    surface_blur: int = Field(default=14, ge=0, le=40)
    saturation: float = Field(default=1.0, ge=0.0, le=2.0)
    grayscale: float = Field(default=0.0, ge=0.0, le=1.0)
    random_on_load: bool = False
    rotation_enabled: bool = False
    rotation_interval_minutes: int = Field(default=30, ge=1, le=1440)
    auto_theme: bool = False
    text_enhancement: Literal["off", "soft_shadow", "stroke"] = "soft_shadow"
    text_enhancement_strength: float = Field(default=1.0, ge=0.0, le=2.0)
    mobile_sidebar_blur: int = Field(default=18, ge=0, le=40)


class DataFileContentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(max_length=1024 * 1024)
    expected_etag: str | None = Field(default=None, max_length=256)
    encoding: Literal["utf-8"] = "utf-8"


class DataFileEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    type: Literal["file", "directory"] = "file"
    content: str = Field(default="", max_length=1024 * 1024)


class DataFileMoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(min_length=1, max_length=4096)
    target_path: str = Field(min_length=1, max_length=4096)


class DataFileDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    recursive: bool = False


class PluginDashboardSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal[1]
    expected_generation: str = Field(min_length=1, max_length=128)


class PluginDashboardActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal[1]
    instance_id: str = Field(min_length=1, max_length=128)
    expected_generation: str = Field(min_length=1, max_length=128)
    payload: Any


class PluginDashboardFileRequest(PluginDashboardActionRequest):
    expected_disposition: Literal["inline", "attachment"]


class PluginDashboardUploadMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal[1]
    instance_id: str = Field(min_length=1, max_length=128)
    expected_generation: str = Field(min_length=1, max_length=128)
    fields: Any


def _reject_legacy_mcp_request_fields(
    value: Any,
    *,
    forbidden: tuple[str, ...],
) -> Any:
    mapping = _plain_dict(value)
    if mapping is None:
        return value
    reject_forbidden_keys(
        mapping,
        forbidden,
        label="Legacy MCP request fields are not supported",
    )
    return value


_REMOVED_CONFIG_FIELDS = frozenset(
    {
        "admins_id",
        "tool_permissions",
        "disable_builtin_commands",
        "group_wake_policy",
        "enable_id_white_list",
        "id_whitelist",
        "id_whitelist_log",
        "wl_ignore_admin_on_group",
        "wl_ignore_admin_on_friend",
    }
)


def _collect_removed_config_fields(value: Any) -> list[str]:
    found: set[str] = set()

    def walk(node: Any) -> None:
        mapping = _plain_dict(node)
        if mapping is not None:
            found.update(_REMOVED_CONFIG_FIELDS.intersection(mapping))
            for child in mapping.values():
                walk(child)
            return
        if isinstance(node, list):
            for item in cast(list[Any], node):
                walk(item)

    walk(value)
    return sorted(found)


def _reject_removed_config_fields(value: Any) -> Any:
    """Reject removed config fields at the Dashboard config boundary."""
    fields = _collect_removed_config_fields(value)
    if fields:
        joined = ", ".join(fields)
        raise ValueError(f"Removed config fields are not supported: {joined}")
    return value


class ConfigProfileCreateRequest(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_removed_config_fields(cls, value: Any) -> Any:
        mapping = _plain_dict(value)
        if mapping is not None:
            _reject_removed_config_fields(mapping.get("config"))
        return value


class ConfigContentRequest(OpenModel):
    @model_validator(mode="before")
    @classmethod
    def reject_removed_config_fields(cls, value: Any) -> Any:
        return _reject_removed_config_fields(value)


class RenameRequest(BaseModel):
    name: str | None = None


class EnabledPatch(BaseModel):
    enabled: bool


class ApiKeyCreateRequest(OpenModel):
    name: str | None = None
    scopes: list[str] | None = None
    expires_in_days: int | None = None


class ApiKeyIdRequest(BaseModel):
    key_id: str


class LoginRequest(OpenModel):
    username: str | None = None
    password: str | None = None
    code: str | None = None
    trust_device_flag: bool | None = None


class AuthSetupRequest(OpenModel):
    username: str | None = None
    password: str | None = None
    confirm_password: str | None = None


class TotpSetupRequest(OpenModel):
    secret: str | None = None
    code: str | None = None


class AccountUpdateRequest(OpenModel):
    password: str | None = None
    new_password: str | None = None
    confirm_password: str | None = None
    new_username: str | None = None


class DashboardAccountCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=1024)
    role: Literal["operator", "root"] = "operator"


class DashboardAccountUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str | None = Field(default=None, min_length=3, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=1024)
    is_active: bool | None = None


class AuthorizationBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: str = Field(min_length=3, max_length=512)
    role: Literal[
        "root",
        "operator",
        "instance_operator",
        "session_owner",
        "session_admin",
        "member",
    ]
    scope_type: Literal["global", "instance", "session", "resource"]
    scope_id: str = Field(min_length=1, max_length=4096)
    config_id: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None


class AuthorizationStepUpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=128)
    resource_type: str = Field(min_length=1, max_length=128)
    resource_id: str = Field(min_length=1, max_length=4096)
    config_id: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=1024)
    code: str | None = Field(default=None, max_length=128)


class WebChatStepUpRequest(BaseModel):
    """Fresh Dashboard factor for the current WebChat session's tools."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=512)
    password: str | None = Field(default=None, max_length=1024)
    code: str | None = Field(default=None, max_length=128)


class AuthorizationBindingBatchRevokeRequest(BaseModel):
    """One exact binding set plus an optional factor for issuing step-up."""

    model_config = ConfigDict(extra="forbid")

    binding_ids: list[str] = Field(min_length=1, max_length=100)
    password: str | None = Field(default=None, max_length=1024)
    code: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_binding_ids(self) -> AuthorizationBindingBatchRevokeRequest:
        if any(
            not binding_id or len(binding_id) > 128 for binding_id in self.binding_ids
        ):
            raise ValueError("Invalid binding id")
        if len(set(self.binding_ids)) != len(self.binding_ids):
            raise ValueError("Binding IDs must be unique")
        return self


class BackupUploadInitRequest(OpenModel):
    filename: str | None = None
    total_size: int | None = None


class BackupUploadSessionRequest(OpenModel):
    upload_id: str | None = None


class ChatUploadInitRequest(OpenModel):
    filename: str | None = None
    total_size: int | None = None
    content_type: str | None = None


class ChatUploadSessionRequest(OpenModel):
    upload_id: str | None = None


class BackupImportRequest(OpenModel):
    confirmed: bool | None = None


class BackupRenameRequest(OpenModel):
    new_name: str | None = None


class PipInstallRequest(OpenModel):
    package: str | None = None
    mirror: str | None = None


class ChatProjectRequest(OpenModel):
    project_id: str | None = None
    title: str | None = None
    emoji: str | None = None
    description: str | None = None


class ChatProjectSessionRequest(OpenModel):
    project_id: str | None = None
    session_id: str | None = None


class ChatSessionBatchDeleteRequest(OpenModel):
    session_ids: list[str]


class ChatSessionPatchRequest(OpenModel):
    display_name: str | None = None


class ChatShareCreateRequest(OpenModel):
    expires_in_days: Literal[0, 1, 7, 30, 90] = 7


class ChatMessagePatchRequest(OpenModel):
    content: dict[str, Any]


class ChatFlags(BaseModel):
    enable_inline_genui: bool = True
    enable_default_system_prompt: bool = True
    enable_streaming: bool = True
    enable_reasoning: bool = True


CHAT_RUN_REQUEST_ID_PATTERN = r"^[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,127}$"


class ChatMessageRegenerateRequest(OpenModel):
    request_id: str | None = Field(
        default=None,
        max_length=128,
        pattern=CHAT_RUN_REQUEST_ID_PATTERN,
        description=(
            "Client-chosen request identifier for the regenerated chat run so "
            "an interrupted stream can resume by run id. Must be a URL-safe "
            "token because it becomes the run id path segment."
        ),
    )
    locale: str | None = None
    selected_provider: str | None = None
    selected_model: str | None = None
    enable_streaming: bool | None = None
    enable_reasoning: bool | None = None
    flags: ChatFlags | None = None
    webchat_step_up_tokens: dict[str, str] | None = Field(
        default=None,
        alias="_webchat_step_up_tokens",
        description="Internal WebUI in-memory WebChat step-up proofs.",
        json_schema_extra={"writeOnly": True},
    )


class ChatThreadCreateRequest(OpenModel):
    session_id: str
    parent_message_id: str | int
    selected_text: str


class ChatThreadMessageRequest(OpenModel):
    locale: str | None = None
    message: Any
    selected_provider: str | None = None
    selected_model: str | None = None
    enable_streaming: bool | None = None
    enable_reasoning: bool | None = None
    flags: ChatFlags | None = None
    webchat_step_up_tokens: dict[str, str] | None = Field(
        default=None,
        alias="_webchat_step_up_tokens",
        description="Internal WebUI in-memory WebChat step-up proofs.",
        json_schema_extra={"writeOnly": True},
    )


class CronJobRequest(OpenModel):
    interval_seconds: int | None = Field(
        default=None, strict=True, ge=60, le=2_147_483_647, multiple_of=60
    )


class CommandUpdateRequest(BaseModel):
    enabled: bool | None = None
    alias: str | None = None
    aliases: list[str] | None = None
    action: str | None = Field(default=None, min_length=3, max_length=128)
    takeover: bool | None = None
    config_id: str | None = None


class CommandToggleRequest(BaseModel):
    command_id: str
    enabled: bool


class BuiltinCommandBulkToggleRequest(BaseModel):
    enabled: bool


class CommandRenameRequest(BaseModel):
    command_id: str
    new_name: str
    aliases: list[str] | None = None
    config_id: str | None = None


class CommandPermissionRequest(BaseModel):
    command_id: str
    action: str


class SubAgentConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    main_enable: bool | None = None
    remove_main_duplicate_tools: bool | None = None
    agents: list[dict[str, Any]] | None = None


class TraceSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class StorageCleanupRequest(BaseModel):
    target: Literal["logs", "cache", "traces", "all"] = "all"


class GhProxyTestRequest(BaseModel):
    proxy_url: str | None = None


class PypiIndexTestRequest(BaseModel):
    index_url: str | None = None


class OpenApiChatRequest(OpenModel):
    locale: str | None = None
    message: Any = None
    session_id: str | None = None
    username: str | None = Field(
        default=None,
        description=(
            "Caller-declared WebChat sender/session owner. This value is used "
            "as the message sender identity and may participate in "
            "sender-ID-based permission checks; trusted integrations should "
            "validate or map it before accepting end-user input."
        ),
    )
    config_id: str | None = None
    config_name: str | None = None
    platform_id: str | None = None
    enable_streaming: bool | None = None
    enable_reasoning: bool | None = None
    flags: ChatFlags | None = None
    webchat_step_up_tokens: dict[str, str] | None = Field(
        default=None,
        alias="_webchat_step_up_tokens",
        description="Internal WebUI in-memory WebChat step-up proofs.",
        json_schema_extra={"writeOnly": True},
    )


class ImMessageRequest(OpenModel):
    umo: str | None = None
    message: Any = None
    type: str | None = None


class KnowledgeBaseRequest(OpenModel):
    kb_name: str | None = None
    description: str | None = None
    emoji: str | None = None
    embedding_provider_id: str | None = None
    rerank_provider_id: str | None = None
    chunk_size: int | None = Field(default=None, ge=1, le=8192)
    chunk_overlap: int | None = Field(default=None, ge=0, le=8191)
    top_k_dense: int | None = None
    top_k_sparse: int | None = None
    top_m_final: int | None = None

    @model_validator(mode="after")
    def validate_chunking(self):
        if (
            self.chunk_size is not None
            and self.chunk_overlap is not None
            and self.chunk_overlap >= self.chunk_size
        ):
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return self

    def canonical_payload(self) -> dict[str, Any]:
        """Return the service-facing knowledge base payload.

        Returns:
            Dictionary accepted by KnowledgeBaseService.
        """
        return self.model_dump(
            exclude_unset=True,
            include={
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
            },
        )


class KnowledgeBaseCreateRequest(KnowledgeBaseRequest):
    model_config = ConfigDict(
        json_schema_extra={"required": ["kb_name", "embedding_provider_id"]},
    )


class KnowledgeBaseImportRequest(OpenModel):
    documents: list[dict[str, Any]] | None = None
    batch_size: int | None = Field(default=None, ge=1, le=128)
    tasks_limit: int | None = Field(default=None, ge=1, le=8)
    max_retries: int | None = Field(default=None, ge=0, le=10)


class KnowledgeBaseUrlImportRequest(OpenModel):
    url: str | None = None
    urls: list[str] | None = None
    chunk_size: int | None = Field(default=None, ge=1, le=8192)
    chunk_overlap: int | None = Field(default=None, ge=0, le=8191)
    batch_size: int | None = Field(default=None, ge=1, le=128)
    tasks_limit: int | None = Field(default=None, ge=1, le=8)
    max_retries: int | None = Field(default=None, ge=0, le=10)

    @model_validator(mode="after")
    def validate_chunking(self):
        if (
            self.chunk_size is not None
            and self.chunk_overlap is not None
            and self.chunk_overlap >= self.chunk_size
        ):
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return self


class KnowledgeBaseRetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    top_k: int = Field(default=5, ge=1, le=50)
    debug: bool = False


class MemoryFactCreateRequest(OpenModel):
    person_id: str
    chat_id: str
    fact_text: str
    scope_id: str | None = None
    fact_type: str | None = None
    source_message_id: str | None = None
    evidence_message_ids: list[str] | None = None
    confidence: float | None = None
    reason: str | None = None


class MemoryFactPatchRequest(OpenModel):
    fact_text: str | None = None
    fact_type: str | None = None
    confidence: float | None = None
    reason: str | None = None


class MemoryFactActionRequest(OpenModel):
    reason: str | None = None


class MemoryProfileRefreshRequest(OpenModel):
    chat_scope: str | None = None
    scope_id: str | None = None
    chat_id: str | None = None


class ToolEnabledRequest(BaseModel):
    enabled: bool


class McpServerRequest(BaseModel):
    """The strict modern MCP server configuration accepted by Dashboard APIs."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    active: bool | None = None
    transport: Literal["stdio", "streamable_http"] | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    allow_private_network: bool | None = None
    connect_timeout_seconds: float | None = None
    read_timeout_seconds: float | None = None
    terminate_on_close: bool | None = None
    auth_ref: str | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_fields(cls, value: Any) -> Any:
        return _reject_legacy_mcp_request_fields(
            value,
            forbidden=(
                "enabled",
                "mcpServers",
                "mcp_server_config",
                "oldName",
                "type",
                "sse",
                "sse_read_timeout",
                "session_read_timeout",
                "timeout",
                "config",
            ),
        )


class ModelScopeSyncRequest(BaseModel):
    access_token: str | None = None


class McpResourceReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str = Field(min_length=1, max_length=4096)


class McpPromptGetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    arguments: dict[str, str] | None = None


class McpCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference: dict[str, Any]
    argument: dict[str, str]
    context_arguments: dict[str, str] | None = None


class T2iTemplateRequest(BaseModel):
    name: str | None = None
    content: str | None = None


class T2iActiveTemplateRequest(BaseModel):
    name: str


class PromptRequest(OpenModel):
    prompt_id: str | None = None
    system_prompt: str | None = None
    begin_dialogs: list[Any] | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None
    custom_error_message: str | None = None
    folder_id: str | None = None
    sort_order: int | None = None


class PromptMoveRequest(BaseModel):
    prompt_id: str
    folder_id: str | None = None


class PromptReorderItem(BaseModel):
    id: str
    type: Literal["prompt", "folder"]
    sort_order: int


class PromptReorderRequest(BaseModel):
    items: list[PromptReorderItem]


class PromptFolderRequest(OpenModel):
    folder_id: str | None = None
    name: str | None = None
    parent_id: str | None = None
    description: str | None = None
    sort_order: int | None = None


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool


class ConversationRef(BaseModel):
    user_id: str
    cid: str


class ConversationPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str | None = None
    title: str | None = None
    prompt_id: str | None = None


class ConversationMessagesReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str | None = None
    history: list[Any] | str | None = None
    messages: list[Any] | str | None = None


class ConversationBatchDeleteRequest(BaseModel):
    conversations: list[ConversationRef]


class ConversationExportRequest(BaseModel):
    conversations: list[ConversationRef]


class BotConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any]


class BotActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_name: str
    payload: dict[str, Any] | None = None


class BotRegistrationRequest(OpenModel):
    action: Literal["start", "poll", "verify"] | str | None = None
    platform_config: dict[str, Any] | None = None
    registration_code: str | None = None
    device_code: str | None = None
    verify_code: str | None = None


class ProviderSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any]


class ProviderConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any]


class ProviderEmbeddingDimensionRequest(OpenModel):
    config: dict[str, Any] | None = None


class PluginGithubInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository: str
    download_url: str | None = None
    proxy: str | None = None
    ignore_version_check: bool | None = Field(
        default=None,
        deprecated=True,
        description="Accepted for compatibility. Installation always checks AstrBot version requirements.",
    )
    install_method: str | None = None
    registry_url: str | None = None
    market_plugin_id: str | None = None


class PluginUrlInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    download_url: str | None = None
    proxy: str | None = None
    ignore_version_check: bool | None = Field(
        default=None,
        deprecated=True,
        description="Accepted for compatibility. Installation always checks AstrBot version requirements.",
    )
    install_method: str | None = None
    registry_url: str | None = None
    market_plugin_id: str | None = None


class PluginSourceBindRequest(OpenModel):
    install_method: str | None = None
    registry_url: str | None = None
    market_plugin_id: str | None = None


class PluginUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proxy: str | None = None


class PluginBatchUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    names: list[str]
    proxy: str | None = None


class PluginConfigPayload(OpenModel):
    config: dict[str, Any] | None = None


class PluginLogLevelPayload(OpenModel):
    level: str | None = None


class PluginSourceRequest(OpenModel):
    id: str | None = None
    name: str | None = None
    url: str | None = None
    sources: list[Any] | None = None


class PluginUninstallRequest(OpenModel):
    delete_config: bool | None = None
    delete_data: bool | None = None


class PluginConfigFileDeleteRequest(OpenModel):
    path: str | None = None
    file: str | None = None
    filename: str | None = None
    key: str | None = None


class ConfigRoutesReplaceRequest(BaseModel):
    routing: dict[str, str]


class ConfigRouteUpsertRequest(BaseModel):
    config_id: str = Field(..., min_length=1)


class SessionRuleRequest(OpenModel):
    target_type: Literal["session", "sender"] | None = None
    umo: str | None = None
    sender_id: str | None = None
    rule_key: str | None = None
    rule_value: Any = None


class UmoListRequest(OpenModel):
    target_type: Literal["session", "sender"] | None = None
    umo: str | None = None
    umos: list[str] | None = None
    sender_id: str | None = None
    sender_ids: list[str] | None = None
    scope: Literal["all", "group", "private", "custom_group"] | None = None
    group_id: str | None = None
    rule_key: str | None = None


class BatchSessionProviderRequest(UmoListRequest):
    provider_id: str | None = None
    provider_type: (
        Literal[
            "chat_completion",
            "speech_to_text",
            "text_to_speech",
        ]
        | None
    ) = None


class BatchSessionServiceRequest(UmoListRequest):
    session_enabled: bool | None = None
    llm_enabled: bool | None = None
    tts_enabled: bool | None = None
    session_blocked: bool | None = None


class SessionGroupRequest(OpenModel):
    id: str | None = None
    name: str | None = None
    umos: list[str] | None = None
    add_umos: list[str] | None = None
    remove_umos: list[str] | None = None


class CodingCliSwitchRequest(BaseModel):
    """Ask for one configured provider to become a CLI's default on this host."""

    cli: Literal["claude_code", "codex"]
    provider_id: str
