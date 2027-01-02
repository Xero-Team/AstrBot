import json
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from astrbot.api.event.filter import option
from astrbot.builtin_stars.builtin_commands.commands import help as help_cmd_module
from astrbot.builtin_stars.builtin_commands.commands.admin import AdminCommands
from astrbot.builtin_stars.builtin_commands.commands.bot import (
    BotCommands,
    _flag_enabled,
)
from astrbot.builtin_stars.builtin_commands.commands.chat import ChatCommands
from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
from astrbot.builtin_stars.builtin_commands.commands.plugin import PluginCommands
from astrbot.builtin_stars.builtin_commands.commands.prompt import PromptCommands
from astrbot.builtin_stars.builtin_commands.commands.provider import ProviderCommands
from astrbot.builtin_stars.builtin_commands.commands.tts import TtsCommands
from astrbot.builtin_stars.builtin_commands.commands.user import (
    UserCommands,
    sender_key_from_token,
)
from astrbot.builtin_stars.builtin_commands.commands.work import WorkCommands
from astrbot.builtin_stars.builtin_commands.main import Main
from astrbot.core.auth.admission import (
    sender_admission_key_from_event,
    session_admission_key_from_event,
)
from astrbot.core.command import (
    CommandEngine,
    CommandError,
    CommandErrorCode,
    CommandResolutionKind,
    build_command_catalog,
)
from astrbot.core.command.schema import compile_command_schema
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderType
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import ActionPermissionFilter
from astrbot.core.star.register.star_handler import collect_plugin_module_declarations
from astrbot.core.star.star import StarMetadata
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    materialize_handler_declarations,
)
from tests.unit.builtin_command_fakes import FakeI18n
from tests.unit.test_waking_check_stage import make_real_event


class DummyEvent:
    def __init__(
        self,
        *,
        message_str: str,
        unified_msg_origin: str = "napcat:FriendMessage:42",
        platform_name: str = "napcat",
        platform_id: str = "napcat",
        role: str = "admin",
        group_id: str | None = None,
        sender_id: str = "42",
        supported_actions: tuple[str, ...] = (),
    ) -> None:
        self.message_str = message_str
        self.unified_msg_origin = unified_msg_origin
        self._platform_name = platform_name
        self._platform_id = platform_id
        self.role = role
        self._group_id = group_id
        self._sender_id = sender_id
        self.result = None
        self.extras: dict[str, object] = {}
        self.temporary_files: list[str] = []
        self.call_llm = False
        self.stopped = False
        self.sent: list[object] = []
        self._supported_actions = supported_actions

    def get_extra(self, key: str | None = None, default=None):
        if key is None:
            return self.extras
        return self.extras.get(key, default)

    def set_result(self, result) -> None:
        self.result = result

    async def send(self, result) -> None:
        self.sent.append(result)
        self.result = result

    def get_platform_name(self) -> str:
        return self._platform_name

    def get_platform_id(self) -> str:
        return self._platform_id

    def get_group_id(self) -> str | None:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return "bot"

    def get_session_id(self) -> str:
        return self.unified_msg_origin.rsplit(":", 1)[-1]

    def get_message_type(self) -> MessageType:
        if self._group_id:
            return MessageType.GROUP_MESSAGE
        return MessageType.FRIEND_MESSAGE

    def set_extra(self, key: str, value: object) -> None:
        self.extras[key] = value

    def track_temporary_local_file(self, path: str, *, own_media: bool = True) -> None:
        del own_media
        self.temporary_files.append(path)

    def should_call_llm(self, call_llm: bool) -> None:
        self.call_llm = call_llm

    def supports_platform_action(self, action_name: str) -> bool:
        return action_name in self._supported_actions

    def clear_result(self) -> None:
        self.result = None

    def stop_event(self) -> None:
        self.stopped = True
        if self.result is not None and hasattr(self.result, "stop_event"):
            self.result.stop_event()

    def is_stopped(self) -> bool:
        if self.stopped:
            return True
        checker = getattr(self.result, "is_stopped", None)
        return bool(callable(checker) and checker())


def _plain_text(result) -> str:
    return result.chain[0].text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("work", ""),
        ("work status", "status"),
        ("work STATUS", "STATUS"),
        ("work refactor this module", "refactor this module"),
        ("work status refactor", "status refactor"),
        ('work "inspect the file"', "inspect the file"),
    ],
)
def test_work_command_binds_the_complete_task(text, expected):
    from astrbot.builtin_stars.builtin_commands import main as builtin_commands_main

    declarations = collect_plugin_module_declarations(builtin_commands_main)
    handlers = materialize_handler_declarations(list(declarations.handlers))
    engine = CommandEngine(build_command_catalog(handlers))
    result = engine.resolve(text)
    assert result.resolution.command_path == ("work",)
    assert dict(engine.bind(result.resolution.entries[0], result).values) == {
        "task": expected
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"btw": "yes"},
        {"btw": {"enabled": False, "work_loop": {"enabled": True}}},
        {"btw": {"enabled": True, "work_loop": {"enabled": False}}},
    ],
)
async def test_work_submit_requires_both_loop_switches(config):
    command = WorkCommands(
        SimpleNamespace(config=SimpleNamespace(get=lambda **_: config), i18n=FakeI18n())
    )
    event = DummyEvent(message_str="work inspect the file")
    await command.handle(event, "inspect the file")
    assert _plain_text(event.result) == "The BTW work loop is not enabled."
    assert event.is_stopped()
    assert event.get_extra("btw_force_work") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["", "status", " STATUS "])
async def test_work_empty_and_status_remainders_query_status(task):
    command = WorkCommands(
        SimpleNamespace(
            i18n=FakeI18n(),
            config=SimpleNamespace(get=lambda **_: {"btw": {"enabled": True}}),
        )
    )
    event = DummyEvent(message_str="work " + task)
    await command.handle(event, task)
    assert _plain_text(event.result) == "No BTW work task has run in this session."
    assert event.is_stopped()
    assert event.get_extra("btw_force_work") is None


@pytest.mark.asyncio
async def test_work_submission_continues_through_process_into_work_loop():
    from astrbot.core.agent.conversation_loop import ConversationLoop
    from astrbot.core.pipeline.process_stage.stage import ProcessStage

    profile = {
        "provider_settings": {"enable": True},
        "btw": {"enabled": True, "work_loop": {"enabled": True}},
    }
    command = WorkCommands(
        SimpleNamespace(
            config=SimpleNamespace(get=lambda **_: profile), i18n=FakeI18n()
        )
    )

    class Agent:
        async def initialize(self, ctx):
            pass

        async def process(self, event):
            received.append((event.message_str, event.get_extra("btw_loop")))
            yield

    class Handler:
        async def process(self, event):
            await command.handle(event, "status inspect the file")
            yield

    received = []
    agent = Agent()
    loop = ConversationLoop(agent)
    await loop.initialize(SimpleNamespace(astrbot_config=profile))
    stage = ProcessStage()
    stage.ctx = SimpleNamespace(astrbot_config=profile)
    stage.agent_sub_stage = agent
    stage.conversation_loop = loop
    stage.star_request_sub_stage = Handler()
    event = DummyEvent(message_str="work status inspect the file")
    event._has_send_oper = False
    event.get_result = lambda: event.result
    event.set_extra("activated_handlers", [object()])

    _ = [part async for part in stage.process(event)]

    assert received == [("status inspect the file", "work")]
    assert event.get_extra("should_run_command") is False
    assert event.get_extra("btw_force_work") is True
    assert not event.is_stopped()
    assert event.result is None
    await loop.close()


def test_all_builtin_extension_commands_use_native_command_schemas():
    expected_handlers = {
        "admin_list",
        "admin_grant",
        "admin_revoke",
        "conversation_compact",
        "conversation_create",
        "conversation_create_for",
        "conversation_delete",
        "conversation_history",
        "conversation_list",
        "conversation_rename",
        "conversation_reset",
        "conversation_snapshot",
        "conversation_stats",
        "conversation_switch",
        "help",
        "bot_status",
        "bot_enable",
        "bot_disable",
        "bot_leave",
        "llm_disable",
        "llm_enable",
        "llm_status",
        "model_list",
        "model_set",
        "session_name",
        "session_info",
        "session_watch",
        "session_unwatch",
        "session_watches",
        "session_connect",
        "session_disconnect",
        "session_pair",
        "session_unpair",
        "session_links",
        "session_unlink",
        "session_filter",
        "session_health",
        "session_block",
        "session_unblock",
        "send_to_session",
        "tts_disable",
        "tts_enable",
        "tts_status",
        "user_block",
        "user_unblock",
        "user_llm_on",
        "user_llm_off",
        "prompt_list",
        "prompt_set",
        "prompt_status",
        "prompt_unset",
        "prompt_show",
        "plugin_install",
        "plugin_show",
        "plugin_list",
        "plugin_disable",
        "plugin_enable",
        "provider_list",
        "provider_set_llm",
        "provider_set_stt",
        "provider_set_tts",
        "task_stop",
        "work",
        "variable_set",
        "variable_unset",
        "flow_enable",
        "flow_disable",
        "flow_unset",
        "flow_status",
    }
    assert expected_handlers <= vars(Main).keys()

    required_params = {
        "admin_revoke": ("user_id",),
        "conversation_create_for": ("session_id",),
        "model_set": ("model_or_index",),
        "admin_grant": ("user_id",),
        "prompt_set": ("prompt_id",),
        "prompt_show": ("prompt_id",),
        "plugin_install": ("repository_url",),
        "plugin_show": ("plugin_name",),
        "plugin_disable": ("plugin_name",),
        "plugin_enable": ("plugin_name",),
        "provider_set_llm": ("index",),
        "provider_set_stt": ("index",),
        "provider_set_tts": ("index",),
        "conversation_rename": ("title",),
        "variable_set": ("key", "value"),
        "conversation_switch": ("index",),
        "variable_unset": ("key",),
    }
    for handler_name, names in required_params.items():
        params = compile_command_schema(getattr(Main, handler_name)).params
        assert tuple(param.name for param in params) == names
    assert all(param.is_required for param in params)


@pytest.mark.asyncio
async def test_admin_list_reports_authorization_bindings():
    bindings = [
        SimpleNamespace(
            subject_id="im:napcat:bot:42",
            role="session_admin",
            scope_type="session",
        )
    ]
    authz = SimpleNamespace(list_bindings=AsyncMock(return_value=bindings))
    context = SimpleNamespace(authz=authz, i18n=FakeI18n())
    command = AdminCommands(context)

    event = DummyEvent(message_str="admin list")
    await command.list_admins(event)
    assert _plain_text(event.result) == (
        "Authorization bindings:\n- im:napcat:bot:42: session_admin (session)"
    )
    assert event.result.is_stopped()
    authz.list_bindings.assert_awaited_once_with(event)

    authz.list_bindings.reset_mock(return_value=True)
    authz.list_bindings.return_value = []
    empty_event = DummyEvent(message_str="admin list")
    await command.list_admins(empty_event)
    assert _plain_text(empty_event.result) == "Authorization bindings:\n- none"


@pytest.mark.asyncio
async def test_admin_grant_and_revoke_delegate_to_authorization_capability():
    authz = SimpleNamespace(
        grant_session_admin=AsyncMock(),
        revoke_session_admin=AsyncMock(return_value=True),
    )
    context = SimpleNamespace(authz=authz, i18n=FakeI18n())
    command = AdminCommands(context)

    grant_event = DummyEvent(message_str="admin grant 42")
    revoke_event = DummyEvent(message_str="admin revoke 42")
    await command.grant(grant_event, "42")
    await command.revoke(revoke_event, "42")

    authz.grant_session_admin.assert_awaited_once_with(grant_event, "42")
    authz.revoke_session_admin.assert_awaited_once_with(revoke_event, "42")
    assert _plain_text(grant_event.result) == "Session administrator granted."
    assert _plain_text(revoke_event.result) == "Session administrator revoked."


@pytest.mark.asyncio
async def test_admin_commands_report_authorization_denial():
    authz = SimpleNamespace(
        grant_session_admin=AsyncMock(side_effect=PermissionError),
        revoke_session_admin=AsyncMock(side_effect=PermissionError),
    )
    context = SimpleNamespace(authz=authz, i18n=FakeI18n())
    command = AdminCommands(context)

    grant_event = DummyEvent(message_str="admin grant 42")
    await command.grant(grant_event, "42")

    assert _plain_text(grant_event.result) == "Authorization denied."

    revoke_event = DummyEvent(message_str="admin revoke 42")
    await command.revoke(revoke_event, "42")

    assert _plain_text(revoke_event.result) == "Authorization denied."


@pytest.mark.asyncio
async def test_help_command_defaults_to_plain_text(monkeypatch):
    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            },
            {
                "reserved": True,
                "enabled": True,
                "type": "command_group",
                "parent_signature": None,
                "effective_command": "plugin",
                "description": "Plugin management",
            },
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "model",
                "description": "View or switch the current model",
            },
            {
                "reserved": True,
                "enabled": True,
                "type": "group",
                "parent_signature": None,
                "effective_command": "variable",
                "description": "Manage session variables",
                "sub_commands": [
                    {
                        "reserved": True,
                        "enabled": True,
                        "effective_command": "variable set",
                        "description": "Set a session variable",
                    }
                ],
            },
        ]

    async def fake_dashboard_version():
        return "test-ui"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
        )
    )
    event = DummyEvent(message_str="help")
    await command.help(event)

    text = _plain_text(event.result)
    assert "AstrBot v" in text
    assert "/prompt - View or switch prompt" in text
    assert "/plugin - Plugin management" in text
    assert "/model - View or switch the current model" in text
    assert "/variable - Manage session variables" in text
    assert "  /variable set - Set a session variable" in text
    assert "/help --image" in text
    assert event.result.use_t2i_ is False
    assert event.result.is_stopped()
    assert event.call_llm is False


@pytest.mark.asyncio
async def test_help_command_supports_image_mode(monkeypatch):
    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    render_calls: list[dict[str, object]] = []

    async def fake_render_t2i(
        text: str,
        *,
        template_name: str | None = None,
    ) -> str:
        render_calls.append(
            {
                "text": text,
                "template_name": template_name,
            }
        )
        return "D:/Documents/Github/AstrBot/data/temp/help-card.png"

    async def fake_register_file(path: str) -> str:
        assert path == "D:/Documents/Github/AstrBot/data/temp/help-card.png"
        return "token-123"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(
                get=lambda umo=None: {"callback_api_base": "http://127.0.0.1:6185"},
            ),
            rendering=SimpleNamespace(text_to_image=fake_render_t2i),
            files=SimpleNamespace(publish=fake_register_file),
        )
    )
    event = DummyEvent(message_str="help --image")
    await command.help(event, image=True)

    assert len(render_calls) == 1
    assert render_calls[0]["template_name"] == "astrbot_help"
    markup = str(render_calls[0]["text"])
    assert "help-grid" in markup
    assert "AstrBot v9.9.9" in markup
    assert "WebUI test-ui" in markup

    assert event.result.chain[0].file == (
        "http://127.0.0.1:6185/api/v1/files/tokens/token-123"
    )
    assert event.result.chain[0].path == ""
    assert event.result.use_t2i_ is False
    assert event.temporary_files == [
        "D:/Documents/Github/AstrBot/data/temp/help-card.png"
    ]
    assert event.call_llm is False
    assert event.result.is_stopped()


@pytest.mark.asyncio
async def test_help_command_sends_local_image_when_callback_url_is_unavailable(
    monkeypatch,
    tmp_path,
):
    image_path = tmp_path / "help-card.png"

    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    async def fake_render_t2i(
        text: str,
        *,
        template_name: str | None = None,
    ) -> str:
        _ = text, template_name
        return str(image_path)

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(get=lambda umo=None: {}),
            rendering=SimpleNamespace(text_to_image=fake_render_t2i),
            files=SimpleNamespace(publish=AsyncMock()),
        )
    )
    event = DummyEvent(message_str="help --image")
    await command.help(event, image=True)

    assert event.result.chain[0].file == image_path.resolve().as_uri()
    assert event.result.chain[0].path == str(image_path.resolve())
    assert event.result.use_t2i_ is False
    assert event.temporary_files == [str(image_path)]


@pytest.mark.asyncio
async def test_help_command_sends_local_image_when_file_token_registration_fails(
    monkeypatch,
    tmp_path,
):
    image_path = tmp_path / "help-card.png"

    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    async def fake_render_t2i(
        text: str,
        *,
        template_name: str | None = None,
    ) -> str:
        _ = text, template_name
        return str(image_path)

    async def fake_register_file(path: str) -> str:
        assert path == str(image_path)
        raise RuntimeError("file service unavailable")

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(
                get=lambda umo=None: {"callback_api_base": "http://127.0.0.1:6185"},
            ),
            rendering=SimpleNamespace(text_to_image=fake_render_t2i),
            files=SimpleNamespace(publish=fake_register_file),
        )
    )
    event = DummyEvent(message_str="help --image")
    await command.help(event, image=True)

    assert event.result.chain[0].file == image_path.resolve().as_uri()
    assert event.result.chain[0].path == str(image_path.resolve())
    assert event.temporary_files == [str(image_path)]


@pytest.mark.asyncio
async def test_help_command_uses_file_token_for_local_image_when_callback_is_available(
    monkeypatch,
):
    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    async def fake_render_t2i(
        text: str,
        *,
        template_name: str | None = None,
    ) -> str:
        _ = text, template_name
        return "D:/Documents/Github/AstrBot/data/temp/help-card.png"

    async def fake_register_file(path: str) -> str:
        assert path == "D:/Documents/Github/AstrBot/data/temp/help-card.png"
        return "token-123"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(
                get=lambda umo=None: {"callback_api_base": "http://127.0.0.1:6185"},
            ),
            rendering=SimpleNamespace(text_to_image=fake_render_t2i),
            files=SimpleNamespace(publish=fake_register_file),
        )
    )
    event = DummyEvent(message_str="help --image")
    await command.help(event, image=True)

    assert event.result.chain[0].file == (
        "http://127.0.0.1:6185/api/v1/files/tokens/token-123"
    )
    assert event.temporary_files == [
        "D:/Documents/Github/AstrBot/data/temp/help-card.png"
    ]


class _FakeContentStream:
    def __init__(
        self,
        chunks: list[bytes] | None = None,
        raw: bytes = b"",
        stream_error: Exception | None = None,
    ) -> None:
        self.chunks = chunks
        self.raw = raw
        self.stream_error = stream_error
        self.iterated_chunks: list[bytes] = []

    async def iter_chunked(self, chunk_size: int):
        if self.stream_error:
            raise self.stream_error
        if self.chunks is not None:
            for chunk in self.chunks:
                self.iterated_chunks.append(chunk)
                yield chunk
            return
        for i in range(0, len(self.raw), chunk_size):
            chunk = self.raw[i : i + chunk_size]
            self.iterated_chunks.append(chunk)
            yield chunk


class _FakeNoticeResponse:
    def __init__(
        self,
        data: object = None,
        raw_body: bytes | None = None,
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
        status: int = 200,
        error: Exception | None = None,
        stream_error: Exception | None = None,
    ) -> None:
        self.data = data
        self.headers = headers or {}
        self.status = status
        self.error = error
        if raw_body is not None:
            raw = raw_body
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                raw = bytes(data)
            elif isinstance(data, str):
                raw = data.encode("utf-8")
            else:
                raw = json.dumps(data).encode("utf-8")
        else:
            raw = b""
        self.content = _FakeContentStream(
            chunks=chunks, raw=raw, stream_error=stream_error
        )

    def raise_for_status(self) -> None:
        if self.error:
            raise self.error
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
            )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args) -> None:
        pass


class _FakeNoticeSession:
    def __init__(
        self,
        response: _FakeNoticeResponse | None = None,
        get_error: Exception | None = None,
    ) -> None:
        self.response = response or _FakeNoticeResponse()
        self.get_error = get_error

    def get(self, url: str, **kwargs) -> _FakeNoticeResponse:
        if self.get_error:
            raise self.get_error
        return self.response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args) -> None:
        pass


def _patch_notice_session(
    monkeypatch,
    *,
    response: _FakeNoticeResponse | None = None,
    get_error: Exception | None = None,
) -> _FakeNoticeSession:
    session = _FakeNoticeSession(response=response, get_error=get_error)
    monkeypatch.setattr(
        help_cmd_module.aiohttp,
        "ClientSession",
        lambda **kwargs: session,
    )
    return session


@pytest.mark.asyncio
async def test_help_notice_query_valid_string_and_truncation(monkeypatch):
    command = HelpCommand(MagicMock())

    # Valid string under 2000 chars is returned as-is
    _patch_notice_session(
        monkeypatch,
        response=_FakeNoticeResponse(data={"notice": "AstrBot is running smoothly."}),
    )
    assert await command._query_astrbot_notice() == "AstrBot is running smoothly."

    # Excessive string is truncated at 2000 chars
    long_notice = "A" * 3000
    _patch_notice_session(
        monkeypatch,
        response=_FakeNoticeResponse(data={"notice": long_notice}),
    )
    truncated = await command._query_astrbot_notice()
    assert len(truncated) == 2000
    assert truncated == "A" * 2000


@pytest.mark.parametrize(
    ("response_kwargs", "get_error"),
    [
        # Missing or empty notice values
        ({"data": {"notice": ""}}, None),
        ({"data": {}}, None),
        ({"data": {"other_field": "val"}}, None),
        # Non-string types in notice field
        ({"data": {"notice": {"nested": "dict"}}}, None),
        ({"data": {"notice": ["item1", "item2"]}}, None),
        ({"data": {"notice": 12345}}, None),
        ({"data": {"notice": 3.14}}, None),
        ({"data": {"notice": True}}, None),
        ({"data": {"notice": False}}, None),
        ({"data": {"notice": None}}, None),
        # Non-dict payload structures
        ({"data": [{"notice": "array_root"}]}, None),
        ({"data": "string_root"}, None),
        ({"data": 123}, None),
        ({"data": None}, None),
        # Malformed non-JSON payloads
        ({"raw_body": b"<html>502 Bad Gateway</html>"}, None),
        ({"raw_body": b"not valid json {"}, None),
        # Stream read failure
        (
            {
                "stream_error": aiohttp.ClientPayloadError(
                    "Premature end of chunked stream"
                )
            },
            None,
        ),
        # HTTP error status codes (404, 500)
        ({"data": {"notice": "error"}, "status": 404}, None),
        ({"data": {"notice": "error"}, "status": 500}, None),
        # JSON decode / content type errors
        (
            {
                "error": aiohttp.ContentTypeError(
                    request_info=MagicMock(), history=(), message="Not JSON"
                )
            },
            None,
        ),
        # Network errors and timeouts
        (None, aiohttp.ClientConnectionError("Connection refused")),
        (None, TimeoutError("timed out")),
    ],
)
@pytest.mark.asyncio
async def test_help_notice_query_invalid_or_error_scenarios(
    monkeypatch, response_kwargs, get_error
):
    command = HelpCommand(MagicMock())
    response = _FakeNoticeResponse(**response_kwargs) if response_kwargs else None
    _patch_notice_session(monkeypatch, response=response, get_error=get_error)
    assert await command._query_astrbot_notice() == ""


@pytest.mark.asyncio
async def test_help_notice_query_body_size_limits(monkeypatch):
    command = HelpCommand(MagicMock())

    # 1. Body exactly at the size limit of 64 KiB (65,536 bytes)
    prefix = b'{"notice": "ok", "pad": "'
    suffix = b'"}'
    target_len = 64 * 1024  # 65,536
    pad_len = target_len - len(prefix) - len(suffix)
    exact_body = prefix + (b"a" * pad_len) + suffix
    assert len(exact_body) == target_len

    response_at_limit = _FakeNoticeResponse(raw_body=exact_body)
    _patch_notice_session(monkeypatch, response=response_at_limit)
    assert await command._query_astrbot_notice() == "ok"
    assert sum(len(c) for c in response_at_limit.content.iterated_chunks) == target_len

    # 2. Body exceeding the size limit by 1 byte (65,537 bytes)
    oversized_body = exact_body + b"!"
    response_over_by_one = _FakeNoticeResponse(raw_body=oversized_body)
    _patch_notice_session(monkeypatch, response=response_over_by_one)
    assert await command._query_astrbot_notice() == ""

    # 3. Streamed chunks exceeding size limit: proves reading stops immediately without buffering the rest
    chunk1 = b"x" * (40 * 1024)
    chunk2 = b"x" * (30 * 1024)
    chunk3 = b"x" * (50 * 1024)
    streaming_response = _FakeNoticeResponse(chunks=[chunk1, chunk2, chunk3])
    _patch_notice_session(monkeypatch, response=streaming_response)

    assert await command._query_astrbot_notice() == ""
    # Only the first two chunks were read before immediately aborting; chunk3 was never consumed
    assert len(streaming_response.content.iterated_chunks) == 2
    assert chunk3 not in streaming_response.content.iterated_chunks

    # 4. Content-Length header exceeding limit: rejects immediately without reading any chunks
    header_response = _FakeNoticeResponse(
        headers={"Content-Length": str(70 * 1024)},
        chunks=[b"x" * 1000],
    )
    _patch_notice_session(monkeypatch, response=header_response)
    assert await command._query_astrbot_notice() == ""
    assert len(header_response.content.iterated_chunks) == 0

    # 5. Content-Length header is smaller than limit (or missing) but actual stream exceeds limit
    mismatched_response = _FakeNoticeResponse(
        headers={"Content-Length": "100"},
        chunks=[chunk1, chunk2, chunk3],
    )
    _patch_notice_session(monkeypatch, response=mismatched_response)
    assert await command._query_astrbot_notice() == ""
    assert len(mismatched_response.content.iterated_chunks) == 2


@pytest.mark.asyncio
async def test_help_command_displays_notice_in_plain_text(monkeypatch):
    _patch_notice_session(
        monkeypatch,
        response=_FakeNoticeResponse(data={"notice": "Important update available."}),
    )

    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
        )
    )
    event = DummyEvent(message_str="help")
    await command.help(event, image=False)
    text = _plain_text(event.result)
    assert "Important update available." in text


@pytest.mark.asyncio
async def test_help_command_displays_notice_in_image_mode(monkeypatch):
    _patch_notice_session(
        monkeypatch,
        response=_FakeNoticeResponse(data={"notice": "Image notice announcement."}),
    )
    render_calls: list[dict[str, object]] = []

    async def fake_render(text: str, *, template_name: str | None = None) -> str:
        render_calls.append({"text": text, "template_name": template_name})
        return "https://example.com/rendered-help.png"

    async def fake_list_commands():
        return []

    async def fake_dashboard_version():
        return "test-ui"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(get=lambda umo=None: {}),
            rendering=SimpleNamespace(text_to_image=fake_render),
            files=SimpleNamespace(publish=AsyncMock()),
        )
    )
    event = DummyEvent(message_str="help --image")
    await command.help(event, image=True)

    assert len(render_calls) == 1
    assert "notice-box" in render_calls[0]["text"]
    assert "Image notice announcement." in render_calls[0]["text"]


@pytest.mark.asyncio
async def test_help_command_malformed_remote_notice_does_not_crash(monkeypatch):
    _patch_notice_session(
        monkeypatch,
        response=_FakeNoticeResponse(data={"notice": {"nested": "value"}}),
    )

    async def fake_list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "effective_command": "prompt",
                "description": "View or switch prompt",
            }
        ]

    async def fake_dashboard_version():
        return "test-ui"

    async def fake_render(text: str, *, template_name: str | None = None) -> str:
        return "https://example.com/help.png"

    command = HelpCommand(
        SimpleNamespace(
            runtime_info=SimpleNamespace(
                commands=fake_list_commands,
                version="9.9.9",
                dashboard_version=fake_dashboard_version,
            ),
            i18n=FakeI18n(),
            config=SimpleNamespace(get=lambda umo=None: {}),
            rendering=SimpleNamespace(text_to_image=fake_render),
            files=SimpleNamespace(publish=AsyncMock()),
        )
    )

    text_event = DummyEvent(message_str="help")
    await command.help(text_event, image=False)
    text = _plain_text(text_event.result)
    assert "AstrBot v" in text
    assert "/prompt - View or switch prompt" in text

    image_event = DummyEvent(message_str="help --image")
    await command.help(image_event, image=True)
    assert image_event.result.chain[0].file == "https://example.com/help.png"


@pytest.mark.asyncio
async def test_plugin_show_lists_command_signatures_and_aliases():
    catalogs = RuntimeCatalogs()
    plugin = StarMetadata(
        name="demo",
        author="Tester",
        version="1.2.3",
        module_path="plugin.demo",
        activated=True,
    )
    catalogs.plugins.publish(plugin)

    async def greet(
        self,
        event,
        name: str,
        force: Annotated[bool, option("--force", "-f")] = False,
    ) -> None: ...

    greet.__module__ = "plugin.demo"
    greet_handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name="plugin.demo_greet",
        handler_name="greet",
        handler_module_path="plugin.demo",
        handler=greet,
        event_filters=[],
        desc="Greet someone",
    )
    greet_filter = CommandFilter("greet", alias={"hello"})
    greet_filter.init_handler_md(greet_handler)
    greet_handler.event_filters.append(greet_filter)
    catalogs.handlers.append(greet_handler)

    async def tools(self, event) -> None: ...

    tools.__module__ = "plugin.demo"
    tools_handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name="plugin.demo_tools",
        handler_name="tools",
        handler_module_path="plugin.demo",
        handler=tools,
        event_filters=[],
        desc="Tool commands",
    )
    tools_handler.event_filters.append(CommandGroupFilter("tools", alias={"t"}))
    catalogs.handlers.append(tools_handler)

    from astrbot.core.star.plugin_context import RuntimeInfoCapability

    context = SimpleNamespace(
        runtime_info=RuntimeInfoCapability(
            catalogs,
            MagicMock(),
            demo_mode=False,
        ),
        i18n=FakeI18n(),
    )
    command = PluginCommands(context)
    event = DummyEvent(message_str="plugin show demo")

    await command.show(event, "demo")

    text = _plain_text(event.result)
    assert "/greet (name(str),force[--force/-f](bool)=False) [aliases: hello]" in text
    assert "/tools [aliases: t]" in text
    assert "Greet someone" in text
    assert "Tool commands" in text


@pytest.mark.asyncio
async def test_chat_commands_report_and_set_session_service_status():
    calls: list[tuple[str, dict[str, bool]]] = []
    settings = {"llm_enabled": True}
    session_key = session_admission_key_from_event(
        DummyEvent(message_str="chat status")
    )

    async def session_get(
        umo: str, key: str, default: dict[str, bool]
    ) -> dict[str, bool]:
        assert umo == session_key
        assert key == "session_service_config"
        assert default == {}
        return dict(settings)

    async def session_put(umo: str, key: str, value: dict[str, bool]) -> None:
        assert umo == session_key
        assert key == "session_service_config"
        calls.append((umo, dict(value)))
        settings.update(value)

    command = ChatCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                session_get=session_get,
                session_put=session_put,
            ),
            i18n=FakeI18n(),
        )
    )
    status_event = DummyEvent(message_str="chat status")
    await command.status(status_event)
    assert "enabled" in _plain_text(status_event.result)

    disable_event = DummyEvent(message_str="chat disable")
    await command.set_enabled(disable_event, False)
    enable_event = DummyEvent(message_str="chat enable")
    await command.set_enabled(enable_event, True)

    assert session_key == "session:napcat:private:42"
    assert calls == [
        (session_key, {"llm_enabled": False}),
        (session_key, {"llm_enabled": True}),
    ]
    assert "disabled" in _plain_text(disable_event.result)
    assert "enabled" in _plain_text(enable_event.result)


@pytest.mark.asyncio
async def test_user_commands_write_sender_overlays():
    stored: dict[tuple[str, str], dict] = {}

    async def sender_get(sender_id: str, key: str, default: dict) -> dict:
        assert key == "session_service_config"
        return dict(stored.get((sender_id, key), default))

    async def sender_put(sender_id: str, key: str, value: dict) -> None:
        assert key == "session_service_config"
        stored[(sender_id, key)] = dict(value)

    command = UserCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                sender_get=sender_get,
                sender_put=sender_put,
            ),
            i18n=FakeI18n(),
        )
    )
    event = DummyEvent(message_str="user block 99")
    await command.set_blocked(event, "99", True)
    minted = "im:napcat:bot:99"
    assert stored[(minted, "session_service_config")] == {"blocked": True}
    assert minted in _plain_text(event.result)

    full_id = "im:napcat:bot:other"
    llm_event = DummyEvent(message_str="user llm on")
    await command.set_llm_enabled(llm_event, full_id, True)
    assert stored[(full_id, "session_service_config")] == {"llm_enabled": True}

    await command.set_blocked(DummyEvent(message_str="user unblock"), full_id, False)
    assert stored[(full_id, "session_service_config")] == {
        "blocked": False,
        "llm_enabled": True,
    }
    await command.set_llm_enabled(
        DummyEvent(message_str="user llm off"), full_id, False
    )
    assert stored[(full_id, "session_service_config")] == {
        "blocked": False,
        "llm_enabled": False,
    }

    stored[(full_id, "session_service_config")] = {
        "blocked": False,
        "llm_enabled": False,
        "session_enabled": False,
        "tts_enabled": False,
        "prompt_id": "p1",
    }
    await command.set_blocked(DummyEvent(message_str="user block"), full_id, True)
    assert stored[(full_id, "session_service_config")] == {
        "blocked": True,
        "llm_enabled": False,
    }

    empty_event = DummyEvent(message_str="user block")
    await command.set_blocked(empty_event, "  ", True)
    assert "Usage:" in _plain_text(empty_event.result)
    assert ("", "session_service_config") not in stored

    invalid_event = DummyEvent(message_str="user block")
    await command.set_blocked(invalid_event, "im:foo", True)
    assert "Usage:" in _plain_text(invalid_event.result)
    assert ("im:foo", "session_service_config") not in stored


def test_sender_key_from_token_mints_raw_ids_like_admission():
    event = DummyEvent(message_str="user block", platform_id="", platform_name="napcat")
    assert sender_key_from_token(event, " 99 ") == "im:napcat:bot:99"
    assert sender_key_from_token(event, "im:napcat:bot:other") == "im:napcat:bot:other"
    assert sender_key_from_token(event, "IM:napcat:bot:other") == "im:napcat:bot:other"
    assert sender_key_from_token(event, "im:other:bot:99") is None
    assert sender_key_from_token(event, "im:napcat:other:99") is None
    assert sender_key_from_token(event, "im:foo") is None
    assert sender_key_from_token(event, "im:napcat:bot:") is None
    assert sender_key_from_token(event, "  ") is None
    empty = DummyEvent(message_str="user block", platform_id="", platform_name="")
    assert sender_key_from_token(empty, "99") == "im:unknown:bot:99"
    real = make_real_event(message_type=MessageType.GROUP_MESSAGE)
    minted = sender_admission_key_from_event(real)
    assert sender_key_from_token(real, real.get_sender_id()) == minted
    assert sender_key_from_token(real, minted) == minted


@pytest.mark.asyncio
async def test_chat_commands_disable_unique_session_group_on_canonical_key():
    calls: list[str] = []

    async def session_get(umo: str, key: str, default: dict) -> dict:
        return {}

    async def session_put(umo: str, key: str, value: dict) -> None:
        calls.append(umo)

    command = ChatCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                session_get=session_get,
                session_put=session_put,
            ),
            i18n=FakeI18n(),
        )
    )
    event = DummyEvent(
        message_str="chat disable",
        unified_msg_origin="napcat:GroupMessage:user-1_room-a",
        group_id="room-a",
        sender_id="user-1",
    )
    await command.set_enabled(event, False)

    assert calls == ["session:napcat:group:room-a"]


@pytest.mark.asyncio
async def test_tts_commands_report_and_set_session_service_status():
    calls: list[tuple[str, dict[str, bool]]] = []
    settings = {"tts_enabled": True}

    async def session_get(
        umo: str, key: str, default: dict[str, bool]
    ) -> dict[str, bool]:
        assert umo == "napcat:FriendMessage:42"
        assert key == "session_service_config"
        assert default == {}
        return dict(settings)

    async def session_put(umo: str, key: str, value: dict[str, bool]) -> None:
        assert umo == "napcat:FriendMessage:42"
        assert key == "session_service_config"
        calls.append((umo, dict(value)))
        settings.update(value)

    command = TtsCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                session_get=session_get,
                session_put=session_put,
            ),
            i18n=FakeI18n(),
        )
    )
    status_event = DummyEvent(message_str="tts status")
    await command.status(status_event)
    assert "enabled" in _plain_text(status_event.result)

    disable_event = DummyEvent(message_str="tts disable")
    await command.set_enabled(disable_event, False)
    enable_event = DummyEvent(message_str="tts enable")
    await command.set_enabled(enable_event, True)

    assert calls == [
        ("napcat:FriendMessage:42", {"tts_enabled": False}),
        ("napcat:FriendMessage:42", {"tts_enabled": True}),
    ]
    assert "disabled" in _plain_text(disable_event.result)
    assert "enabled" in _plain_text(enable_event.result)


def test_bot_flag_enabled_defaults_missing_and_invalid_values():
    im_umo = "napcat:FriendMessage:42"
    webchat_umo = "webchat:FriendMessage:webchat!u!c"
    assert _flag_enabled({}, "session_enabled", scope_id=im_umo) is False
    assert (
        _flag_enabled({"session_enabled": False}, "session_enabled", scope_id=im_umo)
        is False
    )
    assert (
        _flag_enabled({"session_enabled": "no"}, "session_enabled", scope_id=im_umo)
        is False
    )
    assert _flag_enabled({}, "session_enabled", scope_id=webchat_umo) is True
    assert (
        _flag_enabled(
            {"session_enabled": "no"}, "session_enabled", scope_id=webchat_umo
        )
        is True
    )


@pytest.mark.asyncio
async def test_bot_commands_report_and_set_session_enabled():
    settings = {"llm_enabled": False, "tts_enabled": True}

    async def session_get(umo: str, key: str, default: dict) -> dict:
        assert umo == "napcat:FriendMessage:42"
        assert key == "session_service_config"
        return dict(settings)

    async def session_put(umo: str, key: str, value: dict) -> None:
        assert umo == "napcat:FriendMessage:42"
        assert key == "session_service_config"
        settings.clear()
        settings.update(value)

    command = BotCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                session_get=session_get,
                session_put=session_put,
            ),
            i18n=FakeI18n(),
            runtime_info=SimpleNamespace(version="9.9.9"),
        )
    )
    status_event = DummyEvent(message_str="bot status")
    await command.status(status_event)
    status_text = _plain_text(status_event.result)
    assert "v9.9.9" in status_text
    assert "Session: disabled" in status_text
    assert "LLM: disabled" in status_text
    assert "TTS: enabled" in status_text
    assert "Fully blocked: no" in status_text

    disable_event = DummyEvent(message_str="bot disable")
    await command.set_enabled(disable_event, False)
    enable_event = DummyEvent(message_str="bot enable")
    await command.set_enabled(enable_event, True)

    assert settings["session_enabled"] is True
    assert "disabled" in _plain_text(disable_event.result)
    assert "enabled" in _plain_text(enable_event.result)


@pytest.mark.asyncio
async def test_bot_leave_requires_group_support_and_confirmation():
    invokes: list[tuple[object, str, dict]] = []

    async def invoke_for_event(event, action_name: str, **kwargs):
        invokes.append((event, action_name, kwargs))

    command = BotCommands(
        SimpleNamespace(
            i18n=FakeI18n(),
            platform_actions=SimpleNamespace(invoke_for_event=invoke_for_event),
        )
    )

    private_event = DummyEvent(message_str="bot leave --confirm")
    await command.leave(private_event, confirm=True)
    assert "group chats" in _plain_text(private_event.result)
    assert invokes == []

    unsupported = DummyEvent(message_str="bot leave --confirm", group_id="99")
    await command.leave(unsupported, confirm=True)
    assert "does not support" in _plain_text(unsupported.result)
    assert invokes == []

    unconfirmed = DummyEvent(
        message_str="bot leave",
        group_id="99",
        supported_actions=("leave_group",),
    )
    await command.leave(unconfirmed, confirm=False)
    assert "--confirm" in _plain_text(unconfirmed.result)
    assert invokes == []

    confirmed = DummyEvent(
        message_str="bot leave --confirm",
        group_id="99",
        supported_actions=("leave_group",),
    )
    await command.leave(confirmed, confirm=True)
    assert invokes == [(confirmed, "leave_group", {"group_id": "99"})]
    assert confirmed.stopped is True
    assert confirmed.result is None
    assert "Leaving" in confirmed.sent[0].chain[0].text


@pytest.mark.asyncio
async def test_bot_leave_reports_failure_without_leaving_result():
    async def invoke_for_event(event, action_name: str, **kwargs):
        raise RuntimeError("adapter down")

    command = BotCommands(
        SimpleNamespace(
            i18n=FakeI18n(),
            platform_actions=SimpleNamespace(invoke_for_event=invoke_for_event),
        )
    )
    event = DummyEvent(
        message_str="bot leave --confirm",
        group_id="99",
        supported_actions=("leave_group",),
    )
    await command.leave(event, confirm=True)
    assert len(event.sent) == 1
    assert "Failed to leave" in event.sent[0].chain[0].text
    assert event.stopped is True
    assert event.result is None


@pytest.mark.asyncio
async def test_prompt_command_switches_current_conversation_prompt():
    updates: list[tuple[str, str]] = []

    async def current_id(_umo: str) -> str:
        return "abcd-1234"

    async def get(_umo: str, _conversation_id: str, *, create_if_missing: bool):
        assert create_if_missing is True
        return SimpleNamespace(title="Current", prompt_id=None)

    async def update(umo: str, *, prompt_id: str, **kwargs) -> None:
        _ = kwargs
        updates.append((umo, prompt_id))

    async def resolve(**kwargs):
        _ = kwargs
        return ("default", {"name": "default"}, None, False)

    context = SimpleNamespace(
        conversations=SimpleNamespace(
            current_id=current_id,
            get=get,
            update=update,
        ),
        prompts=SimpleNamespace(
            resolve=resolve,
            get=lambda prompt_id: (
                {"name": prompt_id, "prompt": "prompt"}
                if prompt_id == "assistant"
                else None
            ),
        ),
        config=SimpleNamespace(get=lambda umo=None: {"provider_settings": {}}),
        i18n=FakeI18n(),
    )

    command = PromptCommands(context)
    event = DummyEvent(message_str="prompt set assistant")
    await command.set_prompt(event, "assistant")

    assert updates == [("napcat:FriendMessage:42", "assistant")]
    assert "Prompt updated" in _plain_text(event.result)


def test_prompt_operations_are_registered_as_native_subcommands():
    prompt_group = Main.prompt.parent_group
    subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in prompt_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }

    assert prompt_group.group_name == "prompt"
    assert set(subcommands) == {"list", "set", "show", "status", "unset"}
    assert subcommands["status"].alias == set()
    assert subcommands["set"].handler_params[0].is_greedy is True
    assert subcommands["set"].handler_params[0].is_required is True
    assert subcommands["show"].handler_params[0].is_required is True


def test_provider_operations_are_registered_as_native_subcommands():
    provider_group = Main.provider.parent_group
    root_subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in provider_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }
    set_group = next(
        filter_ref
        for filter_ref in provider_group.sub_command_filters
        if isinstance(filter_ref, CommandGroupFilter) and filter_ref.group_name == "set"
    )
    set_subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in set_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }

    assert provider_group.group_name == "provider"
    assert set(root_subcommands) == {"list"}
    assert set(set_subcommands) == {"llm", "stt", "tts"}
    for name in ("llm", "stt", "tts"):
        assert set_subcommands[name].handler_params[0].value_type is int
        assert set_subcommands[name].handler_params[0].is_required is True


def test_model_operations_are_registered_as_native_subcommands():
    model_group = Main.model.parent_group
    subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in model_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }

    assert model_group.group_name == "model"
    assert set(subcommands) == {"list", "set"}
    assert subcommands["set"].handler_params[0].is_greedy is True
    assert subcommands["set"].handler_params[0].is_required is True


def test_user_operations_are_registered_as_native_subcommands():
    user_group = Main.user.parent_group
    root_subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in user_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }
    llm_group = next(
        filter_ref
        for filter_ref in user_group.sub_command_filters
        if isinstance(filter_ref, CommandGroupFilter) and filter_ref.group_name == "llm"
    )
    llm_subcommands = {
        filter_ref.command_name: filter_ref
        for filter_ref in llm_group.sub_command_filters
        if isinstance(filter_ref, CommandFilter)
    }

    assert user_group.group_name == "user"
    assert set(root_subcommands) == {"block", "unblock"}
    assert set(llm_subcommands) == {"on", "off"}
    for name in ("block", "unblock"):
        assert root_subcommands[name].handler_params[0].is_required is False
    for name in ("on", "off"):
        assert llm_subcommands[name].handler_params[0].is_required is False


def test_builtin_command_names_follow_grouped_cli_conventions():
    def command_names(group: CommandGroupFilter) -> set[str]:
        return {
            filter_ref.command_name
            for filter_ref in group.sub_command_filters
            if isinstance(filter_ref, CommandFilter)
        }

    expected_groups = {
        "bot": {"disable", "enable", "leave", "status"},
        "session": {
            "block",
            "info",
            "name",
            "unblock",
            "watch",
            "unwatch",
            "watches",
            "connect",
            "disconnect",
            "pair",
            "unpair",
            "links",
            "unlink",
            "filter",
            "health",
        },
        "conversation": {
            "compact",
            "create",
            "create-for",
            "delete",
            "history",
            "list",
            "rename",
            "reset",
            "snapshot",
            "stats",
            "switch",
        },
        "task": {"stop"},
        "model": {"list", "set"},
        "variable": {"set", "unset"},
        "llm": {"disable", "enable", "status"},
        "tts": {"disable", "enable", "status"},
        "flow": {"disable", "enable", "status", "unset"},
        "admin": {"grant", "list", "revoke"},
        "prompt": {"list", "set", "show", "status", "unset"},
        "plugin": {"disable", "enable", "install", "list", "show"},
        "user": {"block", "unblock"},
    }
    for attribute, expected in expected_groups.items():
        group = getattr(Main, attribute).parent_group
        assert group.group_name == attribute
        assert command_names(group) == expected

    history_param = compile_command_schema(Main.conversation_history).params[0]
    list_param = compile_command_schema(Main.conversation_list).params[0]
    leave_param = compile_command_schema(Main.bot_leave).params[0]
    name_params = compile_command_schema(Main.session_name).params
    assert history_param.option.names == ("--page", "-p")
    assert list_param.option.names == ("--page", "-p")
    assert history_param.default == 1
    assert list_param.default == 1
    assert leave_param.option.names == ("--confirm", "-c")
    assert leave_param.default is False
    assert [param.name for param in name_params] == ["alias", "target", "clear"]
    assert name_params[1].option.names == ("--target", "-t")
    assert name_params[2].option.names == ("--clear", "-c")


def test_non_public_builtin_commands_declare_the_planned_actions():
    from astrbot.builtin_stars.builtin_commands import main as builtin_commands_main

    declarations = collect_plugin_module_declarations(builtin_commands_main)
    handlers = materialize_handler_declarations(list(declarations.handlers))
    actions = {
        handler.handler_name: next(
            (
                filter_ref.action
                for filter_ref in handler.event_filters
                if isinstance(filter_ref, ActionPermissionFilter)
            ),
            None,
        )
        for handler in handlers
    }

    assert {
        "session_info": "session.read",
        "session_watch": "session.watch",
        "session_unwatch": "session.read",
        "session_watches": "session.read",
        "session_connect": "session.watch",
        "session_disconnect": "session.read",
        "session_pair": "session.watch",
        "session_unpair": "session.read",
        "session_links": "session.read",
        "session_unlink": "session.read",
        "session_filter": "session.read",
        "session_health": "session.read",
        "session_block": "session.block",
        "session_unblock": "session.block",
        "send_to_session": "session.send",
        "tts_status": "session.manage",
        "tts_enable": "session.manage",
        "tts_disable": "session.manage",
        "bot_status": "session.read",
        "bot_enable": "session.manage",
        "bot_disable": "session.manage",
        "bot_leave": "session.manage",
        "user_block": "session.manage",
        "user_unblock": "session.manage",
        "user_llm_on": "session.manage",
        "user_llm_off": "session.manage",
        "task_stop": "session.manage",
        "work": "session.read",
        "conversation_compact": "session.manage",
        "conversation_create": "session.manage",
        "conversation_stats": "session.read",
        "conversation_history": "session.read",
        "conversation_snapshot": "session.read",
        "conversation_list": "session.read",
        "conversation_switch": "session.manage",
        "conversation_rename": "session.manage",
        "variable_set": "session.manage",
        "variable_unset": "session.manage",
        "plugin_list": "extension.read",
        "plugin_show": "extension.read",
        "conversation_create_for": "session.assign",
    }.items() <= actions.items()


def test_normalized_builtin_paths_resolve_and_legacy_subcommands_do_not():
    # Static declarations intentionally have no live handler metadata. Build the
    # catalog through the same materialization boundary as the plugin runtime.
    from astrbot.builtin_stars.builtin_commands import main as builtin_commands_main

    declarations = collect_plugin_module_declarations(builtin_commands_main)
    handlers = materialize_handler_declarations(list(declarations.handlers))
    engine = CommandEngine(build_command_catalog(handlers))

    plugin = engine.resolve("plugin list")
    provider = engine.resolve("provider set llm 2")
    conversations = engine.resolve("conversation list --page 3")

    assert plugin.resolution.command_path == ("plugin", "list")
    assert provider.resolution.command_path == ("provider", "set", "llm")
    assert conversations.resolution.command_path == ("conversation", "list")
    entry = conversations.resolution.entries[0]
    assert dict(engine.bind(entry, conversations).values) == {"page": 3}

    flow = engine.resolve("flow enable")
    assert flow.resolution.command_path == ("flow", "enable")

    tts = engine.resolve("tts enable")
    assert tts.resolution.command_path == ("tts", "enable")

    user_block = engine.resolve("user block 99")
    assert user_block.resolution.command_path == ("user", "block")
    user_block_entry = user_block.resolution.entries[0]
    assert dict(engine.bind(user_block_entry, user_block).values) == {"sender_id": "99"}

    user_llm = engine.resolve("user llm off im:napcat:bot:99")
    assert user_llm.resolution.command_path == ("user", "llm", "off")
    user_llm_entry = user_llm.resolution.entries[0]
    assert dict(engine.bind(user_llm_entry, user_llm).values) == {
        "sender_id": "im:napcat:bot:99"
    }

    missing = engine.resolve("user block")
    assert missing.resolution.command_path == ("user", "block")
    missing_entry = missing.resolution.entries[0]
    assert dict(engine.bind(missing_entry, missing).values) == {"sender_id": ""}

    extra = engine.resolve("user block 99 extra")
    extra_entry = extra.resolution.entries[0]
    with pytest.raises(CommandError) as exc:
        engine.bind(extra_entry, extra)
    assert exc.value.diagnostic.code is CommandErrorCode.TOO_MANY_ARGUMENTS

    assert declarations.function_tools == ()
    black = engine.resolve("black 99")
    assert black.resolution.kind is CommandResolutionKind.UNKNOWN_ROOT

    named = engine.resolve("session name --clear")
    assert named.resolution.command_path == ("session", "name")
    named_entry = named.resolution.entries[0]
    assert dict(engine.bind(named_entry, named).values)["clear"] is True

    targeted = engine.resolve("session name --target qq:GroupMessage:2000 Ops Room")
    targeted_entry = targeted.resolution.entries[0]
    assert dict(engine.bind(targeted_entry, targeted).values) == {
        "alias": "Ops Room",
        "target": "qq:GroupMessage:2000",
        "clear": False,
    }

    connected = engine.resolve("session connect target:GroupMessage:room")
    assert connected.resolution.command_path == ("session", "connect")
    connected_entry = connected.resolution.entries[0]
    assert dict(engine.bind(connected_entry, connected).values) == {
        "target": "target:GroupMessage:room"
    }

    linked_send = engine.resolve("send hello")
    assert linked_send.resolution.command_path == ("send",)
    send_entry = linked_send.resolution.entries[0]
    assert dict(engine.bind(send_entry, linked_send).values) == {"spec": "hello"}

    bot_leave = engine.resolve("bot leave --confirm")
    assert bot_leave.resolution.command_path == ("bot", "leave")
    bot_entry = bot_leave.resolution.entries[0]
    assert dict(engine.bind(bot_entry, bot_leave).values) == {"confirm": True}

    with pytest.raises(CommandError) as legacy:
        engine.resolve("plugin ls")
    assert legacy.value.diagnostic.code is CommandErrorCode.UNKNOWN_SUBCOMMAND

    with pytest.raises(CommandError) as flow_legacy:
        engine.resolve("flow on")
    assert flow_legacy.value.diagnostic.code is CommandErrorCode.UNKNOWN_SUBCOMMAND


class DummyProvider:
    def __init__(self) -> None:
        self.model = "model-a"

    def meta(self):
        return SimpleNamespace(
            id="demo",
            model=self.model,
            provider_type=ProviderType.CHAT_COMPLETION,
        )

    async def get_models(self) -> list[str]:
        return ["model-a", "model-b"]

    def get_model(self) -> str:
        return self.model

    def set_model(self, model: str) -> None:
        self.model = model


@pytest.mark.asyncio
async def test_provider_native_switch_methods_use_explicit_provider_types():
    provider = DummyProvider()
    calls = []

    async def set_provider(**kwargs):
        calls.append(kwargs)

    context = SimpleNamespace(
        models=SimpleNamespace(
            on_change=lambda hook: None,
            select=set_provider,
            chat=lambda: (provider,),
            text_to_speech=lambda: (provider,),
            speech_to_text=lambda: (provider,),
        ),
        i18n=FakeI18n(),
    )
    command = ProviderCommands(context)

    await command.set_llm_provider(DummyEvent(message_str="provider set llm 1"), 1)
    await command.set_tts_provider(DummyEvent(message_str="provider set tts 1"), 1)
    await command.set_stt_provider(DummyEvent(message_str="provider set stt 1"), 1)

    assert [call["provider_type"] for call in calls] == [
        ProviderType.CHAT_COMPLETION,
        ProviderType.TEXT_TO_SPEECH,
        ProviderType.SPEECH_TO_TEXT,
    ]
    assert all(call["provider_id"] == "demo" for call in calls)


@pytest.mark.asyncio
async def test_provider_model_commands_list_and_switch_by_index():
    provider = DummyProvider()

    async def set_provider(**kwargs):
        _ = kwargs
        return None

    context = SimpleNamespace(
        models=SimpleNamespace(
            on_change=lambda hook: None,
            select=set_provider,
            chat=lambda: (provider,),
            text_to_speech=lambda: (),
            speech_to_text=lambda: (),
            using_chat=lambda umo=None: provider,
            using_text_to_speech=lambda umo=None: None,
            using_speech_to_text=lambda umo=None: None,
        ),
        config=SimpleNamespace(get=lambda umo=None: {"provider_settings": {}}),
        i18n=FakeI18n(),
    )

    command = ProviderCommands(context)

    list_event = DummyEvent(message_str="model")
    await command.list_models(list_event)
    assert "Available models" in _plain_text(list_event.result)
    assert "model-b" in _plain_text(list_event.result)

    switch_event = DummyEvent(message_str="model 2")
    await command.set_model(switch_event, "2")
    assert provider.model == "model-b"
    assert "Switched model." in _plain_text(switch_event.result)


@pytest.mark.asyncio
async def test_bot_enable_clears_blocked_state_after_authorization():
    settings = {"session_blocked": True, "session_enabled": False}

    async def session_get(umo: str, key: str, default: dict) -> dict:
        return dict(settings)

    async def session_put(umo: str, key: str, value: dict) -> None:
        settings.clear()
        settings.update(value)

    async def authorize_target_session(event, *, action: str, umo: str):
        assert action == "session.block"
        return SimpleNamespace(allowed=True)

    command = BotCommands(
        SimpleNamespace(
            preferences=SimpleNamespace(
                session_get=session_get,
                session_put=session_put,
            ),
            authz=SimpleNamespace(
                authorize_target_session=authorize_target_session,
            ),
            i18n=FakeI18n(),
        )
    )
    event = DummyEvent(message_str="bot enable")

    await command.set_enabled(event, True)

    assert settings["session_enabled"] is True
    assert settings["session_blocked"] is False


def test_sender_key_from_token_normalizes_platform_components():
    from astrbot.api import Subject

    event = DummyEvent(
        message_str="user block",
        platform_id="my platform",
        platform_name="custom",
    )
    minted = Subject.im(
        platform_instance="my platform",
        bot_account_id="bot",
        sender_id="99",
    ).id
    assert sender_key_from_token(event, minted) == minted
    assert sender_key_from_token(event, "im:my platform:bot:99") == minted
    assert sender_key_from_token(event, "im:other:bot:99") is None
