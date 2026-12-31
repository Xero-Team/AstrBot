from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from astrbot.core import conversation_compact
from astrbot.core.agent.message import Message
from astrbot.core.conversation_compact import (
    ConversationCompactionError,
    compact_conversation,
    night_compact_loop,
    run_night_compact,
)
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.star.plugin_context import ConversationCapability
from astrbot.core.utils.shared_preferences import SharedPreferences


def _chat_model(*, max_context_tokens: int = 1000):
    return SimpleNamespace(
        provider_config={"max_context_tokens": max_context_tokens},
        get_model=lambda: "fake-model",
        meta=lambda: SimpleNamespace(id="fake", type="fake"),
        text_chat=lambda **_kwargs: None,
        text_chat_stream=lambda **_kwargs: None,
    )


def _runner_config(
    *,
    enable: bool = False,
    hour: int = 3,
    threshold_ratio: float = 0.8,
    runner_type: str = "local",
):
    return {
        "agent_runner": {
            "runner_type": runner_type,
            "config": {
                "compression": {
                    "instruction": "",
                    "keep_recent_ratio": 0.15,
                    "provider_id": "",
                    "fallback_max_tokens": 128000,
                },
                "upkeep": {
                    "night_compact": {
                        "enable": enable,
                        "hour": hour,
                        "threshold_ratio": threshold_ratio,
                    }
                },
            },
        }
    }


def _execution(
    *,
    manager: ConversationManager,
    database,
    configs: dict[str, dict] | None = None,
    provider=None,
    chat_provider=None,
    committer=None,
):
    provider = provider or _chat_model()
    chat_provider = chat_provider or provider
    configs = configs or {}

    def get_conf(umo: str) -> dict:
        return configs.get(umo, _runner_config())

    return SimpleNamespace(
        astrbot_config_mgr=SimpleNamespace(get_conf=get_conf),
        conversation_manager=manager,
        database=database,
        llm_metadata_catalog=SimpleNamespace(get=lambda _model: None),
        get_provider_by_id=lambda _provider_id: provider,
        get_using_provider=lambda _umo: chat_provider,
        assistant_history_committer=committer,
    )


def _history(user_text: str = "old question") -> list[dict]:
    return [
        {"role": "user", "content": user_text},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "latest question"},
        {"role": "assistant", "content": "latest answer"},
    ]


def _install_compressor(monkeypatch: pytest.MonkeyPatch, behavior):
    calls: list[dict] = []

    class FakeCompressor:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.kwargs = kwargs

        async def __call__(self, messages):
            calls[-1]["messages"] = messages
            return await behavior(messages, calls[-1])

    monkeypatch.setattr(conversation_compact, "LLMSummaryCompressor", FakeCompressor)
    return calls


async def _setup_manager(temp_db, tmp_path):
    await temp_db.initialize()
    preferences = SharedPreferences(temp_db, tmp_path / "preferences.json")
    await preferences.initialize()
    manager = ConversationManager(temp_db, preferences)
    return manager, preferences


@pytest.mark.asyncio
async def test_compaction_writes_summary_and_retains_pre_compression_snapshot(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(
            umo, cid, history=_history(), token_usage=90000
        )
        original = _history()

        async def compact(messages, call):
            assert [message.role for message in messages] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
            return [
                Message(role="assistant", content="summary of earlier turns"),
                messages[-1],
            ]

        calls = _install_compressor(monkeypatch, compact)
        execution = _execution(manager=manager, database=temp_db)

        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
        )

        assert result.status == "compacted"
        assert result.before_messages == 4
        assert result.after_messages == 2
        assert result.snapshot_id is not None
        assert calls[0]["keep_recent_ratio"] == 0.15
        assert calls[0]["instruction_text"] is None
        assert calls[0]["provider"].get_model() == "fake-model"

        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        assert [
            record["role"]
            for record in conversation_compact.load_sanitized_history(
                updated.history,
            )
        ] == ["assistant", "assistant"]
        assert updated.token_usage == 0

        snapshots = await temp_db.get_conversation_compression_snapshots(
            conversation_id=cid,
            user_id=umo,
        )
        assert len(snapshots) == 1
        assert snapshots[0].history == original
        assert snapshots[0].source == "manual"
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_failure_keeps_history_and_writes_no_snapshot(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())

        async def fail(_messages, _call):
            raise RuntimeError("model unavailable")

        _install_compressor(monkeypatch, fail)
        execution = _execution(manager=manager, database=temp_db)

        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(execution, umo=umo, conversation_id=cid)

        assert exc_info.value.reason == "failed"
        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        assert conversation_compact.load_sanitized_history(updated.history) == (
            _history()
        )
        assert (
            await temp_db.get_conversation_compression_snapshots(
                conversation_id=cid,
                user_id=umo,
            )
            == []
        )
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_rejects_unsupported_runner_missing_conversation_and_empty_history(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        other = "webchat:FriendMessage:bob"
        cid = await manager.new_conversation(umo, title="Alice")
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs={umo: _runner_config(runner_type="dify")},
        )
        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(execution, umo=umo, conversation_id=cid)
        assert exc_info.value.reason == "unsupported_runner"

        local_execution = _execution(manager=manager, database=temp_db)
        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(
                local_execution,
                umo=other,
                conversation_id=cid,
            )
        assert exc_info.value.reason == "no_conversation"

        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(
                local_execution,
                umo=umo,
                conversation_id=cid,
            )
        assert exc_info.value.reason == "empty_history"
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_rejects_missing_chat_capable_provider(
    temp_db,
    tmp_path,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())
        execution = _execution(
            manager=manager,
            database=temp_db,
            provider=SimpleNamespace(provider_config={}),
        )

        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(execution, umo=umo, conversation_id=cid)

        assert exc_info.value.reason == "no_provider"
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_returns_unchanged_when_compressor_keeps_history(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())

        async def keep(messages, _call):
            return messages

        _install_compressor(monkeypatch, keep)
        execution = _execution(manager=manager, database=temp_db)

        result = await compact_conversation(execution, umo=umo, conversation_id=cid)

        assert result.status == "unchanged"
        assert result.snapshot_id is None
        assert (
            await temp_db.get_conversation_compression_snapshots(
                conversation_id=cid,
                user_id=umo,
            )
            == []
        )
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_detects_concurrent_history_update(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())
        newer = _history("newer question") + [{"role": "assistant", "content": "newer"}]

        async def compact_during_update(messages, _call):
            await manager.update_conversation(umo, cid, history=newer)
            return [Message(role="assistant", content="stale summary"), messages[-1]]

        _install_compressor(monkeypatch, compact_during_update)
        execution = _execution(manager=manager, database=temp_db)

        with pytest.raises(ConversationCompactionError) as exc_info:
            await compact_conversation(execution, umo=umo, conversation_id=cid)

        assert exc_info.value.reason == "conflict"
        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        assert conversation_compact.load_sanitized_history(updated.history) == newer
        assert (
            await temp_db.get_conversation_compression_snapshots(
                conversation_id=cid,
                user_id=umo,
            )
            == []
        )
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_serializes_writeback_with_assistant_history_commit(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    from astrbot.core.assistant_history import (
        AssistantHistoryCommitter,
        build_pending_assistant_history,
        make_projection,
    )
    from astrbot.core.platform.send_result import DeliveryAttempt, DeliveryReceipt

    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        original = _history()
        await manager.update_conversation(umo, cid, history=original)

        snapshot_started = asyncio.Event()
        release_snapshot = asyncio.Event()
        save_snapshot = temp_db.save_conversation_compression_snapshot

        async def blocking_snapshot(**kwargs):
            snapshot_started.set()
            await release_snapshot.wait()
            return await save_snapshot(**kwargs)

        monkeypatch.setattr(
            temp_db,
            "save_conversation_compression_snapshot",
            blocking_snapshot,
        )

        async def compact(messages, _call):
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, compact)
        committer = AssistantHistoryCommitter()
        execution = _execution(
            manager=manager,
            database=temp_db,
            committer=committer,
        )
        compaction = asyncio.create_task(
            compact_conversation(
                execution,
                umo=umo,
                conversation_id=cid,
            )
        )
        await snapshot_started.wait()

        pending = build_pending_assistant_history(
            unified_msg_origin=umo,
            conversation_id=cid,
            history_snapshot=[
                *original,
                {"role": "user", "content": "next question"},
            ],
            token_usage=1,
            assistant_semantic_output="",
            checkpoint_id=None,
            run_id="run-1",
            base_history=original,
            unit_start=len(original),
            expected_total=len(original) + 2,
        )
        projection = make_projection(
            DeliveryReceipt.aggregate(
                [DeliveryAttempt(status="accepted", semantic_text="new reply")]
            )
        )
        commit = asyncio.create_task(committer.commit(manager, pending, projection))
        await asyncio.sleep(0.01)
        assert not commit.done()

        release_snapshot.set()
        result = await compaction
        assert result.status == "compacted"
        assert await commit is True
        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        # The turn that started before compaction appends to the summary
        # instead of restoring the pre-compaction history.
        assert conversation_compact.load_sanitized_history(updated.history) == [
            {"role": "assistant", "content": "summary"},
            original[-1],
            {"role": "user", "content": "next question"},
            {"role": "assistant", "content": "new reply"},
        ]
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_background_history_persist_keeps_compacted_history(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from astrbot.core.agent.llm_types import ProviderRequest
    from astrbot.core.assistant_history import AssistantHistoryCommitter
    from astrbot.core.utils.history_saver import persist_agent_history

    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())
        stale = await manager.get_conversation(umo, cid)
        assert stale is not None

        async def compact(messages, _call):
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, compact)
        committer = AssistantHistoryCommitter()
        execution = _execution(
            manager=manager,
            database=temp_db,
            committer=committer,
        )
        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
        )
        assert result.status == "compacted"

        latest = await manager.get_conversation(umo, cid)
        assert latest is not None
        await manager.update_conversation(
            umo,
            cid,
            history=conversation_compact.load_sanitized_history(latest.history)
            + [{"role": "user", "content": "intervening turn"}],
        )

        req = ProviderRequest()
        req.conversation = stale
        await persist_agent_history(
            manager,
            event=SimpleNamespace(unified_msg_origin=umo),
            req=req,
            summary_note="[BackgroundTask] result",
            assistant_history_committer=committer,
        )

        updated = await manager.get_conversation(umo, cid)
        assert updated is not None
        assert conversation_compact.load_sanitized_history(updated.history) == [
            {"role": "assistant", "content": "summary"},
            {"role": "assistant", "content": "latest answer"},
            {"role": "user", "content": "intervening turn"},
            {"role": "user", "content": "Output your last task result below."},
            {"role": "assistant", "content": "[BackgroundTask] result"},
        ]
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_night_threshold_uses_chat_model_window(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())
        config = _runner_config(enable=True, threshold_ratio=0.8)
        config["agent_runner"]["config"]["compression"]["provider_id"] = "summary"
        summary_provider = _chat_model(max_context_tokens=100)
        large_chat = _chat_model(max_context_tokens=1_000_000)

        async def keep(messages, _call):
            return messages

        _install_compressor(monkeypatch, keep)
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs={umo: config},
            provider=summary_provider,
            chat_provider=large_chat,
        )

        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
            minimum_ratio=0.8,
        )

        assert result.status == "unchanged"
        small_chat = _chat_model(max_context_tokens=1)
        large_summary = _chat_model(max_context_tokens=1_000_000)
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs={umo: config},
            provider=large_summary,
            chat_provider=small_chat,
        )

        async def compact(messages, _call):
            return [Message(role="assistant", content="summary"), messages[-1]]

        calls = _install_compressor(monkeypatch, compact)
        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
            minimum_ratio=0.8,
        )

        assert result.status == "compacted"
        assert calls[0]["provider"] is large_summary
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_with_unknown_window_skips_night_threshold(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())
        config = _runner_config(enable=True, threshold_ratio=0.8)
        config["agent_runner"]["config"]["compression"]["provider_id"] = "summary"
        config["agent_runner"]["config"]["compression"]["fallback_max_tokens"] = 0

        async def should_not_run(_messages, _call):
            raise AssertionError("compressor must not run with an unknown window")

        _install_compressor(monkeypatch, should_not_run)
        unknown_model = _chat_model(max_context_tokens=0)
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs={umo: config},
            provider=unknown_model,
            chat_provider=unknown_model,
        )

        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
            minimum_ratio=0.8,
        )

        assert result.status == "unchanged"
        assert result.before_messages == 4
        assert result.after_messages == 4
    finally:
        await preferences.terminate()


def test_night_compact_loop_aligns_to_next_hour_boundary():
    from astrbot.core.conversation_compact import _next_hour_boundary

    start = datetime(2026, 1, 2, 14, 55, 30, tzinfo=UTC)
    assert _next_hour_boundary(start) == datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
    on_hour = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
    assert _next_hour_boundary(on_hour) == datetime(2026, 1, 2, 16, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_compaction_skips_below_minimum_ratio_before_summarizing(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())

        async def should_not_run(_messages, _call):
            raise AssertionError("compressor must not run below threshold")

        _install_compressor(monkeypatch, should_not_run)
        execution = _execution(
            manager=manager,
            database=temp_db,
            provider=_chat_model(max_context_tokens=1_000_000),
        )

        result = await compact_conversation(
            execution,
            umo=umo,
            conversation_id=cid,
            minimum_ratio=0.8,
        )

        assert result.status == "unchanged"
        assert result.before_messages == 4
        assert result.after_messages == 4
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_compaction_concurrency_is_capped_at_two(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cids = []
        for index in range(5):
            cid = await manager.new_conversation(umo, title=f"Chat {index}")
            await manager.update_conversation(umo, cid, history=_history())
            cids.append(cid)

        active = 0
        peak = 0

        async def slow_compact(messages, _call):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.05)
            finally:
                active -= 1
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, slow_compact)
        execution = _execution(manager=manager, database=temp_db)

        results = await asyncio.gather(
            *(
                compact_conversation(execution, umo=umo, conversation_id=cid)
                for cid in cids
            )
        )

        assert [result.status for result in results] == ["compacted"] * 5
        assert peak == 2
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_night_compaction_filters_by_enable_hour_idle_window_and_threshold(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        now = (
            datetime.now()
            .astimezone()
            .replace(hour=3, minute=0, second=0, microsecond=0)
        )

        async def create(umo: str, cid: str, age: timedelta):
            await temp_db.create_conversation(
                user_id=umo,
                platform_id="webchat",
                cid=cid,
                content=_history(),
                created_at=(now - age).astimezone(UTC),
                updated_at=(now - age).astimezone(UTC),
            )

        await create(
            "webchat:FriendMessage:disabled", "cid-disabled", timedelta(hours=2)
        )
        await create(
            "webchat:FriendMessage:wrong-hour", "cid-wrong-hour", timedelta(hours=2)
        )
        await create(
            "webchat:FriendMessage:too-recent", "cid-too-recent", timedelta(minutes=5)
        )
        await create("webchat:FriendMessage:too-old", "cid-too-old", timedelta(days=8))
        await create(
            "webchat:FriendMessage:under-threshold", "cid-low", timedelta(hours=2)
        )
        await create(
            "webchat:FriendMessage:eligible", "cid-eligible", timedelta(hours=2)
        )

        configs = {
            "webchat:FriendMessage:disabled": _runner_config(enable=False),
            "webchat:FriendMessage:wrong-hour": _runner_config(enable=True, hour=4),
            "webchat:FriendMessage:too-recent": _runner_config(enable=True),
            "webchat:FriendMessage:too-old": _runner_config(enable=True),
            "webchat:FriendMessage:under-threshold": _runner_config(
                enable=True,
                threshold_ratio=0.8,
            ),
            "webchat:FriendMessage:eligible": _runner_config(
                enable=True,
                threshold_ratio=0.0,
            ),
        }
        compacted: list[str] = []

        async def record(messages, _call):
            compacted.append(messages[0].content)
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, record)
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs=configs,
            provider=_chat_model(max_context_tokens=1_000_000),
        )

        count = await run_night_compact(execution, now=now)

        assert count == 1
        assert compacted == ["old question"]
        snapshots = await temp_db.get_conversation_compression_snapshots(
            conversation_id="cid-eligible",
            user_id="webchat:FriendMessage:eligible",
        )
        assert len(snapshots) == 1
        assert snapshots[0].source == "night"
        for cid, umo in (
            ("cid-disabled", "webchat:FriendMessage:disabled"),
            ("cid-wrong-hour", "webchat:FriendMessage:wrong-hour"),
            ("cid-too-recent", "webchat:FriendMessage:too-recent"),
            ("cid-too-old", "webchat:FriendMessage:too-old"),
            ("cid-low", "webchat:FriendMessage:under-threshold"),
        ):
            assert (
                await temp_db.get_conversation_compression_snapshots(
                    conversation_id=cid,
                    user_id=umo,
                )
                == []
            )
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_night_compaction_continues_after_one_session_fails(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        now = (
            datetime.now()
            .astimezone()
            .replace(hour=3, minute=0, second=0, microsecond=0)
        )
        updated_at = (now - timedelta(hours=2)).astimezone(UTC)
        for umo, cid, marker in (
            ("webchat:FriendMessage:broken", "cid-broken", "broken question"),
            ("webchat:FriendMessage:healthy", "cid-healthy", "healthy question"),
        ):
            await temp_db.create_conversation(
                user_id=umo,
                platform_id="webchat",
                cid=cid,
                content=_history(marker),
                updated_at=updated_at,
            )

        async def fail_on_broken(messages, _call):
            if messages[0].content == "broken question":
                raise RuntimeError("summary failed")
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, fail_on_broken)
        configs = {
            "webchat:FriendMessage:broken": _runner_config(
                enable=True, threshold_ratio=0.0
            ),
            "webchat:FriendMessage:healthy": _runner_config(
                enable=True, threshold_ratio=0.0
            ),
        }
        execution = _execution(
            manager=manager,
            database=temp_db,
            configs=configs,
        )

        count = await run_night_compact(execution, now=now)

        assert count == 1
        broken = await manager.get_conversation(
            "webchat:FriendMessage:broken",
            "cid-broken",
        )
        assert broken is not None
        assert conversation_compact.load_sanitized_history(broken.history) == (
            _history("broken question")
        )
        healthy = await manager.get_conversation(
            "webchat:FriendMessage:healthy",
            "cid-healthy",
        )
        assert healthy is not None
        assert conversation_compact.load_sanitized_history(healthy.history)[0] == {
            "role": "assistant",
            "content": "summary",
        }
    finally:
        await preferences.terminate()


@pytest.mark.asyncio
async def test_night_compaction_loop_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio

    started = asyncio.Event()

    async def wait_forever(_execution):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(conversation_compact, "run_night_compact", wait_forever)

    task = asyncio.create_task(night_compact_loop(SimpleNamespace()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_conversation_capability_compacts_current_and_lists_snapshots(
    temp_db,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    manager, preferences = await _setup_manager(temp_db, tmp_path)
    try:
        umo = "webchat:FriendMessage:alice"
        cid = await manager.new_conversation(umo, title="Alice")
        await manager.update_conversation(umo, cid, history=_history())

        async def compact(messages, _call):
            return [Message(role="assistant", content="summary"), messages[-1]]

        _install_compressor(monkeypatch, compact)
        execution = _execution(manager=manager, database=temp_db)
        capability = ConversationCapability(execution, manager, temp_db)

        result = await capability.compact(umo)

        assert result.status == "compacted"
        snapshots = await capability.snapshots(umo, cid)
        assert len(snapshots) == 1
        assert snapshots[0].history == _history()
        assert await capability.snapshots("webchat:FriendMessage:other", cid) == []
    finally:
        await preferences.terminate()
