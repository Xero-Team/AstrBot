"""Tests for send_message_to_user session handling."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from astrbot.core.astr_agent_runtime.tools.computer_tools.util import session_temp_roots
from astrbot.core.astr_agent_runtime.tools.message_tools import SendMessageToUserTool
from astrbot.core.auth.models import AuthContext, Resource, Role, Subject
from astrbot.core.auth.service import AuthorizationService
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.send_result import (
    DeliveryAttempt,
    PlatformSendResult,
    delivery_has_output,
)


@pytest_asyncio.fixture
async def authorization(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "authorization.db"))
    await db.initialize()
    service = AuthorizationService(db)
    await service.start()
    try:
        yield service
    finally:
        await service.close()
        await db.close()


def _make_context(
    current_session="feishu:GroupMessage:oc_xxx",
    role="admin",
    require_admin=True,
    runtime="local",
    computer_runtime=None,
    targetless=False,
):
    """Build a minimal ContextWrapper for SendMessageToUserTool."""
    cfg = {
        "provider_settings": {
            "computer_use_runtime": runtime,
        }
    }
    extras = {}
    subject = Subject.im(
        platform_instance="feishu",
        bot_account_id="bot-1",
        sender_id="user-1",
    )
    resource = Resource.session("default", current_session)
    event = SimpleNamespace(
        unified_msg_origin=current_session,
        role=role,
        subject=subject,
        resource=resource,
        auth_context=AuthContext(
            subject=subject,
            source="im",
            config_id="default",
            message_type="GroupMessage",
            authenticated=True,
            origin_session_resource_id=resource.id,
        ),
        _has_send_oper=False,
        targetless=targetless,
        get_sender_id=lambda: "user-1",
        get_self_id=lambda: "bot-1",
        trace=MagicMock(),
    )
    event.set_extra = lambda key, value: extras.__setitem__(key, value)
    event.get_extra = lambda key, default=None: extras.get(key, default)
    event._outline_chain = lambda chain: AstrMessageEvent._outline_chain(event, chain)
    event._record_delivery_outcome = lambda outcome: setattr(
        event,
        "_has_send_oper",
        event._has_send_oper or delivery_has_output(outcome),
    )
    return SimpleNamespace(
        context=SimpleNamespace(
            event=event,
            context=SimpleNamespace(
                get_config=lambda umo: cfg,
                computer_runtime=computer_runtime,
                authorization=SimpleNamespace(
                    authorize=AsyncMock(
                        return_value=SimpleNamespace(allowed=role == "admin")
                    )
                ),
                send_message=AsyncMock(
                    return_value=PlatformSendResult(
                        platform_id="feishu",
                        success=True,
                        target="oc_xxx",
                        message_count=1,
                    )
                ),
            ),
        )
    )


class _DummyRespondEvent:
    def __init__(self, result_text: str, sent_plain_texts: list[str]) -> None:
        self._extras = {
            "_send_message_to_user_current_session_plain_texts": sent_plain_texts,
        }
        self._result = MessageEventResult().message(result_text)
        self.unified_msg_origin = "test:FriendMessage:user-1"
        self._call_order: list[str] = []
        self.send = AsyncMock(side_effect=self._record_send)
        self.send_streaming = AsyncMock(side_effect=self._record_send_streaming)
        self.stop_typing = AsyncMock(side_effect=self._record_stop_typing)
        self.trace = MagicMock()
        self.plugins_name = []

    def get_result(self):
        """Return the current message result."""
        return self._result

    def set_extra(self, key, value) -> None:
        """Set pipeline extra data."""
        self._extras[key] = value

    def get_extra(self, key, default=None):
        """Get pipeline extra data."""
        return self._extras.get(key, default)

    def get_sender_name(self) -> str:
        """Return a sender name for respond-stage logging."""
        return "tester"

    def get_sender_id(self) -> str:
        """Return a sender ID for respond-stage logging."""
        return "user-1"

    def get_platform_id(self) -> str:
        """Return a platform ID for respond-stage logging."""
        return "test"

    def get_platform_name(self) -> str:
        """Return a platform name for segmented-reply checks."""
        return "test"

    def _outline_chain(self, chain) -> str:
        """Return a readable outline for respond-stage logging."""
        return " ".join(comp.text for comp in chain if hasattr(comp, "text"))

    def is_stopped(self) -> bool:
        """Return whether this dummy event has stopped."""
        return False

    def clear_result(self) -> None:
        """Clear the current message result."""
        self._result = None

    async def _record_send(self, *_args, **_kwargs) -> None:
        """Record send ordering for assertions."""
        self._call_order.append("send")
        return PlatformSendResult(
            platform_id="test",
            success=True,
            target="session-1",
            message_count=1,
        )

    async def _record_send_streaming(self, *_args, **_kwargs) -> None:
        """Record streaming-send ordering for assertions."""
        self._call_order.append("send_streaming")
        return PlatformSendResult(
            platform_id="test",
            success=True,
            target="session-1",
        )

    async def _record_stop_typing(self, *_args, **_kwargs) -> None:
        """Record stop_typing ordering for assertions."""
        self._call_order.append("stop_typing")


def _make_respond_stage() -> RespondStage:
    """Build a minimally initialized RespondStage for unit tests."""
    stage = RespondStage()
    stage.config = {"provider_settings": {}}
    stage.platform_settings = {"path_mapping": []}
    stage.enable_seg = False
    stage.ctx = SimpleNamespace(
        astrbot_config={},
        file_token_service=MagicMock(),
        handlers=SimpleNamespace(
            get_handlers_by_event_type=lambda *_args, **_kwargs: []
        ),
        plugins=SimpleNamespace(),
        execution_context=SimpleNamespace(
            persist_accepted_group_response=AsyncMock(),
        ),
    )
    return stage


@pytest.mark.asyncio
async def test_send_message_with_full_three_part_session():
    """LLM passes a complete three-part session string."""
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="feishu:GroupMessage:oc_aaa")
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
        session="feishu:GroupMessage:oc_aaa",
    )
    assert "Message sent to session" in result


@pytest.mark.asyncio
async def test_send_message_with_partial_session_id_fallback():
    """LLM passes only session_id (no colons) — fallback to current_session's prefix."""
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="feishu:GroupMessage:oc_abc")
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
        session="oc_abc",
    )
    assert "Message sent to session" in result
    # Verify the target session was reconstructed with current_session's platform/msg_type
    call_args = ctx.context.context.send_message.call_args
    target_session = call_args[0][0]
    assert target_session.platform_id == "feishu"
    assert target_session.message_type.value == "GroupMessage"
    assert target_session.session_id == "oc_abc"


@pytest.mark.asyncio
async def test_send_message_defaults_to_current_session():
    """LLM does not pass session — uses current_session directly."""
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="feishu:GroupMessage:oc_xxx")
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
    )
    assert "Message sent to session" in result
    call_args = ctx.context.context.send_message.call_args
    target_session = call_args[0][0]
    assert str(target_session) == "feishu:GroupMessage:oc_xxx"
    assert ctx.context.event._has_send_oper is True
    ctx.context.event.trace.record.assert_not_called()
    assert ctx.context.event.get_extra(
        "_send_message_to_user_current_session_plain_texts",
    ) == ["hello"]


@pytest.mark.asyncio
async def test_send_message_returns_error_when_delivery_fails():
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="feishu:GroupMessage:oc_xxx")
    ctx.context.context.send_message.return_value = PlatformSendResult(
        platform_id="feishu",
        success=False,
        target="oc_xxx",
        message_count=1,
        error_message="adapter rejected payload",
    )

    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
    )

    assert (
        result
        == "error: failed to send message to session feishu:GroupMessage:oc_xxx: "
        "adapter rejected payload"
    )
    assert ctx.context.event._has_send_oper is False
    assert (
        ctx.context.event.get_extra(
            "_send_message_to_user_current_session_plain_texts",
        )
        is None
    )
    ctx.context.event.trace.record.assert_not_called()


@pytest.mark.asyncio
async def test_send_message_records_partial_delivery_as_output():
    ctx = _make_context(current_session="feishu:GroupMessage:oc_xxx")
    ctx.context.context.send_message.return_value = (
        PlatformSendResult.from_delivery_attempts(
            [
                DeliveryAttempt(status="accepted", semantic_text="hello"),
                DeliveryAttempt(status="failed", semantic_text="file"),
            ],
            platform_id="feishu",
            target="oc_xxx",
        )
    )

    result = await SendMessageToUserTool().call(
        ctx, messages=[{"type": "plain", "text": "hello"}]
    )

    assert result.startswith("error:")
    assert ctx.context.event._has_send_oper is True


@pytest.mark.asyncio
async def test_send_message_missing_platform_does_not_record_delivery():
    """Keep missing-platform failures out of delivered-response traces."""
    ctx = _make_context()
    ctx.context.context.send_message.return_value = PlatformSendResult(
        platform_id="feishu", success=False, target="oc_xxx"
    )
    result = await SendMessageToUserTool().call(
        ctx, messages=[{"type": "plain", "text": "hello"}]
    )
    assert result.startswith("error:")
    ctx.context.event.trace.record.assert_not_called()
    assert ctx.context.event._has_send_oper is False


@pytest.mark.asyncio
async def test_send_message_other_session_does_not_record_current_text():
    """Messages sent to another session do not affect current-session dedupe."""
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="feishu:GroupMessage:oc_xxx")
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
        session="feishu:GroupMessage:oc_other",
    )
    assert "Message sent to session" in result
    assert ctx.context.event._has_send_oper is False
    ctx.context.event.trace.record.assert_not_called()
    assert (
        ctx.context.event.get_extra(
            "_send_message_to_user_current_session_plain_texts",
        )
        is None
    )


@pytest.mark.asyncio
async def test_respond_stage_skips_same_text_after_send_message_to_user():
    """RespondStage skips only when the tool already sent the same text."""
    stage = _make_respond_stage()
    event = _DummyRespondEvent(
        result_text="duplicate reply",
        sent_plain_texts=["duplicate reply"],
    )

    result = await stage.process(event)

    assert result is None
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_respond_stage_sends_different_text_after_send_message_to_user():
    """RespondStage still sends a distinct completion after the tool call."""
    stage = _make_respond_stage()
    event = _DummyRespondEvent(
        result_text="I have sent the message with the tool.",
        sent_plain_texts=["duplicate reply"],
    )

    result = await stage.process(event)

    assert result is None
    event.send.assert_awaited_once()
    event.trace.record.assert_not_called()
    assert event.get_result() is None
    assert event._call_order == ["stop_typing", "send"]


@pytest.mark.asyncio
async def test_respond_stage_stops_typing_before_streaming_send():
    """RespondStage stops typing before handing off streaming output."""
    stage = _make_respond_stage()
    event = _DummyRespondEvent(result_text="", sent_plain_texts=[])

    async def _stream():
        if False:
            yield None

    event._result = MessageEventResult(
        result_content_type=ResultContentType.STREAMING_RESULT,
        async_stream=_stream(),
    )

    result = await stage.process(event)

    assert result is None
    event.send.assert_not_awaited()
    event.send_streaming.assert_awaited_once()
    assert event._call_order == ["stop_typing", "send_streaming"]


@pytest.mark.asyncio
async def test_respond_stage_logs_failed_send_result():
    stage = _make_respond_stage()
    event = _DummyRespondEvent(
        result_text="failure reply",
        sent_plain_texts=[],
    )
    event.send = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="test",
            success=False,
            target="session-1",
            message_count=1,
            error_message="adapter rejected payload",
        )
    )

    with pytest.MonkeyPatch.context() as monkeypatch:
        error_mock = MagicMock()
        monkeypatch.setattr(
            "astrbot.core.pipeline.respond.stage.logger.error",
            error_mock,
        )
        await stage.process(event)

    assert error_mock.call_count == 1
    assert "发送消息链失败" in error_mock.call_args.args[0]


@pytest.mark.asyncio
async def test_respond_stage_does_not_log_skipped_send_result():
    stage = _make_respond_stage()
    event = _DummyRespondEvent(
        result_text="empty reply",
        sent_plain_texts=[],
    )
    event.send = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="test",
            success=False,
            target="session-1",
            message_count=0,
            status="skipped",
        )
    )

    with pytest.MonkeyPatch.context() as monkeypatch:
        error_mock = MagicMock()
        monkeypatch.setattr(
            "astrbot.core.pipeline.respond.stage.logger.error",
            error_mock,
        )
        await stage.process(event)

    error_mock.assert_not_called()


@pytest.mark.asyncio
async def test_send_message_partial_session_falls_back_to_current():
    """LLM passes session_id matching current_session's id — same session, just incomplete format."""
    tool = SendMessageToUserTool()
    ctx = _make_context(current_session="qq_official:GroupMessage:g123")
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "world"}],
        session="g123",
    )
    assert "Message sent to session" in result
    call_args = ctx.context.context.send_message.call_args
    target_session = call_args[0][0]
    assert target_session.platform_id == "qq_official"
    assert target_session.message_type.value == "GroupMessage"
    assert target_session.session_id == "g123"


@pytest.mark.asyncio
async def test_cron_context_current_session_is_target_session():
    """在 cron 场景中，current_session 就是 cron 任务的目标 session。

    cron 是主动唤醒，没有用户消息触发，因此没有"正在聊天的 session"。
    event.unified_msg_origin 来自 CronMessageEvent.session，
    而 CronMessageEvent.session 来自 cron job payload.session，
    即用户在 cron 配置中填写的目标会话。
    """
    tool = SendMessageToUserTool()
    # cron 任务的目标 session（用户配置的完整三段式）
    cron_target_session = "feishu:GroupMessage:oc_cron_target"
    ctx = _make_context(current_session=cron_target_session)

    # LLM 在 cron 上下文中只传了 session_id 部分
    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "cron message"}],
        session="oc_cron_target",
    )
    assert "Message sent to session" in result
    call_args = ctx.context.context.send_message.call_args
    target_session = call_args[0][0]
    # 补全后的 session 应与 cron 目标 session 完全一致
    assert str(target_session) == cron_target_session
    assert target_session.platform_id == "feishu"
    assert target_session.message_type.value == "GroupMessage"
    assert target_session.session_id == "oc_cron_target"


@pytest.mark.asyncio
async def test_targetless_cron_rejects_default_session_delivery():
    """A targetless cron event must require an explicit target session."""
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="cron:OtherMessage:job-1",
        targetless=True,
    )

    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
    )

    assert "no default delivery target" in result
    ctx.context.context.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_message_empty_messages_returns_error():
    """Empty or missing messages returns error before session resolution."""
    tool = SendMessageToUserTool()
    ctx = _make_context()
    result = await tool.call(ctx, messages=[], session="oc_xxx")
    assert "error:" in result
    assert "messages" in result.lower()


@pytest.mark.asyncio
async def test_send_message_rejects_non_string_media_location():
    """Media locations must be strings before constructing platform components."""
    tool = SendMessageToUserTool()
    ctx = _make_context()

    result = await tool.call(
        ctx,
        messages=[{"type": "image", "url": 123}],
    )

    assert "error: messages[0] must include path or url" in result
    ctx.context.context.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_send_file_with_caption_preserves_local_filename(tmp_path, monkeypatch):
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="feishu:GroupMessage:oc_workspace",
        role="member",
        require_admin=True,
    )
    workspace_root = tmp_path / "workspaces"
    file_path = workspace_root / "feishu_GroupMessage_oc_workspace" / "report.html"
    file_path.parent.mkdir(parents=True)
    file_path.write_text("result", encoding="utf-8")
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(workspace_root),
    )

    result = await tool.call(
        ctx,
        messages=[
            {"type": "file", "path": "report.html", "text": "Open in a browser."}
        ],
    )

    assert "Message sent to session" in result
    caption, sent_file = ctx.context.context.send_message.await_args.args[1].chain
    assert caption.text == "Open in a browser."
    assert (await sent_file.to_dict())["data"]["name"] == file_path.name


@pytest.mark.asyncio
async def test_send_file_url_with_separate_caption():
    ctx = _make_context()
    url = "https://example.com/files/test%20report.html?download=1#preview"

    await SendMessageToUserTool().call(
        ctx,
        messages=[
            {"type": "plain", "text": "Open in a browser."},
            {"type": "file", "url": url},
        ],
    )

    caption, sent_file = ctx.context.context.send_message.await_args.args[1].chain
    assert caption.text == "Open in a browser."
    assert (await sent_file.to_dict())["data"] == {
        "file": url,
        "name": "test report.html",
    }


@pytest.mark.asyncio
async def test_send_message_missing_image_path_stops_before_send(tmp_path, monkeypatch):
    """Missing image paths fail before sending any message components."""
    tool = SendMessageToUserTool()
    ctx = _make_context()
    missing_image_path = tmp_path / "missing.png"

    async def mock_get_booter(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("sandbox unavailable")

    ctx.context.context.computer_runtime = SimpleNamespace(
        get_booter=mock_get_booter,
    )

    result = await tool.call(
        ctx,
        messages=[
            {"type": "plain", "text": "before image"},
            {"type": "image", "path": str(missing_image_path)},
        ],
    )

    assert "error: image path does not exist:" in result
    ctx.context.context.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_send_message_none_runtime_enforces_local_permissions(
    tmp_path, monkeypatch
):
    """Default runtime='none' denies host files outside allowed roots."""
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_temp_path",
        lambda: str(temp_root),
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_system_tmp_path",
        lambda: str(tmp_path / "system-tmp"),
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(tmp_path / "workspaces"),
    )

    tool = SendMessageToUserTool()
    ctx = _make_context(role="admin", runtime="none")
    allowed_dir = session_temp_roots(ctx.context.event.unified_msg_origin)[1]
    allowed_dir.mkdir(parents=True)
    allowed = allowed_dir / "allowed.png"
    allowed.write_bytes(b"ok")
    secret = tmp_path / "host-secret.png"
    secret.write_bytes(b"secret")

    resolved, downloaded = await tool._resolve_component_path(ctx, str(allowed))
    assert resolved == str(allowed.resolve())
    assert downloaded is False

    with pytest.raises(PermissionError):
        await tool._resolve_component_path(ctx, str(secret))

    with pytest.raises(FileNotFoundError):
        await tool._resolve_component_path(ctx, str(tmp_path / "missing.png"))


@pytest.mark.asyncio
async def test_non_admin_cannot_send_arbitrary_local_absolute_file(tmp_path):
    """Non-admin users cannot send host files outside the allowed local roots."""
    tool = SendMessageToUserTool()
    ctx = _make_context(role="member", require_admin=True)
    secret_path = tmp_path / "secret.txt"
    secret_path.write_text("secret", encoding="utf-8")

    result = await tool.call(
        ctx,
        messages=[{"type": "file", "path": str(secret_path)}],
    )

    assert "error: Local file send is restricted for this user" in result
    assert str(secret_path) in result
    ctx.context.context.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_local_runtime_admin_cannot_send_host_file_outside_roots(tmp_path):
    """Admin host filesystem scope does not open an arbitrary outbound path."""
    tool = SendMessageToUserTool()
    ctx = _make_context(role="admin", runtime="local")
    host_file = tmp_path / "report.txt"
    host_file.write_text("host file", encoding="utf-8")

    result = await tool.call(
        ctx,
        messages=[{"type": "file", "path": str(host_file)}],
    )

    assert "error: Local file send is restricted for this user" in result
    assert "Allowed directories:" in result
    ctx.context.context.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_local_runtime_admin_can_send_workspace_and_system_temp_files(
    tmp_path, monkeypatch
):
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="feishu:GroupMessage:oc_workspace",
        role="admin",
        runtime="local",
    )
    workspace_root = tmp_path / "workspaces"
    workspace_file = workspace_root / "feishu_GroupMessage_oc_workspace" / "report.txt"
    workspace_file.parent.mkdir(parents=True)
    workspace_file.write_text("result", encoding="utf-8")
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(workspace_root),
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_system_tmp_path",
        lambda: str(system_tmp),
    )
    system_temp_dir = session_temp_roots(ctx.context.event.unified_msg_origin)[0]
    system_temp_dir.mkdir(parents=True)
    system_temp_file = system_temp_dir / "render.png"
    system_temp_file.write_bytes(b"png")

    for path in (workspace_file, system_temp_file):
        result = await tool.call(
            ctx,
            messages=[{"type": "file", "path": str(path)}],
        )
        assert "Message sent to session" in result
    assert ctx.context.context.send_message.await_count == 2


@pytest.mark.asyncio
async def test_local_runtime_admin_can_send_cached_tool_images(tmp_path, monkeypatch):
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="feishu:GroupMessage:oc_tool_image",
        role="admin",
        runtime="local",
    )
    temp_root = tmp_path / "temp"
    tool_images = temp_root / "tool_images"
    tool_images.mkdir(parents=True)
    cached_image = tool_images / "call_0_deadbeef.png"
    cached_image.write_bytes(b"png")
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_temp_path",
        lambda: str(temp_root),
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_system_tmp_path",
        lambda: str(tmp_path / "system-tmp"),
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(tmp_path / "workspaces"),
    )

    result = await tool.call(
        ctx,
        messages=[{"type": "image", "path": str(cached_image)}],
    )

    assert "Message sent to session" in result
    ctx.context.context.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_message_rejects_credential_files_in_workspace(
    tmp_path, monkeypatch, caplog
):
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="feishu:GroupMessage:oc_workspace",
        role="admin",
        runtime="local",
    )
    workspace_root = tmp_path / "workspaces"
    workspace_dir = workspace_root / "feishu_GroupMessage_oc_workspace"
    workspace_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(workspace_root),
    )

    for name in ("id_rsa", "server.pem", "credentials"):
        secret_file = workspace_dir / name
        secret_file.write_text("secret", encoding="utf-8")
        result = await tool.call(
            ctx,
            messages=[{"type": "file", "path": str(secret_file)}],
        )
        assert "error: Access denied: credential files cannot be sent" in result
        assert str(secret_file) not in result
    assert "Blocked outbound attachment path" in caplog.text
    ctx.context.context.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_non_admin_can_send_workspace_file(tmp_path, monkeypatch):
    """Non-admin users can send files inside their per-session workspace."""
    tool = SendMessageToUserTool()
    ctx = _make_context(
        current_session="feishu:GroupMessage:oc_workspace",
        role="member",
        require_admin=True,
    )
    workspace_root = tmp_path / "workspaces"
    workspace_file = workspace_root / "feishu_GroupMessage_oc_workspace" / "result.txt"
    workspace_file.parent.mkdir(parents=True)
    workspace_file.write_text("result", encoding="utf-8")
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_workspaces_path",
        lambda: str(workspace_root),
    )

    result = await tool.call(
        ctx,
        messages=[{"type": "file", "path": "result.txt"}],
    )

    assert "Message sent to session" in result
    ctx.context.context.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_non_admin_can_send_temp_file(tmp_path, monkeypatch):
    """Non-admin users can send generated files under AstrBot temp."""
    tool = SendMessageToUserTool()
    ctx = _make_context(role="member", require_admin=True)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_astrbot_temp_path",
        lambda: str(temp_root),
    )
    session_dir = session_temp_roots(ctx.context.event.unified_msg_origin)[1]
    session_dir.mkdir(parents=True, exist_ok=True)
    output_path = session_dir / "output.txt"
    output_path.write_text("output", encoding="utf-8")

    result = await tool.call(
        ctx,
        messages=[{"type": "file", "path": str(output_path)}],
    )

    assert "Message sent to session" in result
    ctx.context.context.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_private_session_owner_cannot_send_to_other_session(authorization):
    tool = SendMessageToUserTool()
    current_session = "feishu:FriendMessage:user-1"
    ctx = _make_context(current_session=current_session)
    ctx.context.event.auth_context = replace(
        ctx.context.event.auth_context,
        message_type="FriendMessage",
    )
    ctx.context.context.authorization = authorization
    msg = [{"type": "plain", "text": "hello"}]

    result = await tool.call(ctx, messages=msg, session="feishu:GroupMessage:oc_other")

    assert result.startswith("error: Permission denied.")
    ctx.context.context.send_message.assert_not_awaited()
    same_session = await tool.call(ctx, messages=msg, session=current_session)
    assert "Message sent to session" in same_session


@pytest.mark.asyncio
async def test_instance_operator_can_send_to_other_session(authorization):
    tool = SendMessageToUserTool()
    current_session = "feishu:GroupMessage:oc_origin"
    ctx = _make_context(current_session=current_session)
    ctx.context.context.authorization = authorization
    await authorization.grant_binding(
        actor=Subject.system("test"),
        subject_id=ctx.context.event.subject.id,
        role=Role.INSTANCE_OPERATOR,
        scope_type="instance",
        scope_id="default",
        config_id="default",
        enforce_actor=False,
    )

    result = await tool.call(
        ctx,
        messages=[{"type": "plain", "text": "hello"}],
        session="feishu:GroupMessage:oc_other",
    )

    assert result == "Message sent to session feishu:GroupMessage:oc_other"
    ctx.context.context.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_message_file_url_requires_http_url():
    tool = SendMessageToUserTool()
    ctx = _make_context(role="member", runtime="none")

    for invalid_url in (
        "data/cmd_config.json",
        "file:///etc/passwd",
        "http:///etc/passwd",
        "https:\n//example.com/a.pdf",
        "http://bad host/a.pdf",
        "https://example.com:abc/a.pdf",
        "https://[::1]:65536/a.pdf",
    ):
        result = await tool.call(ctx, messages=[{"type": "file", "url": invalid_url}])
        assert "not a valid url" in result
    ctx.context.context.send_message.assert_not_awaited()

    for raw_url, expected_url, expected_name in (
        (
            "HTTPS://example.com/files/report%201.pdf",
            "https://example.com/files/report%201.pdf",
            "report 1.pdf",
        ),
        (
            "https://[2001:db8::1]:8443/dir%5Cdoc.txt",
            "https://[2001:db8::1]:8443/dir%5Cdoc.txt",
            "doc.txt",
        ),
    ):
        ok = await tool.call(ctx, messages=[{"type": "file", "url": raw_url}])
        assert "Message sent to session" in ok
        sent_file = ctx.context.context.send_message.await_args.args[1].chain[0]
        assert sent_file.url == expected_url
        assert sent_file.name == expected_name
