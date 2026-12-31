from types import SimpleNamespace

import pytest

from astrbot.core.star.plugin_context import ConversationCapability


def _execution(
    *,
    session_get,
    session_remove,
    provider_config,
    agent_runner_type="deerflow",
):
    return SimpleNamespace(
        astrbot_config_mgr=SimpleNamespace(
            get_conf=lambda _umo: {
                "agent_runner": {
                    "runner_type": agent_runner_type,
                    "config": {
                        "deerflow_api_base": "http://127.0.0.1:2026",
                        "deerflow_api_key": "token",
                        "deerflow_auth_header": "",
                        "proxy": "",
                    },
                }
            }
        ),
        preferences=SimpleNamespace(
            session_get=session_get,
            session_remove=session_remove,
        ),
        provider_manager=SimpleNamespace(
            get_provider_config_by_id=lambda provider_id, merged=False: (
                provider_config if merged else {"id": provider_id}
            )
        ),
    )


@pytest.mark.asyncio
async def test_reset_session_state_deletes_deerflow_thread_before_local_state(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        async def delete_thread(self, thread_id: str, timeout_s: float = 20):
            calls.append(("delete", thread_id, timeout_s))

        async def close(self):
            calls.append(("close",))

    async def fake_session_get(*args, **kwargs):
        _ = args, kwargs
        return "thread-123"

    async def fake_session_remove(umo, key):
        calls.append(("remove", "umo", umo, key))

    monkeypatch.setattr(
        "astrbot.core.agent.runners.deerflow.deerflow_api_client.DeerFlowAPIClient",
        FakeClient,
    )

    capability = ConversationCapability(
        _execution(
            session_get=fake_session_get,
            session_remove=fake_session_remove,
            provider_config={
                "id": "deerflow-runner",
                "deerflow_api_base": "http://127.0.0.1:2026",
                "deerflow_api_key": "token",
                "deerflow_auth_header": "",
                "proxy": "",
            },
        ),
        SimpleNamespace(),
        None,
    )
    await capability.reset_session_state("umo-1")

    assert ("delete", "thread-123", 20) in calls
    assert ("remove", "umo", "umo-1", "deerflow_thread_id") in calls
    assert calls.index(("delete", "thread-123", 20)) < calls.index(
        ("remove", "umo", "umo-1", "deerflow_thread_id")
    )


@pytest.mark.asyncio
async def test_reset_session_state_removes_local_state_when_deerflow_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []

    class FakeClient:
        def __init__(self, **kwargs):
            _ = kwargs

        async def delete_thread(self, thread_id: str, timeout_s: float = 20):
            _ = thread_id, timeout_s
            raise RuntimeError("gateway down")

        async def close(self):
            calls.append(("close",))

    async def fake_session_get(*args, **kwargs):
        _ = args, kwargs
        return "thread-456"

    async def fake_session_remove(umo, key):
        calls.append(("remove", "umo", umo, key))

    monkeypatch.setattr(
        "astrbot.core.agent.runners.deerflow.deerflow_api_client.DeerFlowAPIClient",
        FakeClient,
    )

    capability = ConversationCapability(
        _execution(
            session_get=fake_session_get,
            session_remove=fake_session_remove,
            provider_config={
                "id": "deerflow-runner",
                "deerflow_api_base": "http://127.0.0.1:2026",
                "deerflow_api_key": "",
                "deerflow_auth_header": "",
                "proxy": "",
            },
        ),
        SimpleNamespace(),
        None,
    )
    await capability.reset_session_state("umo-2")

    assert ("remove", "umo", "umo-2", "deerflow_thread_id") in calls


@pytest.mark.asyncio
async def test_reset_session_state_removes_local_state_when_deerflow_client_init_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[object] = []

    class FakeClient:
        def __init__(self, **kwargs):
            _ = kwargs
            raise RuntimeError("invalid deerflow config")

    async def fake_session_get(*args, **kwargs):
        _ = args, kwargs
        return "thread-789"

    async def fake_session_remove(umo, key):
        calls.append(("remove", "umo", umo, key))

    monkeypatch.setattr(
        "astrbot.core.agent.runners.deerflow.deerflow_api_client.DeerFlowAPIClient",
        FakeClient,
    )

    capability = ConversationCapability(
        _execution(
            session_get=fake_session_get,
            session_remove=fake_session_remove,
            provider_config={
                "id": "deerflow-runner",
                "deerflow_api_base": "http://127.0.0.1:2026",
                "deerflow_api_key": "",
                "deerflow_auth_header": "",
                "proxy": "",
            },
        ),
        SimpleNamespace(),
        None,
    )
    await capability.reset_session_state("umo-3")

    assert ("remove", "umo", "umo-3", "deerflow_thread_id") in calls


@pytest.mark.asyncio
async def test_conversation_compact_command_maps_outcomes(
    monkeypatch: pytest.MonkeyPatch,
):
    from astrbot.builtin_stars.builtin_commands.commands import (
        conversation as conversation_module,
    )
    from astrbot.builtin_stars.builtin_commands.commands.conversation import (
        ConversationCommands,
    )

    replies: list[tuple[str, dict]] = []

    async def record(_context, _message, key, **kwargs):
        replies.append((key, kwargs))

    monkeypatch.setattr(conversation_module, "reply_i18n", record)

    class FakeConversations:
        def __init__(self, *, third_party=False, result=None, error=None):
            self._third_party = third_party
            self._result = result
            self._error = error

        def third_party_agent_runner(self, _umo: str) -> bool:
            return self._third_party

        def third_party_agent_runner_names(self) -> list[str]:
            return ["Dify", "DeerFlow"]

        async def compact(self, _umo: str, *, source: str = "manual"):
            assert source == "manual"
            if self._error is not None:
                raise self._error
            return self._result

    event = SimpleNamespace(unified_msg_origin="webchat:FriendMessage:alice")

    unsupported = ConversationCommands(
        SimpleNamespace(conversations=FakeConversations(third_party=True)),
    )
    await unsupported.compact(event)
    assert replies[-1] == (
        "conversation.compact.unsupported",
        {"runners": ["Dify", "DeerFlow"]},
    )

    from astrbot.core.conversation_compact import ConversationCompactionError

    conflict = ConversationCommands(
        SimpleNamespace(
            conversations=FakeConversations(
                error=ConversationCompactionError("conflict")
            ),
        ),
    )
    await conflict.compact(event)
    assert replies[-1][0] == "conversation.compact.conflict"

    unchanged = ConversationCommands(
        SimpleNamespace(
            conversations=FakeConversations(
                result=SimpleNamespace(
                    status="unchanged",
                    before_messages=4,
                    after_messages=4,
                )
            ),
        ),
    )
    await unchanged.compact(event)
    assert replies[-1][0] == "conversation.compact.unchanged"

    compacted = ConversationCommands(
        SimpleNamespace(
            conversations=FakeConversations(
                result=SimpleNamespace(
                    status="compacted",
                    before_messages=8,
                    after_messages=3,
                )
            ),
        ),
    )
    await compacted.compact(event)
    assert replies[-1] == (
        "conversation.compact.ok",
        {"before": 8, "after": 3},
    )


@pytest.mark.asyncio
async def test_conversation_snapshot_command_reports_state_and_paginates(
    monkeypatch: pytest.MonkeyPatch,
):
    from datetime import UTC, datetime

    from astrbot.builtin_stars.builtin_commands.commands import (
        conversation as conversation_module,
    )
    from astrbot.builtin_stars.builtin_commands.commands.conversation import (
        ConversationCommands,
    )
    from tests.unit.builtin_command_fakes import FakeI18n

    replies: list[tuple[str, dict]] = []

    async def record(_context, _message, key, **kwargs):
        replies.append((key, kwargs))

    monkeypatch.setattr(conversation_module, "reply_i18n", record)

    class FakeConversations:
        def __init__(self, *, cid="cid-1", snapshots=None):
            self._cid = cid
            self._snapshots = snapshots or []

        def third_party_agent_runner(self, _umo: str) -> bool:
            return False

        async def current_id(self, _umo: str):
            return self._cid

        async def snapshots(self, _umo: str, _cid: str):
            return self._snapshots

    event = SimpleNamespace(unified_msg_origin="webchat:FriendMessage:alice")

    missing = ConversationCommands(
        SimpleNamespace(conversations=FakeConversations(cid=None), i18n=FakeI18n()),
    )
    await missing.snapshot(event)
    assert replies[-1][0] == "conversation.snapshot.no_conversation"

    empty = ConversationCommands(
        SimpleNamespace(conversations=FakeConversations(), i18n=FakeI18n()),
    )
    await empty.snapshot(event)
    assert replies[-1][0] == "conversation.snapshot.none"

    history = [{"role": "user", "content": f"question {index}"} for index in range(8)]
    snapshot = SimpleNamespace(
        history=history,
        source="night",
        created_at=datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
    )
    paginated = ConversationCommands(
        SimpleNamespace(
            conversations=FakeConversations(snapshots=[snapshot]),
            i18n=FakeI18n(),
        ),
    )
    await paginated.snapshot(event, index=1, page=99)
    key, kwargs = replies[-1]
    assert key == "conversation.snapshot.body"
    assert kwargs["index"] == 1
    assert kwargs["total"] == 1
    assert kwargs["source"] == "night"
    assert kwargs["page"] == 2
    assert kwargs["total_pages"] == 2
    assert "question 6" in kwargs["history"]
    assert "question 7" in kwargs["history"]
    assert "question 5" not in kwargs["history"]

    from datetime import timedelta, timezone

    from astrbot.builtin_stars.builtin_commands.commands.conversation import (
        _format_snapshot_time,
    )

    expected_created = (
        datetime(2026, 1, 2, 3, 4, tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )
    assert _format_snapshot_time(datetime(2026, 1, 2, 3, 4)) == expected_created
    assert (
        _format_snapshot_time(
            datetime(2026, 1, 2, 4, 4, tzinfo=timezone(timedelta(hours=1)))
        )
        == expected_created
    )

    invalid = ConversationCommands(
        SimpleNamespace(
            conversations=FakeConversations(snapshots=[snapshot]),
            i18n=FakeI18n(),
        ),
    )
    await invalid.snapshot(event, index=2)
    assert replies[-1] == (
        "conversation.snapshot.invalid",
        {"index": 2, "total": 1},
    )
