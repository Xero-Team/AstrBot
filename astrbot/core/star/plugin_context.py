"""Capability-scoped context exposed to Star plugins.

The public plugin SDK deliberately does not expose the core lifecycle, service
locator, database implementation, or mutable runtime catalogs.  The execution
context stays internal; this module adapts its narrowly scoped operations into
plugin-facing capabilities.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pydantic import JsonValue, TypeAdapter

from astrbot.core.agent.llm_types import LLMResponse
from astrbot.core.agent.message import Message
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.auth.models import Decision, Resource, Role, Subject
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.i18n import get_config_locale
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import (
    AstrMessageEvent,
    MessageSession,
)
from astrbot.core.platform.current_event import current_message_event
from astrbot.core.platform.onebot_capability import OneBotCapability
from astrbot.core.platform.send_result import DeliveryReceipt, PlatformSendResult
from astrbot.core.platform.session_bridge import (
    SessionBridgeHealth,
    SessionBridgeManager,
    SessionBridgeQuota,
    SessionWatch,
)
from astrbot.core.platform.telegram_capability import TelegramCapability
from astrbot.core.provider.entities import ProviderType
from astrbot.core.provider.provider import (
    ClassifierProvider,
    EmbeddingProvider,
    Provider,
    Providers,
    RerankProvider,
    STTProvider,
    TTSProvider,
)
from astrbot.core.star.command_management import list_commands
from astrbot.core.star.dashboard_extension import DashboardExtensionAccess
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star import StarMetadata
from astrbot.core.star.star_handler import StarHandlerMetadata
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.io import ensure_dir

if TYPE_CHECKING:
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.auth.service import AuthorizationService
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.cron.manager import CronJobManager
    from astrbot.core.db.protocols import CommandStore, UmoAliasStore
    from astrbot.core.execution_context import CoreExecutionContext
    from astrbot.core.file_token_service import FileTokenService
    from astrbot.core.prompt_mgr import PromptManager
    from astrbot.core.provider.manager import ProviderManager
    from astrbot.core.runtime_catalogs import RuntimeCatalogs
    from astrbot.core.utils.session_waiter import SessionWait
    from astrbot.core.utils.shared_preferences import SharedPreferences
    from astrbot.core.utils.t2i.renderer import HtmlRenderer


logger = logging.getLogger("astrbot")
_VT = TypeVar("_VT")
_JSON_VALUE = TypeAdapter(JsonValue)


class PluginLifecycleControl(Protocol):
    """Small lifecycle control surface needed by the bundled plugin commands."""

    async def turn_off_plugin(self, plugin_name: str) -> None: ...

    async def turn_on_plugin(self, plugin_name: str) -> None: ...

    async def reload(
        self,
        specified_plugin_name: str | None = None,
        *,
        load_if_missing: bool = False,
    ) -> tuple[bool, str | None]: ...

    async def install_plugin(self, repo_url: str) -> object | None: ...


@dataclass(frozen=True, slots=True)
class PluginInfo:
    """Read-only plugin metadata safe to expose through the SDK."""

    name: str
    author: str
    description: str
    version: str
    active: bool


@dataclass(frozen=True, slots=True)
class PluginCommandInfo:
    """One command belonging to a published plugin."""

    invocation: str
    description: str


@dataclass(frozen=True, slots=True)
class ConversationTokenUsage:
    """Aggregated token usage for one internal-agent conversation."""

    record_count: int
    input_other: int
    input_cached: int
    output: int

    @property
    def total(self) -> int:
        """Return all input and output tokens combined."""
        return self.input_other + self.input_cached + self.output


class MessageCapability:
    """Send messages or submit explicitly constructed inbound events."""

    __slots__ = ("_execution",)

    def __init__(self, execution: CoreExecutionContext) -> None:
        self._execution = execution

    async def send(
        self,
        session: str | MessageSession,
        message_chain: MessageChain,
    ) -> PlatformSendResult:
        """Send a message to one session."""
        return await self._execution.send_message(session, message_chain)

    def submit(self, event: AstrMessageEvent) -> bool:
        """Submit an explicitly constructed event to the bounded event queue."""
        return self._execution.commit_event(event)

    def create_event(
        self,
        platform: str,
        event_message: object,
        *,
        is_wake: bool = True,
    ) -> None:
        """Create and submit an adapter event through its declared platform."""
        self._execution.create_platform_event(
            platform,
            event_message,
            is_wake=is_wake,
        )

    def start_wait(
        self,
        event: AstrMessageEvent,
        handler: Callable[[Any, AstrMessageEvent], Awaitable[Any]],
        *,
        timeout_seconds: int = 30,
        record_history_chains: bool = False,
    ) -> SessionWait:
        """Register a wait immediately and return its completion handle.

        Use this instead of ``wait_for`` when asynchronous setup must happen
        after the wait is active. Callers must ``close()`` the returned handle.
        """
        return self._execution.session_waiter_registry.start_wait(
            event,
            handler,
            timeout_seconds=timeout_seconds,
            record_history_chains=record_history_chains,
        )

    async def wait_for(
        self,
        event: AstrMessageEvent,
        handler: Callable[[Any, AstrMessageEvent], Awaitable[Any]],
        *,
        timeout_seconds: int = 30,
        record_history_chains: bool = False,
    ) -> None:
        """Wait for one later message in the current runtime-owned session."""
        wait = self.start_wait(
            event,
            handler,
            timeout_seconds=timeout_seconds,
            record_history_chains=record_history_chains,
        )
        try:
            await wait.future
        finally:
            wait.close()

    async def dispatch_waiter(self, event: AstrMessageEvent) -> bool:
        """Dispatch an inbound event to matching interactive waits."""
        return await self._execution.session_waiter_registry.dispatch(event)


class SessionBridgeCapability:
    """Manage expiring cross-session watches through a narrow SDK facade."""

    __slots__ = ("_manager",)

    def __init__(self, manager: SessionBridgeManager) -> None:
        self._manager = manager

    async def watch(
        self,
        event: AstrMessageEvent,
        target_umo: str,
        *,
        source_umo: str | None = None,
        ttl_seconds: int | None = None,
    ) -> SessionWatch:
        """Authorize and create a watch owned by the event's trusted actor."""
        return await self._manager.watch(
            event, target_umo, source_umo=source_umo, ttl_seconds=ttl_seconds
        )

    async def unwatch(
        self,
        event: AstrMessageEvent,
        target_umo: str,
        *,
        source_umo: str | None = None,
    ) -> bool:
        """Remove one watch owned by the event's trusted actor."""
        return await self._manager.unwatch(event, target_umo, source_umo=source_umo)

    async def list(
        self,
        event: AstrMessageEvent,
        *,
        source_umo: str | None = None,
    ) -> tuple[SessionWatch, ...]:
        """List active watches owned by the event's trusted actor."""
        return await self._manager.list_watches(event, source_umo=source_umo)

    async def connect(self, event: AstrMessageEvent, target_umo: str) -> SessionWatch:
        """Authorize and create an unbounded link from the current session."""
        return await self._manager.connect(event, target_umo)

    async def disconnect(self, event: AstrMessageEvent) -> bool:
        """Remove the unbounded link owned by the event's trusted actor."""
        return await self._manager.disconnect(event)

    async def connection(self, event: AstrMessageEvent) -> SessionWatch | None:
        """Return the unbounded link for the current actor in this session."""
        return await self._manager.connection(event)

    async def send(
        self,
        event: AstrMessageEvent,
        target_umo: str,
        *,
        target_in_header: bool = True,
    ) -> DeliveryReceipt:
        """Authorize and send the command body, attachments, and quote."""
        return await self._manager.send(
            event, target_umo, target_in_header=target_in_header
        )

    async def pair(
        self, event: AstrMessageEvent, target_umo: str
    ) -> tuple[SessionWatch, SessionWatch]:
        """Authorize and create two reverse edges between the current session and target."""
        return await self._manager.pair(event, target_umo)

    async def unpair(
        self, event: AstrMessageEvent, target_umo: str | None = None
    ) -> bool:
        """Remove both pair edges owned by the event's trusted actor."""
        return await self._manager.unpair(event, target_umo)

    async def list_links(
        self, event: AstrMessageEvent
    ) -> tuple[tuple[SessionWatch, str], ...]:
        """List watch, connect, and pair edges visible to the event's actor."""
        return await self._manager.list_links(event)

    async def unlink(self, event: AstrMessageEvent, rule_id: str) -> bool:
        """Remove a watch or connect by public id under creator or operator rules."""
        return await self._manager.unlink(event, rule_id)

    async def get_filter(
        self, event: AstrMessageEvent, rule_id: str
    ) -> tuple[dict, dict] | None:
        """Return the match/except filters visible to the event's actor."""
        return await self._manager.get_filter(event, rule_id)

    async def append_filter(
        self,
        event: AstrMessageEvent,
        rule_id: str,
        side: str,
        dimension: str,
        value: str,
    ) -> tuple[dict, dict] | None:
        """Append one match or except value onto an edge owned by the actor."""
        return await self._manager.append_filter(event, rule_id, side, dimension, value)

    async def clear_filter(
        self, event: AstrMessageEvent, rule_id: str, side: str
    ) -> tuple[dict, dict] | None:
        """Clear match, except, or both sides of an edge owned by the actor."""
        return await self._manager.clear_filter(event, rule_id, side)

    async def quota_usage(
        self, event: AstrMessageEvent
    ) -> dict[str, SessionBridgeQuota]:
        """Return per-kind usage and cap for the event's trusted actor."""
        return await self._manager.quota_usage(event)

    async def health(self, event: AstrMessageEvent) -> SessionBridgeHealth:
        """Return forwarding health visible to the event's trusted actor."""
        return await self._manager.health_for(event)


class ModelCapability:
    """Access configured chat-model operations without exposing ProviderManager."""

    __slots__ = ("_provider_manager", "_execution")

    def __init__(
        self,
        execution: CoreExecutionContext,
        provider_manager: ProviderManager,
    ) -> None:
        self._execution = execution
        self._provider_manager = provider_manager

    async def generate(
        self,
        *,
        chat_provider_id: str,
        prompt: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        tools: ToolSet | None = None,
        system_prompt: str | None = None,
        contexts: list[Message] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Generate one chat completion without executing tool calls."""
        return await self._execution.llm_generate(
            chat_provider_id=chat_provider_id,
            prompt=prompt,
            image_urls=image_urls,
            audio_urls=audio_urls,
            tools=tools,
            system_prompt=system_prompt,
            contexts=contexts,
            **kwargs,
        )

    async def tool_loop(
        self,
        *,
        event: AstrMessageEvent,
        chat_provider_id: str,
        prompt: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        tools: ToolSet | None = None,
        system_prompt: str | None = None,
        contexts: list[Message] | None = None,
        max_steps: int = 30,
        tool_call_timeout: int = 120,
        **kwargs: Any,
    ) -> LLMResponse:
        """Run the bounded tool-loop agent for a plugin-owned request."""
        return await self._execution.tool_loop_agent(
            event=event,
            chat_provider_id=chat_provider_id,
            prompt=prompt,
            image_urls=image_urls,
            audio_urls=audio_urls,
            tools=tools,
            system_prompt=system_prompt,
            contexts=contexts,
            max_steps=max_steps,
            tool_call_timeout=tool_call_timeout,
            **kwargs,
        )

    async def current_chat_provider_id(self, umo: str) -> str:
        """Return the selected chat provider ID for one session."""
        return await self._execution.get_current_chat_provider_id(umo)

    def get(
        self,
        provider_id: str,
    ) -> Providers | None:
        """Return one configured provider instance by ID."""
        return self._execution.get_provider_by_id(provider_id)

    def chat(self) -> tuple[Provider, ...]:
        """Return configured chat providers as an immutable snapshot."""
        return tuple(self._execution.get_all_providers())

    def text_to_speech(self) -> tuple[TTSProvider, ...]:
        """Return configured text-to-speech providers."""
        return tuple(self._execution.get_all_tts_providers())

    def speech_to_text(self) -> tuple[STTProvider, ...]:
        """Return configured speech-to-text providers."""
        return tuple(self._execution.get_all_stt_providers())

    def embeddings(self) -> tuple[EmbeddingProvider, ...]:
        """Return configured embedding providers."""
        return tuple(self._execution.get_all_embedding_providers())

    def rerank(self) -> tuple[RerankProvider, ...]:
        """Return configured rerank providers."""
        return tuple(self._execution.get_all_rerank_providers())

    def classifiers(self) -> tuple[ClassifierProvider, ...]:
        """Return configured typed classifier providers."""
        return tuple(self._execution.get_all_classifier_providers())

    def using_chat(self, umo: str | None = None) -> Provider | None:
        """Return the active chat provider for a session."""
        return self._execution.get_using_provider(umo)

    def using_text_to_speech(self, umo: str | None = None) -> TTSProvider | None:
        """Return the active text-to-speech provider for a session."""
        return self._execution.get_using_tts_provider(umo)

    def using_speech_to_text(self, umo: str | None = None) -> STTProvider | None:
        """Return the active speech-to-text provider for a session."""
        return self._execution.get_using_stt_provider(umo)

    def configuration(
        self,
        provider_id: str,
        *,
        merged: bool = False,
    ) -> dict | None:
        """Return a provider configuration snapshot for a configured ID."""
        return self._provider_manager.get_provider_config_by_id(
            provider_id,
            merged=merged,
        )

    async def select(
        self,
        *,
        provider_id: str,
        provider_type: ProviderType,
        umo: str | None = None,
    ) -> None:
        """Select a configured provider for a global or session scope."""
        await self._provider_manager.set_provider(
            provider_id=provider_id,
            provider_type=provider_type,
            umo=umo,
        )

    def on_change(
        self,
        callback: Callable[[str, ProviderType, str | None], None],
    ) -> None:
        """Register a local callback for provider selection changes."""
        self._provider_manager.register_provider_change_hook(callback)


class ToolCapability:
    """Manage plugin-owned function tools through the runtime tool catalog."""

    __slots__ = ("_execution",)

    def __init__(self, execution: CoreExecutionContext) -> None:
        self._execution = execution

    def add(self, *tools: FunctionTool) -> None:
        """Publish function tools belonging to the current plugin module."""
        self._execution.add_llm_tools(*tools)

    async def activate(self, name: str) -> bool:
        """Activate one declared function tool."""
        return await self._execution.activate_llm_tool(name)

    async def deactivate(self, name: str) -> bool:
        """Deactivate one declared function tool."""
        return await self._execution.deactivate_llm_tool(name)


class PreferenceCapability:
    """Scope-limited preference operations without exposing the database."""

    __slots__ = ("_preferences",)

    def __init__(self, preferences: SharedPreferences) -> None:
        self._preferences = preferences

    async def session_get(
        self,
        umo: str,
        key: str,
        default: _VT = None,
    ) -> _VT:
        """Read a session-scoped preference."""
        return await self._preferences.session_get(umo, key, default)  # type: ignore[return-value]

    async def session_put(self, umo: str, key: str, value: Any) -> None:
        """Store a session-scoped preference."""
        await self._preferences.session_put(umo, key, value)

    async def session_remove(self, umo: str, key: str) -> None:
        """Remove a session-scoped preference."""
        await self._preferences.session_remove(umo, key)

    async def sender_get(
        self,
        sender_id: str,
        key: str,
        default: _VT = None,
    ) -> _VT:
        """Read a sender-scoped preference."""
        return await self._preferences.sender_get(sender_id, key, default)

    async def sender_put(self, sender_id: str, key: str, value: Any) -> None:
        """Store a sender-scoped preference."""
        await self._preferences.sender_put(sender_id, key, value)

    async def global_get(self, key: str, default: _VT = None) -> _VT:
        """Read a global preference."""
        return await self._preferences.global_get(key, default)  # type: ignore[return-value]

    async def global_put(self, key: str, value: Any) -> None:
        """Store a global preference."""
        await self._preferences.global_put(key, value)

    async def global_remove(self, key: str) -> None:
        """Remove a global preference."""
        await self._preferences.global_remove(key)

    async def streaming_override(self, umo: str) -> bool | None:
        """Return the session streaming override, or None when unset."""
        from astrbot.core.streaming_override import STREAMING_OVERRIDE_KEY

        value = await self.session_get(umo, STREAMING_OVERRIDE_KEY, None)
        if value is None:
            return None
        return bool(value)

    async def set_streaming_override(self, umo: str, enabled: bool) -> None:
        """Force streaming on or off for one session."""
        from astrbot.core.streaming_override import STREAMING_OVERRIDE_KEY

        await self.session_put(umo, STREAMING_OVERRIDE_KEY, enabled)

    async def clear_streaming_override(self, umo: str) -> None:
        """Remove the session streaming override."""
        from astrbot.core.streaming_override import STREAMING_OVERRIDE_KEY

        await self.session_remove(umo, STREAMING_OVERRIDE_KEY)


class PluginStorageCapability:
    """Persistent plugin KV data and plugin-owned filesystem paths."""

    __slots__ = ("_preferences", "_catalogs")

    def __init__(
        self,
        preferences: SharedPreferences,
        catalogs: RuntimeCatalogs,
    ) -> None:
        self._preferences = preferences
        self._catalogs = catalogs

    def for_plugin(self, plugin_id: str) -> PluginStorage:
        """Return a KV storage handle bound to one plugin."""
        return PluginStorage(plugin_id, self)

    def data_directory(self, plugin_name: str | None = None) -> Path:
        """Return and create a dedicated plugin data directory.

        When no plugin name is supplied, the caller's module must belong to a
        currently published plugin.
        """
        if not plugin_name:
            frame = inspect.currentframe()
            try:
                caller = frame.f_back if frame else None
                while caller is not None:
                    module = inspect.getmodule(caller)
                    if module is not None:
                        metadata = self._catalogs.plugins.get_by_module(module.__name__)
                        if metadata is not None and metadata.name:
                            plugin_name = metadata.name
                            break
                    caller = caller.f_back
            finally:
                del frame
            if not plugin_name:
                raise RuntimeError("Unable to resolve caller plugin metadata")

        data_dir = Path(get_astrbot_data_path(), "plugin_data", plugin_name)
        try:
            ensure_dir(data_dir)
        except OSError as exc:
            if isinstance(exc, PermissionError):
                raise RuntimeError(
                    f"Unable to create directory {data_dir}: permission denied",
                ) from exc
            raise RuntimeError(
                f"Unable to create directory {data_dir}: {exc!s}"
            ) from exc
        return data_dir.resolve()


class PluginStorage:
    """Persistent key-value storage bound to one plugin, including across awaits."""

    __slots__ = ("_plugin_id", "_storage")

    def __init__(self, plugin_id: str | None, storage: PluginStorageCapability) -> None:
        """Bind the storage handle to its owner.

        Args:
            plugin_id: Full plugin identity captured from the current callback.
            storage: Shared capability providing preference and directory access.

        Raises:
            RuntimeError: No plugin is active.
        """
        # An absent scope ID would turn a range read into a cross-plugin query.
        if not plugin_id:
            raise RuntimeError("Access context.storage from a plugin callback")
        self._plugin_id = plugin_id
        self._storage = storage

    @staticmethod
    def _validate_key(key: str) -> str:
        # None is a wildcard for preference queries. Never pass it as a key.
        if not isinstance(key, str):
            raise TypeError("Storage keys must be strings")
        return key

    async def get(self, key: str, default: Any = None) -> Any:
        """Read one value.

        Args:
            key: Storage key.
            default: Fallback for a missing key.

        Returns:
            The stored value, including None, or the fallback.
        """
        return await self._storage._preferences.get_async(
            "plugin",
            self._plugin_id,
            self._validate_key(key),
            default,
        )

    async def set(self, key: str, value: JsonValue) -> None:
        """Insert or replace a value.

        Args:
            key: Storage key.
            value: JSON-compatible value to persist.

        Raises:
            ValueError: The value contains unsupported data.
        """
        # SharedPreferences updates its cache before the database serializes the value.
        await self._storage._preferences.put_async(
            "plugin",
            self._plugin_id,
            self._validate_key(key),
            _JSON_VALUE.validate_python(value, strict=True),
        )

    async def delete(self, key: str) -> None:
        """Delete a key if present.

        Args:
            key: Storage key.
        """
        await self._storage._preferences.remove_async(
            "plugin",
            self._plugin_id,
            self._validate_key(key),
        )

    async def has(self, key: str) -> bool:
        """Check whether a key exists without reading its value.

        Args:
            key: Storage key.

        Returns:
            True even if the stored value is None.
        """
        matches = await self._storage._preferences.count_async(
            "plugin",
            self._plugin_id,
            key=self._validate_key(key),
        )
        return matches > 0

    async def clear(self) -> None:
        """Delete all KV entries belonging to this plugin."""
        await self._storage._preferences.clear_async("plugin", self._plugin_id)

    async def keys(self) -> list[str]:
        """Return this plugin's keys in ascending order."""
        return await self._storage._preferences.keys_async("plugin", self._plugin_id)

    async def items(self) -> list[tuple[str, JsonValue]]:
        """Return a snapshot of this plugin's key-value pairs ordered by key."""
        rows = await self._storage._preferences.range_get_async(
            "plugin",
            self._plugin_id,
        )
        return sorted((row.key, row.value["val"]) for row in rows)

    async def count(self) -> int:
        """Return the number of keys belonging to this plugin."""
        return await self._storage._preferences.count_async("plugin", self._plugin_id)

    def data_directory(self, plugin_name: str | None = None) -> Path:
        """Return and create a dedicated plugin data directory."""
        return self._storage.data_directory(plugin_name)


class ConfigurationCapability:
    """Read the resolved configuration for global or session scope."""

    __slots__ = ("_config", "_config_manager")

    def __init__(
        self,
        config: AstrBotConfig,
        config_manager: AstrBotConfigManager,
    ) -> None:
        self._config = config
        self._config_manager = config_manager

    def get(self, umo: str | None = None) -> AstrBotConfig:
        """Return the configuration resolved for an optional session."""
        if not umo:
            return self._config
        return self._config_manager.get_conf(umo)


class ConversationCapability:
    """Conversation operations needed by plugins and bundled command Stars."""

    __slots__ = ("_execution_context", "_manager", "_statistics_store")

    def __init__(
        self,
        execution_context: CoreExecutionContext,
        manager: ConversationManager,
        statistics_store: Any,
    ) -> None:
        self._execution_context = execution_context
        self._manager = manager
        self._statistics_store = statistics_store

    async def current_id(self, umo: str) -> str | None:
        """Return the selected conversation ID for a session."""
        return await self._manager.get_curr_conversation_id(umo)

    async def get(
        self,
        umo: str,
        conversation_id: str,
        *,
        create_if_missing: bool = False,
    ) -> Any:
        """Return a conversation record, optionally creating a replacement."""
        return await self._manager.get_conversation(
            umo,
            conversation_id,
            create_if_not_exists=create_if_missing,
        )

    async def create(
        self,
        umo: str,
        platform_id: str | None = None,
        *,
        content: list[dict] | None = None,
        title: str | None = None,
        prompt_id: str | None = None,
    ) -> str:
        """Create and select a conversation for a session."""
        return await self._manager.new_conversation(
            umo,
            platform_id,
            content=content,
            title=title,
            prompt_id=prompt_id,
        )

    async def update(
        self,
        umo: str,
        *,
        conversation_id: str | None = None,
        history: list[dict] | None = None,
        title: str | None = None,
        prompt_id: str | None = None,
        token_usage: int | None = None,
    ) -> None:
        """Update one conversation selected by ID or current session state."""
        await self._manager.update_conversation(
            umo,
            conversation_id,
            history,
            title,
            prompt_id,
            token_usage,
        )

    async def switch(self, umo: str, conversation_id: str) -> None:
        """Select an existing conversation for a session."""
        await self._manager.switch_conversation(umo, conversation_id)

    async def delete(
        self,
        umo: str,
        conversation_id: str | None = None,
    ) -> None:
        """Delete a conversation from a session."""
        await self._manager.delete_conversation(umo, conversation_id)

    def on_deleted(
        self,
        *,
        current: Callable[[str], object] | None = None,
        platform: Callable[[str], None] | None = None,
    ) -> Callable[[], None]:
        """Register cleanup hooks for deleted conversations.

        Args:
            current: Called with the session origin when its active conversation
                is deleted.
            platform: Called with an adapter ID after all of its conversations
                are purged.

        Returns:
            Callable that unregisters the hooks it installed.
        """
        manager = self._manager
        unregister_callbacks: list[Callable[[], None]] = []
        if current is not None:
            unregister_callbacks.append(
                manager.register_on_current_conversation_deleted(current)
            )
        if platform is not None:
            unregister_callbacks.append(
                manager.register_on_platform_conversations_deleted(platform)
            )

        def unregister() -> None:
            for unregister_callback in unregister_callbacks:
                unregister_callback()

        return unregister

    def stop_active_events(
        self,
        umo: str,
        *,
        exclude: AstrMessageEvent | None = None,
    ) -> int:
        """Stop all active events for a session except an optional command event."""
        return self._execution_context.active_event_registry.stop_all(
            umo,
            exclude=exclude,
        )

    def request_agent_stop_all(
        self,
        umo: str,
        *,
        exclude: AstrMessageEvent | None = None,
    ) -> int:
        """Request cooperative Agent cancellation for every event in a session."""
        return self._execution_context.active_event_registry.request_agent_stop_all(
            umo,
            exclude=exclude,
        )

    async def list(
        self, umo: str | None = None, platform_id: str | None = None
    ) -> list[Any]:
        """Return conversation records matching a session or platform."""
        return await self._manager.get_conversations(umo, platform_id)

    async def readable_history(
        self,
        umo: str,
        conversation_id: str,
        *,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[str], int]:
        """Return paged human-readable conversation history."""
        return await self._manager.get_human_readable_context(
            umo,
            conversation_id,
            page,
            page_size,
        )

    async def compact(
        self,
        umo: str,
        conversation_id: str | None = None,
        *,
        source: str = "manual",
    ) -> Any:
        """Summarize a conversation and retain its pre-compression snapshot."""
        from astrbot.core.conversation_compact import (
            ConversationCompactionError,
            compact_conversation,
        )

        cid = conversation_id or await self._manager.get_curr_conversation_id(umo)
        if not cid:
            raise ConversationCompactionError("no_conversation")
        return await compact_conversation(
            self._execution_context,
            umo=umo,
            conversation_id=cid,
            source=source,
        )

    async def snapshots(
        self,
        umo: str,
        conversation_id: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[Any]:
        """Return newest-first pre-compression snapshots for a conversation."""
        return await self._statistics_store.get_conversation_compression_snapshots(
            conversation_id=conversation_id,
            user_id=umo,
            offset=offset,
            limit=limit,
        )

    async def token_usage(self, conversation_id: str) -> ConversationTokenUsage:
        """Return aggregate model token usage for one conversation.

        The SQL session remains internal to this capability.  Plugins receive
        only the aggregate values needed for display or accounting.
        """
        from sqlalchemy import func, select

        from astrbot.core.db.chat_usage import chat_usage

        async with self._statistics_store.get_db() as session:
            result = await session.execute(
                select(
                    func.count().label("record_count"),
                    func.coalesce(func.sum(chat_usage.c.token_input_other), 0).label(
                        "total_input_other",
                    ),
                    func.coalesce(func.sum(chat_usage.c.token_input_cached), 0).label(
                        "total_input_cached",
                    ),
                    func.coalesce(func.sum(chat_usage.c.token_output), 0).label(
                        "total_output",
                    ),
                ).where(chat_usage.c.conversation_id == conversation_id)
            )
            stats = result.one()
        return ConversationTokenUsage(
            record_count=int(stats.record_count or 0),
            input_other=int(stats.total_input_other or 0),
            input_cached=int(stats.total_input_cached or 0),
            output=int(stats.total_output or 0),
        )

    _THIRD_PARTY_AGENT_RUNNER_KEYS = {
        "dify": "dify_conversation_id",
        "coze": "coze_conversation_id",
        "dashscope": "dashscope_conversation_id",
        "deerflow": "deerflow_thread_id",
    }

    def third_party_agent_runner(self, umo: str) -> str | None:
        """Return the third-party agent runner type for a session, if any."""
        cfg = self._execution_context.astrbot_config_mgr.get_conf(umo)
        runner = str(cfg.get("agent_runner", {}).get("runner_type", "") or "")
        if runner in self._THIRD_PARTY_AGENT_RUNNER_KEYS:
            return runner
        return None

    def third_party_agent_runner_names(self) -> str:
        """Return a comma-separated list of third-party agent runner types."""
        return ", ".join(self._THIRD_PARTY_AGENT_RUNNER_KEYS)

    async def reset_session_state(self, umo: str) -> None:
        """Clear third-party agent runner session state for one UMO."""
        runner = self.third_party_agent_runner(umo)
        if not runner:
            return
        session_key = self._THIRD_PARTY_AGENT_RUNNER_KEYS[runner]
        if runner == "deerflow":
            await self._cleanup_deerflow_thread(umo)
        await self._execution_context.preferences.session_remove(umo, session_key)

    async def _cleanup_deerflow_thread(self, umo: str) -> None:
        from astrbot.core.agent.runners.deerflow.constants import (
            DEERFLOW_THREAD_ID_KEY,
        )
        from astrbot.core.agent.runners.deerflow.deerflow_api_client import (
            DeerFlowAPIClient,
        )
        from astrbot.core.utils.proxy_route import resolve_proxy_route

        try:
            thread_id = await self._execution_context.preferences.session_get(
                umo,
                DEERFLOW_THREAD_ID_KEY,
                "",
            )
            if not thread_id:
                return
            cfg = self._execution_context.astrbot_config_mgr.get_conf(umo)
            agent_runner = cfg.get("agent_runner", {})
            if agent_runner.get("runner_type") != "deerflow":
                return
            runner_config = agent_runner.get("config", {})
            if not isinstance(runner_config, dict):
                return
            client = DeerFlowAPIClient(
                api_base=runner_config.get(
                    "deerflow_api_base",
                    "http://127.0.0.1:2026",
                ),
                api_key=runner_config.get("deerflow_api_key", ""),
                auth_header=runner_config.get("deerflow_auth_header", ""),
                proxy=resolve_proxy_route(local_config=runner_config).proxy_url or "",
            )
            try:
                await client.delete_thread(thread_id)
            finally:
                try:
                    await client.close()
                except Exception as exc:
                    logger.warning(
                        "Failed to close DeerFlow API client after thread cleanup: %s",
                        exc,
                    )
        except Exception as exc:
            logger.warning(
                "Failed to clean up DeerFlow thread for session %s: %s",
                umo,
                exc,
            )


class PromptCapability:
    """Read and select prompts without exposing PromptManager."""

    __slots__ = ("_manager",)

    def __init__(self, manager: PromptManager) -> None:
        self._manager = manager

    async def default(self, umo: str | MessageSession | None = None) -> Any:
        """Return the configured default runtime prompt."""
        return await self._manager.get_default_runtime_prompt(umo)

    def get(self, prompt_id: str | None) -> Any:
        """Return one runtime prompt by identifier."""
        return self._manager.get_runtime_prompt_by_id(prompt_id)

    async def folders(self) -> list[dict]:
        """Return the current prompt folder hierarchy."""
        return await self._manager.get_folder_tree()

    def all(self) -> tuple[Any, ...]:
        """Return an immutable snapshot of configured prompts."""
        return tuple(self._manager.prompts)

    async def resolve(
        self,
        *,
        umo: str,
        conversation_prompt_id: str | None,
        platform_name: str,
    ) -> tuple[str | None, Any, str | None, Any]:
        """Resolve the effective prompt under session routing rules."""
        return await self._manager.resolve_selected_prompt(
            umo=umo,
            conversation_prompt_id=conversation_prompt_id,
            platform_name=platform_name,
        )


class CronCapability:
    """Schedule and inspect cron jobs through the managed cron runtime."""

    __slots__ = ("_manager",)

    def __init__(self, manager: CronJobManager) -> None:
        self._manager = manager

    async def add_basic(self, **kwargs: Any) -> Any:
        """Add a plugin-owned basic cron job."""
        return await self._manager.add_basic_job(**kwargs)

    async def add_active(self, **kwargs: Any) -> Any:
        """Add an active-agent cron job."""
        return await self._manager.add_active_job(**kwargs)

    async def update(self, job_id: str, **kwargs: Any) -> Any:
        """Update one cron job."""
        return await self._manager.update_job(job_id, **kwargs)

    async def delete(self, job_id: str) -> None:
        """Delete one cron job."""
        await self._manager.delete_job(job_id)

    async def list(self, job_type: str | None = None) -> list[Any]:
        """List cron jobs visible to the runtime."""
        return await self._manager.list_jobs(job_type)

    async def run_now(self, job_id: str) -> None:
        """Run one cron job immediately."""
        await self._manager.run_job_now(job_id)


class KnowledgeCapability:
    """Knowledge-base operations exposed as a constrained facade."""

    __slots__ = ("_execution", "_manager")

    def __init__(self, execution: CoreExecutionContext) -> None:
        self._execution = execution
        self._manager = execution.kb_manager

    async def list(self) -> list[Any]:
        """List available knowledge bases."""
        return await self._manager.list_kbs()

    async def retrieve(
        self,
        query: str,
        knowledge_base_names: list[str],
        *,
        top_k_fusion: int = 20,
        top_m_final: int = 5,
    ) -> dict | None:
        """Retrieve grounded context from named knowledge bases."""
        return await self._manager.retrieve(
            query,
            knowledge_base_names,
            top_k_fusion=top_k_fusion,
            top_m_final=top_m_final,
            locale=await self._execution.get_locale(),
        )


class PlatformActionsCapability:
    """Invoke explicitly declared proactive platform actions."""

    __slots__ = ("_execution",)

    def __init__(self, execution: CoreExecutionContext) -> None:
        self._execution = execution

    async def invoke(
        self,
        platform_id: str,
        action_name: str,
        **kwargs: Any,
    ) -> dict[str, object]:
        """Invoke a declared action for a platform adapter."""
        return await self._execution.invoke_platform_action(
            platform_id,
            action_name,
            **kwargs,
        )

    async def invoke_for_event(
        self,
        event: AstrMessageEvent,
        action_name: str,
        **kwargs: Any,
    ) -> dict[str, object]:
        """Invoke a declared action for the event's source adapter."""
        return await self._execution.invoke_event_platform_action(
            event,
            action_name,
            **kwargs,
        )


class RenderingCapability:
    """Render HTML and text through the managed renderer."""

    __slots__ = ("_renderer",)

    def __init__(self, renderer: HtmlRenderer) -> None:
        self._renderer = renderer

    async def text_to_image(
        self,
        text: str,
        *,
        template_name: str | None = None,
    ) -> str:
        """Render text using the configured text-to-image template."""
        return await self._renderer.render_t2i(text, template_name=template_name)

    async def render_help(self, text: str) -> str:
        """Render the internal help template for the help command."""
        return await self._renderer.render_help(text)

    async def html(
        self,
        template: str,
        data: dict,
        *,
        options: dict | None = None,
    ) -> str:
        """Render a custom HTML template to an image."""
        return await self._renderer.render_custom_template(
            template,
            data,
            options=options,
        )


class FileCapability:
    """Publish temporary files through short-lived Dashboard file tokens."""

    __slots__ = ("_file_token_service",)

    def __init__(self, file_token_service: FileTokenService) -> None:
        self._file_token_service = file_token_service

    async def publish(self, file_path: str, *, ttl_seconds: float | None = None) -> str:
        """Publish a local file and return its short-lived token."""
        return await self._file_token_service.register_file(file_path, ttl_seconds)

    async def publish_owned(
        self,
        file_path: str,
        event: object,
        *,
        ttl_seconds: float | None = None,
    ) -> str:
        """Publish a file owned by ``event`` and transfer its cleanup ownership."""
        return await self._file_token_service.register_owned_file(
            file_path,
            event,
            ttl_seconds,
        )


class SessionCapability:
    """Read and update UMO aliases without exposing a database session."""

    __slots__ = ("_store",)

    def __init__(self, store: UmoAliasStore) -> None:
        self._store = store

    async def alias(self, umo: str) -> Any:
        """Return the optional display alias for one UMO."""
        return await self._store.get_umo_alias(umo)

    def auto_name(self, event: AstrMessageEvent) -> str:
        """Return the automatic display name for the current event session."""
        from astrbot.core.umo_alias import get_event_auto_name

        return get_event_auto_name(event)

    def normalize_name(self, name: Any) -> str:
        """Normalize a user-supplied UMO display name."""
        from astrbot.core.umo_alias import normalize_umo_name

        return normalize_umo_name(name)

    def parse(self, umo: str) -> dict[str, str]:
        """Split a UMO into platform, message type, and session id."""
        from astrbot.core.umo_alias import parse_umo

        return parse_umo(umo)

    async def set_alias(
        self,
        *,
        umo: str,
        creator_sender_id: str,
        auto_name: str | None,
        user_alias: str | None,
    ) -> Any:
        """Create or update the display alias for one UMO."""
        return await self._store.upsert_umo_alias(
            umo=umo,
            creator_sender_id=creator_sender_id,
            auto_name=auto_name,
            user_alias=user_alias,
        )


class AuthBindingView(Protocol):
    """Plugin-visible authorization binding fields."""

    subject_id: str
    role: str
    scope_type: str
    binding_id: str
    scope_id: str


class AuthorizationCapability:
    """Event-bound authorization access without exposing database tables."""

    __slots__ = (
        "_authorization",
        "_plugin_id",
        "_declared_actions",
        "_allow_core_actions",
    )

    def __init__(
        self,
        authorization: AuthorizationService | None,
        *,
        plugin_id: str | None = None,
        declared_actions: frozenset[str] = frozenset(),
        allow_core_actions: bool = False,
    ) -> None:
        self._authorization = authorization
        self._plugin_id = plugin_id
        self._declared_actions = declared_actions
        self._allow_core_actions = allow_core_actions

    def for_plugin(
        self,
        plugin_id: str,
        declared_actions: frozenset[str],
        *,
        allow_core_actions: bool = False,
    ) -> AuthorizationCapability:
        """Return a plugin-bound view limited to declared plugin actions."""

        return AuthorizationCapability(
            self._authorization,
            plugin_id=plugin_id,
            declared_actions=declared_actions,
            allow_core_actions=allow_core_actions,
        )

    async def authorize(
        self,
        event: AstrMessageEvent,
        action: str,
        resource: Resource | None = None,
    ) -> Decision:
        """Authorize an event's trusted actor against an explicit resource."""

        if self._plugin_id is not None and not self._allow_core_actions:
            if (
                not action.startswith("plugin:")
                or action not in self._declared_actions
                or not action.startswith(f"plugin:{self._plugin_id}:")
            ):
                raise PermissionError("Plugin action is not declared by this plugin")
        if (
            self._authorization is None
            or event.subject is None
            or event.resource is None
            or event.auth_context is None
        ):
            raise PermissionError("Authorization context is unavailable")
        return await self._authorization.authorize(
            event.subject,
            action,
            resource or event.resource,
            event.auth_context,
        )

    async def authorize_target_session(
        self,
        event: AstrMessageEvent,
        *,
        action: str,
        umo: str,
    ) -> Decision:
        """Authorize an explicit cross-session operation against its target.

        Session facts attached to the inbound event are only valid for the
        inbound resource. Clearing them prevents a command argument from
        inheriting the caller's owner/admin fact or member fallback.
        """

        if self._plugin_id is not None and not self._allow_core_actions:
            if (
                not action.startswith("plugin:")
                or action not in self._declared_actions
                or not action.startswith(f"plugin:{self._plugin_id}:")
            ):
                raise PermissionError("Plugin action is not declared by this plugin")
        if (
            self._authorization is None
            or event.subject is None
            or event.auth_context is None
            or not event.auth_context.config_id
        ):
            raise PermissionError("Authorization context is unavailable")
        target = Resource.session(event.auth_context.config_id, umo)
        target_context = replace(
            event.auth_context,
            platform_member_role="unknown",
            platform_role_source="none",
            platform_role_expires_at=None,
        )
        target_context.metadata["target_session_operation"] = True
        return await self._authorization.authorize(
            event.subject,
            action,
            target,
            target_context,
        )

    def session_resource(
        self, event: AstrMessageEvent, *, umo: str | None = None
    ) -> Resource:
        """Build a config-scoped session resource from a trusted event context."""

        if event.auth_context is None or not event.auth_context.config_id:
            raise PermissionError("Authorization context is unavailable")
        return Resource.session(
            event.auth_context.config_id, umo or event.unified_msg_origin
        )

    async def list_bindings(self, event: AstrMessageEvent) -> Sequence[AuthBindingView]:
        """List bindings visible to the caller's authorized scope.

        Session owners may inspect the bindings for their current session, while
        instance operators and Dashboard control-plane identities may inspect
        the bindings in their authorized configuration scope.  Do not widen a
        session owner's read to every session in the configuration.
        """

        if self._plugin_id is not None and not self._allow_core_actions:
            raise PermissionError("Plugin cannot manage authorization bindings")
        if event.auth_context is None or not event.auth_context.config_id:
            raise PermissionError("Authorization context is unavailable")
        decision = await self.authorize(event, "identity.manage")
        if not decision.allowed:
            raise PermissionError("Authorization denied")
        assert self._authorization is not None
        bindings = await self._authorization.list_bindings(
            config_id=event.auth_context.config_id
        )
        if decision.effective_role is Role.SESSION_OWNER:
            if event.resource is None or event.resource.type != "session":
                raise PermissionError("Authorization context is unavailable")
            return [
                binding
                for binding in bindings
                if binding.scope_type == "session"
                and binding.scope_id == event.resource.id
            ]
        return bindings

    async def grant_session_admin(
        self, event: AstrMessageEvent, target_sender_id: str
    ) -> object:
        """Grant only a current-session administrator binding."""

        if self._plugin_id is not None and not self._allow_core_actions:
            raise PermissionError("Plugin cannot manage authorization bindings")
        decision = await self.authorize(event, "identity.manage")
        if not decision.allowed:
            raise PermissionError("Authorization denied")
        assert self._authorization is not None
        assert event.resource is not None
        if event.subject is None:
            raise PermissionError("Authorization context is unavailable")
        target = Subject.im(
            platform_instance=event.get_platform_id(),
            bot_account_id=event.get_self_id() or "default",
            sender_id=target_sender_id,
        )
        return await self._authorization.grant_binding(
            actor=event.subject,
            subject_id=target.id,
            role=Role.SESSION_ADMIN,
            scope_type="session",
            scope_id=event.resource.id,
            config_id=event.resource.config_id,
            context=event.auth_context,
        )

    async def revoke_session_admin(
        self, event: AstrMessageEvent, target_sender_id: str
    ) -> bool:
        """Revoke a current-session administrator binding if one exists."""

        if self._plugin_id is not None and not self._allow_core_actions:
            raise PermissionError("Plugin cannot manage authorization bindings")
        decision = await self.authorize(event, "identity.manage")
        if not decision.allowed:
            raise PermissionError("Authorization denied")
        assert self._authorization is not None
        assert event.resource is not None
        if event.subject is None:
            raise PermissionError("Authorization context is unavailable")
        target = Subject.im(
            platform_instance=event.get_platform_id(),
            bot_account_id=event.get_self_id() or "default",
            sender_id=target_sender_id,
        )
        bindings = await self._authorization.list_bindings(subject_id=target.id)
        for binding in bindings:
            if (
                getattr(binding, "role", None) == Role.SESSION_ADMIN.value
                and getattr(binding, "scope_id", None) == event.resource.id
            ):
                return await self._authorization.revoke_binding(
                    actor=event.subject,
                    binding_id=getattr(binding, "binding_id"),
                    context=event.auth_context,
                )
        return False


class RuntimeInfoCapability:
    """Read runtime metadata and invoke the narrow plugin lifecycle controls."""

    __slots__ = ("_catalogs", "_command_store", "_demo_mode", "_plugin_control")

    def __init__(
        self,
        catalogs: RuntimeCatalogs,
        command_store: CommandStore,
        *,
        demo_mode: bool,
    ) -> None:
        self._catalogs = catalogs
        self._command_store = command_store
        self._demo_mode = demo_mode
        self._plugin_control: PluginLifecycleControl | None = None

    @property
    def demo_mode(self) -> bool:
        """Whether this runtime is running in restricted demo mode."""
        return self._demo_mode

    @property
    def version(self) -> str:
        """Return the running AstrBot version string."""
        from astrbot.core.config.default import VERSION

        return str(VERSION)

    async def dashboard_version(self) -> str | None:
        """Return the effective Dashboard version for this runtime."""
        from astrbot.core.utils.io import get_dashboard_version

        return await get_dashboard_version()

    def plugins(self) -> tuple[PluginInfo, ...]:
        """Return a read-only snapshot of published plugins."""
        return tuple(
            self._to_plugin_info(metadata) for metadata in self._catalogs.plugins
        )

    def plugin(self, name: str) -> PluginInfo | None:
        """Return read-only metadata for a named plugin."""
        metadata = self._catalogs.plugins.get_by_name(name)
        return self._to_plugin_info(metadata) if metadata is not None else None

    async def commands(self) -> list[dict]:
        """Return the resolved command tree without exposing command storage."""
        return await list_commands(self._command_store, self._catalogs.handlers)

    def commands_for_plugin(self, plugin_name: str) -> tuple[PluginCommandInfo, ...]:
        """Return formatted command invocations declared by one plugin."""
        metadata = self._catalogs.plugins.get_by_name(plugin_name)
        if metadata is None or metadata.module_path is None:
            return ()

        entries: list[PluginCommandInfo] = []
        for handler in self._catalogs.handlers:
            if not isinstance(handler, StarHandlerMetadata):
                continue
            if handler.handler_module_path != metadata.module_path:
                continue
            for filter_ in handler.event_filters:
                if not isinstance(filter_, (CommandFilter, CommandGroupFilter)):
                    continue
                command_names = filter_.get_complete_command_names()
                if not command_names:
                    continue
                entries.append(
                    PluginCommandInfo(
                        invocation=filter_.format_invocation(
                            command_name=command_names[0],
                            include_aliases=True,
                        ),
                        description=handler.desc or "",
                    ),
                )
                break
        return tuple(sorted(entries, key=lambda item: item.invocation.lower()))

    def _bind_plugin_control(self, control: PluginLifecycleControl) -> None:
        """Attach the internal lifecycle port after PluginManager construction."""
        self._plugin_control = control

    async def enable_plugin(self, plugin_name: str) -> None:
        """Enable a plugin through the runtime's lifecycle owner."""
        await self._require_plugin_control().turn_on_plugin(plugin_name)

    async def disable_plugin(self, plugin_name: str) -> None:
        """Disable a plugin through the runtime's lifecycle owner."""
        await self._require_plugin_control().turn_off_plugin(plugin_name)

    async def reload_plugin(self, plugin_name: str) -> tuple[bool, str | None]:
        """Reload a plugin by metadata name.

        A plugin that is installed under ``data/plugins`` with a directory name
        matching its metadata name is loaded on the first call.

        Args:
            plugin_name: Exact metadata name of the plugin.

        Returns:
            Whether the plugin loaded successfully and an error message on failure.
        """
        if not isinstance(plugin_name, str) or not plugin_name.strip():
            return False, "A plugin name is required."
        return await self._require_plugin_control().reload(
            plugin_name,
            load_if_missing=True,
        )

    async def install_plugin(self, repo_url: str) -> None:
        """Install a plugin through the runtime's lifecycle owner."""
        await self._require_plugin_control().install_plugin(repo_url)

    def _require_plugin_control(self) -> PluginLifecycleControl:
        if self._plugin_control is None:
            raise RuntimeError("Plugin lifecycle control is not available")
        return self._plugin_control

    @staticmethod
    def _to_plugin_info(metadata: StarMetadata) -> PluginInfo:
        return PluginInfo(
            name=metadata.name or "",
            author=metadata.author or "",
            description=metadata.desc or "",
            version=metadata.version or "",
            active=metadata.activated,
        )


class I18nCapability:
    """Translate plugin-owned strings from StarMetadata.i18n catalogs."""

    __slots__ = ("_catalogs", "_config", "_plugin_id", "_preferences")

    def __init__(
        self,
        catalogs: RuntimeCatalogs,
        preferences: SharedPreferences,
        plugin_id: str | None = None,
        *,
        config: ConfigurationCapability | None = None,
    ) -> None:
        self._catalogs = catalogs
        self._preferences = preferences
        self._plugin_id = plugin_id
        self._config = config

    def for_plugin(self, plugin_id: str) -> I18nCapability:
        """Return a view bound to one plugin's i18n catalog."""
        return I18nCapability(
            self._catalogs,
            self._preferences,
            plugin_id,
            config=self._config,
        )

    async def t(
        self,
        event: AstrMessageEvent | None,
        message_key: str,
        **kwargs: Any,
    ) -> str:
        """Translate one key for the resolved locale.

        Locale order: event extra `locale`, session preference `locale`, the
        effective configuration profile language, then `zh-CN`. Missing keys
        fall back to `en-US`, then the key itself.
        """
        locale = await self._locale(event)
        text = self._lookup(locale, message_key)
        if text is None and locale != "en-US":
            text = self._lookup("en-US", message_key)
        if text is None:
            return message_key
        if not kwargs:
            return text
        try:
            return text.format(**kwargs)
        except KeyError, IndexError, ValueError:
            return text

    async def _locale(self, event: AstrMessageEvent | None) -> str:
        umo: str | None = None
        if event is not None:
            extra = event.get_extra("locale")
            if extra:
                return str(extra)
            umo = getattr(event, "unified_msg_origin", None)
            if umo:
                stored = await self._preferences.session_get(umo, "locale", None)
                if stored:
                    return str(stored)
        if self._config is not None:
            return get_config_locale(self._config.get(umo))
        return "zh-CN"

    def _lookup(self, locale: str, key: str) -> str | None:
        metadata = self._plugin_metadata()
        if metadata is None:
            return None
        bundle = metadata.i18n.get(locale) or {}
        if key.startswith("metadata."):
            value = _nested_i18n_value(bundle, key)
            return value if isinstance(value, str) else None
        commands = bundle.get("commands")
        if isinstance(commands, dict) and key in commands:
            value = commands[key]
            return value if isinstance(value, str) else None
        value = _nested_i18n_value(bundle, key)
        return value if isinstance(value, str) else None

    def _plugin_metadata(self) -> StarMetadata | None:
        if not self._plugin_id:
            return None
        for metadata in self._catalogs.plugins:
            if (
                metadata.plugin_id == self._plugin_id
                or metadata.name == self._plugin_id
            ):
                return metadata
        return None


def _nested_i18n_value(bundle: dict, key: str) -> Any:
    current: Any = bundle
    for part in key.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


class PluginContext:
    """Public, capability-scoped context passed to every :class:`Star`.

    The context intentionally owns no mutable registrations and does not
    expose core managers, a lifecycle object, or database access.  Each field
    is a narrow capability façade with a stable plugin-facing purpose.
    """

    __slots__ = (
        "messages",
        "models",
        "tools",
        "storage",
        "preferences",
        "config",
        "conversations",
        "prompts",
        "cron",
        "knowledge",
        "platform_actions",
        "onebot",
        "telegram",
        "dashboard_extensions",
        "runtime_info",
        "rendering",
        "files",
        "sessions",
        "bridges",
        "authz",
        "i18n",
    )

    def __init__(
        self,
        *,
        messages: MessageCapability,
        models: ModelCapability,
        tools: ToolCapability,
        storage: PluginStorageCapability | PluginStorage,
        preferences: PreferenceCapability,
        config: ConfigurationCapability,
        conversations: ConversationCapability,
        prompts: PromptCapability,
        cron: CronCapability,
        knowledge: KnowledgeCapability,
        platform_actions: PlatformActionsCapability,
        onebot: OneBotCapability,
        telegram: TelegramCapability,
        dashboard_extensions: DashboardExtensionAccess,
        runtime_info: RuntimeInfoCapability,
        rendering: RenderingCapability,
        files: FileCapability,
        sessions: SessionCapability,
        bridges: SessionBridgeCapability,
        authz: AuthorizationCapability,
        i18n: I18nCapability,
    ) -> None:
        self.messages = messages
        self.models = models
        self.tools = tools
        self.storage = storage
        self.preferences = preferences
        self.config = config
        self.conversations = conversations
        self.prompts = prompts
        self.cron = cron
        self.knowledge = knowledge
        self.platform_actions = platform_actions
        self.onebot = onebot
        self.telegram = telegram
        self.dashboard_extensions = dashboard_extensions
        self.runtime_info = runtime_info
        self.rendering = rendering
        self.files = files
        self.sessions = sessions
        self.bridges = bridges
        self.authz = authz
        self.i18n = i18n

    async def get_locale(self, umo: str | None = None) -> str:
        """Resolve the bot reply language for a session.

        Args:
            umo: Unified message origin. Omit to use the active message's
                session, or the default profile if there is no active message.

        Returns:
            ``zh-CN`` or ``en-US`` from the effective configuration, falling
            back to ``zh-CN`` when missing or unsupported. This is independent
            of the WebUI display language.
        """
        if umo is None:
            event = current_message_event.get()
            if event is not None and event._execution_active:
                umo = event.unified_msg_origin
        return get_config_locale(self.config.get(umo))

    @classmethod
    def from_execution_context(cls, execution: CoreExecutionContext) -> PluginContext:
        """Build the public SDK façade from the internal execution context.

        This is the only bridge that knows both sides of the boundary.  The
        resulting object retains capability facades only, never the execution
        context itself.
        """
        catalogs = execution.catalogs
        config = ConfigurationCapability(
            execution._config,
            execution.astrbot_config_mgr,
        )
        return cls(
            messages=MessageCapability(execution),
            models=ModelCapability(execution, execution.provider_manager),
            tools=ToolCapability(execution),
            storage=PluginStorageCapability(execution.preferences, catalogs),
            preferences=PreferenceCapability(execution.preferences),
            config=config,
            conversations=ConversationCapability(
                execution,
                execution.conversation_manager,
                execution.database,
            ),
            prompts=PromptCapability(execution.prompt_manager),
            cron=CronCapability(execution.cron_manager),
            knowledge=KnowledgeCapability(execution),
            platform_actions=PlatformActionsCapability(execution),
            onebot=OneBotCapability(execution),
            telegram=TelegramCapability(execution),
            dashboard_extensions=execution.dashboard_extensions,
            runtime_info=RuntimeInfoCapability(
                catalogs,
                execution.database,
                demo_mode=execution.demo_mode,
            ),
            rendering=RenderingCapability(execution.html_renderer),
            files=FileCapability(execution.file_token_service),
            sessions=SessionCapability(execution.database),
            bridges=SessionBridgeCapability(execution.session_bridge_manager),
            authz=AuthorizationCapability(getattr(execution, "authorization", None)),
            i18n=I18nCapability(
                catalogs,
                execution.preferences,
                config=config,
            ),
        )

    def _bind_plugin_lifecycle_control(self, control: PluginLifecycleControl) -> None:
        """Bind internal plugin lifecycle control during runtime construction."""
        self.runtime_info._bind_plugin_control(control)

    def for_plugin(
        self,
        plugin_id: str,
        declared_actions: frozenset[str],
        *,
        allow_core_actions: bool = False,
    ) -> PluginContext:
        """Create a plugin-scoped SDK view with a restricted authz capability."""
        storage = self.storage
        if not isinstance(storage, PluginStorageCapability):
            raise RuntimeError("Cannot scope an already plugin-scoped context")
        return PluginContext(
            messages=self.messages,
            models=self.models,
            tools=self.tools,
            storage=storage.for_plugin(plugin_id),
            preferences=self.preferences,
            config=self.config,
            conversations=self.conversations,
            prompts=self.prompts,
            cron=self.cron,
            knowledge=self.knowledge,
            platform_actions=self.platform_actions,
            onebot=self.onebot,
            telegram=self.telegram,
            dashboard_extensions=self.dashboard_extensions,
            runtime_info=self.runtime_info,
            rendering=self.rendering,
            files=self.files,
            sessions=self.sessions,
            bridges=self.bridges,
            authz=self.authz.for_plugin(
                plugin_id,
                declared_actions,
                allow_core_actions=allow_core_actions,
            ),
            i18n=self.i18n.for_plugin(plugin_id),
        )

    def _rebind_runtime_catalogs(self, catalogs: RuntimeCatalogs) -> None:
        """Move a staged context's catalog-facing capabilities to live state.

        Plugin reload initializes a replacement against isolated catalogs. Once
        that generation is published, only these catalog-facing capability
        facades retain a direct catalog reference; the remaining facades call
        their execution context and therefore follow its live catalog assignment.
        """
        storage = self.storage
        if isinstance(storage, PluginStorageCapability):
            storage._catalogs = catalogs
        self.runtime_info._catalogs = catalogs
        self.i18n._catalogs = catalogs


__all__ = [
    "ConfigurationCapability",
    "ConversationTokenUsage",
    "ConversationCapability",
    "CronCapability",
    "FileCapability",
    "I18nCapability",
    "KnowledgeCapability",
    "MessageCapability",
    "SessionBridgeCapability",
    "ModelCapability",
    "PromptCapability",
    "PlatformActionsCapability",
    "OneBotCapability",
    "TelegramCapability",
    "PluginCommandInfo",
    "PluginContext",
    "PluginInfo",
    "PluginLifecycleControl",
    "PluginStorage",
    "PluginStorageCapability",
    "PreferenceCapability",
    "RenderingCapability",
    "RuntimeInfoCapability",
    "SessionCapability",
    "ToolCapability",
]
