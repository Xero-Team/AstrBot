"""AstrBot 会话-对话管理器, 维护两个本地存储, 其中一个是 json 格式的shared_preferences, 另外一个是数据库.

在 AstrBot 中, 会话和对话是独立的, 会话用于标记对话窗口, 例如群聊"123456789"可以建立一个会话,
在一个会话中可以建立多个对话, 并且支持对话的切换和删除
"""

import asyncio
import json
from collections.abc import Awaitable, Callable

from sqlalchemy import inspect as sa_inspect

from astrbot import logger
from astrbot.core.agent.history_sanitizer import sanitize_history_for_storage
from astrbot.core.agent.message import (
    AssistantMessageSegment,
    Message,
    UserMessageSegment,
    dump_messages_with_checkpoints,
)
from astrbot.core.conversation_models import Conversation
from astrbot.core.db.po import ConversationV2
from astrbot.core.db.protocols import ConversationStore
from astrbot.core.utils.datetime_utils import to_utc_timestamp
from astrbot.core.utils.session_lock import SessionLockManager
from astrbot.core.utils.shared_preferences import SharedPreferences

# Allow SQLite's 30-second busy timeout to settle before cancelling a delete.
DELETION_TIMEOUT_SECONDS = 35

DIALOGUE_LOOP_SCOPE = ""
"""The conversation scope a session's chat uses by default."""

WORK_LOOP_SCOPE = "work"
"""The conversation scope owned by the BTW work loop.

A work run keeps its own conversation so the two loops never write one
history.  Both conversations still belong to the same session, so the
session's conversation list and the Dashboard show them side by side.
"""

_SCOPE_KEY_SEP = ":"


def _scoped_selection_key(scope: str) -> str:
    """Return the session preference key that stores one scope's selection."""
    if not scope:
        return "sel_conv_id"
    return f"sel_conv_id{_SCOPE_KEY_SEP}{scope}"


def _scoped_cache_key(unified_msg_origin: str, scope: str) -> str:
    """Return the in-memory cache key that stores one scope's selection."""
    if not scope:
        return unified_msg_origin
    return f"{unified_msg_origin}{_SCOPE_KEY_SEP}{scope}"


class _HistoryLock:
    """Per-conversation lock that may be re-entered by its owning task.

    Compaction and the assistant-history committer hold the lock across their
    compare-then-write section and call :meth:`ConversationManager.update_conversation`,
    which locks history writes itself.  Allowing the owning task back in keeps
    those nested writes serialized without an unlocked bypass.
    """

    def __init__(self, on_idle: Callable[[_HistoryLock], None] | None = None) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0
        self._users = 0
        self._on_idle = on_idle

    async def __aenter__(self) -> None:
        task = asyncio.current_task()
        if task is not None and self._owner is task:
            self._depth += 1
            return
        self._users += 1
        acquired = False
        try:
            await self._lock.acquire()
            acquired = True
        finally:
            if not acquired:
                self._users -= 1
                self._cleanup_if_idle()
        self._owner = task
        self._depth = 1

    async def __aexit__(self, *_exc: object) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()
            self._users -= 1
            self._cleanup_if_idle()

    def _cleanup_if_idle(self) -> None:
        if self._users == 0 and self._depth == 0 and not self._lock.locked():
            if self._on_idle is not None:
                self._on_idle(self)


def load_sanitized_history(history_json: str | None) -> list[dict]:
    """Deserialize provider history while removing legacy base64 image data.

    Args:
        history_json: Serialized conversation history.

    Returns:
        Provider-safe message history, or an empty list for empty history.
    """
    if not history_json:
        return []
    return sanitize_history_for_storage(json.loads(history_json))


class ConversationManager:
    """负责管理会话与 LLM 的对话，某个会话当前正在用哪个对话。"""

    def __init__(
        self,
        db_helper: ConversationStore,
        preferences: SharedPreferences,
    ) -> None:
        self.session_conversations: dict[str, str] = {}
        self._selection_locks = SessionLockManager(
            acquisition_timeout=DELETION_TIMEOUT_SECONDS
        )
        self._on_current_conversation_deleted_callbacks: list[
            Callable[[str], object]
        ] = []
        self._on_platform_conversations_deleted_callbacks: list[
            Callable[[str], None]
        ] = []
        self.db = db_helper
        self.preferences = preferences
        self.save_interval = 60  # 每 60 秒保存一次
        self._conversation_locks: dict[str, _HistoryLock] = {}

        # 会话删除回调函数列表（用于级联清理，如知识库配置）
        self._on_session_deleted_callbacks: list[Callable[[str], Awaitable[None]]] = []

    def register_on_session_deleted(
        self,
        callback: Callable[[str], Awaitable[None]],
    ) -> None:
        """注册会话删除回调函数.

        其他模块可以注册回调来响应会话删除事件，实现级联清理。
        例如：知识库模块可以注册回调来清理会话的知识库配置。

        Args:
            callback: 回调函数，接收会话ID (unified_msg_origin) 作为参数

        """
        self._on_session_deleted_callbacks.append(callback)

    def register_on_current_conversation_deleted(
        self,
        callback: Callable[[str], object],
    ) -> Callable[[], None]:
        """Register cleanup for deletion of a session's active conversation.

        Args:
            callback: Receives the session origin whose active conversation
                was deleted.

        Returns:
            Callable that unregisters this listener.
        """
        callbacks = self._on_current_conversation_deleted_callbacks
        callbacks.append(callback)

        def unregister() -> None:
            if callback in callbacks:
                callbacks.remove(callback)

        return unregister

    def register_on_platform_conversations_deleted(
        self,
        callback: Callable[[str], None],
    ) -> Callable[[], None]:
        """Register cleanup after all conversations for an adapter are purged.

        Args:
            callback: Receives the adapter identifier.

        Returns:
            Callable that unregisters this listener.
        """
        callbacks = self._on_platform_conversations_deleted_callbacks
        callbacks.append(callback)

        def unregister() -> None:
            if callback in callbacks:
                callbacks.remove(callback)

        return unregister

    def notify_platform_conversations_deleted(self, platform_id: str) -> None:
        """Notify listeners that an adapter's conversations were purged.

        Args:
            platform_id: Identifier of the adapter whose conversations were
                deleted.
        """
        for callback in list(self._on_platform_conversations_deleted_callbacks):
            try:
                callback(platform_id)
            except Exception as e:
                logger.error(f"平台对话清理回调执行失败 (platform: {platform_id}): {e}")

    def _trigger_current_conversation_deleted(self, unified_msg_origin: str) -> None:
        for callback in list(self._on_current_conversation_deleted_callbacks):
            try:
                callback(unified_msg_origin)
            except Exception as e:
                logger.error(
                    f"对话删除回调执行失败 (session: {unified_msg_origin}): {e}"
                )

    async def _trigger_session_deleted(self, unified_msg_origin: str) -> None:
        """触发会话删除回调.

        Args:
            unified_msg_origin: 会话ID

        """
        for callback in self._on_session_deleted_callbacks:
            try:
                await callback(unified_msg_origin)
            except Exception as e:
                logger.error(
                    f"会话删除回调执行失败 (session: {unified_msg_origin}): {e}",
                )

    def _convert_conv_from_v2_to_v1(self, conv_v2: ConversationV2) -> Conversation:
        """将 ConversationV2 对象转换为 Conversation 对象"""
        created_ts = to_utc_timestamp(conv_v2.created_at)
        updated_ts = to_utc_timestamp(conv_v2.updated_at)
        created_at = int(created_ts) if created_ts is not None else 0
        updated_at = int(updated_ts) if updated_ts is not None else 0
        inspector = sa_inspect(conv_v2, raiseerr=False)
        content_unloaded = bool(inspector and "content" in inspector.unloaded)
        return Conversation(
            platform_id=conv_v2.platform_id,
            user_id=conv_v2.user_id,
            cid=conv_v2.conversation_id,
            history="[]"
            if content_unloaded
            else json.dumps(conv_v2.content or [], ensure_ascii=False),
            title=conv_v2.title,
            prompt_id=conv_v2.prompt_id,
            created_at=created_at,
            updated_at=updated_at,
            token_usage=conv_v2.token_usage,
        )

    async def new_conversation(
        self,
        unified_msg_origin: str,
        platform_id: str | None = None,
        content: list[dict] | None = None,
        title: str | None = None,
        prompt_id: str | None = None,
        scope: str = DIALOGUE_LOOP_SCOPE,
    ) -> str:
        """新建对话，并将当前会话的对话转移到新对话.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            scope (str): 拥有该对话的循环。空字符串为对话循环的默认对话；
                `WORK_LOOP_SCOPE` 为工作循环的独立对话。
        Returns:
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串

        """
        if not platform_id:
            # 如果没有提供 platform_id，则从 unified_msg_origin 中解析
            parts = unified_msg_origin.split(":")
            if len(parts) >= 3:
                platform_id = parts[0]
        if not platform_id:
            platform_id = "unknown"
        async with self._selection_locks.acquire_lock(unified_msg_origin):
            conv = await self.db.create_conversation(
                user_id=unified_msg_origin,
                platform_id=platform_id,
                content=content,
                title=title,
                prompt_id=prompt_id,
            )
            self.session_conversations[_scoped_cache_key(unified_msg_origin, scope)] = (
                conv.conversation_id
            )
            await self.preferences.session_put(
                unified_msg_origin,
                _scoped_selection_key(scope),
                conv.conversation_id,
            )
            return conv.conversation_id

    async def switch_conversation(
        self, unified_msg_origin: str, conversation_id: str
    ) -> None:
        """切换会话的对话

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串

        """
        async with self._selection_locks.acquire_lock(unified_msg_origin):
            target = await self.db.get_conversation_by_id(conversation_id)
            if target is None or target.user_id != unified_msg_origin:
                raise ValueError("Conversation not found or inaccessible")
            self.session_conversations[unified_msg_origin] = conversation_id
            await self.preferences.session_put(
                unified_msg_origin, "sel_conv_id", conversation_id
            )

    async def delete_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str | None = None,
    ) -> None:
        """删除会话的对话，当 conversation_id 为 None 时删除会话当前的对话

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串

        """
        async with self._selection_locks.acquire_lock(unified_msg_origin):
            curr_cid = await asyncio.wait_for(
                self._load_selection(unified_msg_origin), DELETION_TIMEOUT_SECONDS
            )
            conversation_id = conversation_id or curr_cid
            if not conversation_id:
                return
            if conversation_id != curr_cid:
                target = await asyncio.wait_for(
                    self.db.get_conversation_by_id(
                        conversation_id, include_history=False
                    ),
                    DELETION_TIMEOUT_SECONDS,
                )
                if target is None:
                    return
                if target.user_id != unified_msg_origin:
                    raise ValueError("Conversation not found or inaccessible")
            await self._delete_records(
                unified_msg_origin, conversation_id, curr_cid == conversation_id
            )
            if curr_cid == conversation_id:
                try:
                    self._trigger_current_conversation_deleted(unified_msg_origin)
                finally:
                    self.session_conversations.pop(unified_msg_origin, None)
                    await asyncio.wait_for(
                        self.preferences.session_remove(
                            unified_msg_origin, "sel_conv_id"
                        ),
                        DELETION_TIMEOUT_SECONDS,
                    )

    async def delete_conversations_by_user_id(self, unified_msg_origin: str) -> None:
        """删除会话的所有对话

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id

        """
        async with self._selection_locks.acquire_lock(unified_msg_origin):
            await self._delete_records(unified_msg_origin, None, True)
            try:
                self._trigger_current_conversation_deleted(unified_msg_origin)
            finally:
                self.session_conversations.pop(unified_msg_origin, None)
                self.session_conversations.pop(
                    _scoped_cache_key(unified_msg_origin, WORK_LOOP_SCOPE), None
                )
                await asyncio.wait_for(
                    self.preferences.session_remove(unified_msg_origin, "sel_conv_id"),
                    DELETION_TIMEOUT_SECONDS,
                )
                await asyncio.wait_for(
                    self.preferences.session_remove(
                        unified_msg_origin, _scoped_selection_key(WORK_LOOP_SCOPE)
                    ),
                    DELETION_TIMEOUT_SECONDS,
                )

        # 触发会话删除回调（级联清理）
        await self._trigger_session_deleted(unified_msg_origin)

    async def _delete_records(
        self, umo: str, cid: str | None, clears_current: bool
    ) -> None:
        """Delete records and reconcile a timeout at the commit boundary.

        Args:
            umo: Owner of the deleted conversations.
            cid: Single conversation ID, or None for the entire origin.
            clears_current: Whether pending observations belong to the deletion.

        Raises:
            TimeoutError: Deletion timed out and its outcome requires a retry.
        """
        deletion = (
            self.db.delete_conversation(cid=cid)
            if cid is not None
            else self.db.delete_conversations_by_user_id(user_id=umo)
        )
        try:
            await asyncio.wait_for(deletion, DELETION_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            # Cancellation can race a commit. Check the rows before changing the selection.
            try:
                remaining = await asyncio.wait_for(
                    self.db.has_records(user_id=umo, cid=cid),
                    DELETION_TIMEOUT_SECONDS,
                )
            except Exception as recovery_error:
                # Discard potentially deleted context if storage is unavailable.
                if clears_current:
                    self._trigger_current_conversation_deleted(umo)
                raise TimeoutError(
                    "Deletion outcome unknown. Refresh and retry."
                ) from recovery_error
            if remaining:
                raise TimeoutError(
                    "Conversation deletion timed out. Please retry."
                ) from exc
            # Rows are gone. The caller can now finish selection and buffer cleanup.

    async def get_curr_conversation_id(
        self,
        unified_msg_origin: str,
        scope: str = DIALOGUE_LOOP_SCOPE,
    ) -> str | None:
        """获取会话当前的对话 ID

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            scope (str): 拥有该对话的循环。空字符串为对话循环的默认对话；
                `WORK_LOOP_SCOPE` 为工作循环的独立对话。
        Returns:
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串

        """
        async with self._selection_locks.acquire_lock(unified_msg_origin):
            return await self._load_selection(unified_msg_origin, scope)

    async def _load_selection(
        self,
        unified_msg_origin: str,
        scope: str = DIALOGUE_LOOP_SCOPE,
    ) -> str | None:
        """Read through the selection cache while holding the origin's lock.

        Args:
            unified_msg_origin: Origin whose selected conversation is requested.
            scope: Loop scope whose selection key is read.

        Returns:
            The selected conversation ID, if present.
        """
        cache_key = _scoped_cache_key(unified_msg_origin, scope)
        ret = self.session_conversations.get(cache_key, None)
        if not ret:
            ret = await self.preferences.session_get(
                unified_msg_origin, _scoped_selection_key(scope), None
            )
            if ret:
                self.session_conversations[cache_key] = ret
        return ret

    async def get_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str,
        create_if_not_exists: bool = False,
    ) -> Conversation | None:
        """获取会话的对话.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串
            create_if_not_exists (bool): 如果对话不存在,是否创建一个新的对话
        Returns:
            conversation (Conversation): 对话对象

        """
        conv = await self.db.get_conversation_by_id(cid=conversation_id)
        if not conv and create_if_not_exists:
            # 如果对话不存在且需要创建，则新建一个对话
            conversation_id = await self.new_conversation(unified_msg_origin)
            conv = await self.db.get_conversation_by_id(cid=conversation_id)
        conv_res = None
        if conv:
            conv_res = self._convert_conv_from_v2_to_v1(conv)
        return conv_res

    async def get_conversations(
        self,
        unified_msg_origin: str | None = None,
        platform_id: str | None = None,
    ) -> list[Conversation]:
        """获取对话列表.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id，可选
            platform_id (str): 平台 ID, 可选参数, 用于过滤对话
        Returns:
            conversations (List[Conversation]): 对话对象列表

        """
        convs = await self.db.get_conversations(
            user_id=unified_msg_origin,
            platform_id=platform_id,
        )
        convs_res = []
        for conv in convs:
            conv_res = self._convert_conv_from_v2_to_v1(conv)
            convs_res.append(conv_res)
        return convs_res

    async def get_filtered_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
        platform_ids: list[str] | None = None,
        search_query: str = "",
        **kwargs,
    ) -> tuple[list[Conversation], int]:
        """获取过滤后的对话列表.

        Args:
            page (int): 页码, 默认为 1
            page_size (int): 每页大小, 默认为 20
            platform_ids (list[str]): 平台 ID 列表, 可选
            search_query (str): 搜索查询字符串, 可选
        Returns:
            conversations (list[Conversation]): 对话对象列表

        """
        convs, cnt = await self.db.get_filtered_conversations(
            page=page,
            page_size=page_size,
            platform_ids=platform_ids,
            search_query=search_query,
            **kwargs,
        )
        convs_res = []
        for conv in convs:
            conv_res = self._convert_conv_from_v2_to_v1(conv)
            convs_res.append(conv_res)
        return convs_res, cnt

    async def update_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str | None = None,
        history: list[dict] | None = None,
        title: str | None = None,
        prompt_id: str | None = None,
        token_usage: int | None = None,
    ) -> None:
        """更新会话的对话.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串
            history (List[Dict]): 对话历史记录, 是一个字典列表, 每个字典包含 role 和 content 字段
            token_usage (int | None): token 使用量。None 表示不更新

        """
        if not conversation_id:
            # 如果没有提供 conversation_id，则获取当前的
            conversation_id = await self.get_curr_conversation_id(unified_msg_origin)
        if not conversation_id:
            return
        # A history rewrite serializes against every other writer of the same
        # conversation, including compaction's compare-then-write section.
        if history is None:
            await self.db.update_conversation(
                cid=conversation_id,
                title=title,
                prompt_id=prompt_id,
                content=None,
                token_usage=token_usage,
            )
            return
        async with self.history_lock(conversation_id):
            await self.db.update_conversation(
                cid=conversation_id,
                title=title,
                prompt_id=prompt_id,
                content=history,
                token_usage=token_usage,
            )

    async def update_conversation_title(
        self,
        unified_msg_origin: str,
        title: str,
        conversation_id: str | None = None,
    ) -> None:
        """更新会话的对话标题.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            title (str): 对话标题
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串
        Deprecated:
            Use `update_conversation` with `title` parameter instead.

        """
        await self.update_conversation(
            unified_msg_origin=unified_msg_origin,
            conversation_id=conversation_id,
            title=title,
        )

    async def update_conversation_prompt_id(
        self,
        unified_msg_origin: str,
        prompt_id: str,
        conversation_id: str | None = None,
    ) -> None:
        """更新会话的对话 Prompt ID.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            prompt_id (str): 对话 Prompt ID
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串
        Deprecated:
            Use `update_conversation` with `prompt_id` parameter instead.

        """
        await self.update_conversation(
            unified_msg_origin=unified_msg_origin,
            conversation_id=conversation_id,
            prompt_id=prompt_id,
        )

    def history_lock(self, conversation_id: str) -> _HistoryLock:
        """Return the per-conversation lock that serializes history writes.

        The map keeps a strong reference while writers or waiters use a lock,
        so a waiter cannot lose its lock to garbage collection, and discards the
        entry when the last user leaves so idle conversations keep no state.

        Args:
            conversation_id: Conversation identifier.

        Returns:
            Lock guarding multi-step history reads and writes for the conversation.
        """
        lock = self._conversation_locks.get(conversation_id)
        if lock is None:
            lock = _HistoryLock(
                on_idle=lambda idle: self._release_history_lock(conversation_id, idle)
            )
            self._conversation_locks[conversation_id] = lock
        return lock

    def _release_history_lock(
        self,
        conversation_id: str,
        lock: _HistoryLock,
    ) -> None:
        if self._conversation_locks.get(conversation_id) is lock:
            self._conversation_locks.pop(conversation_id, None)

    async def add_message_pair(
        self,
        cid: str,
        user_message: UserMessageSegment | dict,
        assistant_message: AssistantMessageSegment | dict,
    ) -> None:
        """Add a user-assistant message pair to the conversation history.

        Args:
            cid (str): Conversation ID
            user_message (UserMessageSegment | dict): OpenAI-format user message object or dict
            assistant_message (AssistantMessageSegment | dict): OpenAI-format assistant message object or dict

        Raises:
            Exception: If the conversation with the given ID is not found
        """
        async with self.history_lock(cid):
            conv = await self.db.get_conversation_by_id(cid=cid)
            if not conv:
                raise Exception(f"Conversation with id {cid} not found")
            history = list(conv.content or [])
            user_msg_dict = (
                dump_messages_with_checkpoints([user_message])[0]
                if isinstance(user_message, Message)
                else user_message
            )
            assistant_msg_dict = (
                dump_messages_with_checkpoints([assistant_message])[0]
                if isinstance(assistant_message, Message)
                else assistant_message
            )
            history.append(user_msg_dict)
            history.append(assistant_msg_dict)
            await self.db.update_conversation(
                cid=cid,
                content=history,
            )

    async def get_human_readable_context(
        self,
        unified_msg_origin: str,
        conversation_id: str,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[str], int]:
        """获取人类可读的上下文.

        Args:
            unified_msg_origin (str): 统一的消息来源字符串。格式为 platform_name:message_type:session_id
            conversation_id (str): 对话 ID, 是 uuid 格式的字符串
            page (int): 页码
            page_size (int): 每页大小

        """
        conversation = await self.get_conversation(unified_msg_origin, conversation_id)
        if not conversation:
            return [], 0
        history = json.loads(conversation.history)

        # contexts_groups 存放按顺序的段落（每个段落是一个 str 列表），
        # 之后会被展平成一个扁平的 str 列表返回。
        contexts_groups: list[list[str]] = []
        temp_contexts: list[str] = []
        for record in history:
            if record["role"] == "user":
                temp_contexts.append(f"User: {record['content']}")
            elif record["role"] == "assistant":
                if record.get("content"):
                    temp_contexts.append(f"Assistant: {record['content']}")
                elif "tool_calls" in record:
                    tool_calls_str = json.dumps(
                        record["tool_calls"],
                        ensure_ascii=False,
                    )
                    temp_contexts.append(f"Assistant: [函数调用] {tool_calls_str}")
                else:
                    temp_contexts.append("Assistant: [未知的内容]")
                contexts_groups.insert(0, temp_contexts)
                temp_contexts = []

        # 展平分组后的 contexts 列表为单层字符串列表
        contexts = [item for sublist in contexts_groups for item in sublist]

        # 计算分页
        paged_contexts = contexts[(page - 1) * page_size : page * page_size]
        total_pages = len(contexts) // page_size
        if len(contexts) % page_size != 0:
            total_pages += 1

        return paged_contexts, total_pages
