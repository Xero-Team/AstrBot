import json
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import (
    AssistantMessageSegment,
    TextPart,
    UserMessageSegment,
)
from astrbot.core.conversation_mgr import (
    WORK_LOOP_SCOPE,
    ConversationManager,
    load_sanitized_history,
)
from astrbot.core.star.plugin_context import ConversationCapability
from astrbot.core.utils.shared_preferences import SharedPreferences


@pytest.mark.asyncio
async def test_conversation_manager_creates_loads_and_isolates_sessions(
    temp_db, tmp_path
):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo_a = "webchat:FriendMessage:alice"
        umo_b = "webchat:FriendMessage:bob"
        cid_a = await manager.new_conversation(umo_a, title="Alice chat")
        cid_b = await manager.new_conversation(umo_b, title="Bob chat")
        dirty_history = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,aGVsbG8="},
                    },
                ],
            }
        ]
        await manager.update_conversation(umo_a, cid_a, history=dirty_history)

        conv_a = await manager.get_conversation(umo_a, cid_a)
        conv_b = await manager.get_conversation(umo_b, cid_b)
        assert conv_a is not None
        assert conv_b is not None
        assert conv_a.title == "Alice chat"
        assert conv_b.title == "Bob chat"
        assert await manager.get_curr_conversation_id(umo_a) == cid_a
        assert await manager.get_curr_conversation_id(umo_b) == cid_b
        sanitized = load_sanitized_history(conv_a.history)
        assert sanitized[0]["content"][0]["text"] == "hello"
        assert "base64" not in json.dumps(sanitized)

        deleted: list[str] = []

        async def on_deleted(umo: str) -> None:
            deleted.append(umo)

        manager.register_on_session_deleted(on_deleted)
        await manager.delete_conversations_by_user_id(umo_a)

        assert deleted == [umo_a]
        assert await manager.get_conversation(umo_a, cid_a) is None
        remaining = await manager.get_conversation(umo_b, cid_b)
        assert remaining is not None
        assert remaining.title == "Bob chat"
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_delete_current_conversation_loads_persisted_selection(temp_db, tmp_path):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice chat")
        manager.session_conversations.clear()

        await manager.delete_conversation(umo)

        assert await manager.get_conversation(umo, cid) is None
        assert await preferences.session_get(umo, "sel_conv_id", None) is None
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_work_loop_scope_keeps_a_separate_conversation_per_session(
    temp_db, tmp_path
):
    """The work loop writes its own conversation next to the session's chat."""
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo = "webchat:FriendMessage:alice"
        chat_cid = await manager.new_conversation(umo, title="Alice chat")
        work_cid = await manager.new_conversation(
            umo,
            title="Work",
            scope=WORK_LOOP_SCOPE,
        )

        assert work_cid != chat_cid
        # The work loop does not take over the session's current chat.
        assert await manager.get_curr_conversation_id(umo) == chat_cid
        assert await manager.get_curr_conversation_id(umo, WORK_LOOP_SCOPE) == work_cid

        await manager.update_conversation(
            umo, chat_cid, history=[{"role": "user", "content": "chat turn"}]
        )
        await manager.update_conversation(
            umo, work_cid, history=[{"role": "user", "content": "work turn"}]
        )

        chat = await manager.get_conversation(umo, chat_cid)
        work = await manager.get_conversation(umo, work_cid)
        assert load_sanitized_history(chat.history) == [
            {"role": "user", "content": "chat turn"}
        ]
        assert load_sanitized_history(work.history) == [
            {"role": "user", "content": "work turn"}
        ]

        # Both conversations belong to the one session.
        listed = {
            conversation.cid for conversation in await manager.get_conversations(umo)
        }
        assert listed == {chat_cid, work_cid}

        # The selection survives a restart: a fresh cache reads it back.
        manager.session_conversations.clear()
        assert await manager.get_curr_conversation_id(umo, WORK_LOOP_SCOPE) == work_cid
        assert await manager.get_curr_conversation_id(umo) == chat_cid

        await manager.delete_conversations_by_user_id(umo)
        assert await manager.get_curr_conversation_id(umo, WORK_LOOP_SCOPE) is None
        assert await manager.get_curr_conversation_id(umo) is None
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_switch_conversation_rejects_unowned_or_missing_conversations(
    temp_db, tmp_path
):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        owner = "webchat:FriendMessage:alice"
        intruder = "webchat:FriendMessage:bob"
        cid = await manager.new_conversation(owner, title="Alice chat")

        with pytest.raises(ValueError, match="Conversation not found or inaccessible"):
            await manager.switch_conversation(intruder, cid)
        assert await manager.get_curr_conversation_id(intruder) is None
        assert await preferences.session_get(intruder, "sel_conv_id", None) is None

        with pytest.raises(ValueError, match="Conversation not found or inaccessible"):
            await manager.switch_conversation(owner, "missing-conversation")
        assert await manager.get_curr_conversation_id(owner) == cid

        await manager.switch_conversation(owner, cid)
        assert await manager.get_curr_conversation_id(owner) == cid
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_delete_conversation_reports_only_active_deletions(temp_db, tmp_path):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        owner = "webchat:FriendMessage:alice"
        other = "webchat:FriendMessage:bob"
        previous = await manager.new_conversation(owner, title="Previous")
        active = await manager.new_conversation(owner, title="Active")
        foreign = await manager.new_conversation(other, title="Foreign")
        deleted: list[str] = []
        manager.register_on_current_conversation_deleted(deleted.append)

        with pytest.raises(ValueError, match="Conversation not found or inaccessible"):
            await manager.delete_conversation(owner, foreign)
        await manager.delete_conversation(owner, previous)
        assert deleted == []

        await manager.delete_conversation(owner, active)
        assert deleted == [owner]

        await manager.delete_conversations_by_user_id(other)
        assert deleted == [owner, other]
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_conversation_deletion_listeners_are_independent_and_isolated(
    temp_db, tmp_path
):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    capability = ConversationCapability(SimpleNamespace(), manager, None)
    try:
        umo = "webchat:FriendMessage:alice"
        calls: list[tuple[str, str]] = []

        def failing_current(session: str) -> None:
            calls.append(("failing", session))
            raise RuntimeError("cleanup failed")

        def second_current(session: str) -> None:
            calls.append(("second", session))

        def first_platform(platform_id: str) -> None:
            calls.append(("platform-a", platform_id))

        def second_platform(platform_id: str) -> None:
            calls.append(("platform-b", platform_id))

        unregister_first = capability.on_deleted(
            current=failing_current,
            platform=first_platform,
        )
        unregister_second = capability.on_deleted(
            current=second_current,
            platform=second_platform,
        )

        cid = await manager.new_conversation(umo, title="Active")
        await manager.delete_conversation(umo, cid)
        manager.notify_platform_conversations_deleted("aiocqhttp")

        assert ("failing", umo) in calls
        assert ("second", umo) in calls
        assert ("platform-a", "aiocqhttp") in calls
        assert ("platform-b", "aiocqhttp") in calls
        assert umo not in manager.session_conversations
        assert await preferences.session_get(umo, "sel_conv_id", None) is None

        unregister_first()
        calls.clear()
        await manager.delete_conversations_by_user_id(umo)
        manager.notify_platform_conversations_deleted("aiocqhttp")

        assert ("failing", umo) not in calls
        assert ("second", umo) in calls
        assert ("platform-a", "aiocqhttp") not in calls
        assert ("platform-b", "aiocqhttp") in calls
        unregister_second()
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_add_message_pair_keeps_temp_parts_out_of_restored_history(
    temp_db, tmp_path
):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice chat")
        user = UserMessageSegment(
            content=[TextPart(text="task"), TextPart(text="worksheet").mark_as_temp()]
        )
        await manager.add_message_pair(
            cid, user, AssistantMessageSegment(content="answer")
        )

        restored = await manager.get_conversation(umo, cid)
        assert restored is not None
        assert json.loads(restored.history) == [
            {"role": "user", "content": [{"type": "text", "text": "task"}]},
            {"role": "assistant", "content": "answer"},
        ]
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_conversation_history_keeps_unicode_unencoded(temp_db, tmp_path):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        content = [{"role": "assistant", "content": "中文正文 😀"}]
        conversation = await temp_db.create_conversation(
            user_id="webchat:FriendMessage:alice",
            platform_id="webchat",
            title="中文标题",
            content=content,
            cid="unicode-conversation",
        )

        conversations, total = await manager.get_filtered_conversations(page_size=10)
        assert total == 1
        assert conversations[0].history == json.dumps(content, ensure_ascii=False)
        assert "中文正文 😀" in conversations[0].history
        assert json.loads(conversations[0].history) == conversation.content

        legacy = await manager.get_conversation(
            "webchat:FriendMessage:alice", "unicode-conversation"
        )
        assert legacy is not None
        assert legacy.history == json.dumps(content, ensure_ascii=False)
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_history_lock_waiters_keep_the_same_lock_across_gc(temp_db, tmp_path):
    import asyncio
    import gc

    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        order: list[str] = []

        async def writer(name: str) -> None:
            async with manager.history_lock(cid):
                order.append(f"enter {name}")
                if name == "first":
                    first_entered.set()
                    await release_first.wait()
                order.append(f"exit {name}")

        first = asyncio.create_task(writer("first"))
        await first_entered.wait()
        second = asyncio.create_task(writer("second"))
        await asyncio.sleep(0)
        gc.collect()
        assert order == ["enter first"]

        release_first.set()
        await asyncio.gather(first, second)

        assert order == ["enter first", "exit first", "enter second", "exit second"]
        assert cid not in manager._conversation_locks
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_history_lock_serializes_history_writes_and_releases_idle_entries(
    temp_db, tmp_path
):
    import asyncio

    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(
            umo, cid, history=[{"role": "user", "content": "first"}]
        )
        lock = manager.history_lock(cid)
        started = asyncio.Event()

        async def write_second() -> None:
            started.set()
            await manager.update_conversation(
                umo, cid, history=[{"role": "user", "content": "second"}]
            )

        async with lock:
            task = asyncio.create_task(write_second())
            await started.wait()
            await asyncio.sleep(0.01)
            assert not task.done()
        await task
        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        assert load_sanitized_history(updated.history)[0]["content"] == "second"

        del lock
        await asyncio.sleep(0)
        assert cid not in manager._conversation_locks
    finally:
        await preferences.terminate()
