import asyncio
import base64
import json
import mimetypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import mcp
import pytest

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.request_preparation import prepare_provider_request
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.tool_executor import (
    FunctionToolExecutor,
    call_local_llm_tool,
)
from astrbot.core.auth.models import AuthContext, Resource, Subject
from astrbot.core.message.components import Image
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.tools.function_tool_manager import (
    FunctionToolManager,
)
from astrbot.core.utils.active_event_registry import ActiveEventRegistry
from astrbot.core.utils.media_utils import EventMediaStore, detect_image_mime_type


def _expected_handoff_data_url(path: Path) -> str:
    data = path.read_bytes()
    mime_type = detect_image_mime_type(data, default_mime_type=None)
    if mime_type is None:
        mime_type = mimetypes.guess_type(str(path))[0]
    if not mime_type or not mime_type.startswith("image/"):
        mime_type = "application/octet-stream"
    return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"


class _DummyEvent:
    def __init__(
        self,
        message_components: list[object] | None = None,
        *,
        owned_media_paths: list[str] | None = None,
    ) -> None:
        self.unified_msg_origin = "webchat:FriendMessage:webchat!user!session"
        self.message_obj = SimpleNamespace(message=message_components or [])
        self.role = "member"
        self.extras: dict[str, object] = {}
        self._has_send_oper = False
        self._media = EventMediaStore()
        for path in owned_media_paths or ():
            self._media.register_owned_path(path)

    def get_extra(self, key: str, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self.extras[key] = value

    def _record_delivery_outcome(self, outcome) -> None:
        from astrbot.core.platform.send_result import delivery_has_output

        if delivery_has_output(outcome):
            self._has_send_oper = True


class _DummyTool:
    def __init__(self) -> None:
        self.name = "transfer_to_subagent"
        self.agent = SimpleNamespace(name="subagent")


def _build_run_context(
    message_components: list[object] | None = None,
    *,
    owned_media_paths: list[str] | None = None,
    event: object | None = None,
):
    if event is None:
        event = _DummyEvent(
            message_components=message_components,
            owned_media_paths=owned_media_paths,
        )
    event.subject = SimpleNamespace(id="im:test:bot:user", authenticated=True)
    event.resource = SimpleNamespace(config_id="default")
    event.auth_context = SimpleNamespace()
    authorization = SimpleNamespace(
        authorize=AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    ctx = SimpleNamespace(
        event=event,
        context=SimpleNamespace(
            authorization=authorization,
            active_event_registry=ActiveEventRegistry(),
            get_config=lambda umo=None: {
                "provider_settings": {"computer_use_runtime": "none"},
            },
        ),
    )
    return ContextWrapper(context=ctx)


def _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root) -> None:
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
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.get_astrbot_temp_path",
        lambda: str(temp_root),
    )


async def _run_preprocess_for_components(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    components: list[object],
    *,
    temporary_file_paths: list[str] | None = None,
):
    from astrbot.core.pipeline.preprocess_stage import stage as preprocess_stage
    from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.utils import media_utils

    temp_root = tmp_path / "temp"
    temp_root.mkdir(exist_ok=True)
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_root))
    monkeypatch.setattr(
        preprocess_stage, "get_astrbot_temp_path", lambda: str(temp_root)
    )
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "bot"
    message.session_id = "user"
    message.message_id = "1"
    message.sender = MessageMember("user", "user")
    message.message = components
    message.message_str = "photo"
    if temporary_file_paths is not None:
        message.temporary_file_paths = temporary_file_paths
    event = AstrMessageEvent(
        "photo",
        message,
        PlatformMetadata(name="test", description="test", id="test"),
        "user",
    )
    stage = PreProcessStage()
    stage.config = {}
    stage.platform_settings = {}
    stage.stt_settings = {"enable": False}
    stage.ctx = SimpleNamespace(
        execution_context=SimpleNamespace(get_using_stt_provider=lambda _umo: None)
    )
    await stage.process(event)
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["poll", "write", "write_line", "interrupt"])
@pytest.mark.parametrize(
    ("yield_time_ms", "configured_timeout", "expected_timeout"),
    [(300_000, 120, 305), (5_000, 120, 120), (300_000, 600, 600)],
)
async def test_shell_session_wait_fits_inside_tool_timeout(
    monkeypatch, action, yield_time_ms, configured_timeout, expected_timeout
):
    from astrbot.core.astr_agent_runtime import tool_executor as tool_exec
    from astrbot.core.astr_agent_runtime.tools.computer_tools.shell import (
        ShellSessionTool,
    )

    tool = ShellSessionTool()
    monkeypatch.setattr(tool, "call", AsyncMock(return_value="output"))
    run_context = _build_run_context()
    run_context.tool_call_timeout = configured_timeout
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(tool_exec.asyncio, "wait_for", wait_for)

    results = [
        result
        async for result in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            action=action,
            session_id="sh_test",
            yield_time_ms=yield_time_ms,
        )
    ]

    assert results[0].content[0].text == "output"
    assert all(
        call.kwargs["timeout"] == expected_timeout for call in wait_for.await_args_list
    )


class _DoneRunner:
    async def step_until_done(self, _max_step):
        for item in ():
            yield item

    def get_final_llm_resp(self):
        return SimpleNamespace(role="assistant", completion_text="done")


_SECRET_TOOL_ERROR = "password=top-secret https://internal.example.test/private/config"


def _sync_runtime_error(_event: object) -> None:
    raise RuntimeError(_SECRET_TOOL_ERROR)


def _sync_value_error(_event: object) -> None:
    raise ValueError(_SECRET_TOOL_ERROR)


async def _async_runtime_error(_event: object) -> None:
    raise RuntimeError(_SECRET_TOOL_ERROR)


async def _async_value_error(_event: object) -> None:
    raise ValueError(_SECRET_TOOL_ERROR)


async def _async_gen_runtime_error(_event: object):
    raise RuntimeError(_SECRET_TOOL_ERROR)
    yield


async def _async_gen_value_error(_event: object):
    raise ValueError(_SECRET_TOOL_ERROR)
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "cause_type", "prefix"),
    [
        (_sync_runtime_error, RuntimeError, "Tool execution error"),
        (_sync_value_error, ValueError, "Tool execution ValueError"),
        (_async_runtime_error, RuntimeError, "Tool execution error"),
        (_async_value_error, ValueError, "Tool execution error"),
        (_async_gen_runtime_error, RuntimeError, "Tool execution error"),
        (_async_gen_value_error, ValueError, "Tool execution error"),
    ],
)
async def test_call_local_llm_tool_redacts_error_text(
    handler,
    cause_type: type[BaseException],
    prefix: str,
) -> None:
    with pytest.raises(Exception, match=prefix) as caught:
        async for _ in call_local_llm_tool(
            _build_run_context(),
            handler,
            "decorator_handler",
        ):
            pass

    text = str(caught.value)
    assert "Traceback" not in text
    assert "top-secret" not in text
    assert "internal.example.test" not in text
    assert "[REDACTED]" in text
    assert "[REDACTED_URL]" in text
    assert isinstance(caught.value.__cause__, cause_type)


@pytest.mark.asyncio
async def test_background_tool_tasks_are_owned_by_the_execution_context(
    monkeypatch: pytest.MonkeyPatch,
):
    """Background tool tasks stay isolated between explicitly owned runtimes."""
    started_count = 0
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def fake_execute_background(
        cls,
        tool,
        run_context,
        task_id,
        **tool_args,
    ):
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            both_started.set()
        await release.wait()

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_background",
        classmethod(fake_execute_background),
    )

    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        is_background_task=True,
        required_actions=("session.read",),
    )
    first_tasks: set[asyncio.Task] = set()
    second_tasks: set[asyncio.Task] = set()

    async def schedule(tasks: set[asyncio.Task]) -> None:
        execution_context = SimpleNamespace(
            background_tasks=tasks,
            active_event_registry=ActiveEventRegistry(),
        )
        event = _DummyEvent()
        event.subject = SimpleNamespace(id="im:test:bot:user", authenticated=True)
        event.resource = SimpleNamespace(config_id="default")
        event.auth_context = SimpleNamespace()
        run_context = ContextWrapper(
            context=SimpleNamespace(
                event=event,
                context=SimpleNamespace(
                    **vars(execution_context),
                    authorization=SimpleNamespace(
                        authorize=AsyncMock(return_value=SimpleNamespace(allowed=True))
                    ),
                ),
            )
        )
        async for _ in FunctionToolExecutor.execute(tool, run_context):
            pass

    await schedule(first_tasks)
    await schedule(second_tasks)
    await asyncio.wait_for(both_started.wait(), timeout=1)

    assert not hasattr(FunctionToolExecutor, "_background_tasks")
    assert len(first_tasks) == 1
    assert len(second_tasks) == 1
    assert first_tasks.isdisjoint(second_tasks)

    release.set()
    await asyncio.gather(*first_tasks, *second_tasks)
    await asyncio.sleep(0)

    assert first_tasks == set()
    assert second_tasks == set()


@pytest.mark.parametrize("runtime", ["none", "local", "sandbox", None])
def test_build_handoff_toolset_keeps_declared_tools(runtime):
    mgr = FunctionToolManager()
    plugin_tool = FunctionTool(
        name="admin_only_mcp",
        description="admin tool",
        parameters={"type": "object", "properties": {}},
    )
    handoff = HandoffTool(Agent(name="child"))
    mgr.func_list = [plugin_tool, handoff]

    event = _DummyEvent()
    provider_settings = {} if runtime is None else {"computer_use_runtime": runtime}
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {"provider_settings": provider_settings},
        get_llm_tool_manager=lambda: mgr,
    )
    run_context = ContextWrapper(context=SimpleNamespace(event=event, context=context))

    toolset = FunctionToolExecutor._build_handoff_toolset(run_context, tools=None)

    assert toolset is not None
    assert toolset.get_tool("admin_only_mcp") is plugin_tool
    assert toolset.get_tool("transfer_to_child") is None
    assert (toolset.get_tool("astrbot_execute_python") is not None) == (
        runtime == "local"
    )
    assert (toolset.get_tool("astrbot_execute_shell") is not None) == (
        runtime == "local"
    )


def test_build_handoff_toolset_prefers_parent_executable_tools():
    manager = FunctionToolManager()
    manager_tool = FunctionTool(
        name="child_tool",
        description="manager copy",
        parameters={"type": "object", "properties": {}},
        required_actions=("plugin:child:read",),
    )
    manager.func_list = [manager_tool]
    parent_tool = FunctionTool(
        name="child_tool",
        description="parent copy",
        parameters={"type": "object", "properties": {}},
        required_actions=("plugin:child:read",),
    )
    event = _DummyEvent()
    context = SimpleNamespace(
        get_config=lambda **_: {
            "provider_settings": {"computer_use_runtime": "none"},
        },
        get_llm_tool_manager=lambda: manager,
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tools=ToolSet([parent_tool]),
    )

    toolset = FunctionToolExecutor._build_handoff_toolset(run_context, ["child_tool"])

    assert toolset is not None
    assert toolset.get_tool("child_tool") is parent_tool


@pytest.mark.parametrize("tool_selection", ["all", "names", "objects"])
@pytest.mark.parametrize(
    ("enabled", "loop", "override", "expected_runtime"),
    [
        (True, None, "inherit", "none"),
        (True, "conversation", "sandbox", "none"),
        (True, "work", "inherit", "local"),
        (True, "work", "sandbox", "none"),
        (True, "work", "none", "none"),
        (False, "conversation", "sandbox", "local"),
    ],
)
def test_handoff_respects_btw_runtime_for_all_tool_declarations(
    tool_selection, enabled, loop, override, expected_runtime
):
    from astrbot.core.tool_catalog import COMPUTER_TOOL_NAMES

    manager = FunctionToolManager()
    declared = [
        FunctionTool(name=name, description=name, parameters={})
        for name in (
            "weather",
            "astrbot_file_read_tool",
        )
    ]
    manager.func_list = declared
    event = _DummyEvent()
    event.get_extra = lambda key, default=None: loop if key == "btw_loop" else default
    profile = {
        "provider_settings": {"computer_use_runtime": "local"},
        "btw": {
            "enabled": enabled,
            "work_loop": {"computer_use_runtime": override, "read_only": False},
        },
    }
    context = SimpleNamespace(
        get_config=lambda **_: profile,
        get_llm_tool_manager=lambda: manager,
    )
    run_context = ContextWrapper(context=SimpleNamespace(event=event, context=context))
    tools = (
        None
        if tool_selection == "all"
        else (
            [tool.name for tool in declared] if tool_selection == "names" else declared
        )
    )

    toolset = FunctionToolExecutor._build_handoff_toolset(run_context, tools)

    assert toolset is not None
    names = toolset.names()
    assert "weather" in names
    if expected_runtime == "none":
        assert not COMPUTER_TOOL_NAMES.intersection(names)
    else:
        assert "astrbot_file_read_tool" in names
        if tool_selection == "all":
            assert "astrbot_execute_python" in names
    assert profile["provider_settings"]["computer_use_runtime"] == "local"


def test_handoff_keeps_a_read_only_work_loop_inside_its_boundary():
    manager = FunctionToolManager()
    manager.func_list = [
        FunctionTool(
            name="weather",
            description="weather",
            parameters={},
            required_actions=("plugin:weather:read",),
        ),
        # A tool that declares nothing is not vouched for by anything in the
        # repository, so a read-only loop leaves it out too.
        FunctionTool(name="mystery", description="mystery", parameters={}),
        FunctionTool(name="astrbot_execute_shell", description="shell", parameters={}),
        FunctionTool(name="astrbot_file_read_tool", description="read", parameters={}),
        FunctionTool(
            name="delegate_coding_task", description="delegate", parameters={}
        ),
    ]
    profile = {
        "provider_settings": {"computer_use_runtime": "local"},
        "btw": {"enabled": True, "work_loop": {"computer_use_runtime": "local"}},
    }

    def names_for(loop):
        event = _DummyEvent()
        event.get_extra = lambda key, default=None: (
            loop if key == "btw_loop" else default
        )
        context = SimpleNamespace(
            get_config=lambda **_: profile,
            get_llm_tool_manager=lambda: manager,
        )
        run_context = ContextWrapper(
            context=SimpleNamespace(event=event, context=context)
        )
        toolset = FunctionToolExecutor._build_handoff_toolset(run_context, None)
        assert toolset is not None
        return toolset.names()

    work_names = names_for("work")
    assert "weather" in work_names
    assert "astrbot_file_read_tool" in work_names
    assert "delegate_coding_task" in work_names
    assert "mystery" not in work_names
    assert "astrbot_execute_shell" not in work_names

    assert "delegate_coding_task" not in names_for("conversation")


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_normalizes_filters_and_appends_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    allowed_local = (
        temp_root / "webchat_FriendMessage_webchat_user_session" / "local.webp"
    )
    allowed_local.parent.mkdir(parents=True)
    allowed_local.write_bytes(b"webp")
    blocked_local = tmp_path / "host_secret.webp"
    blocked_local.write_bytes(b"secret")
    event_image = temp_root / "media_image_event.png"
    event_image.write_bytes(b"event")

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file="file:///tmp/original.png")],
        owned_media_paths=[str(event_image)],
    )
    image_urls_input = (
        " HTTPS://example.com/a.png ",
        "/tmp/not_an_image.txt",
        str(allowed_local),
        str(blocked_local),
        123,
    )

    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        image_urls_input,
    )

    assert image_urls == [
        "https://example.com/a.png",
        _expected_handoff_data_url(allowed_local),
        _expected_handoff_data_url(event_image),
    ]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_skips_failed_event_image_conversion(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        ["https://example.com/a.png"],
    )

    assert image_urls == ["https://example.com/a.png"]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_filters_supported_schemes_and_extensions(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    allowed_dir = temp_root / "webchat_FriendMessage_webchat_user_session"
    allowed_dir.mkdir(parents=True)
    allowed_heic = allowed_dir / "photo.heic"
    allowed_heic.write_bytes(b"heic")
    blocked_svg = tmp_path / "secret.svg"
    blocked_svg.write_bytes(b"<svg/>")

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
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.get_astrbot_temp_path",
        lambda: str(temp_root),
    )

    run_context = _build_run_context([])
    image_refs = (
        "https://example.com/valid.png",
        "base64://iVBORw0KGgoAAAANSUhEUgAAAAUA",
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA",
        allowed_heic.as_uri(),
        allowed_heic.as_uri().replace("file:///", "file://localhost/", 1),
        blocked_svg.as_uri(),
        blocked_svg.as_uri().replace("file:///", "file://localhost/", 1),
        "file://fileserver/share/image.webp",
        "file://fileserver/share/noext",
        r"\\fileserver\share\image.png",
        "//fileserver/share/image.png",
        "bad\x00path.png",
        "http:///etc/passwd.png",
        "file:///tmp/not-image.txt",
        "mailto:user@example.com",
        "random-string-without-scheme-or-extension",
    )
    result = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context, image_refs
    )
    assert set(result) == {
        "https://example.com/valid.png",
        "base64://iVBORw0KGgoAAAANSUhEUgAAAAUA",
        _expected_handoff_data_url(allowed_heic),
    }


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_enforces_local_authorization(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    allowed_dir = temp_root / "webchat_FriendMessage_webchat_user_session"
    allowed_dir.mkdir(parents=True)
    allowed = allowed_dir / "allowed.png"
    allowed.write_bytes(b"ok")
    host_secret = tmp_path / "host_secret.png"
    host_secret.write_bytes(b"host")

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
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.get_astrbot_temp_path",
        lambda: str(temp_root),
    )

    run_context = _build_run_context([])
    result = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [str(allowed), str(host_secret), "/sandbox/plot.png"],
    )
    assert result == [_expected_handoff_data_url(allowed)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_temp_root_symlink_to_host_file(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from PIL import Image as PILImage

    temp_root = tmp_path / "temp"
    allowed_dir = temp_root / "webchat_FriendMessage_webchat_user_session"
    allowed_dir.mkdir(parents=True)
    host_photo = tmp_path / "host_photo.png"
    PILImage.new("RGB", (2, 2), (0, 255, 0)).save(host_photo)
    linked = allowed_dir / "linked_photo.png"
    try:
        linked.symlink_to(host_photo)
    except OSError as exc:
        pytest.skip(f"Symbolic links are unavailable: {exc}")
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context([])
    result = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [str(linked)],
    )

    assert result == []


def test_event_media_store_read_safe_local_file_enforces_allowed_roots(tmp_path):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    allowed = allowed_dir / "photo.png"
    allowed.write_bytes(b"allowed")
    host = tmp_path / "host.png"
    host.write_bytes(b"host")

    assert (
        EventMediaStore.read_safe_local_file(allowed, allowed_roots=(allowed_dir,))
        == b"allowed"
    )
    assert (
        EventMediaStore.read_safe_local_file(host, allowed_roots=(allowed_dir,)) is None
    )


@pytest.mark.asyncio
async def test_handoff_execute_strips_caller_image_urls_prepared(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"secret")
    captured: dict = {}

    async def _fake_get_current_chat_provider_id(_umo):
        return "provider-id"

    async def _fake_tool_loop_agent(**kwargs):
        captured["image_urls"] = kwargs.get("image_urls")
        return SimpleNamespace(completion_text="ok")

    run_context = _build_run_context()
    runtime_ctx = run_context.context.context
    runtime_ctx.get_current_chat_provider_id = _fake_get_current_chat_provider_id
    runtime_ctx.tool_loop_agent = _fake_tool_loop_agent

    handoff = HandoffTool(
        Agent(name="worker", tools=[], instructions="worker", begin_dialogs=[])
    )
    results = [
        r
        async for r in FunctionToolExecutor.execute(
            handoff,
            run_context,
            input="hi",
            image_urls=[str(secret)],
            image_urls_prepared=True,
        )
    ]
    assert len(results) == 1
    assert captured["image_urls"] == []


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_collects_event_image_when_args_is_none(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    event_image = temp_root / "media_image_event_only.png"
    event_image.write_bytes(b"event")

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file="file:///tmp/original.png")],
        owned_media_paths=[str(event_image)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        None,
    )

    assert image_urls == [_expected_handoff_data_url(event_image)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_keeps_deferred_adapter_download(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from PIL import Image as PILImage

    downloaded = tmp_path / "temp" / "line_photo.png"
    downloaded.parent.mkdir()
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(downloaded)
    image = Image(file="")

    async def _resolve_image_source():
        return str(downloaded)

    image.set_source_resolver(_resolve_image_source)
    event = await _run_preprocess_for_components(tmp_path, monkeypatch, [image])

    run_context = _build_run_context(event=event)
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(downloaded)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_keeps_deferred_file_uri_source(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from PIL import Image as PILImage

    downloaded = tmp_path / "deferred_photo.png"
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(downloaded)
    image = Image(file="")

    async def _resolve_image_source():
        return downloaded.as_uri()

    image.set_source_resolver(_resolve_image_source)
    event = await _run_preprocess_for_components(tmp_path, monkeypatch, [image])

    run_context = _build_run_context(event=event)
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(downloaded)]


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["path", "file_uri"])
async def test_collect_handoff_image_urls_keeps_existing_local_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
):
    from PIL import Image as PILImage

    downloaded = tmp_path / "local_photo.png"
    PILImage.new("RGB", (2, 2), (0, 255, 0)).save(downloaded)
    image = (
        Image.fromFileSystem(downloaded)
        if reference == "file_uri"
        else Image(file=str(downloaded), url=str(downloaded))
    )
    event = await _run_preprocess_for_components(
        tmp_path,
        monkeypatch,
        [image],
        temporary_file_paths=[str(downloaded)],
    )

    run_context = _build_run_context(event=event)
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert event._media.owns_path(downloaded)
    assert image_urls == [_expected_handoff_data_url(downloaded)]


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["path", "file_uri"])
async def test_collect_handoff_image_urls_drops_undeclared_existing_local_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
):
    from PIL import Image as PILImage

    existing = tmp_path / "host_photo.png"
    PILImage.new("RGB", (2, 2), (0, 255, 0)).save(existing)
    image = (
        Image.fromFileSystem(existing)
        if reference == "file_uri"
        else Image(file=str(existing), url=str(existing))
    )
    event = await _run_preprocess_for_components(tmp_path, monkeypatch, [image])

    run_context = _build_run_context(event=event)
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert not event._media.owns_path(existing)
    assert image_urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink", "parent_symlink"])
async def test_collect_handoff_image_urls_drops_linked_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    link_kind: str,
):
    from PIL import Image as PILImage

    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    target = target_dir / "target_photo.png"
    PILImage.new("RGB", (2, 2), (0, 0, 255)).save(target)
    if link_kind == "parent_symlink":
        link_dir = tmp_path / "link_dir"
        try:
            link_dir.symlink_to(target_dir, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Symbolic links are unavailable: {exc}")
        linked = link_dir / target.name
    else:
        linked = tmp_path / "linked_photo.png"
        if link_kind == "symlink":
            try:
                linked.symlink_to(target)
            except OSError as exc:
                pytest.skip(f"Symbolic links are unavailable: {exc}")
        else:
            linked.hardlink_to(target)
    image = Image(file=str(linked), url=str(linked))
    event = await _run_preprocess_for_components(tmp_path, monkeypatch, [image])

    run_context = _build_run_context(event=event)
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []
    assert not event._media.owns_path(target)
    assert not event._media.owns_path(linked)


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_hardlink_before_registration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from PIL import Image as PILImage

    event_image = tmp_path / "event_photo.png"
    PILImage.new("RGB", (2, 2), (0, 0, 255)).save(event_image)
    alias = tmp_path / "event_alias.png"
    alias.hardlink_to(event_image)
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(alias)

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(event_image))],
        owned_media_paths=[str(event_image)],
    )

    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []
    assert not run_context.context.event._media.owns_path(event_image)


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_hardlink_created_after_registration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from PIL import Image as PILImage

    event_image = tmp_path / "event_photo.png"
    PILImage.new("RGB", (2, 2), (0, 0, 255)).save(event_image)

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(event_image))],
        owned_media_paths=[str(event_image)],
    )
    alias = tmp_path / "event_alias.png"
    alias.hardlink_to(event_image)
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(alias)

    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_snapshots_bytes_before_provider_read(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    from io import BytesIO

    from PIL import Image as PILImage

    event_image = tmp_path / "event_photo.png"
    PILImage.new("RGB", (4, 4), (255, 0, 0)).save(event_image)
    original_bytes = event_image.read_bytes()
    replacement = tmp_path / "replacement.png"
    PILImage.new("RGB", (4, 4), (0, 0, 255)).save(replacement)

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(event_image))],
        owned_media_paths=[str(event_image)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )
    assert image_urls == [
        "data:image/png;base64," + base64.b64encode(original_bytes).decode("ascii")
    ]

    event_image.unlink()
    event_image.write_bytes(replacement.read_bytes())

    prepared = await prepare_provider_request(
        ProviderRequest(prompt="look", image_urls=image_urls)
    )
    assert prepared.image_urls
    prepared_bytes = base64.b64decode(prepared.image_urls[0].split(",", 1)[1])
    with PILImage.open(BytesIO(prepared_bytes)) as opened:
        red, _, blue = opened.convert("RGB").getpixel((0, 0))
    assert red > 200
    assert blue < 50


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_unauthorized_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    blocked_event = tmp_path / "host_event.webp"
    blocked_event.write_bytes(b"secret")

    async def _fake_convert_to_file_path(self):
        return str(blocked_event)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context([Image(file=str(blocked_event))])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_allows_webchat_attachment_event_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    attachment = tmp_path / "data" / "attachments" / "upload.png"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"upload")

    async def _fake_convert_to_file_path(self):
        return str(attachment)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(attachment))],
        owned_media_paths=[str(attachment)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(attachment)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_other_session_shared_temp_image(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    other_session_image = (
        temp_root / "webchat_FriendMessage_webchat_other_session" / "photo.png"
    )
    other_session_image.parent.mkdir(parents=True)
    other_session_image.write_bytes(b"other-session")

    async def _fake_convert_to_file_path(self):
        return str(other_session_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context([Image(file=str(other_session_image))])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_attachment_owned_by_other_event(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    attachment = tmp_path / "data" / "attachments" / "other-user.png"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"other-user")

    async def _fake_convert_to_file_path(self):
        return str(attachment)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context([Image(file=str(attachment))])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_keeps_extensionless_owned_attachment(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    attachment = tmp_path / "data" / "attachments" / "upload"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"upload")

    async def _fake_convert_to_file_path(self):
        return str(attachment)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(attachment))],
        owned_media_paths=[str(attachment)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(attachment)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_drops_owned_secret_file_and_keeps_images(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    secret = temp_root / "id_rsa"
    secret.write_bytes(b"secret")
    image = temp_root / "photo.png"
    image.write_bytes(b"image")
    converted_paths = iter([str(secret), str(image)])

    async def _fake_convert_to_file_path(self):
        return next(converted_paths)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file=str(secret)), Image(file=str(image))],
        owned_media_paths=[str(secret), str(image)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(image)]


@pytest.mark.asyncio
async def test_do_handoff_background_reports_prepared_image_urls(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_handoff(
        cls, tool, run_context, image_urls_prepared=False, **tool_args
    ):
        assert image_urls_prepared is True
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="ok")]
        )

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_handoff",
        classmethod(_fake_execute_handoff),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    run_context = _build_run_context()
    await FunctionToolExecutor._do_handoff_background(
        tool=_DummyTool(),
        run_context=run_context,
        task_id="task-id",
        input="hello",
        image_urls="https://example.com/raw.png",
    )

    assert captured["tool_args"]["image_urls"] == ["https://example.com/raw.png"]


@pytest.mark.asyncio
async def test_do_handoff_background_omits_inline_image_payloads_from_wake_args(
    monkeypatch: pytest.MonkeyPatch,
):
    captured_execute: dict = {}
    captured_wake: dict = {}
    inline_image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA"

    async def _fake_collect(cls, run_context, raw_image_urls):
        return [inline_image]

    async def _fake_execute_handoff(
        cls, tool, run_context, image_urls_prepared=False, **tool_args
    ):
        assert image_urls_prepared is True
        captured_execute.update(tool_args)
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="ok")]
        )

    async def _fake_wake(cls, run_context, **kwargs):
        captured_wake.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_collect_handoff_image_urls",
        classmethod(_fake_collect),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_handoff",
        classmethod(_fake_execute_handoff),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    await FunctionToolExecutor._do_handoff_background(
        tool=_DummyTool(),
        run_context=_build_run_context(),
        task_id="task-id",
        input="hello",
        image_urls="local.png",
    )

    assert captured_execute["image_urls"] == [inline_image]
    assert captured_wake["tool_args"]["image_urls"] == [
        "data URI mime='image/png' payload_len=28"
    ]


@pytest.mark.asyncio
async def test_execute_handoff_skips_renormalize_when_image_urls_prepared(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    def _boom(_items):
        raise RuntimeError("normalize should not be called")

    async def _fake_get_current_chat_provider_id(_umo):
        return "provider-id"

    async def _fake_tool_loop_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completion_text="ok")

    context = SimpleNamespace(
        get_current_chat_provider_id=_fake_get_current_chat_provider_id,
        tool_loop_agent=_fake_tool_loop_agent,
        get_config=lambda **_kwargs: {"provider_settings": {}},
    )
    event = _DummyEvent([])
    run_context = ContextWrapper(context=SimpleNamespace(event=event, context=context))
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.normalize_and_dedupe_strings",
        _boom,
    )

    results = []
    async for result in FunctionToolExecutor._execute_handoff(
        tool,
        run_context,
        image_urls_prepared=True,
        input="hello",
        image_urls=["https://example.com/raw.png"],
    ):
        results.append(result)

    assert len(results) == 1
    assert captured["image_urls"] == ["https://example.com/raw.png"]


@pytest.mark.asyncio
async def test_execute_handoff_normalizes_missing_completion_text_to_empty_string():
    async def _fake_get_current_chat_provider_id(_umo):
        return "provider-id"

    async def _fake_tool_loop_agent(**_kwargs):
        return SimpleNamespace(completion_text=None)

    context = SimpleNamespace(
        get_current_chat_provider_id=_fake_get_current_chat_provider_id,
        tool_loop_agent=_fake_tool_loop_agent,
        get_config=lambda **_kwargs: {"provider_settings": {}},
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=_DummyEvent([]), context=context)
    )
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )

    results = [
        result
        async for result in FunctionToolExecutor._execute_handoff(
            tool,
            run_context,
            image_urls_prepared=True,
            input="hello",
            image_urls=[],
        )
    ]

    assert results[0].content[0].text == ""


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_keeps_extensionless_existing_event_file(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    event_image = temp_root / "astrbot-handoff-image"
    event_image.write_bytes(b"event")

    async def _fake_convert_to_file_path(self):
        return str(event_image)

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    _patch_handoff_media_roots(monkeypatch, tmp_path, temp_root)

    run_context = _build_run_context(
        [Image(file="file:///tmp/original.png")],
        owned_media_paths=[str(event_image)],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == [_expected_handoff_data_url(event_image)]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_filters_extensionless_missing_event_file(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/tmp/astrbot-handoff-missing-image"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.get_astrbot_temp_path",
        lambda: "/tmp",
    )
    monkeypatch.setattr(
        "astrbot.core.utils.image_ref_utils.os.path.exists", lambda _: False
    )

    run_context = _build_run_context(
        [Image(file="file:///tmp/original.png")],
        owned_media_paths=["/tmp/astrbot-handoff-missing-image"],
    )
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_execute_handoff_passes_tool_call_timeout_to_tool_loop_agent(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_get_current_chat_provider_id(_umo):
        return "provider-id"

    async def _fake_tool_loop_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completion_text="ok")

    context = SimpleNamespace(
        get_current_chat_provider_id=_fake_get_current_chat_provider_id,
        tool_loop_agent=_fake_tool_loop_agent,
        get_config=lambda **_kwargs: {"provider_settings": {}},
    )
    event = _DummyEvent([])
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=120,
    )
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )

    results = []
    async for result in FunctionToolExecutor._execute_handoff(
        tool,
        run_context,
        image_urls_prepared=True,
        input="hello",
        image_urls=[],
    ):
        results.append(result)

    assert len(results) == 1
    assert captured["tool_call_timeout"] == 120


@pytest.mark.asyncio
async def test_background_wakeup_passes_history_and_provider_settings_to_main_agent(
    monkeypatch: pytest.MonkeyPatch,
):
    provider_settings = {
        "streaming_response": True,
    }
    history = [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]
    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history=json.dumps(history))

    async def _fake_build_main_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "plugin_set": ["allowed"],
            "provider_settings": provider_settings,
            "agent_runner": {
                "runner_type": "local",
                "config": {
                    "model": {
                        "fallback_provider_ids": ["fallback-provider"],
                        "request_max_retries": 3,
                    },
                    "misc": {
                        "max_steps": 30,
                        "tool_call_timeout": 120,
                    },
                },
            },
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
    )
    event = _DummyEvent([])
    subject = Subject.dashboard_account("account-1", "user")
    resource = Resource.session("default", "webchat:FriendMessage:webchat!user!session")
    event.subject = subject
    event.resource = resource
    event.auth_context = AuthContext(
        subject=subject,
        source="webchat",
        config_id="default",
        authenticated=True,
        origin_session_resource_id=resource.id,
        metadata={
            "dashboard_session_id": "sid-1",
            "webchat_step_up_tokens": {"tool.local_exec": "raw-proof"},
            "_webchat_step_up_consumed": {
                "tool.local_exec": {"credential_id": "credential-1", "expires_at": 1}
            },
        },
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=456,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok {{prompt}}",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    config = captured["config"]
    assert config.tool_call_timeout == 456
    assert config.streaming_response == provider_settings["streaming_response"]
    assert config.computer_use_runtime == "none"
    assert config.llm_safety_mode is True
    assert config.fallback_provider_ids == ["fallback-provider"]
    assert config.request_max_retries == 3
    assert config.provider_settings == provider_settings
    request = captured["req"]
    assert "old question" not in request.system_prompt
    assert "old answer" not in request.system_prompt
    assert request.contexts == history
    assert "ok {{prompt}}" in request.system_prompt
    assert "{{background_task_result}}" not in request.system_prompt
    assert (
        "Only messages sent through `send_message_to_user` are delivered to the user."
        in request.prompt
    )
    assert 'When finished, respond only with "Task complete".' in request.prompt
    assert (
        "After completing your task, summarize and output your actions and results."
        not in request.prompt
    )
    assert captured["event"].plugins_name == ["allowed"]
    cron_context = captured["event"].auth_context
    assert cron_context is not event.auth_context
    assert cron_context.request_id != event.auth_context.request_id
    assert cron_context.metadata == {"dashboard_session_id": "sid-1"}


@pytest.mark.asyncio
async def test_background_wakeup_honors_explicit_runtime_and_safety_mode(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "provider_settings": {"computer_use_runtime": "local"},
            "agent_runner": {"config": {"safety_mode": False}},
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
        preferences=None,
    )
    event = _DummyEvent([])
    event.subject = None
    event.resource = None
    event.auth_context = None
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=60,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    config = captured["config"]
    assert config.computer_use_runtime == "local"
    assert config.llm_safety_mode is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_error", "expected_notice"),
    [
        (False, "The tool returned no content."),
        (True, "error: The tool failed without returning any content."),
    ],
)
async def test_background_wakeup_reports_empty_tool_result(
    monkeypatch: pytest.MonkeyPatch,
    is_error: bool,
    expected_notice: str,
):
    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "provider_settings": {},
            "agent_runner": {"runner_type": "local", "config": {}},
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
        preferences=None,
    )
    event = _DummyEvent([])
    event.subject = None
    event.resource = None
    event.auth_context = None
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=60,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="\n",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
        is_error=is_error,
    )

    assert expected_notice in captured["req"].system_prompt


@pytest.mark.asyncio
async def test_background_wakeup_inherits_targetless_delivery_isolation(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "provider_settings": {},
            "agent_runner": {"runner_type": "local", "config": {}},
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: FunctionTool(
                name="send_message_to_user",
                description="send",
                parameters={"type": "object", "properties": {}},
            )
        ),
        conversation_manager=SimpleNamespace(),
        preferences=None,
    )
    event = _DummyEvent([])
    event.targetless = True
    event.subject = None
    event.resource = None
    event.auth_context = None
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=60,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    assert captured["event"].targetless is True


@pytest.mark.asyncio
@pytest.mark.parametrize("early_return", [False, True])
async def test_background_wakeup_closes_synthetic_event_trace(
    monkeypatch: pytest.MonkeyPatch,
    early_return: bool,
):
    """The background wake run owns and finishes its synthetic event trace."""
    from astrbot.core.utils import trace as trace_module

    frames: list[dict] = []

    class _CaptureStore:
        def append(self, payload, **_kwargs):
            frames.append(json.loads(json.dumps(payload)))
            return True

    monkeypatch.setattr(trace_module, "_config", {"trace": {"enable": True}})
    monkeypatch.setattr(trace_module, "get_trace_store", lambda *_: _CaptureStore())
    monkeypatch.setattr(trace_module, "_get_log_broker", lambda: None)

    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        captured["event"] = kwargs["event"]
        if early_return:
            return None
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "provider_settings": {},
            "agent_runner": {"runner_type": "local", "config": {}},
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
        preferences=None,
    )
    event = _DummyEvent([])
    event.subject = None
    event.resource = None
    event.auth_context = None
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=60,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    trace = captured["event"].trace
    assert trace._finished is True
    assert trace._summary["state"] == "completed"
    assert frames[-1]["trace"]["state"] == "completed"
    assert not trace._pending


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("misc_config", "expected_max_step"),
    [
        pytest.param({"max_steps": 50}, 50, id="configured"),
        pytest.param({}, 128, id="missing_falls_back_to_default"),
        pytest.param({"max_steps": True}, 128, id="boolean_falls_back_to_default"),
        pytest.param({"max_steps": "50"}, 50, id="numeric_string_coerced"),
        pytest.param({"max_steps": 0}, 1, id="zero_clamped_to_min"),
    ],
)
async def test_background_wakeup_applies_max_agent_step(
    monkeypatch: pytest.MonkeyPatch,
    misc_config: dict,
    expected_max_step: int,
):
    class _StepCapturingRunner:
        def __init__(self):
            self.captured_max_step = None

        async def step_until_done(self, max_step):
            self.captured_max_step = max_step
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(role="assistant", completion_text="done")

    runner = _StepCapturingRunner()

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**_kwargs):
        return SimpleNamespace(agent_runner=runner)

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        active_event_registry=ActiveEventRegistry(),
        get_config=lambda **_kwargs: {
            "provider_settings": {},
            "agent_runner": {
                "runner_type": "local",
                "config": {
                    "misc": dict(misc_config),
                },
            },
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
    )
    event = _DummyEvent([])
    subject = Subject.dashboard_account("account-1", "user")
    resource = Resource.session("default", "webchat:FriendMessage:webchat!user!session")
    event.subject = subject
    event.resource = resource
    event.auth_context = AuthContext(
        subject=subject,
        source="webchat",
        config_id="default",
        authenticated=True,
        origin_session_resource_id=resource.id,
        metadata={"dashboard_session_id": "sid-1"},
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=120,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    assert runner.captured_max_step == expected_max_step


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
async def test_background_wakeup_warns_when_result_is_not_sent_to_user(
    monkeypatch: pytest.MonkeyPatch,
    delivered: bool,
):
    """The user only sees the result if the main agent sends it to them."""
    from astrbot.core.astr_agent_runtime.tools.message_tools import (
        SendMessageToUserTool,
    )

    send_tool = SendMessageToUserTool()
    send_message = AsyncMock(
        return_value=PlatformSendResult(
            platform_id="test",
            success=True,
            target="session-1",
            message_count=1,
        )
    )
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {},
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
        send_message=send_message,
        active_event_registry=ActiveEventRegistry(),
    )

    class _Runner:
        def __init__(self, event):
            self.event = event

        async def step_until_done(self, _max_step):
            if delivered:
                await send_tool.call(
                    ContextWrapper(
                        context=SimpleNamespace(event=self.event, context=context)
                    ),
                    messages=[{"type": "plain", "text": "the report is ready"}],
                )
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(role="assistant", completion_text="done")

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        return SimpleNamespace(agent_runner=_Runner(kwargs["event"]))

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.request._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.builder.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.persist_agent_history",
        AsyncMock(),
    )
    logger = MagicMock()
    monkeypatch.setattr("astrbot.core.astr_agent_runtime.tool_executor.logger", logger)
    run_context = ContextWrapper(
        context=SimpleNamespace(event=_DummyEvent([]), context=context),
        tool_call_timeout=120,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    assert send_message.await_count == int(delivered)
    warned = any(
        "long_tool" in call.args[0] and "task_id=task-id" in call.args[0]
        for call in logger.warning.call_args_list
    )
    assert warned is not delivered


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_filters_extensionless_file_outside_temp_root(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/var/tmp/astrbot-handoff-image"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.tool_executor.get_astrbot_temp_path",
        lambda: "/tmp",
    )
    monkeypatch.setattr(
        "astrbot.core.utils.image_ref_utils.os.path.exists", lambda _: True
    )

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_do_handoff_background_redacts_failure_text(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_handoff(
        cls, tool, run_context, image_urls_prepared=False, **tool_args
    ):
        raise RuntimeError(
            "handoff failed https://user:pass@internal.example.test/path?token=secret"
        )
        yield

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_handoff",
        classmethod(_fake_execute_handoff),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    await FunctionToolExecutor._do_handoff_background(
        tool=_DummyTool(),
        run_context=_build_run_context(),
        task_id="task-id",
        input="hello",
    )

    result_text = captured["result_text"]
    assert "internal.example.test" not in result_text
    assert "user:pass" not in result_text
    assert "token=secret" not in result_text


@pytest.mark.asyncio
async def test_execute_background_redacts_failure_text(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_local(
        cls, tool, run_context, tool_call_timeout=3600, **tool_args
    ):
        raise RuntimeError(
            "background failed https://user:pass@internal.example.test/path?token=secret"
        )
        yield

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_local",
        classmethod(_fake_execute_local),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        is_background_task=True,
    )
    await FunctionToolExecutor._execute_background(
        tool=tool,
        run_context=_build_run_context(),
        task_id="task-id",
    )

    result_text = captured["result_text"]
    assert "internal.example.test" not in result_text
    assert "user:pass" not in result_text
    assert "token=secret" not in result_text


@pytest.mark.asyncio
async def test_background_tool_denied_by_authorization_is_not_scheduled(
    monkeypatch: pytest.MonkeyPatch,
):
    started = asyncio.Event()

    async def fake_execute_background(cls, tool, run_context, task_id, **tool_args):
        started.set()

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_background",
        classmethod(fake_execute_background),
    )
    handler = AsyncMock(return_value="done")
    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        is_background_task=True,
        required_actions=("session.read",),
    )
    run_context = _build_run_context()
    run_context.context.context.authorization = SimpleNamespace(
        authorize=AsyncMock(return_value=SimpleNamespace(allowed=False))
    )

    results = [
        result async for result in FunctionToolExecutor.execute(tool, run_context)
    ]

    assert "Permission denied" in results[0].content[0].text
    assert not run_context.context.context.active_event_registry._background_tasks
    assert not started.is_set()
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_tool_copies_run_context_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}
    finished = asyncio.Event()

    async def fake_execute_background(cls, tool, run_context, task_id, **tool_args):
        captured["run_context"] = run_context
        finished.set()

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_background",
        classmethod(fake_execute_background),
    )
    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        handler=AsyncMock(return_value="done"),
        is_background_task=True,
        required_actions=("session.read",),
    )
    run_context = _build_run_context()
    run_context.context.context.background_tasks = set()

    async for _ in FunctionToolExecutor.execute(tool, run_context):
        pass

    await asyncio.wait_for(finished.wait(), timeout=1)
    assert captured["run_context"] is not run_context


@pytest.mark.asyncio
async def test_execute_background_accumulates_all_tool_result_fragments(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_local(
        cls, tool, run_context, tool_call_timeout=3600, **tool_args
    ):
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="first")]
        )
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="second")]
        )

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_local",
        classmethod(_fake_execute_local),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        is_background_task=True,
    )
    await FunctionToolExecutor._execute_background(
        tool=tool,
        run_context=_build_run_context(),
        task_id="task-id",
    )

    assert "first" in captured["result_text"]
    assert "second" in captured["result_text"]


@pytest.mark.asyncio
async def test_execute_background_forwards_empty_error_result(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_local(
        cls, tool, run_context, tool_call_timeout=3600, **tool_args
    ):
        yield mcp.types.CallToolResult(content=[], is_error=True)

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_local",
        classmethod(_fake_execute_local),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    tool = FunctionTool(
        name="background-tool",
        description="run in the background",
        parameters={"type": "object", "properties": {}},
        is_background_task=True,
    )
    await FunctionToolExecutor._execute_background(
        tool=tool,
        run_context=_build_run_context(),
        task_id="task-id",
    )

    assert captured["result_text"] == ""
    assert captured["is_error"] is True
