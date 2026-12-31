from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import inspect as sqlalchemy_inspect

from astrbot.core.db.sqlite import SQLiteDatabase


@pytest.mark.asyncio
async def test_update_conversation_returns_none_for_empty_update_and_applies_partial_fields(
    temp_db: SQLiteDatabase,
):
    conversation = await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        title="Original",
        content=[{"text": "before"}],
        prompt_id="prompt-before",
        cid="conv-update",
    )

    assert await temp_db.update_conversation(conversation.conversation_id) is None

    updated = await temp_db.update_conversation(
        conversation.conversation_id,
        title="Updated",
        content=[{"text": "after"}],
        token_usage=12,
    )

    assert updated is not None
    assert updated.conversation_id == conversation.conversation_id
    assert updated.title == "Updated"
    assert updated.prompt_id == "prompt-before"
    assert updated.content == [{"text": "after"}]
    assert updated.token_usage == 12


@pytest.mark.asyncio
async def test_get_conversations_filters_and_get_all_conversations_paginates_by_latest(
    temp_db: SQLiteDatabase,
):
    now = datetime.now(UTC)
    await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        title="Old telegram",
        cid="conv-old",
        created_at=now - timedelta(minutes=3),
        updated_at=now - timedelta(minutes=3),
    )
    await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        title="New telegram",
        cid="conv-new",
        created_at=now - timedelta(minutes=1),
        updated_at=now - timedelta(minutes=1),
    )
    await temp_db.create_conversation(
        user_id="discord:FriendMessage:user-2",
        platform_id="discord",
        title="Discord",
        cid="conv-discord",
        created_at=now - timedelta(minutes=2),
        updated_at=now - timedelta(minutes=2),
    )

    filtered = await temp_db.get_conversations(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
    )
    paged = await temp_db.get_all_conversations(page=1, page_size=2)

    assert [conversation.conversation_id for conversation in filtered] == [
        "conv-new",
        "conv-old",
    ]
    assert [conversation.conversation_id for conversation in paged] == [
        "conv-new",
        "conv-discord",
    ]


@pytest.mark.asyncio
async def test_delete_conversation_and_delete_conversations_by_user_id_scope_correctly(
    temp_db: SQLiteDatabase,
):
    target = await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        cid="conv-target",
    )
    await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        cid="conv-user-delete",
    )
    survivor = await temp_db.create_conversation(
        user_id="discord:FriendMessage:user-2",
        platform_id="discord",
        cid="conv-survivor",
    )

    await temp_db.delete_conversation(target.conversation_id)
    await temp_db.delete_conversations_by_user_id("telegram:FriendMessage:user-1")

    assert await temp_db.get_conversation_by_id(target.conversation_id) is None
    assert await temp_db.get_conversation_by_id("conv-user-delete") is None
    remaining = await temp_db.get_conversation_by_id(survivor.conversation_id)
    assert remaining is not None
    assert remaining.conversation_id == survivor.conversation_id


@pytest.mark.asyncio
async def test_get_filtered_conversations_combines_filters_and_paginates(
    temp_db: SQLiteDatabase,
):
    now = datetime.now(UTC)
    await temp_db.create_conversation(
        user_id="telegram:FriendMessage:user-1",
        platform_id="telegram",
        title="Alpha match",
        content=[{"text": "one"}],
        cid="conv-1",
        created_at=now - timedelta(minutes=3),
        updated_at=now - timedelta(minutes=3),
    )
    await temp_db.create_conversation(
        user_id="telegram:GroupMessage:user-2",
        platform_id="telegram",
        title="Alpha group",
        content=[{"text": "two"}],
        cid="conv-2",
        created_at=now - timedelta(minutes=2),
        updated_at=now - timedelta(minutes=2),
    )
    await temp_db.create_conversation(
        user_id="discord:FriendMessage:user-3",
        platform_id="discord",
        title="Alpha discord",
        content=[{"text": "three"}],
        cid="conv-3",
        created_at=now - timedelta(minutes=1),
        updated_at=now - timedelta(minutes=1),
    )

    conversations, total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=1,
        platform_ids=["telegram", "discord"],
        search_query="Alpha",
        message_types=["FriendMessage"],
        platforms=["telegram"],
    )

    assert total == 1
    assert [conversation.conversation_id for conversation in conversations] == [
        "conv-1"
    ]


@pytest.mark.asyncio
async def test_get_filtered_conversations_supports_unicode_and_literal_wildcards(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="wechat:FriendMessage:user-1",
        platform_id="wechat",
        title="中文 100% 命中",
        content=[{"text": "内容"}],
        cid="conv-unicode",
    )
    await temp_db.create_conversation(
        user_id="wechat:FriendMessage:user-2",
        platform_id="wechat",
        title="中文 100X 命中",
        content=[{"text": "内容"}],
        cid="conv-other",
    )

    conversations, total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=10,
        search_query="中文 100%",
    )

    assert total == 1
    assert [conversation.conversation_id for conversation in conversations] == [
        "conv-unicode"
    ]


@pytest.mark.asyncio
async def test_get_filtered_conversations_treats_search_wildcards_and_webchat_session_suffixes_literally(
    temp_db: SQLiteDatabase,
):
    for cid, name, progress in [
        ("doc_id", "file_name", "100%"),
        ("docXid", "fileXname", "1000"),
    ]:
        session_id = f"session-{name}"
        await temp_db.create_platform_session(
            creator="user",
            session_id=session_id,
            display_name=f"Upload {progress}",
        )
        await temp_db.create_conversation(
            cid=cid,
            platform_id="webchat",
            user_id=f"webchat:FriendMessage:webchat!user!{session_id}",
            title=f"Report {progress}",
            content=[
                {"role": "user", "content": rf"Open {name} at C:\{progress}"},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": f'路径 "{name}"'}],
                },
            ],
        )

    for filters in [
        {"keyword_query": "open file_name"},
        {"keyword_query": r"C:\100%"},
        {"keyword_query": '路径 "file_name"'},
        {"keyword_query": "Report 100%"},
        {"keyword_query": "Upload 100%"},
        {"search_query": "doc_id", "platform_ids": ["webchat", "qq"]},
        {"umo_query": "file_name"},
    ]:
        matches, total = await temp_db.get_filtered_conversations(**filters)
        assert total == 1, filters
        assert [item.conversation_id for item in matches] == ["doc_id"]

    await temp_db.create_platform_session(
        creator="user",
        session_id="sess_1",
        display_name="Only First Session",
    )
    await temp_db.create_conversation(
        cid="suffix-match",
        platform_id="webchat",
        user_id="webchat:FriendMessage:webchat!user!sess_1",
        title="first",
        content=[{"role": "user", "content": "neutral"}],
    )
    await temp_db.create_conversation(
        cid="suffix-decoy",
        platform_id="webchat",
        user_id="webchat:FriendMessage:webchat!user!sessX1",
        title="second",
        content=[{"role": "user", "content": "neutral"}],
    )

    suffix_matches, suffix_total = await temp_db.get_filtered_conversations(
        search_query="Only First Session"
    )
    assert suffix_total == 1
    assert [item.conversation_id for item in suffix_matches] == ["suffix-match"]


@pytest.mark.asyncio
async def test_get_filtered_conversations_supports_keyword_umo_sort_and_session_groups(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="qq:GroupMessage:1",
        platform_id="qq",
        title="group",
        content=[{"role": "user", "content": "x" * 40}],
        cid="group",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await temp_db.create_conversation(
        user_id="qq:FriendMessage:2",
        platform_id="qq",
        title="中文标题",
        content=[{"role": "assistant", "content": "中文正文 😀"}],
        cid="friend",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    await temp_db.create_conversation(
        user_id="telegram:FriendMessage:3",
        platform_id="telegram",
        title="other",
        content=[{"role": "assistant", "content": "ordinary"}],
        cid="other",
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    await temp_db.create_conversation(
        user_id="webchat:FriendMessage:4",
        platform_id="webchat",
        title="webchat",
        content=[{"role": "assistant", "content": "excluded"}],
        cid="webchat",
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        updated_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    await temp_db.create_conversation(
        user_id="astrbot:FriendMessage:5",
        platform_id="astrbot",
        title="astrbot",
        content=[{"role": "assistant", "content": "excluded"}],
        cid="astrbot",
        created_at=datetime(2023, 1, 1, tzinfo=UTC),
        updated_at=datetime(2023, 1, 1, tzinfo=UTC),
    )

    keyword_matches, _ = await temp_db.get_filtered_conversations(
        keyword_query="中文正文",
        include_history=False,
    )
    keyword_does_not_match_umo, _ = await temp_db.get_filtered_conversations(
        keyword_query="FriendMessage:2",
        include_history=False,
    )
    assert [item.conversation_id for item in keyword_matches] == ["friend"]
    assert keyword_does_not_match_umo == []
    assert all(
        "content" in sqlalchemy_inspect(item).unloaded for item in keyword_matches
    )

    umo_matches, _ = await temp_db.get_filtered_conversations(
        umo_query="FriendMessage:2",
        include_history=False,
    )
    assert [item.conversation_id for item in umo_matches] == ["friend"]

    updated_ascending, _ = await temp_db.get_filtered_conversations(
        page_size=10,
        sort_by="updated_at",
        sort_order="asc",
        include_history=False,
    )
    assert [item.conversation_id for item in updated_ascending] == [
        "astrbot",
        "webchat",
        "other",
        "group",
        "friend",
    ]

    assert await temp_db.get_conversation_platform_ids() == [
        "astrbot",
        "qq",
        "telegram",
        "webchat",
    ]


@pytest.mark.asyncio
async def test_get_filtered_conversations_exclude_ids_match_umo_or_platform(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="astrbot:FriendMessage:5",
        platform_id="astrbot",
        title="astrbot",
        content=[{"role": "assistant", "content": "excluded"}],
        cid="astrbot",
    )
    await temp_db.create_conversation(
        user_id="astrbotweb:GroupMessage:9",
        platform_id="astrbotweb",
        title="astrbotweb",
        content=[{"role": "assistant", "content": "kept"}],
        cid="astrbotweb",
    )
    await temp_db.create_conversation(
        user_id="astrbot",
        platform_id="astrbot",
        title="legacy",
        content=[{"role": "assistant", "content": "excluded"}],
        cid="astrbot-legacy",
    )
    await temp_db.create_conversation(
        user_id="qq:FriendMessage:2",
        platform_id="qq",
        title="friend",
        content=[{"role": "assistant", "content": "kept"}],
        cid="friend",
    )

    segment_matches, segment_total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=10,
        include_history=False,
        exclude_ids=["astrbot"],
    )
    assert segment_total == 2
    assert [item.conversation_id for item in segment_matches] == [
        "friend",
        "astrbotweb",
    ]

    _, wildcard_total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=10,
        include_history=False,
        exclude_ids=["%"],
    )
    assert wildcard_total == 4


@pytest.mark.asyncio
async def test_filtered_conversations_can_paginate_complete_session_groups(
    temp_db: SQLiteDatabase,
):
    def conversation(cid: str, user_id: str, day: int):
        timestamp = datetime(2026, 1, day, tzinfo=UTC)
        return temp_db.create_conversation(
            user_id=user_id,
            platform_id=user_id.split(":", 1)[0],
            content=[{"role": "user", "content": cid}],
            cid=cid,
            created_at=timestamp,
            updated_at=timestamp,
        )

    await conversation("a-old", "qq:FriendMessage:a", 1)
    await conversation("a-new", "qq:FriendMessage:a", 2)
    await conversation("b-old", "qq:FriendMessage:b", 3)
    await conversation("b-new", "qq:FriendMessage:b", 4)
    await conversation("c-only", "qq:FriendMessage:c", 5)
    await conversation("web-old", "webchat:FriendMessage:webchat!user!session-1", 2)
    await conversation("web-new", "webchat:FriendMessage:webchat!user!session-2", 6)

    page_one, total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=2,
        sort_by="updated_at",
        sort_order="desc",
        group_by_session=True,
        group_webchat=True,
        include_history=False,
    )
    page_two, second_total = await temp_db.get_filtered_conversations(
        page=2,
        page_size=2,
        sort_by="updated_at",
        sort_order="desc",
        group_by_session=True,
        group_webchat=True,
        include_history=False,
    )

    assert total == second_total == 4
    assert [item.conversation_id for item in page_one] == [
        "web-new",
        "web-old",
        "c-only",
    ]
    assert [item.conversation_id for item in page_two] == [
        "b-new",
        "b-old",
        "a-new",
        "a-old",
    ]
    assert all("content" in sqlalchemy_inspect(item).unloaded for item in page_one)

    default_groups, default_total = await temp_db.get_filtered_conversations(
        page=1,
        page_size=2,
        group_by_session=True,
        include_history=False,
    )
    assert default_total == 5
    assert [item.conversation_id for item in default_groups] == ["web-new", "c-only"]

    filtered, filtered_total = await temp_db.get_filtered_conversations(
        group_by_session=True,
        group_webchat=True,
        umo_query="session-2",
        include_history=False,
    )
    assert filtered_total == 1
    assert [item.conversation_id for item in filtered] == ["web-new"]


@pytest.mark.asyncio
async def test_get_session_conversations_joins_preferences_conversations_and_prompts(
    temp_db: SQLiteDatabase,
):
    prompt = await temp_db.insert_prompt(
        prompt_id="prompt-a",
        system_prompt="prompt",
    )
    await temp_db.create_conversation(
        user_id="umo-1",
        platform_id="webchat",
        title="Session Alpha",
        prompt_id=prompt.prompt_id,
        cid="conv-a",
    )
    await temp_db.create_conversation(
        user_id="umo-2",
        platform_id="telegram",
        title="Other Title",
        cid="conv-b",
    )
    await temp_db.insert_preference_or_update(
        "umo",
        "webchat:FriendMessage:webchat!alice!session-a",
        "sel_conv_id",
        {"val": "conv-a"},
    )
    await temp_db.insert_preference_or_update(
        "umo",
        "telegram:FriendMessage:telegram!alice!session-b",
        "sel_conv_id",
        {"val": "conv-b"},
    )

    rows, total = await temp_db.get_session_conversations(
        page=1,
        page_size=10,
        search_query="Alpha",
        platform="webchat",
    )

    assert total == 1
    assert rows == [
        {
            "session_id": "webchat:FriendMessage:webchat!alice!session-a",
            "conversation_id": "conv-a",
            "prompt_id": "prompt-a",
            "title": "Session Alpha",
            "prompt_name": "prompt-a",
        }
    ]


@pytest.mark.asyncio
async def test_get_session_conversations_handles_missing_related_rows_and_pagination(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="umo-1",
        platform_id="webchat",
        title="Alpha",
        cid="conv-a",
    )
    await temp_db.insert_preference_or_update(
        "umo",
        "a:webchat:session",
        "sel_conv_id",
        {"val": "missing-conv"},
    )
    await temp_db.insert_preference_or_update(
        "umo",
        "b:webchat:session",
        "sel_conv_id",
        {"val": "conv-a"},
    )

    page_one, total = await temp_db.get_session_conversations(
        page=1,
        page_size=1,
    )
    page_two, _ = await temp_db.get_session_conversations(
        page=2,
        page_size=1,
    )
    missing = await temp_db.get_session_conversations(
        page=1,
        page_size=10,
        search_query="does-not-exist",
        platform="discord",
    )

    assert total == 2
    assert page_one == [
        {
            "session_id": "a:webchat:session",
            "conversation_id": "missing-conv",
            "prompt_id": None,
            "title": None,
            "prompt_name": None,
        }
    ]
    assert page_two == [
        {
            "session_id": "b:webchat:session",
            "conversation_id": "conv-a",
            "prompt_id": None,
            "title": "Alpha",
            "prompt_name": None,
        }
    ]
    assert missing == ([], 0)


@pytest.mark.asyncio
async def test_compression_snapshots_retain_newest_five_and_enforce_ownership(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="webchat:FriendMessage:user-1",
        platform_id="webchat",
        cid="conv-snap",
    )

    saved = [
        await temp_db.save_conversation_compression_snapshot(
            conversation_id="conv-snap",
            user_id="webchat:FriendMessage:user-1",
            history=[{"role": "user", "content": f"turn {index}"}],
            source="manual" if index % 2 == 0 else "night",
        )
        for index in range(7)
    ]

    snapshots = await temp_db.get_conversation_compression_snapshots(
        conversation_id="conv-snap",
        user_id="webchat:FriendMessage:user-1",
    )
    assert [snapshot.history[0]["content"] for snapshot in snapshots] == [
        "turn 6",
        "turn 5",
        "turn 4",
        "turn 3",
        "turn 2",
    ]
    assert [snapshot.id for snapshot in snapshots] == [
        saved[6].id,
        saved[5].id,
        saved[4].id,
        saved[3].id,
        saved[2].id,
    ]
    page = await temp_db.get_conversation_compression_snapshots(
        conversation_id="conv-snap",
        user_id="webchat:FriendMessage:user-1",
        offset=1,
        limit=2,
    )
    assert [snapshot.history[0]["content"] for snapshot in page] == ["turn 5", "turn 4"]

    assert (
        await temp_db.get_conversation_compression_snapshots(
            conversation_id="conv-snap",
            user_id="webchat:FriendMessage:user-2",
        )
        == []
    )
    with pytest.raises(ValueError):
        await temp_db.save_conversation_compression_snapshot(
            conversation_id="conv-snap",
            user_id="webchat:FriendMessage:user-2",
            history=[{"role": "user", "content": "stolen"}],
        )


@pytest.mark.asyncio
async def test_compression_snapshots_cascade_on_conversation_and_user_delete(
    temp_db: SQLiteDatabase,
):
    await temp_db.create_conversation(
        user_id="webchat:FriendMessage:user-1",
        platform_id="webchat",
        cid="conv-delete",
    )
    await temp_db.create_conversation(
        user_id="webchat:FriendMessage:user-1",
        platform_id="webchat",
        cid="conv-user-delete",
    )
    await temp_db.create_conversation(
        user_id="webchat:FriendMessage:user-2",
        platform_id="webchat",
        cid="conv-survivor",
    )
    for cid, umo in (
        ("conv-delete", "webchat:FriendMessage:user-1"),
        ("conv-user-delete", "webchat:FriendMessage:user-1"),
        ("conv-survivor", "webchat:FriendMessage:user-2"),
    ):
        await temp_db.save_conversation_compression_snapshot(
            conversation_id=cid,
            user_id=umo,
            history=[{"role": "user", "content": cid}],
        )

    await temp_db.delete_conversation("conv-delete")
    await temp_db.delete_conversations_by_user_id("webchat:FriendMessage:user-1")

    assert (
        await temp_db.get_conversation_compression_snapshots(
            conversation_id="conv-delete",
            user_id="webchat:FriendMessage:user-1",
        )
        == []
    )
    assert (
        await temp_db.get_conversation_compression_snapshots(
            conversation_id="conv-user-delete",
            user_id="webchat:FriendMessage:user-1",
        )
        == []
    )
    survivor = await temp_db.get_conversation_compression_snapshots(
        conversation_id="conv-survivor",
        user_id="webchat:FriendMessage:user-2",
    )
    assert len(survivor) == 1
