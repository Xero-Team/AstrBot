"""Tests for astr_main_agent module."""

import asyncio
import base64
import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from astrbot.core import agent_media
from astrbot.core.agent.context.round_utils import split_into_rounds
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.message import (
    Message,
    TextPart,
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.request_preparation import (
    clone_provider_request,
    prepare_provider_request,
)
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.main_agent import builder as ma_builder
from astrbot.core.astr_agent_runtime.main_agent import computer_use as ma_computer_use
from astrbot.core.astr_agent_runtime.main_agent import config as ma_config
from astrbot.core.astr_agent_runtime.main_agent import (
    knowledge_base as ma_knowledge_base,
)
from astrbot.core.astr_agent_runtime.main_agent import persona as ma_persona
from astrbot.core.astr_agent_runtime.main_agent import plugins as ma_plugins
from astrbot.core.astr_agent_runtime.main_agent import providers as ma_providers
from astrbot.core.astr_agent_runtime.main_agent import request as ma_request
from astrbot.core.astr_agent_runtime.main_agent import web_search as ma_web_search
from astrbot.core.astr_agent_runtime.main_agent import workspace as ma_workspace
from astrbot.core.astr_agent_runtime.tools.computer_tools import (
    LOCAL_NETWORK_POLICY_NOTICE,
)
from astrbot.core.astr_main_agent_resources import (
    TOOL_CALL_PROMPT_SKILLS_LIKE_MODE,
)
from astrbot.core.auth.models import WEBCHAT_INSTANCE_TOOL_ACTIONS
from astrbot.core.conversation_mgr import DIALOGUE_LOOP_SCOPE, WORK_LOOP_SCOPE
from astrbot.core.conversation_models import Conversation
from astrbot.core.message.components import (
    Face,
    Image,
    Json,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider import Provider
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.skills.skill_manager import SkillInfo
from astrbot.core.star.star import StarMetadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "loop", "override", "expected"),
    [
        (True, None, "sandbox", "none"),
        (True, "conversation", "local", "none"),
        (True, "work", "inherit", "local"),
        (True, "work", "none", "none"),
        (True, "work", "sandbox", "none"),
        (True, "work", "local", "local"),
        (True, "work", {"invalid": True}, "none"),
        (False, "conversation", "sandbox", "local"),
    ],
)
async def test_btw_build_applies_runtime_before_request_preparation(
    monkeypatch,
    mock_event,
    mock_context,
    mock_provider,
    enabled,
    loop,
    override,
    expected,
):
    mock_event.set_extra("btw_loop", loop)
    mock_context.get_config.return_value = {
        "btw": {"enabled": enabled, "work_loop": {"computer_use_runtime": override}},
    }
    config = ma_config.MainAgentBuildConfig(
        tool_call_timeout=60,
        computer_use_runtime="local",
        provider_settings={
            "computer_use_runtime": "local",
            "image_compress_enabled": False,
        },
    )
    prepare = AsyncMock(return_value=False)
    monkeypatch.setattr(ma_request, "_prepare_request_for_agent", prepare)
    monkeypatch.setattr(agent_media, "prepare_event_attachments", AsyncMock())

    await ma_builder.build_main_agent(
        event=mock_event,
        plugin_context=mock_context,
        config=config,
        provider=mock_provider,
        req=ProviderRequest(prompt="test"),
    )

    effective = prepare.await_args.args[3]
    assert effective.computer_use_runtime == expected
    assert effective.provider_settings["computer_use_runtime"] == expected
    assert effective.allow_computer_tools is (expected != "none")
    assert effective.provider_settings["image_compress_enabled"] is False
    assert config.computer_use_runtime == "local"
    assert config.provider_settings["computer_use_runtime"] == "local"


def test_btw_catalog_rejects_reintroduced_computer_tools(mock_event, mock_context):
    from astrbot.core.tool_catalog import COMPUTER_TOOL_NAMES

    tools = [
        FunctionTool(name=name, description=name, parameters={})
        for name in sorted(COMPUTER_TOOL_NAMES | {"weather"})
    ]
    req = ProviderRequest(prompt="test", func_tool=ToolSet(tools))

    ma_web_search._assemble_request_tool_catalog(
        mock_event,
        req,
        mock_context,
        ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            computer_use_runtime="none",
            allow_computer_tools=False,
        ),
    )

    assert req.func_tool is not None
    assert "weather" in req.func_tool.names()
    assert not COMPUTER_TOOL_NAMES.intersection(req.func_tool.names())


@pytest.fixture
def mock_provider():
    """Create a mock provider."""
    provider = MagicMock(spec=Provider)
    provider.provider_config = {
        "id": "test-provider",
        "modalities": ["image", "tool_use"],
    }
    provider.get_model.return_value = "gpt-4"
    return provider


@pytest.fixture
def mock_context():
    """Create a mock Context."""
    ctx = MagicMock()
    ctx.get_config.return_value = {}
    ctx.conversation_manager = MagicMock()
    ctx.prompt_manager = MagicMock()
    ctx.prompt_manager.runtime_prompts = []
    ctx.prompt_manager.resolve_selected_prompt = AsyncMock(
        return_value=(None, None, None, False)
    )
    ctx.prompt_manager.get_runtime_prompt_by_id = MagicMock(return_value=None)
    tool_mgr = MagicMock()
    tool_mgr.get_builtin_tool.side_effect = lambda cls, **kwargs: cls(**kwargs)
    tool_mgr.get_full_tool_set.return_value = ToolSet()
    tool_mgr.iter_builtin_tools.return_value = []
    tool_mgr.get_tool.return_value = None
    ctx.get_llm_tool_manager.return_value = tool_mgr
    ctx.subagent_orchestrator = None
    ctx.catalogs = RuntimeCatalogs()
    ctx.skill_manager = None
    return ctx


@pytest.fixture
def mock_event():
    """Create a mock AstrMessageEvent."""
    platform_meta = PlatformMetadata(
        id="test_platform",
        name="test_platform",
        description="Test platform",
    )
    message_obj = MagicMock()
    message_obj.message = [Plain(text="Hello")]
    message_obj.sender = MagicMock(user_id="user123", nickname="TestUser")
    message_obj.group_id = None
    message_obj.group = None

    event = MagicMock(spec=AstrMessageEvent)
    event.message_str = "Hello"
    event.message_obj = message_obj
    event.platform_meta = platform_meta
    event.session_id = "session123"
    event.unified_msg_origin = "test_platform:private:session123"
    extras: dict = {}
    event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
    event.get_extra.side_effect = lambda key=None, default=None: (
        extras if key is None else extras.get(key, default)
    )
    event.get_platform_name.return_value = "test_platform"
    event.get_platform_id.return_value = "test_platform"
    event.get_group_id.return_value = None
    event.get_sender_name.return_value = "TestUser"
    event.trace = MagicMock()
    event.plugins_name = None
    return event


@pytest.fixture
def mock_conversation():
    """Create a mock conversation."""
    conv = MagicMock(spec=Conversation)
    conv.cid = "conv-id"
    conv.prompt_id = None
    conv.history = "[]"
    return conv


def test_provider_supports_modality_requires_explicit_list():
    provider = MagicMock(spec=Provider)

    provider.provider_config = {"modalities": ["text", "image"]}
    assert ma_providers._provider_supports_modality(provider, "image")

    provider.provider_config = {"modalities": ["text"]}
    assert not ma_providers._provider_supports_modality(provider, "image")

    provider.provider_config = {}
    assert not ma_providers._provider_supports_modality(provider, "image")

    provider.provider_config = {"modalities": []}
    assert not ma_providers._provider_supports_modality(provider, "image")

    provider.provider_config = {"modalities": "image"}
    assert not ma_providers._provider_supports_modality(provider, "image")


@pytest.mark.asyncio
async def test_prepare_event_attachments_is_idempotent(mock_event, mock_context):
    req = ProviderRequest()
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=120)
    append_direct = AsyncMock()
    append_quoted = AsyncMock()

    with (
        patch.object(agent_media, "_append_direct_attachments", append_direct),
        patch.object(agent_media, "_append_quoted_reply_components", append_quoted),
    ):
        await agent_media.prepare_event_attachments(
            mock_event, req, config, mock_context
        )
        await agent_media.prepare_event_attachments(
            mock_event, req, config, mock_context
        )

    append_direct.assert_awaited_once_with(mock_event, req, config)
    append_quoted.assert_not_awaited()
    assert req._attachments_prepared is True


@pytest.mark.asyncio
async def test_prepare_event_attachments_adds_qq_face_context(mock_event, mock_context):
    mock_event.message_obj.message = [Face(id=111)]
    req = ProviderRequest()
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=120)

    await agent_media.prepare_event_attachments(mock_event, req, config, mock_context)

    expected = "<Message Components>\n[QQ Face: 可怜 (id: 111)]\n</Message Components>"
    assert req.message_component_context == expected
    assert [part.text for part in req.extra_user_content_parts] == [expected]


_MIN_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQD"
    "J/pLvAAAAAElFTkSuQmCC"
)


@pytest.mark.asyncio
async def test_prepare_event_attachments_materializes_quoted_fallback_http(
    mock_event, mock_context, tmp_path, monkeypatch
):
    local_path = tmp_path / "quoted.png"
    local_path.write_bytes(_MIN_PNG)
    http_url = "https://multimedia.nt.qq.com.cn/download?fileid=example"
    mock_event.message_obj.message = [
        Plain(text="what is this"),
        Reply(id="200", chain=None, message_str=""),
    ]
    req = ProviderRequest(prompt="what is this")
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=120)
    monkeypatch.setattr(agent_media, "get_astrbot_temp_path", lambda: str(tmp_path))

    async def _fake_convert(self):
        del self
        return str(local_path)

    with (
        patch(
            "astrbot.core.agent_media.extract_quoted_message_images",
            AsyncMock(return_value=[http_url]),
        ),
        patch.object(Image, "convert_to_file_path", _fake_convert),
        patch(
            "astrbot.core.agent_media._compress_image_for_provider",
            AsyncMock(side_effect=AssertionError("chat path must not compress")),
        ),
    ):
        await agent_media.prepare_event_attachments(
            mock_event, req, config, mock_context
        )

    assert req.image_urls == [str(local_path)]
    extra = "\n".join(part.text for part in req.extra_user_content_parts)
    assert str(local_path) in extra
    assert http_url not in extra
    mock_event.track_temporary_local_file.assert_called_with(str(local_path))

    prepared = await prepare_provider_request(req)
    assert len(prepared.image_urls) == 1
    assert prepared.image_urls[0].startswith("data:image/")
    assert not any(
        "image omitted" in part.text for part in prepared.extra_user_content_parts
    )


@pytest.mark.asyncio
async def test_prepare_event_attachments_defers_jpeg_to_choke_point(
    mock_event, mock_context, tmp_path, monkeypatch
):
    from PIL import Image as PILImage

    import astrbot.core.utils.media_utils as media_utils

    image_path = tmp_path / "direct.png"
    PILImage.new("RGB", (8, 8), (1, 2, 3)).save(image_path)
    mock_event.message_obj.message = [Image(file=str(image_path))]
    req = ProviderRequest(prompt="look")
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=120)
    monkeypatch.setattr(
        media_utils, "get_astrbot_temp_path", lambda: str(tmp_path / "t")
    )
    real_prepare = media_utils.prepare_images_for_provider
    calls: list[str] = []

    async def _count_prepare(url_or_path, **kwargs):
        calls.append(url_or_path)
        return await real_prepare(url_or_path, **kwargs)

    with (
        patch.object(
            Image,
            "convert_to_file_path",
            AsyncMock(return_value=str(image_path)),
        ),
        patch(
            "astrbot.core.agent.request_preparation.prepare_images_for_provider",
            _count_prepare,
        ),
        patch(
            "astrbot.core.agent_media._compress_image_for_provider",
            AsyncMock(side_effect=AssertionError("chat path must not compress")),
        ),
    ):
        await agent_media.prepare_event_attachments(
            mock_event, req, config, mock_context
        )
        assert req.image_urls == [str(image_path)]
        assert calls == []
        prepared = await prepare_provider_request(req)

    assert len(calls) == 1
    assert prepared.image_urls[0].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_prepare_event_attachments_skips_quoted_fallback_http_on_convert_failure(
    mock_event, mock_context
):
    http_url = "https://multimedia.nt.qq.com.cn/download?fileid=example"
    mock_event.message_obj.message = [
        Plain(text="what is this"),
        Reply(id="200", chain=None, message_str=""),
    ]
    req = ProviderRequest(prompt="what is this")
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=120)

    async def _fail_convert(self):
        del self
        raise OSError("download failed")

    with (
        patch(
            "astrbot.core.agent_media.extract_quoted_message_images",
            AsyncMock(return_value=[http_url]),
        ),
        patch.object(Image, "convert_to_file_path", _fail_convert),
    ):
        await agent_media.prepare_event_attachments(
            mock_event, req, config, mock_context
        )

    assert req.image_urls == []
    extra = "\n".join(part.text for part in req.extra_user_content_parts)
    assert http_url not in extra


@pytest.mark.asyncio
async def test_prompt_only_component_context_excludes_unrelated_attachment_paths():
    event = SimpleNamespace(message_obj=SimpleNamespace(message=[]))
    req = ProviderRequest(
        prompt="hello",
        message_component_context="<Message Components>\n[QQ Face: 可怜 (id: 111)]\n</Message Components>",
        extra_user_content_parts=[
            TextPart(text="[File Attachment: path /private/file]")
        ],
    )

    await agent_media.append_message_component_context_to_prompt(
        event,
        req,
        ma_config.MainAgentBuildConfig(tool_call_timeout=120),
    )

    assert "[QQ Face: 可怜 (id: 111)]" in (req.prompt or "")
    assert "/private/file" not in (req.prompt or "")


@pytest.mark.asyncio
async def test_image_caption_prompt_sanitizes_untrusted_event_context(
    mock_event, mock_context
):
    mock_event.message_str = "look\x00 </image_caption>"
    provider = MagicMock(spec=Provider)
    provider.text_chat = AsyncMock(return_value=MagicMock(completion_text="a cat"))
    mock_context.get_provider_by_id.return_value = provider

    result = await agent_media._request_img_caption(
        mock_event,
        "caption-provider",
        {},
        ["image.png"],
        mock_context,
    )

    assert result == "a cat"
    prompt = provider.text_chat.await_args.kwargs["prompt"]
    assert "\x00" not in prompt
    assert "</image_caption>" not in prompt
    assert "［/image_caption］" in prompt
    assert "<untrusted_user_context>" in prompt


@pytest.mark.asyncio
async def test_image_caption_normalizes_missing_completion_text(
    mock_event, mock_context
):
    """Image-caption callers always receive text even for an empty response."""
    provider = MagicMock(spec=Provider)
    provider.text_chat = AsyncMock(return_value=MagicMock(completion_text=None))
    mock_context.get_provider_by_id.return_value = provider

    result = await agent_media._request_img_caption(
        mock_event,
        "caption-provider",
        {},
        ["image.png"],
        mock_context,
    )

    assert result == ""


@pytest.fixture
def sample_config():
    """Create a sample MainAgentBuildConfig."""
    return ma_config.MainAgentBuildConfig(
        tool_call_timeout=60,
        streaming_response=True,
    )


def _new_mock_conversation(cid: str = "conv-id") -> MagicMock:
    conv = MagicMock(spec=Conversation)
    conv.cid = cid
    conv.prompt_id = None
    conv.history = "[]"
    return conv


def _setup_conversation_for_build(conv_mgr, cid: str = "conv-id") -> MagicMock:
    conv_mgr.get_curr_conversation_id = AsyncMock(return_value=None)
    conv_mgr.new_conversation = AsyncMock(return_value=cid)
    conversation = _new_mock_conversation(cid=cid)
    conv_mgr.get_conversation = AsyncMock(return_value=conversation)
    return conversation


_FIXED_NOW = datetime.datetime(2026, 6, 8, 12, 34, tzinfo=datetime.UTC)
_DATETIME_REMINDER = (
    "<system_reminder>Current datetime: "
    "2026-06-08 12:34 (UTC), Weekday: Monday</system_reminder>"
)


class _FixedDateTime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        if tz:
            return _FIXED_NOW.astimezone(tz)
        return _FIXED_NOW


def _append_reminders_at_fixed_now(mock_event, req, cfg, timezone="UTC"):
    with patch(
        "astrbot.core.astr_agent_runtime.main_agent.request.datetime.datetime",
        _FixedDateTime,
    ):
        ma_request._append_system_reminders(mock_event, req, cfg, timezone)


def test_append_system_reminders_includes_weekday(mock_event):
    """Test datetime reminder includes weekday information."""
    req = ProviderRequest(prompt="Hello")
    _append_reminders_at_fixed_now(
        mock_event,
        req,
        {"datetime_system_prompt": True},
    )

    assert [part.text for part in req.extra_user_content_parts] == [_DATETIME_REMINDER]
    assert req.extra_user_content_parts[0].is_temp is True
    assert "Current datetime" not in (req.system_prompt or "")


def test_datetime_reminder_is_temp_without_affecting_identity(mock_event):
    """Test datetime reminder is transient without affecting identity info."""
    req = ProviderRequest(prompt="Hello")
    mock_event.message_obj.group_id = "group123"
    mock_event.message_obj.group = MagicMock(group_name="TestGroup")
    _append_reminders_at_fixed_now(
        mock_event,
        req,
        {
            "datetime_system_prompt": True,
            "identifier": True,
            "group_name_display": True,
        },
    )

    parts = req.extra_user_content_parts
    assert [part.text for part in parts] == [
        "<system_reminder>User ID: user123, Nickname: TestUser\n"
        "Group name: TestGroup</system_reminder>",
        _DATETIME_REMINDER,
    ]
    assert parts[0].is_temp is False
    assert parts[1].is_temp is True


def test_datetime_reminder_ignores_leftover_scope_key(mock_event):
    req = ProviderRequest(prompt="Hello")
    _append_reminders_at_fixed_now(
        mock_event,
        req,
        {
            "datetime_system_prompt": True,
            "datetime_system_prompt_scope": "persistent",
        },
    )

    assert [part.text for part in req.extra_user_content_parts] == [_DATETIME_REMINDER]
    assert req.extra_user_content_parts[0].is_temp is True


def test_datetime_reminder_omitted_when_disabled(mock_event):
    req = ProviderRequest(prompt="Hello")
    _append_reminders_at_fixed_now(
        mock_event,
        req,
        {"datetime_system_prompt": False, "identifier": True},
    )

    assert [part.text for part in req.extra_user_content_parts] == [
        "<system_reminder>User ID: user123, Nickname: TestUser</system_reminder>"
    ]
    assert req.extra_user_content_parts[0].is_temp is False


@pytest.mark.asyncio
async def test_datetime_reminder_not_persisted_in_history(mock_event):
    req = ProviderRequest(prompt="Hello")
    mock_event.message_obj.group_id = "group123"
    mock_event.message_obj.group = MagicMock(group_name="TestGroup")
    _append_reminders_at_fixed_now(
        mock_event,
        req,
        {
            "datetime_system_prompt": True,
            "identifier": True,
            "group_name_display": True,
        },
    )

    cloned = clone_provider_request(req)
    message = Message.model_validate(await cloned.assemble_context())
    assert isinstance(message.content, list)
    datetime_parts = [
        part for part in message.content if "Current datetime" in part.text
    ]
    assert [part.text for part in datetime_parts] == [_DATETIME_REMINDER]
    assert datetime_parts[0].is_temp is True

    dumped = dump_messages_with_checkpoints([message])

    assert dumped == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Hello"},
                {
                    "type": "text",
                    "text": (
                        "<system_reminder>User ID: user123, Nickname: TestUser\n"
                        "Group name: TestGroup</system_reminder>"
                    ),
                },
            ],
        }
    ]
    assert "Current datetime" not in str(dumped)


def test_local_mode_prompt_uses_windows_powershell_51():
    with (
        patch(
            "astrbot.core.astr_agent_runtime.main_agent.computer_use.platform.system",
            return_value="Windows",
        ),
        patch(
            "astrbot.core.astr_agent_runtime.main_agent.computer_use.resolve_windows_shell",
            return_value="powershell.exe",
        ),
    ):
        prompt = ma_computer_use._build_local_mode_prompt()

    assert "Windows PowerShell 5.1 (powershell.exe)" in prompt
    assert "PowerShell 7-only syntax" in prompt
    assert "cmd.exe" not in prompt


def test_local_mode_prompt_hints_pwsh_when_resolved():
    with (
        patch(
            "astrbot.core.astr_agent_runtime.main_agent.computer_use.platform.system",
            return_value="Windows",
        ),
        patch(
            "astrbot.core.astr_agent_runtime.main_agent.computer_use.resolve_windows_shell",
            return_value="C:/Program Files/PowerShell/7/pwsh.exe",
        ),
    ):
        prompt = ma_computer_use._build_local_mode_prompt()

    assert "PowerShell 7 (pwsh.exe)" in prompt
    assert "Windows PowerShell 5.1" not in prompt
    assert "Unix-like" not in prompt


def test_local_mode_prompt_ignores_windows_shell_on_non_windows():
    with patch(
        "astrbot.core.astr_agent_runtime.main_agent.computer_use.platform.system",
        return_value="Linux",
    ):
        prompt = ma_computer_use._build_local_mode_prompt()

    assert "Unix-like" in prompt
    assert "POSIX-compatible" in prompt
    assert "PowerShell" not in prompt


def test_local_mode_prompt_lists_shell_session_actions():
    with patch(
        "astrbot.core.astr_agent_runtime.main_agent.computer_use.platform.system",
        return_value="Linux",
    ):
        prompt = ma_computer_use._build_local_mode_prompt()

    assert "`astrbot_shell_session`" in prompt
    for action in ("list", "poll", "write", "write_line", "interrupt", "terminate"):
        assert f"`{action}`" in prompt
    assert "write raw text" not in prompt


class TestMainAgentBuildConfig:
    """Tests for MainAgentBuildConfig dataclass."""

    def test_config_initialization(self):
        """Test MainAgentBuildConfig initialization with defaults."""
        config = ma_config.MainAgentBuildConfig(tool_call_timeout=60)
        assert config.tool_call_timeout == 60
        assert config.tool_schema_mode == "full"
        assert config.streaming_response is True
        assert config.sanitize_context_by_modalities is False
        assert config.kb_agentic_mode is False
        assert config.llm_safety_mode is True
        assert config.computer_use_runtime == "none"

    def test_config_with_custom_values(self):
        """Test MainAgentBuildConfig with custom values."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=120,
            tool_schema_mode="skills-like",
            streaming_response=False,
            kb_agentic_mode=True,
            computer_use_runtime="local",
            add_cron_tools=False,
        )
        assert config.tool_call_timeout == 120
        assert config.tool_schema_mode == "skills-like"
        assert config.streaming_response is False
        assert config.kb_agentic_mode is True
        assert config.computer_use_runtime == "local"
        assert config.add_cron_tools is False


class TestSelectProvider:
    """Tests for _select_provider function."""

    def test_loop_override_takes_priority_without_changing_event(
        self, mock_event, mock_context, mock_provider
    ):
        mock_event.set_extra("selected_provider", "session-model")
        mock_context.get_provider_by_id.return_value = mock_provider

        assert (
            ma_providers._select_provider(mock_event, mock_context, "loop-model")
            is mock_provider
        )
        mock_context.get_provider_by_id.assert_called_once_with("loop-model")
        mock_context.get_using_provider.assert_not_called()
        assert mock_event.get_extra("selected_provider") == "session-model"

    @pytest.mark.parametrize("provider", [None, "not-a-chat-provider"])
    def test_unavailable_loop_override_falls_back_to_session_provider(
        self, mock_event, mock_context, mock_provider, provider
    ):
        """A configured loop model that is not loaded must not shadow the session."""
        mock_context.get_provider_by_id.return_value = provider
        mock_context.get_using_provider.return_value = mock_provider

        assert (
            ma_providers._select_provider(mock_event, mock_context, "loop-model")
            is mock_provider
        )
        mock_context.get_using_provider.assert_called_once_with(
            umo=mock_event.unified_msg_origin
        )
        assert mock_event.get_extra(ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY) is None

    @pytest.mark.parametrize("provider", [None, "not-a-chat-provider"])
    def test_unavailable_loop_override_keeps_the_request_selection(
        self, mock_event, mock_context, mock_provider, provider
    ):
        """Falling back must not drop the provider this request asked for."""
        mock_event.set_extra("selected_provider", "session-model")
        mock_context.get_provider_by_id.side_effect = lambda provider_id: (
            provider if provider_id == "loop-model" else mock_provider
        )

        assert (
            ma_providers._select_provider(mock_event, mock_context, "loop-model")
            is mock_provider
        )
        mock_context.get_using_provider.assert_not_called()

    @pytest.mark.parametrize("unusable", [None, "not-a-chat-provider"])
    def test_two_unusable_candidates_fail_once(
        self, mock_event, mock_context, unusable
    ):
        """Both candidates unusable: fail loudly, and try each exactly once."""
        mock_event.set_extra("selected_provider", "session-model")
        mock_context.get_provider_by_id.return_value = unusable

        assert (
            ma_providers._select_provider(mock_event, mock_context, "loop-model")
            is None
        )
        assert [
            call.args[0] for call in mock_context.get_provider_by_id.call_args_list
        ] == ["loop-model", "session-model"]
        assert mock_event.get_extra(ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY)
        mock_context.get_using_provider.assert_not_called()

    def test_select_provider_by_id(self, mock_event, mock_context, mock_provider):
        """Test selecting provider by ID from event extra."""
        mock_event.get_extra.side_effect = lambda k: (
            "test-provider" if k == "selected_provider" else None
        )
        mock_context.get_provider_by_id.return_value = mock_provider

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result == mock_provider
        mock_context.get_provider_by_id.assert_called_once_with("test-provider")

    def test_select_provider_not_found(self, mock_event, mock_context):
        """Test selecting provider when ID is not found."""
        mock_event.get_extra.side_effect = lambda k: (
            "non-existent" if k == "selected_provider" else None
        )
        mock_context.get_provider_by_id.return_value = None

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result is None
        mock_event.set_extra.assert_called_with(
            ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY,
            "LLM 请求失败：未找到指定的提供商 `non-existent`。请检查提供商配置或重新选择可用模型。",
        )

    def test_select_provider_invalid_type(self, mock_event, mock_context):
        """Test selecting provider when result is not a Provider instance."""
        mock_event.get_extra.side_effect = lambda k: (
            "invalid" if k == "selected_provider" else None
        )
        mock_context.get_provider_by_id.return_value = "not a provider"

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result is None
        mock_event.set_extra.assert_called_with(
            ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY,
            "LLM 请求失败：选择的提供商类型无效（str），已跳过本次请求。",
        )

    def test_select_provider_requires_chat_model_metadata(
        self,
        mock_event,
        mock_context,
    ):
        """A chat model must provide metadata used by Agent telemetry."""
        mock_event.get_extra.side_effect = lambda key: (
            "incomplete" if key == "selected_provider" else None
        )
        mock_context.get_provider_by_id.return_value = SimpleNamespace(
            provider_config={},
            get_model=lambda: "model",
            text_chat=lambda **_: None,
            text_chat_stream=lambda **_: None,
        )

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result is None
        extras = dict(call.args for call in mock_event.set_extra.call_args_list)
        assert extras["_llm_error_code"] == "invalidProviderType"
        assert "选择的提供商类型无效" in extras["_llm_error_message"]

    def test_select_provider_fallback(self, mock_event, mock_context, mock_provider):
        """Test provider selection fallback to using provider."""
        mock_event.get_extra.return_value = None
        mock_context.get_using_provider.return_value = mock_provider

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result == mock_provider
        mock_context.get_using_provider.assert_called_once_with(
            umo=mock_event.unified_msg_origin
        )

    def test_select_provider_fallback_error(self, mock_event, mock_context):
        """Test provider selection when fallback raises ValueError."""
        mock_event.get_extra.return_value = None
        mock_context.get_using_provider.side_effect = ValueError("Test error")

        result = ma_providers._select_provider(mock_event, mock_context)

        assert result is None
        mock_event.set_extra.assert_called_with(
            ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY,
            "LLM 请求失败：Test error",
        )


class TestGetSessionConv:
    """Tests for _get_session_conv function."""

    @pytest.mark.asyncio
    async def test_get_session_conv_existing(
        self, mock_event, mock_context, mock_conversation
    ):
        """Test getting existing conversation."""
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_curr_conversation_id = AsyncMock(return_value="existing-conv-id")
        conv_mgr.get_conversation = AsyncMock(return_value=mock_conversation)

        result = await ma_request._get_session_conv(mock_event, mock_context)

        assert result == mock_conversation
        conv_mgr.get_curr_conversation_id.assert_called_once_with(
            mock_event.unified_msg_origin, DIALOGUE_LOOP_SCOPE
        )
        conv_mgr.get_conversation.assert_called_once_with(
            mock_event.unified_msg_origin, "existing-conv-id"
        )

    @pytest.mark.asyncio
    async def test_get_session_conv_create_new(self, mock_event, mock_context):
        """Test creating new conversation when none exists."""
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_curr_conversation_id = AsyncMock(return_value=None)
        conv_mgr.new_conversation = AsyncMock(return_value="new-conv-id")
        mock_conversation = MagicMock(spec=Conversation)
        mock_conversation.cid = "new-conv-id"
        mock_conversation.prompt_id = None
        mock_conversation.history = "[]"
        conv_mgr.get_conversation = AsyncMock(return_value=mock_conversation)

        result = await ma_request._get_session_conv(mock_event, mock_context)

        assert result == mock_conversation
        conv_mgr.new_conversation.assert_called_once_with(
            mock_event.unified_msg_origin,
            mock_event.get_platform_id(),
            scope=DIALOGUE_LOOP_SCOPE,
        )

    @pytest.mark.asyncio
    async def test_get_session_conv_work_scope_owns_its_own_conversation(
        self, mock_event, mock_context, mock_conversation
    ):
        """A work run resolves the work loop's conversation, not the chat's."""
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_curr_conversation_id = AsyncMock(return_value="work-conv-id")
        conv_mgr.get_conversation = AsyncMock(return_value=mock_conversation)

        result = await ma_request._get_session_conv(
            mock_event, mock_context, WORK_LOOP_SCOPE
        )

        assert result == mock_conversation
        conv_mgr.get_curr_conversation_id.assert_called_once_with(
            mock_event.unified_msg_origin, WORK_LOOP_SCOPE
        )
        conv_mgr.get_conversation.assert_called_once_with(
            mock_event.unified_msg_origin, "work-conv-id"
        )

    @pytest.mark.asyncio
    async def test_get_session_conv_retry(self, mock_event, mock_context):
        """Test retrying conversation creation after failure."""
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_curr_conversation_id = AsyncMock(return_value="conv-id")
        conv_mgr.get_conversation = AsyncMock(return_value=None)
        conv_mgr.new_conversation = AsyncMock(return_value="retry-conv-id")
        mock_conversation = MagicMock(spec=Conversation)
        mock_conversation.cid = "retry-conv-id"
        mock_conversation.prompt_id = None
        mock_conversation.history = "[]"
        conv_mgr.get_conversation.side_effect = [None, mock_conversation]

        result = await ma_request._get_session_conv(mock_event, mock_context)

        assert result == mock_conversation
        assert conv_mgr.new_conversation.call_count == 1
        assert conv_mgr.get_conversation.call_count == 2

    @pytest.mark.asyncio
    async def test_get_session_conv_failure(self, mock_event, mock_context):
        """Test RuntimeError when conversation creation fails."""
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_curr_conversation_id = AsyncMock(return_value=None)
        conv_mgr.new_conversation = AsyncMock(return_value="new-conv-id")
        conv_mgr.get_conversation = AsyncMock(return_value=None)

        with pytest.raises(RuntimeError, match="无法创建新的对话。"):
            await ma_request._get_session_conv(mock_event, mock_context)


def _loop_conversation(*, cid: str, history: list[dict]) -> MagicMock:
    conversation = MagicMock(spec=Conversation)
    conversation.cid = cid
    conversation.prompt_id = None
    conversation.history = json.dumps(history)
    return conversation


def _loop_context_manager(
    *,
    dialogue: MagicMock | None,
    work: MagicMock | None,
) -> MagicMock:
    """A conversation manager that resolves each loop's own conversation."""

    async def get_curr_conversation_id(_umo, scope=DIALOGUE_LOOP_SCOPE):
        if scope == WORK_LOOP_SCOPE:
            return work.cid if work is not None else None
        return dialogue.cid if dialogue is not None else None

    async def get_conversation(_umo, cid):
        for conversation in (dialogue, work):
            if conversation is not None and conversation.cid == cid:
                return conversation
        return None

    manager = MagicMock()
    manager.get_curr_conversation_id = AsyncMock(side_effect=get_curr_conversation_id)
    manager.get_conversation = AsyncMock(side_effect=get_conversation)
    manager.new_conversation = AsyncMock()
    return manager


class TestPrepareLoopContexts:
    """Tests for the BTW dual-loop hand-off context."""

    @pytest.mark.asyncio
    async def test_dual_loop_disabled_keeps_the_conversation_history(
        self, mock_event, mock_context
    ):
        """With BTW off nothing changes: the run reads its own history."""
        history = [{"role": "user", "content": "hello"}]
        conversation = _loop_conversation(cid="conv-1", history=history)
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=conversation,
            work=None,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            conversation,
            is_work_run=False,
            dual_loop_enabled=False,
        )

        assert contexts == history
        mock_context.conversation_manager.get_curr_conversation_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_work_run_starts_from_no_history(self, mock_event, mock_context):
        """The work loop never reads a history; the tool supplies its task."""
        work = _loop_conversation(
            cid="conv-work",
            history=[
                {"role": "user", "content": "an earlier task"},
                {"role": "assistant", "content": "an earlier answer"},
            ],
        )
        dialogue = _loop_conversation(cid="conv-chat", history=[])
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=work,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            work,
            is_work_run=True,
            dual_loop_enabled=True,
        )

        assert contexts == []
        mock_context.conversation_manager.get_curr_conversation_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_chat_keeps_its_history_and_receives_the_work_turns(
        self, mock_event, mock_context
    ):
        """The dialogue loop adds what the work loop produced, provider-only."""
        own = [{"role": "user", "content": "hi"}]
        dialogue = _loop_conversation(cid="conv-chat", history=own)
        work = _loop_conversation(
            cid="conv-work",
            history=[
                {"role": "user", "content": "the task"},
                {"role": "assistant", "content": "done"},
            ],
        )
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=work,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert contexts == [
            *own,
            {"role": "user", "content": "the task", "_no_save": True},
            {"role": "assistant", "content": "done", "_no_save": True},
        ]

    @pytest.mark.asyncio
    async def test_chat_without_a_work_conversation_only_reads_its_own(
        self, mock_event, mock_context
    ):
        """A session that never ran work keeps a single, untouched history."""
        own = [{"role": "user", "content": "hi"}]
        dialogue = _loop_conversation(cid="conv-chat", history=own)
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=None,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert contexts == own
        mock_context.conversation_manager.new_conversation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handoff_survives_a_conversation_deleted_between_calls(
        self, mock_event, mock_context
    ):
        """A conversation removed mid-flight is skipped, not raised on."""
        own = [{"role": "user", "content": "hi"}]
        dialogue = _loop_conversation(cid="conv-chat", history=own)
        manager = _loop_context_manager(dialogue=dialogue, work=None)

        async def get_curr_conversation_id(_umo, scope=DIALOGUE_LOOP_SCOPE):
            return "conv-gone" if scope == WORK_LOOP_SCOPE else "conv-chat"

        manager.get_curr_conversation_id = AsyncMock(
            side_effect=get_curr_conversation_id
        )
        manager.get_conversation = AsyncMock(return_value=None)
        mock_context.conversation_manager = manager

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert contexts == own

    @pytest.mark.asyncio
    async def test_handoff_drops_tools_and_unanswered_turns(
        self, mock_event, mock_context
    ):
        """Only whole text turns cross the loop boundary, newest last."""
        own: list[dict] = []
        dialogue = _loop_conversation(cid="conv-chat", history=own)
        work = _loop_conversation(
            cid="conv-work",
            history=[
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1"}]},
                {"role": "tool", "content": "result"},
                {"role": "assistant", "content": "old answer"},
                {"role": "user", "content": "newest"},
            ],
        )
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=work,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert contexts == [
            {"role": "user", "content": "old", "_no_save": True},
            {"role": "assistant", "content": "old answer", "_no_save": True},
        ]

    @pytest.mark.asyncio
    async def test_handoff_keeps_continuation_notice_in_originating_turn(
        self, mock_event, mock_context
    ):
        """A handed-over internal notice must not become its own turn."""
        dialogue = _loop_conversation(cid="conv-chat", history=[])
        work = _loop_conversation(
            cid="conv-work",
            history=[
                {"role": "user", "content": "old task"},
                {"role": "assistant", "content": "old answer"},
                {"role": "user", "content": "the task"},
                {"role": "assistant", "content": "working"},
                {
                    "role": "user",
                    "content": "Step limit",
                    "_turn_continuation": True,
                },
                {"role": "assistant", "content": "done"},
            ],
        )
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=work,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert contexts[-2] == {
            "role": "user",
            "content": "Step limit",
            "_no_save": True,
            "_turn_continuation": True,
        }
        messages = bind_checkpoint_messages(contexts)
        assert split_into_rounds(messages) == [messages[:2], messages[2:]]

    @pytest.mark.asyncio
    async def test_handoff_skips_the_selected_work_conversation(
        self, mock_event, mock_context
    ):
        history = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "answer"},
        ]
        selected = _loop_conversation(cid="work", history=history)
        manager = _loop_context_manager(dialogue=selected, work=selected)
        mock_context.conversation_manager = manager
        assert (
            await ma_request._prepare_loop_contexts(
                mock_event,
                mock_context,
                selected,
                is_work_run=False,
                dual_loop_enabled=True,
            )
            == history
        )
        manager.get_conversation.assert_not_awaited()
        assert mock_event.get_extra("_history_merge_base") == history

    def test_handoff_keeps_whole_rounds_and_skips_incomplete_fragments(self):
        history = [
            {"role": "assistant", "content": "orphan"},
            {"role": "user", "content": "unanswered"},
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "in progress"},
            {"role": "user", "content": "notice", "_turn_continuation": True},
            {"role": "assistant", "content": "finished"},
        ]
        for n in range(3):
            history.extend(
                [
                    {"role": "user", "content": f"task{n}"},
                    {"role": "assistant", "content": f"reply{n}"},
                ]
            )
        assert ma_request._provider_only_turns(history) == [
            {**item, "_no_save": True} for item in history[2:]
        ]
        assert ma_request._provider_only_turns(history[:2]) == []

    def test_handoff_requires_an_answer_after_tool_output(self):
        history = [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "calling", "tool_calls": [{"id": "t"}]},
            {"role": "tool", "content": "result", "tool_call_id": "t"},
        ]
        assert ma_request._provider_only_turns(history[:2]) == []
        assert ma_request._provider_only_turns(history) == []
        history.extend(
            [
                {"role": "assistant", "content": "done"},
                {"role": "_checkpoint", "content": {"id": "checkpoint"}},
            ]
        )
        assert ma_request._provider_only_turns(history)[-1]["content"] == "done"

    @pytest.mark.asyncio
    async def test_handoff_is_bounded_to_recent_turns(self, mock_event, mock_context):
        """A long history hands over only its most recent whole turns."""
        own: list[dict] = []
        dialogue = _loop_conversation(cid="conv-chat", history=own)
        history: list[dict] = []
        for index in range(ma_request._LOOP_HANDOFF_TURNS + 3):
            history.append({"role": "user", "content": f"q{index}"})
            history.append({"role": "assistant", "content": f"a{index}"})
        work = _loop_conversation(cid="conv-work", history=history)
        mock_context.conversation_manager = _loop_context_manager(
            dialogue=dialogue,
            work=work,
        )

        contexts = await ma_request._prepare_loop_contexts(
            mock_event,
            mock_context,
            dialogue,
            is_work_run=False,
            dual_loop_enabled=True,
        )

        assert len(contexts) == 2 * ma_request._LOOP_HANDOFF_TURNS
        assert contexts[0]["content"] == "q3"
        assert contexts[-1]["content"] == f"a{ma_request._LOOP_HANDOFF_TURNS + 2}"


class TestApplyKb:
    """Tests for _apply_kb function."""

    @pytest.mark.asyncio
    async def test_apply_kb_without_agentic_mode(self, mock_event, mock_context):
        """Test applying knowledge base in non-agentic mode."""
        req = ProviderRequest(prompt="test question", system_prompt="System prompt")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60, kb_agentic_mode=False
        )

        with patch(
            "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.retrieve_knowledge_base",
            AsyncMock(return_value="KB result"),
        ):
            await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)

        assert req.system_prompt == "System prompt"
        assert len(req.extra_user_content_parts) == 1
        kb_part = req.extra_user_content_parts[0]
        assert kb_part.text == "[Related Knowledge Base Results]:\nKB result"

        message = Message.model_validate(await req.assemble_context())
        assert isinstance(message.content, list)
        assert message.content[0].text == "test question"
        assert message.content[1].text == "[Related Knowledge Base Results]:\nKB result"
        assert dump_messages_with_checkpoints([message]) == [
            {"role": "user", "content": [{"type": "text", "text": "test question"}]}
        ]

    @pytest.mark.asyncio
    async def test_apply_kb_with_agentic_mode(self, mock_event, mock_context):
        """Test applying knowledge base in agentic mode."""
        kb_tool = _named_tool("astr_kb_search")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [kb_tool]
        req = ProviderRequest(prompt="test question")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60, kb_agentic_mode=True
        )

        await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, config
        )

        assert req.func_tool is not None
        assert "astr_kb_search" in req.func_tool.names()

    @pytest.mark.asyncio
    async def test_apply_kb_no_prompt(self, mock_event, mock_context):
        """Test applying knowledge base when prompt is None."""
        req = ProviderRequest(prompt=None, system_prompt="System")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60, kb_agentic_mode=False
        )

        await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)

        assert req.system_prompt == "System"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "expect_retrieval"),
        [("cron", False), ("background_task", True)],
    )
    async def test_apply_kb_only_skips_automatic_retrieval_for_cron(
        self, mock_context, source, expect_retrieval
    ):
        """Scheduled-task prompts stay out of automatic retrieval, other wakes do not."""
        from astrbot.core.cron.events import CronMessageEvent
        from astrbot.core.platform.message_session import MessageSession

        event = CronMessageEvent(
            context=MagicMock(),
            session=MessageSession.from_str("test:FriendMessage:session-1"),
            message="Summarize the recent conversation",
            source=source,
        )
        req = ProviderRequest(prompt="Summarize the recent conversation")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60, kb_agentic_mode=False
        )

        with patch(
            "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.retrieve_knowledge_base",
            AsyncMock(return_value="KB result"),
        ) as retrieve:
            await ma_knowledge_base._apply_kb(event, req, mock_context, config)

        if expect_retrieval:
            retrieve.assert_awaited_once()
            assert len(req.extra_user_content_parts) == 1
        else:
            retrieve.assert_not_awaited()
            assert not req.extra_user_content_parts


@pytest.mark.asyncio
async def test_memory_context_is_extra_user_part(
    mock_event,
    mock_context,
):
    req = ProviderRequest(prompt="hello", conversation=_new_mock_conversation())
    req.system_prompt = ""
    mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
        return_value=(
            "prompt-a",
            {
                "name": "prompt-a",
                "prompt": "Stable seed.",
                "tools": [],
                "skills": [],
                "_begin_dialogs_processed": [],
                "custom_error_message": None,
            },
            None,
            False,
        )
    )
    tool_mgr = MagicMock()
    tool_mgr.get_full_tool_set.return_value = ToolSet()
    mock_context.get_llm_tool_manager.return_value = tool_mgr

    class MemoryManager:
        async def inject_context(self, *, req, event, query=None):
            req.extra_user_content_parts.append(
                TextPart(text=f"<memory>{query}</memory>").mark_as_temp()
            )

    mock_context.memory_manager = MemoryManager()

    await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

    assert "Stable seed." in req.system_prompt
    assert "<memory>" not in req.system_prompt
    texts = [part.text for part in req.extra_user_content_parts]
    assert texts == ["<memory>hello</memory>"]
    assert all(part._no_save for part in req.extra_user_content_parts)


@pytest.mark.asyncio
async def test_memory_retrieval_tools_are_available_for_default_prompt(
    mock_event,
    mock_context,
):
    req = ProviderRequest(prompt="hello", conversation=_new_mock_conversation())
    memory_tools = [
        _named_tool("search_memory"),
        _named_tool("get_person_profile"),
        _named_tool("query_episode"),
        _named_tool("maintain_memory"),
    ]
    tool_mgr = MagicMock()
    tool_mgr.get_full_tool_set.return_value = ToolSet()
    tool_mgr.iter_builtin_tools.return_value = memory_tools
    mock_context.get_llm_tool_manager.return_value = tool_mgr

    class MemoryManager:
        async def inject_context(self, *, req, event, query=None):
            return None

    mock_context.memory_manager = MemoryManager()

    await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)
    ma_web_search._assemble_request_tool_catalog(
        mock_event, req, mock_context, _catalog_config()
    )

    assert req.func_tool is not None
    assert {
        "search_memory",
        "get_person_profile",
        "query_episode",
        "maintain_memory",
    }.issubset(set(req.func_tool.names()))


@pytest.mark.asyncio
async def test_memory_retrieval_builtin_tools_survive_empty_prompt_tools(
    mock_event,
    mock_context,
):
    req = ProviderRequest(prompt="hello", conversation=_new_mock_conversation())
    mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
        return_value=(
            "prompt-no-tools",
            {
                "name": "prompt-no-tools",
                "prompt": "Stable seed.",
                "tools": [],
                "skills": [],
                "_begin_dialogs_processed": [],
                "custom_error_message": None,
            },
            None,
            False,
        )
    )
    tool_mgr = MagicMock()
    tool_mgr.get_full_tool_set.return_value = ToolSet()
    tool_mgr.iter_builtin_tools.return_value = [
        _named_tool("search_memory"),
        _named_tool("get_person_profile"),
        _named_tool("query_episode"),
        _named_tool("maintain_memory"),
    ]
    mock_context.get_llm_tool_manager.return_value = tool_mgr

    class MemoryManager:
        async def inject_context(self, *, req, event, query=None):
            return None

    mock_context.memory_manager = MemoryManager()

    await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)
    ma_web_search._assemble_request_tool_catalog(
        mock_event, req, mock_context, _catalog_config()
    )

    assert req.func_tool is not None
    assert {
        "search_memory",
        "get_person_profile",
        "query_episode",
        "maintain_memory",
    }.issubset(set(req.func_tool.names()))


@pytest.mark.asyncio
async def test_memory_retrieval_tool_can_be_enabled_by_explicit_prompt_tool(
    mock_event,
    mock_context,
):
    req = ProviderRequest(prompt="hello", conversation=_new_mock_conversation())
    mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
        return_value=(
            "prompt-memory-tool",
            {
                "name": "prompt-memory-tool",
                "prompt": "Stable seed.",
                "tools": ["search_memory"],
                "skills": [],
                "_begin_dialogs_processed": [],
                "custom_error_message": None,
            },
            None,
            False,
        )
    )
    search_memory = _named_tool("search_memory")
    tool_mgr = MagicMock()
    tool_mgr.get_full_tool_set.return_value = ToolSet()
    tool_mgr.iter_builtin_tools.return_value = [search_memory]
    mock_context.get_llm_tool_manager.return_value = tool_mgr

    class MemoryManager:
        async def inject_context(self, *, req, event, query=None):
            return None

    mock_context.memory_manager = MemoryManager()

    await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)
    ma_web_search._assemble_request_tool_catalog(
        mock_event, req, mock_context, _catalog_config()
    )

    assert req.func_tool is not None
    assert req.func_tool.names() == ["search_memory"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["", "   \n\t"])
async def test_apply_kb_blank_prompt(prompt, mock_event, mock_context):
    """Test applying knowledge base when prompt is blank."""
    req = ProviderRequest(prompt=prompt, system_prompt="System")
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=60, kb_agentic_mode=False)
    retrieve = AsyncMock(return_value="KB result")

    with patch(
        "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.retrieve_knowledge_base",
        retrieve,
    ):
        await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)

    retrieve.assert_not_awaited()
    assert req.system_prompt == "System"


@pytest.mark.asyncio
async def test_apply_kb_no_result(mock_event, mock_context):
    """Test applying knowledge base when no result is returned."""
    req = ProviderRequest(prompt="test", system_prompt="System")
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=60, kb_agentic_mode=False)

    with patch(
        "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.retrieve_knowledge_base",
        AsyncMock(return_value=None),
    ):
        await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)

    assert req.system_prompt == "System"


@pytest.mark.asyncio
async def test_apply_kb_with_existing_tools(mock_event, mock_context):
    """Test applying knowledge base with existing toolset."""
    existing_tools = ToolSet()
    req = ProviderRequest(prompt="test", func_tool=existing_tools)
    config = ma_config.MainAgentBuildConfig(tool_call_timeout=60, kb_agentic_mode=True)

    await ma_knowledge_base._apply_kb(mock_event, req, mock_context, config)
    kb_tool = _named_tool("astr_kb_search")
    tmgr = mock_context.get_llm_tool_manager.return_value
    tmgr.get_full_tool_set.return_value = ToolSet()
    tmgr.iter_builtin_tools.return_value = [kb_tool]
    ma_web_search._assemble_request_tool_catalog(mock_event, req, mock_context, config)

    assert req.func_tool is not None
    assert "astr_kb_search" in req.func_tool.names()


def _catalog_config(**overrides):
    values = {
        "tool_call_timeout": 60,
        "computer_use_runtime": "none",
        "kb_agentic_mode": False,
        "add_cron_tools": False,
    }
    values.update(overrides)
    return ma_config.MainAgentBuildConfig(**values)


def _named_tool(
    name: str,
    *,
    actions: tuple[str, ...] = ("session.read",),
    handler_module_path: str | None = None,
) -> FunctionTool:
    return FunctionTool(
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}},
        required_actions=actions,
        handler_module_path=handler_module_path,
        active=True,
    )


class TestBuiltinToolInjection:
    """Tests for builtin tool injection paths."""

    def _assemble(self, mock_event, mock_context, req, **config):
        mock_context.get_config.return_value = {
            "provider_settings": config.get(
                "provider_settings",
                {
                    "web_search": True,
                    "websearch_route": ["searxng", "duckduckgo"],
                },
            )
        }
        ma_web_search._assemble_request_tool_catalog(
            mock_event,
            req,
            mock_context,
            _catalog_config(),
        )

    def test_catalog_includes_enabled_web_search_tools(self, mock_event, mock_context):
        search_tool = _named_tool("web_search")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [search_tool]
        req = ProviderRequest()
        self._assemble(mock_event, mock_context, req)
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_search") is search_tool

    def test_catalog_includes_web_fetch_for_configured_extraction_provider(
        self, mock_event, mock_context
    ):
        search_tool = _named_tool("web_search")
        fetch_tool = _named_tool("web_fetch")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [search_tool, fetch_tool]
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["firecrawl"],
                "websearch_firecrawl_key": ["firecrawl-key"],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_search") is search_tool
        assert req.func_tool.get_tool("web_fetch") is fetch_tool

    def test_catalog_omits_web_fetch_without_extraction_provider(
        self, mock_event, mock_context
    ):
        search_tool = _named_tool("web_search")
        fetch_tool = _named_tool("web_fetch")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [search_tool, fetch_tool]
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["searxng", "duckduckgo"],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_search") is search_tool
        assert req.func_tool.get_tool("web_fetch") is None

    def test_catalog_omits_web_fetch_without_provider_key(
        self, mock_event, mock_context
    ):
        search_tool = _named_tool("web_search")
        fetch_tool = _named_tool("web_fetch")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [search_tool, fetch_tool]
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["deepseek"],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_fetch") is None

    def test_catalog_omits_web_fetch_when_search_is_disabled(
        self, mock_event, mock_context
    ):
        search_tool = _named_tool("web_search")
        fetch_tool = _named_tool("web_fetch")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [search_tool, fetch_tool]
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": False,
                "websearch_route": ["deepseek"],
                "websearch_deepseek_key": ["deepseek-key"],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_fetch") is None

    def test_catalog_includes_configured_serpapi_tools(self, mock_event, mock_context):
        serpapi_tools = [
            _named_tool("web_search_serpapi"),
            _named_tool("news_search_serpapi"),
            _named_tool("image_search_serpapi"),
            _named_tool("finance_search_serpapi"),
            _named_tool("scholar_search_serpapi"),
        ]
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = serpapi_tools
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["duckduckgo"],
                "websearch_serpapi_key": ["serpapi-key"],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        for tool in serpapi_tools:
            assert req.func_tool.get_tool(tool.name) is tool

    def test_catalog_omits_serpapi_tools_without_key(self, mock_event, mock_context):
        serpapi_tools = [_named_tool("web_search_serpapi")]
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = serpapi_tools
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["duckduckgo"],
                "websearch_serpapi_key": [],
            }
        }
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("web_search_serpapi") is None

    def test_apply_web_search_citation_prompt_for_webchat(self, mock_event):
        req = ProviderRequest(system_prompt="base")
        search_tool = MagicMock(spec=FunctionTool)
        search_tool.name = "web_search"
        req.func_tool = ToolSet()
        req.func_tool.add_tool(search_tool)
        mock_event.get_platform_name.return_value = "webchat"

        ma_web_search._apply_web_search_citation_prompt(mock_event, req)

        assert ma_web_search.WEB_SEARCH_CITATION_PROMPT in req.system_prompt

    def test_apply_web_search_citation_prompt_is_idempotent(self, mock_event):
        req = ProviderRequest(system_prompt="")
        search_tool = MagicMock(spec=FunctionTool)
        search_tool.name = "web_search"
        req.func_tool = ToolSet()
        req.func_tool.add_tool(search_tool)
        mock_event.get_platform_name.return_value = "webchat"

        ma_web_search._apply_web_search_citation_prompt(mock_event, req)
        ma_web_search._apply_web_search_citation_prompt(mock_event, req)

        assert req.system_prompt.count(ma_web_search.WEB_SEARCH_CITATION_PROMPT) == 1

    def test_apply_web_search_citation_prompt_requires_webchat(self, mock_event):
        req = ProviderRequest(system_prompt="")
        search_tool = MagicMock(spec=FunctionTool)
        search_tool.name = "web_search"
        req.func_tool = ToolSet()
        req.func_tool.add_tool(search_tool)
        mock_event.get_platform_name.return_value = "test_platform"

        ma_web_search._apply_web_search_citation_prompt(mock_event, req)

        assert ma_web_search.WEB_SEARCH_CITATION_PROMPT not in req.system_prompt

    def test_catalog_includes_cron_tool_when_enabled(self, mock_event, mock_context):
        future_task_tool = _named_tool("future_task")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet()
        tmgr.iter_builtin_tools.return_value = [future_task_tool]
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event,
            req,
            mock_context,
            _catalog_config(add_cron_tools=True),
        )
        assert req.func_tool is not None
        assert req.func_tool.get_tool("future_task") is future_task_tool


class TestEnsurePromptAndSkills:
    """Tests for _ensure_prompt_and_skills function."""

    def test_filter_plugin_skills_uses_current_config_plugin_set(self):
        catalogs = RuntimeCatalogs()
        catalogs.plugins.publish(
            StarMetadata(
                name="allowed_plugin",
                root_dir_name="astrbot_plugin_allowed",
                module_path="plugin.allowed",
                activated=True,
            )
        )
        catalogs.plugins.publish(
            StarMetadata(
                name="blocked_plugin",
                root_dir_name="astrbot_plugin_blocked",
                module_path="plugin.blocked",
                activated=True,
            )
        )
        skills = [
            SkillInfo(name="local", description="", path="local/SKILL.md", active=True),
            SkillInfo(
                name="allowed-skill",
                description="",
                path="allowed/SKILL.md",
                active=True,
                source_type="plugin",
                plugin_name="astrbot_plugin_allowed",
            ),
            SkillInfo(
                name="blocked-skill",
                description="",
                path="blocked/SKILL.md",
                active=True,
                source_type="plugin",
                plugin_name="astrbot_plugin_blocked",
            ),
        ]

        filtered = ma_plugins._filter_skills_for_current_config(
            skills,
            {"plugin_set": ["allowed_plugin"]},
            catalogs.plugins,
        )

        assert [skill.name for skill in filtered] == ["local", "allowed-skill"]

    def test_filter_plugin_skills_skips_inactive_plugins_even_when_all_allowed(
        self,
    ):
        catalogs = RuntimeCatalogs()
        catalogs.plugins.publish(
            StarMetadata(
                name="inactive_plugin",
                root_dir_name="astrbot_plugin_inactive",
                module_path="plugin.inactive",
                activated=False,
            )
        )
        skills = [
            SkillInfo(
                name="inactive-skill",
                description="",
                path="inactive/SKILL.md",
                active=True,
                source_type="plugin",
                plugin_name="astrbot_plugin_inactive",
            )
        ]

        filtered = ma_plugins._filter_skills_for_current_config(
            skills,
            {"plugin_set": ["*"]},
            catalogs.plugins,
        )

        assert filtered == []

    @pytest.mark.asyncio
    async def test_ensure_prompt_from_session(self, mock_event, mock_context):
        """Test applying prompt from session service config."""
        prompt = {"name": "test-prompt", "prompt": "You are helpful."}
        mock_context.prompt_manager.runtime_prompts = [prompt]
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("test-prompt", prompt, "test-prompt", False)
        )
        mock_event.trace = MagicMock(record=MagicMock())
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

        assert "You are helpful." in req.system_prompt
        mock_event.set_extra.assert_any_call("_trace_prompt_id", "test-prompt")
        assert not any(
            call.args[0] == "sel_persona"
            for call in mock_event.trace.record.call_args_list
        )

    @pytest.mark.asyncio
    async def test_ensure_prompt_from_conversation(self, mock_event, mock_context):
        """Test applying prompt from conversation setting."""
        prompt = {"name": "conv-prompt", "prompt": "Custom prompt."}
        mock_context.prompt_manager.runtime_prompts = [prompt]
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("conv-prompt", prompt, None, False)
        )
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id="conv-prompt")

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

        assert "Custom prompt." in req.system_prompt
        mock_event.set_extra.assert_any_call("_trace_prompt_id", "conv-prompt")

    @pytest.mark.asyncio
    async def test_ensure_prompt_none_explicit(self, mock_event, mock_context):
        """Test that [%None] prompt is explicitly set to no prompt."""
        mock_context.prompt_manager.runtime_prompts = []
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("[%None]", None, None, False)
        )
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id="[%None]")

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

        assert "Prompt Instructions" not in req.system_prompt

    @pytest.mark.asyncio
    async def test_webchat_default_prompt_is_applied_by_default(
        self, mock_event, mock_context
    ):
        """Test that ChatUI keeps its special default prompt when the flag is unset."""
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("_chatui_default_", None, None, True)
        )
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

        assert ma_persona.CHATUI_SPECIAL_DEFAULT_PROMPT in req.system_prompt

    @pytest.mark.asyncio
    async def test_webchat_default_prompt_can_be_disabled(
        self, mock_event, mock_context
    ):
        """Test that a false enable_default_system_prompt skips the ChatUI prompt."""
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("_chatui_default_", None, None, True)
        )
        mock_event.set_extra("enable_default_system_prompt", False)
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)

        assert ma_persona.CHATUI_SPECIAL_DEFAULT_PROMPT not in req.system_prompt

    @pytest.mark.asyncio
    async def test_ensure_skills_includes_workspace_skills(
        self,
        monkeypatch,
        tmp_path,
        mock_event,
        mock_context,
    ):
        data_dir = tmp_path / "data"
        global_skills_dir = tmp_path / "global_skills"
        plugins_dir = tmp_path / "plugins"
        workspaces_dir = tmp_path / "workspaces"
        for path in (data_dir, global_skills_dir, plugins_dir):
            path.mkdir(parents=True, exist_ok=True)

        global_skill_dir = global_skills_dir / "workspace-skill"
        global_skill_dir.mkdir(parents=True)
        global_skill_dir.joinpath("SKILL.md").write_text(
            "---\ndescription: Global scoped skill.\n---\n",
            encoding="utf-8",
        )

        workspace_root = workspaces_dir / ma_workspace.normalize_umo_for_workspace(
            mock_event.unified_msg_origin
        )
        workspace_skill_dir = workspace_root / "skills" / "workspace-skill"
        workspace_skill_dir.mkdir(parents=True)
        workspace_skill_dir.joinpath("SKILL.md").write_text(
            "---\ndescription: Workspace scoped skill.\n---\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(
            ma_workspace,
            "get_astrbot_workspaces_path",
            lambda: str(workspaces_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_data_path",
            lambda: str(data_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_skills_path",
            lambda: str(global_skills_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_plugin_path",
            lambda: str(plugins_dir),
        )

        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)
        runtime_config = {"computer_use_runtime": "local"}

        await ma_persona._ensure_prompt_and_skills(
            req, runtime_config, mock_context, mock_event
        )

        assert "**workspace-skill**" in req.system_prompt
        assert "Workspace scoped skill." in req.system_prompt
        assert "Global scoped skill." not in req.system_prompt
        assert "read_skill" in req.system_prompt
        assert "cat " not in req.system_prompt

    @pytest.mark.asyncio
    async def test_ensure_skills_respects_empty_prompt_skills_for_workspace(
        self,
        monkeypatch,
        tmp_path,
        mock_event,
        mock_context,
    ):
        data_dir = tmp_path / "data"
        global_skills_dir = tmp_path / "global_skills"
        plugins_dir = tmp_path / "plugins"
        workspaces_dir = tmp_path / "workspaces"
        for path in (data_dir, global_skills_dir, plugins_dir):
            path.mkdir(parents=True, exist_ok=True)

        workspace_root = workspaces_dir / ma_workspace.normalize_umo_for_workspace(
            mock_event.unified_msg_origin
        )
        workspace_skill_dir = workspace_root / "skills" / "workspace-skill"
        workspace_skill_dir.mkdir(parents=True)
        workspace_skill_dir.joinpath("SKILL.md").write_text(
            "---\ndescription: Workspace scoped skill.\n---\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(
            ma_workspace,
            "get_astrbot_workspaces_path",
            lambda: str(workspaces_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_data_path",
            lambda: str(data_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_skills_path",
            lambda: str(global_skills_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_plugin_path",
            lambda: str(plugins_dir),
        )

        prompt = {"name": "no-skills", "prompt": "", "skills": []}
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("no-skills", prompt, None, False)
        )
        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id="no-skills")

        await ma_persona._ensure_prompt_and_skills(
            req, {"computer_use_runtime": "local"}, mock_context, mock_event
        )

        assert "Workspace scoped skill." not in req.system_prompt
        assert "## Skills" not in req.system_prompt

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "runtime_settings",
        [{}, {"computer_use_runtime": "none"}, {"computer_use_runtime": "sandbox"}],
    )
    async def test_ensure_skills_skips_workspace_skills_outside_local_runtime(
        self,
        runtime_settings,
        monkeypatch,
        tmp_path,
        mock_event,
        mock_context,
    ):
        data_dir = tmp_path / "data"
        global_skills_dir = tmp_path / "global_skills"
        plugins_dir = tmp_path / "plugins"
        workspaces_dir = tmp_path / "workspaces"
        for path in (data_dir, global_skills_dir, plugins_dir):
            path.mkdir(parents=True, exist_ok=True)

        workspace_root = workspaces_dir / ma_workspace.normalize_umo_for_workspace(
            mock_event.unified_msg_origin
        )
        workspace_skill_dir = workspace_root / "skills" / "workspace-skill"
        workspace_skill_dir.mkdir(parents=True)
        workspace_skill_dir.joinpath("SKILL.md").write_text(
            "---\ndescription: Workspace scoped skill.\n---\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(
            ma_workspace,
            "get_astrbot_workspaces_path",
            lambda: str(workspaces_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_data_path",
            lambda: str(data_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_skills_path",
            lambda: str(global_skills_dir),
        )
        monkeypatch.setattr(
            "astrbot.core.skills.skill_manager.get_astrbot_plugin_path",
            lambda: str(plugins_dir),
        )

        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)

        await ma_persona._ensure_prompt_and_skills(
            req,
            runtime_settings,
            mock_context,
            mock_event,
        )

        assert "Workspace scoped skill." not in req.system_prompt
        assert "## Skills" not in req.system_prompt

    @pytest.mark.asyncio
    async def test_ensure_tools_from_prompt(self, mock_event, mock_context):
        """Test applying tools from prompt."""
        mock_tool = FunctionTool(
            name="test_tool",
            description="test",
            parameters={"type": "object", "properties": {}},
            required_actions=("session.read",),
            active=True,
        )
        prompt = {"name": "prompt", "prompt": "Test", "tools": ["test_tool"]}
        mock_context.prompt_manager.runtime_prompts = [prompt]
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("prompt", prompt, None, False)
        )
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_func.return_value = mock_tool
        tmgr.get_full_tool_set.return_value = ToolSet([mock_tool])
        tmgr.iter_builtin_tools.return_value = []
        tmgr.get_tool.side_effect = lambda name: (
            mock_tool if name == "test_tool" else None
        )

        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id="prompt")

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)
        config = ma_config.MainAgentBuildConfig(tool_call_timeout=60)
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, config
        )

        assert req.func_tool is not None
        assert "test_tool" in req.func_tool.names()

    @pytest.mark.asyncio
    async def test_prompt_empty_tools_keeps_builtin_tools(
        self, mock_event, mock_context, mock_provider
    ):
        prompt = {"name": "locked", "prompt": "No extension tools.", "tools": []}
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("locked", prompt, None, False)
        )
        mock_context.get_llm_tool_manager.return_value.iter_builtin_tools.return_value = [
            _named_tool("web_search")
        ]
        mock_event.platform_meta.support_proactive_message = False
        mock_context.get_config.return_value = {
            "provider_settings": {
                "web_search": True,
                "websearch_route": ["baidu_ai_search"],
            }
        }
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={
                "web_search": True,
                "websearch_route": ["baidu_ai_search"],
            },
            computer_use_runtime="none",
            add_cron_tools=False,
        )
        req = ProviderRequest(prompt="hello")
        req.conversation = MagicMock(prompt_id="locked", history="[]")

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=config,
                provider=mock_provider,
                req=req,
                apply_reset=False,
            )
        assert result is not None
        try:
            assert result.provider_request.func_tool is not None
            assert "web_search" in result.provider_request.func_tool.names()
        finally:
            if result.reset_coro:
                result.reset_coro.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["admin", "member"])
    @pytest.mark.parametrize(
        "isolation_status", ["detected", "missing", "unavailable", "unsupported"]
    )
    @pytest.mark.parametrize(
        ("allow_execution", "allow_network"),
        [(True, False), (True, True), (False, False)],
    )
    async def test_prompt_empty_tools_keeps_local_runtime_builtin_tools(
        self,
        monkeypatch,
        mock_event,
        mock_context,
        mock_provider,
        role,
        allow_execution,
        allow_network,
        isolation_status,
    ):
        monkeypatch.setattr(
            "astrbot.core.astr_agent_runtime.tools.computer_tools.util.get_process_sandbox_status",
            lambda: {"status": isolation_status},
        )
        prompt = {"name": "locked", "prompt": "No tools.", "tools": []}
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=("locked", prompt, None, False)
        )
        mock_event.platform_meta.support_proactive_message = False
        mock_event._computer_permission_role = role
        mock_context.get_config.return_value = {
            "provider_settings": {
                "computer_use_runtime": "local",
                "computer_use_local_permissions": {
                    role: {
                        "allow_execution": allow_execution,
                        "filesystem_scope": "workspace",
                        "network": {
                            "mode": "unrestricted" if allow_network else "off",
                            "allowed_domains": [],
                            "denied_domains": [],
                            "allow_private_network": allow_network,
                            "allow_loopback": allow_network,
                        },
                        "filesystem": {"deny_read": [], "deny_write": []},
                        "unix_sockets": {
                            "mode": "allow_all" if allow_network else "deny",
                            "allowed_paths": [],
                        },
                    }
                },
            }
        }
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            computer_use_runtime="local",
            add_cron_tools=False,
        )
        req = ProviderRequest(prompt="hello")
        req.conversation = MagicMock(prompt_id="locked", history="[]")

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch(
                "astrbot.core.astr_agent_runtime.context.AstrAgentContext",
                return_value=SimpleNamespace(context=mock_context, event=mock_event),
            ),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=config,
                provider=mock_provider,
                req=req,
                apply_reset=False,
            )
        assert result is not None
        try:
            assert result.provider_request.func_tool is not None
            tool_names = result.provider_request.func_tool.names()
            assert "astrbot_execute_shell" not in tool_names
            assert "astrbot_execute_python" not in tool_names
            assert (
                LOCAL_NETWORK_POLICY_NOTICE not in result.provider_request.system_prompt
            )
        finally:
            if result.reset_coro:
                result.reset_coro.close()

    @pytest.mark.asyncio
    async def test_omitted_runtime_does_not_expose_local_computer_tools(
        self, mock_event, mock_context, mock_provider
    ):
        mock_event.platform_meta.support_proactive_message = False
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            add_cron_tools=False,
        )
        req = ProviderRequest(prompt="hello")
        req.conversation = MagicMock(prompt_id=None, history="[]")

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=config,
                provider=mock_provider,
                req=req,
                apply_reset=False,
            )
        assert result is not None
        try:
            tool_names = (
                result.provider_request.func_tool.names()
                if result.provider_request.func_tool is not None
                else []
            )
            assert "astrbot_execute_python" not in tool_names
            assert "astrbot_execute_ipython" not in tool_names
            assert "astrbot_execute_shell" not in tool_names
        finally:
            if result.reset_coro:
                result.reset_coro.close()

    def test_local_agent_runtime_from_profile_defaults_missing_runtime_to_none(self):
        config, _ = ma_builder.local_agent_runtime_from_profile({})
        assert config.computer_use_runtime == "none"
        assert config.llm_safety_mode is True

    def test_local_agent_runtime_from_profile_keeps_explicit_local_and_safety_mode(
        self,
    ):
        config, _ = ma_builder.local_agent_runtime_from_profile(
            {
                "provider_settings": {"computer_use_runtime": "local"},
                "agent_runner": {"config": {"safety_mode": False}},
            }
        )
        assert config.computer_use_runtime == "local"
        assert config.llm_safety_mode is False

    def test_local_agent_runtime_from_profile_reads_grouped_kb_agentic_mode(self):
        config, _ = ma_builder.local_agent_runtime_from_profile(
            {"knowledge_base": {"agentic_mode": True}}
        )
        assert config.kb_agentic_mode is True

    @pytest.mark.asyncio
    async def test_subagent_dedupe_uses_default_prompt_tools(
        self, mock_event, mock_context
    ):
        """Test dedupe uses resolved default prompt tools in subagent mode."""
        mock_context.prompt_manager.resolve_selected_prompt = AsyncMock(
            return_value=(None, None, None, False)
        )
        mock_context.prompt_manager.get_runtime_prompt_by_id = MagicMock(
            return_value={"name": "default", "tools": ["tool_a"]}
        )

        tool_a = FunctionTool(
            name="tool_a",
            parameters={"type": "object", "properties": {}},
            description="tool a",
        )
        tool_b = FunctionTool(
            name="tool_b",
            parameters={"type": "object", "properties": {}},
            description="tool b",
        )
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.func_list = [tool_a, tool_b]
        tmgr.get_full_tool_set.return_value = ToolSet([tool_a, tool_b])
        tmgr.get_func.side_effect = lambda name: {
            "tool_a": tool_a,
            "tool_b": tool_b,
        }.get(name)

        handoff = MagicMock()
        handoff.name = "transfer_to_planner"
        mock_context.subagent_orchestrator = MagicMock(handoffs=[handoff])
        mock_context.get_config.return_value = {
            "subagent_orchestrator": {
                "main_enable": True,
                "remove_main_duplicate_tools": True,
                "agents": [
                    {
                        "name": "planner",
                        "enabled": True,
                        "prompt_id": "default",
                    }
                ],
            }
        }

        req = ProviderRequest()
        req.conversation = MagicMock(prompt_id=None)

        await ma_persona._ensure_prompt_and_skills(req, {}, mock_context, mock_event)
        config = ma_config.MainAgentBuildConfig(tool_call_timeout=60)
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, config
        )

        assert req.func_tool is not None
        assert "transfer_to_planner" in req.func_tool.names()
        assert "tool_a" not in req.func_tool.names()
        assert "tool_b" in req.func_tool.names()


class TestDecorateLlmRequest:
    """Tests for _decorate_llm_request function."""

    @pytest.mark.asyncio
    async def test_decorate_llm_request_basic(
        self, mock_event, mock_context, sample_config
    ):
        """Test basic LLM request decoration."""
        req = ProviderRequest(prompt="Hello", system_prompt="System")

        await ma_request._decorate_llm_request(
            mock_event, req, mock_context, sample_config
        )

        assert req.prompt == "Hello"
        assert req.system_prompt == "System"

    @pytest.mark.asyncio
    async def test_decorate_llm_request_with_prefix(self, mock_event, mock_context):
        """Test LLM request decoration with prompt prefix."""
        req = ProviderRequest(prompt="Hello")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60, provider_settings={"prompt_prefix": "AI: "}
        )

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "AI: Hello"

    @pytest.mark.asyncio
    async def test_decorate_llm_request_prefix_with_placeholder(
        self, mock_event, mock_context
    ):
        """Test prompt prefix with {{prompt}} placeholder."""
        req = ProviderRequest(prompt="Hello")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={"prompt_prefix": "AI {{prompt}} - Please respond:"},
        )

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "AI Hello - Please respond:"

    @pytest.mark.asyncio
    async def test_decorate_llm_request_prefix_keeps_unknown_placeholder(
        self, mock_event, mock_context
    ):
        req = ProviderRequest(prompt="Hello")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={"prompt_prefix": "{{prompt}} {{nope}}"},
        )

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "Hello {{nope}}"

    @pytest.mark.asyncio
    async def test_decorate_llm_request_prefix_none_prompt_becomes_empty(
        self, mock_event, mock_context
    ):
        req = ProviderRequest(prompt=None)
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={"prompt_prefix": "AI {{prompt}}:"},
        )

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "AI :"

    @pytest.mark.asyncio
    async def test_decorate_llm_request_prefix_none_prompt_prepends_empty(
        self, mock_event, mock_context
    ):
        req = ProviderRequest(prompt=None)
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            provider_settings={"prompt_prefix": "AI: "},
        )

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "AI: "

    @pytest.mark.asyncio
    async def test_decorate_llm_request_no_conversation(self, mock_event, mock_context):
        """Test decoration when no conversation exists."""
        req = ProviderRequest(prompt="Hello")
        req.conversation = None
        config = ma_config.MainAgentBuildConfig(tool_call_timeout=60)

        with patch.object(mock_context, "get_config") as mock_get_config:
            mock_get_config.return_value = {}

            await ma_request._decorate_llm_request(
                mock_event, req, mock_context, config
            )

        assert req.prompt == "Hello"


class TestPluginToolFilter:
    """Session plugin filtering is owned by catalog assembly."""

    def test_catalog_keeps_unfiltered_session_when_plugins_unspecified(
        self, mock_event, mock_context
    ):
        mock_event.plugins_name = None
        req = ProviderRequest(func_tool=ToolSet())
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None

    def test_catalog_keeps_enabled_plugin_tools(self, mock_event, mock_context):
        plugin_tool = _named_tool(
            "plugin_tool", handler_module_path="plugin.test_plugin"
        )
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet([plugin_tool])
        tmgr.iter_builtin_tools.return_value = []
        mock_event.plugins_name = ["test_plugin"]
        mock_context.catalogs.plugins.publish(
            StarMetadata(name="test_plugin", module_path="plugin.test_plugin")
        )
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert "plugin_tool" in req.func_tool.names()

    def test_catalog_preserves_tools_without_plugin_origin(
        self, mock_event, mock_context
    ):
        handoff_tool = _named_tool("transfer_to_demo_agent")
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet([handoff_tool])
        tmgr.iter_builtin_tools.return_value = []
        mock_event.plugins_name = ["other_plugin"]
        req = ProviderRequest()
        ma_web_search._assemble_request_tool_catalog(
            mock_event, req, mock_context, _catalog_config()
        )
        assert req.func_tool is not None
        assert "transfer_to_demo_agent" in req.func_tool.names()

    def test_existing_high_risk_tools_are_stripped_on_social_surface(
        self, mock_event, mock_context
    ):
        shell = _named_tool("astrbot_execute_shell", actions=("tool.local_exec",))
        mock_event.auth_context = SimpleNamespace(
            source="im",
            authenticated=False,
            metadata={},
        )
        req = ProviderRequest(func_tool=ToolSet([shell]))
        ma_web_search._assemble_request_tool_catalog(
            mock_event,
            req,
            mock_context,
            _catalog_config(computer_use_runtime="local"),
        )
        assert req.func_tool is not None
        assert "astrbot_execute_shell" not in req.func_tool.names()

    def test_authenticated_webchat_keeps_only_stepped_up_actions(
        self, mock_event, mock_context
    ):
        shell = _named_tool("astrbot_execute_shell", actions=("tool.local_exec",))
        python = _named_tool("astrbot_execute_python", actions=("tool.python_exec",))
        mock_event.auth_context = SimpleNamespace(
            source="webchat",
            authenticated=True,
            metadata={"webchat_step_up_tokens": {"tool.local_exec": "proof"}},
        )
        mock_event.subject = SimpleNamespace(kind="dashboard-account")
        req = ProviderRequest(func_tool=ToolSet([shell, python]))
        ma_web_search._assemble_request_tool_catalog(
            mock_event,
            req,
            mock_context,
            _catalog_config(computer_use_runtime="local"),
        )
        assert req.func_tool is not None
        assert "astrbot_execute_shell" in req.func_tool.names()
        assert "astrbot_execute_python" not in req.func_tool.names()

    def test_im_instance_operator_keeps_elevated_instance_tools(
        self, mock_event, mock_context
    ):
        shell = _named_tool("astrbot_execute_shell", actions=("tool.local_exec",))
        mock_event.auth_context = SimpleNamespace(
            source="im",
            authenticated=True,
            metadata={
                "elevated_instance_tool_actions": tuple(
                    sorted(WEBCHAT_INSTANCE_TOOL_ACTIONS)
                )
            },
        )
        mock_event.subject = SimpleNamespace(kind="im")
        req = ProviderRequest(func_tool=ToolSet([shell]))
        ma_web_search._assemble_request_tool_catalog(
            mock_event,
            req,
            mock_context,
            _catalog_config(computer_use_runtime="local"),
        )
        assert req.func_tool is not None
        assert "astrbot_execute_shell" in req.func_tool.names()


@pytest.mark.asyncio
async def test_unavailable_voice_attachment_degrades_to_text(monkeypatch):
    record = Record(file="missing.amr")
    event = SimpleNamespace(message_obj=SimpleNamespace(message=[record]))
    request = ProviderRequest()

    async def unavailable(_record):
        raise ValueError("missing voice")

    monkeypatch.setattr(Record, "convert_to_file_path", unavailable)

    await agent_media._append_direct_attachments(
        event,
        request,
        ma_config.MainAgentBuildConfig(tool_call_timeout=60),
    )

    assert request.audio_urls == []
    assert [part.text for part in request.extra_user_content_parts] == [
        "[Voice unavailable]"
    ]


@pytest.mark.asyncio
async def test_voice_attachment_propagates_cancellation(monkeypatch):
    record = Record(file="pending.amr")
    event = SimpleNamespace(message_obj=SimpleNamespace(message=[record]))

    monkeypatch.setattr(
        Record,
        "convert_to_file_path",
        AsyncMock(side_effect=asyncio.CancelledError),
    )

    with pytest.raises(asyncio.CancelledError):
        await agent_media._append_direct_attachments(
            event,
            ProviderRequest(),
            ma_config.MainAgentBuildConfig(tool_call_timeout=60),
        )


class TestBuildMainAgent:
    """Tests for build_main_agent function."""

    @pytest.mark.asyncio
    async def test_build_main_agent_basic(
        self, mock_event, mock_context, mock_provider
    ):
        """Test basic main agent building."""
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        assert isinstance(result, ma_builder.MainAgentBuildResult)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_schema_mode", "expect_tool_prompt"),
        [("full", False), ("skills_like", True)],
    )
    async def test_build_main_agent_only_injects_tool_prompt_for_skills_like(
        self,
        mock_event,
        mock_context,
        mock_provider,
        tool_schema_mode,
        expect_tool_prompt,
    ):
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        tmgr = mock_context.get_llm_tool_manager.return_value
        tmgr.get_full_tool_set.return_value = ToolSet([_named_tool("weather")])
        _setup_conversation_for_build(mock_context.conversation_manager)
        req = ProviderRequest(prompt="Hello")
        req.conversation = _new_mock_conversation()

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    tool_schema_mode=tool_schema_mode,
                    add_cron_tools=False,
                ),
                provider=mock_provider,
                req=req,
                apply_reset=False,
            )

        assert result is not None
        try:
            assert result.provider_request.func_tool is not None
            assert "weather" in result.provider_request.func_tool.names()
            system_prompt = result.provider_request.system_prompt or ""
            assert (
                TOOL_CALL_PROMPT_SKILLS_LIKE_MODE in system_prompt
            ) is expect_tool_prompt
            assert "When using tools:" not in system_prompt
        finally:
            if result.reset_coro:
                result.reset_coro.close()

    @pytest.mark.asyncio
    async def test_build_main_agent_defaults_to_chat_model_for_compression(
        self, mock_event, mock_context, mock_provider
    ):
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        mock_runner.reset.assert_awaited_once()
        kwargs = mock_runner.reset.await_args.kwargs
        assert kwargs["llm_compress_provider"] is mock_provider

    @pytest.mark.asyncio
    async def test_missing_compression_provider_does_not_use_chat_model(
        self, mock_event, mock_context, mock_provider
    ):
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        _setup_conversation_for_build(mock_context.conversation_manager)

        with pytest.raises(ValueError, match="missing-summary"):
            await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    llm_compress_provider_id="missing-summary",
                ),
                provider=mock_provider,
            )

    @pytest.mark.asyncio
    async def test_build_main_agent_resolves_fallback_context_limits(
        self, mock_event, mock_context
    ):
        text_provider = MagicMock(spec=Provider)
        text_provider.provider_config = {
            "id": "text-provider",
            "modalities": ["text", "tool_use"],
            "max_context_tokens": 128000,
        }
        text_provider.get_model.return_value = "text-model"

        fb_meta = MagicMock(spec=Provider)
        fb_meta.provider_config = {"id": "fb-meta", "max_context_tokens": 0}
        fb_meta.get_model.return_value = "meta-model"

        mock_context.get_provider_by_id.side_effect = {
            "fb-meta": fb_meta,
        }.get
        mock_context.llm_metadata_catalog.get.side_effect = {
            "meta-model": {"limit": {"context": 163840}},
        }.get
        mock_context.get_using_provider.return_value = text_provider
        mock_context.get_config.return_value = {}
        _setup_conversation_for_build(mock_context.conversation_manager)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    fallback_provider_ids=["fb-meta"],
                    provider_settings={},
                ),
                provider=text_provider,
            )

        assert result is not None
        assert mock_runner.reset.call_args.kwargs["fallback_context_limits"] == {
            "fb-meta": 163840
        }

    @pytest.mark.asyncio
    async def test_build_main_agent_falls_back_from_unloaded_loop_model(
        self, mock_event, mock_context, mock_provider
    ):
        """An unloaded configured loop model still builds on the session model."""
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_id_override="sukaka/not-loaded",
                ),
            )

        assert result is not None
        assert result.provider is mock_provider
        assert mock_event.get_extra(ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY) is None

    @pytest.mark.asyncio
    async def test_build_main_agent_no_provider(self, mock_event, mock_context):
        """Test building main agent when no provider is available."""
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.side_effect = ValueError("No provider")

        result = await ma_builder.build_main_agent(
            event=mock_event,
            plugin_context=mock_context,
            config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_build_main_agent_with_command_prefixed_message(
        self, mock_event, mock_context, mock_provider
    ):
        """Building the main agent still succeeds for a command-prefixed message."""
        mock_event.message_str = "/command"
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None

    @pytest.mark.asyncio
    async def test_build_main_agent_without_command_prefix(
        self, mock_event, mock_context, mock_provider
    ):
        """Routing owns LLM access; a missing extra prefix no longer blocks build."""
        mock_event.message_str = "hello"
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner
            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("quoted", [False, True])
    async def test_build_main_agent_with_images(
        self, mock_event, mock_context, mock_provider, tmp_path, monkeypatch, quoted
    ):
        """Keep original attachment paths in labels after provider JPEG preparation."""
        from PIL import Image as PILImage

        from astrbot.core.utils import media_utils

        monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
        source_path = tmp_path / "image.jpg"
        PILImage.new("RGB", (8, 8), (255, 0, 0)).save(source_path)
        image = Image.fromFileSystem(str(source_path))
        mock_event.message_obj.message = (
            [Reply(id="reply-1", chain=[image])] if quoted else [image]
        )
        mock_event.track_temporary_local_file = MagicMock()

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_settings={"image_compress_enabled": True},
                ),
            )

        assert result is not None
        request = result.provider_request
        label = "Image Attachment in quoted message" if quoted else "Image Attachment"
        assert f"[{label}: path {source_path}]" in [
            part.text
            for part in request.extra_user_content_parts
            if hasattr(part, "text")
        ]
        assert source_path.exists()
        assert all(str(url).startswith("data:image/jpeg") for url in request.image_urls)

    @pytest.mark.asyncio
    async def test_build_main_agent_can_defer_image_preparation(
        self, mock_event, mock_context, mock_provider, tmp_path, monkeypatch
    ):
        from PIL import Image as PILImage

        from astrbot.core.utils import media_utils

        monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
        source_path = tmp_path / "image.png"
        PILImage.new("RGB", (8, 8), (255, 0, 0)).save(source_path)
        mock_event.message_obj.message = [Image.fromFileSystem(str(source_path))]
        mock_event.track_temporary_local_file = MagicMock()
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner
            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_settings={"image_compress_enabled": True},
                ),
                apply_reset=False,
                prepare_request=False,
            )

        assert result is not None
        try:
            assert result.provider_request.image_urls == [str(source_path)]
        finally:
            if result.reset_coro:
                result.reset_coro.close()

    @pytest.mark.asyncio
    async def test_build_main_agent_skips_caption_when_main_provider_supports_images(
        self, mock_event, mock_context, mock_provider, tmp_path, monkeypatch
    ):
        """Test image-capable chat providers receive quoted images directly."""
        from PIL import Image as PILImage

        import astrbot.core.utils.media_utils as media_utils

        quoted_path = tmp_path / "quoted.jpg"
        PILImage.new("RGB", (8, 8), (20, 40, 60)).save(quoted_path)
        monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
        mock_image = Image(file=quoted_path.as_uri())
        mock_reply = Reply(
            id="reply-1",
            chain=[Plain(text="quoted text"), mock_image],
            sender_nickname="",
            message_str="quoted text",
        )
        mock_event.message_obj.message = [Plain(text="Hello"), mock_reply]

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
            patch.object(
                Image,
                "convert_to_file_path",
                AsyncMock(return_value=str(quoted_path)),
            ),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_settings={
                        "default_image_caption_provider_id": "caption-provider",
                    },
                ),
                provider=mock_provider,
            )

        assert result is not None
        assert result.provider_request.image_urls
        assert all(
            url.startswith("data:image/jpeg;base64,")
            for url in result.provider_request.image_urls
        )
        assert not any(
            "image omitted" in part.text
            for part in result.provider_request.extra_user_content_parts
        )
        assert not any(
            "Image Caption" in part.text or "<image_caption>" in part.text
            for part in result.provider_request.extra_user_content_parts
        )
        mock_provider.text_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_main_agent_does_not_caption_quoted_image_twice(
        self, mock_event, mock_context
    ):
        """Quoted images should not be captioned again after request image captioning."""
        text_provider = MagicMock(spec=Provider)
        text_provider.provider_config = {
            "id": "text-provider",
            "modalities": ["text", "tool_use"],
        }
        text_provider.get_model.return_value = "text-model"

        caption_provider = MagicMock(spec=Provider)
        caption_provider.text_chat = AsyncMock(
            return_value=MagicMock(completion_text="quoted image caption")
        )

        mock_reply = Reply(
            id="reply-1",
            chain=[Plain(text="quoted text"), Image(file="file:///tmp/quoted.jpg")],
            sender_nickname="Alice",
            message_str="quoted text",
        )
        mock_event.message_obj.message = [Plain(text="Hello"), mock_reply]

        mock_context.get_provider_by_id.return_value = caption_provider
        mock_context.get_using_provider.return_value = text_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
            patch.object(
                Image,
                "convert_to_file_path",
                AsyncMock(return_value="/tmp/quoted.jpg"),
            ),
            patch(
                "astrbot.core.agent_media._compress_image_for_provider",
                AsyncMock(side_effect=lambda path, _settings: [path]),
            ),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_settings={
                        "default_image_caption_provider_id": "caption-provider",
                    },
                ),
                provider=text_provider,
            )

        assert result is not None
        assert caption_provider.text_chat.await_count == 1

        extra_text = "\n".join(
            part.text for part in result.provider_request.extra_user_content_parts
        )
        assert "<image_caption>quoted image caption</image_caption>" in extra_text
        assert "[Image Caption in quoted message]" not in extra_text

    @pytest.mark.asyncio
    async def test_build_main_agent_does_not_retry_quoted_image_caption_when_empty(
        self, mock_event, mock_context
    ):
        """Quoted images already sent to image captioning should not be retried."""
        text_provider = MagicMock(spec=Provider)
        text_provider.provider_config = {
            "id": "text-provider",
            "modalities": ["text", "tool_use"],
        }
        text_provider.get_model.return_value = "text-model"

        caption_provider = MagicMock(spec=Provider)
        caption_provider.text_chat = AsyncMock(
            return_value=MagicMock(completion_text="")
        )

        mock_reply = Reply(
            id="reply-1",
            chain=[Plain(text="quoted text"), Image(file="file:///tmp/quoted.jpg")],
            sender_nickname="Alice",
            message_str="quoted text",
        )
        mock_event.message_obj.message = [Plain(text="Hello"), mock_reply]

        mock_context.get_provider_by_id.return_value = caption_provider
        mock_context.get_using_provider.return_value = text_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
            patch.object(
                Image,
                "convert_to_file_path",
                AsyncMock(return_value="/tmp/quoted.jpg"),
            ),
            patch(
                "astrbot.core.agent_media._compress_image_for_provider",
                AsyncMock(side_effect=lambda path, _settings: [path]),
            ),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    provider_settings={
                        "default_image_caption_provider_id": "caption-provider",
                    },
                ),
                provider=text_provider,
            )

        assert result is not None
        assert caption_provider.text_chat.await_count == 1

        extra_text = "\n".join(
            part.text for part in result.provider_request.extra_user_content_parts
        )
        assert "<image_caption>" not in extra_text
        assert "[Image Caption in quoted message]" not in extra_text

    @pytest.mark.asyncio
    async def test_build_main_agent_uses_image_fallback_provider(
        self, mock_event, mock_context
    ):
        """Test image requests use a fallback provider that supports images."""
        text_provider = MagicMock(spec=Provider)
        text_provider.provider_config = {
            "id": "text-provider",
            "modalities": ["text", "tool_use"],
            "max_context_tokens": 128000,
        }
        text_provider.get_model.return_value = "text-model"

        image_provider = MagicMock(spec=Provider)
        image_provider.provider_config = {
            "id": "image-provider",
            "modalities": ["text", "image", "tool_use"],
            "max_context_tokens": 128000,
        }
        image_provider.get_model.return_value = "image-model"

        req = ProviderRequest(
            prompt="describe this",
            image_urls=["/tmp/image.jpg"],
            model="text-model",
        )
        mock_context.get_provider_by_id.side_effect = lambda provider_id: (
            image_provider if provider_id == "image-provider" else None
        )
        mock_context.get_config.return_value = {}

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    llm_safety_mode=False,
                    computer_use_runtime="none",
                    add_cron_tools=False,
                    fallback_provider_ids=["image-provider"],
                    provider_settings={},
                ),
                provider=text_provider,
                req=req,
            )

        assert result is not None
        assert result.provider is image_provider
        assert req.image_urls == ["/tmp/image.jpg"]
        assert result.provider_request.image_urls == []
        assert any(
            "image omitted" in part.text
            for part in result.provider_request.extra_user_content_parts
        )
        assert result.provider_request.model is None
        assert mock_runner.reset.call_args.kwargs["provider"] is image_provider
        assert mock_runner.reset.call_args.kwargs["fallback_providers"] == []

    @pytest.mark.asyncio
    async def test_build_main_agent_keeps_text_provider_without_image_fallback(
        self, mock_event, mock_context
    ):
        """Test image requests fall back to existing sanitizing when no image provider exists."""
        text_provider = MagicMock(spec=Provider)
        text_provider.provider_config = {
            "id": "text-provider",
            "modalities": ["text", "tool_use"],
            "max_context_tokens": 128000,
        }
        text_provider.get_model.return_value = "text-model"

        req = ProviderRequest(
            prompt="describe this",
            image_urls=["/tmp/image.jpg"],
        )
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_config.return_value = {}

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(
                    tool_call_timeout=60,
                    llm_safety_mode=False,
                    computer_use_runtime="none",
                    add_cron_tools=False,
                    fallback_provider_ids=["missing-provider"],
                    provider_settings={},
                ),
                provider=text_provider,
                req=req,
            )

        assert result is not None
        assert result.provider is text_provider
        assert req.image_urls == ["/tmp/image.jpg"]
        assert result.provider_request.image_urls == []
        assert any(
            "image omitted" in part.text
            for part in result.provider_request.extra_user_content_parts
        )
        assert mock_runner.reset.call_args.kwargs["provider"] is text_provider

    @pytest.mark.asyncio
    async def test_build_main_agent_with_video_attachment(
        self, mock_event, mock_context, mock_provider
    ):
        """Test building main agent with video attachments."""
        mock_video = Video(file="file:///path/to/video.mp4")
        mock_event.message_obj.message = [mock_video]

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        assert [
            part.text for part in result.provider_request.extra_user_content_parts
        ] == ["[Video Attachment: name video.mp4, path /path/to/video.mp4]"]

    @pytest.mark.asyncio
    async def test_build_main_agent_with_quoted_video_attachment(
        self, mock_event, mock_context, mock_provider
    ):
        """Test building main agent with quoted video attachments."""
        mock_video = Video(file="file:///path/to/quoted-video.mp4")
        mock_reply = Reply(
            id="reply-1",
            chain=[mock_video],
            sender_nickname="",
            message_str="quoted message",
        )
        mock_event.message_obj.message = [Plain(text="Hello"), mock_reply]

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        assert (
            "[Video Attachment in quoted message: "
            "name quoted-video.mp4, path /path/to/quoted-video.mp4]"
        ) in [part.text for part in result.provider_request.extra_user_content_parts]

    @pytest.mark.asyncio
    async def test_build_main_agent_preserves_quoted_video_when_conversion_fails(
        self, mock_event, mock_context, mock_provider
    ):
        """Test quoted video failures preserve the ref without error logging."""
        mock_video = Video(file="file:///path/to/direct.mp4")
        mock_quoted_video = Video(file="file:///path/to/quoted.mp4")
        mock_reply = Reply(
            id="reply-1",
            chain=[mock_quoted_video],
            sender_nickname="",
            message_str="quoted message",
        )
        mock_event.message_obj.message = [mock_video, mock_reply]

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        async def _raise_video_conversion_error(self):
            if self.file.endswith("direct.mp4"):
                raise RuntimeError("direct")
            raise RuntimeError("quoted")

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
            patch("astrbot.core.agent_media.logger") as mock_logger,
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.retrieve_knowledge_base",
                AsyncMock(return_value=None),
            ),
            patch.object(
                Video,
                "convert_to_file_path",
                AsyncMock(side_effect=_raise_video_conversion_error),
            ),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        extra_texts = [
            part.text for part in result.provider_request.extra_user_content_parts
        ]
        assert (
            "[Video Attachment in quoted message: "
            "name quoted.mp4, ref file:///path/to/quoted.mp4]"
        ) in extra_texts
        assert not any("[Video Attachment: name" in part for part in extra_texts)
        assert mock_logger.error.call_count == 1
        assert (
            "Error processing video attachment"
            in mock_logger.error.call_args_list[0][0][0]
        )
        assert not any(
            "Error processing quoted video attachment" in call[0][0]
            for call in mock_logger.error.call_args_list
        )

    @pytest.mark.asyncio
    async def test_build_main_agent_no_prompt_no_images(
        self, mock_event, mock_context, mock_provider
    ):
        """Test building main agent returns None when no prompt or images."""
        mock_event.message_str = ""
        mock_event.message_obj.message = []

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        result = await ma_builder.build_main_agent(
            event=mock_event,
            plugin_context=mock_context,
            config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_prepare_request_for_agent_uses_json_card_summary(
        self, mock_event, mock_context, mock_provider
    ):
        card_data = {"meta": {"news": {"title": "News"}}}
        mock_event.message_str = ""
        mock_event.message_obj.message = [Json(data=card_data)]
        req = ProviderRequest(prompt="")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            llm_safety_mode=False,
            computer_use_runtime="none",
        )

        with (
            patch.object(ma_request, "_decorate_llm_request", AsyncMock()),
            patch.object(ma_knowledge_base, "_apply_kb", AsyncMock()),
        ):
            ok = await ma_request._prepare_request_for_agent(
                mock_event,
                req,
                mock_context,
                config,
                mock_provider,
            )

        assert ok is True
        assert req.prompt == "[Shared Card: Title: News]"
        assert json.dumps(card_data) not in req.prompt

    @pytest.mark.asyncio
    async def test_prepare_request_for_agent_skips_truly_empty_message(
        self, mock_event, mock_context, mock_provider
    ):
        mock_event.message_str = ""
        mock_event.message_obj.message = []
        req = ProviderRequest(prompt="")
        config = ma_config.MainAgentBuildConfig(tool_call_timeout=60)

        ok = await ma_request._prepare_request_for_agent(
            mock_event,
            req,
            mock_context,
            config,
            mock_provider,
        )

        assert ok is False
        assert not req.prompt

    @pytest.mark.asyncio
    async def test_prepare_request_for_agent_reads_tool_history_policy(
        self, mock_event, mock_context, mock_provider
    ):
        req = ProviderRequest(prompt="hello")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            llm_safety_mode=False,
            computer_use_runtime="none",
            provider_settings={
                "tool_history_policy": {
                    "mode": "compact_consumed",
                    "placeholder": "[stale]",
                    "compress_old_turns": True,
                    "keep_recent_turns": 0,
                    "compress_batch_size": -3,
                }
            },
        )

        with (
            patch.object(ma_request, "_decorate_llm_request", AsyncMock()),
            patch.object(ma_knowledge_base, "_apply_kb", AsyncMock()),
            patch.object(
                ma_request.web_search, "_assemble_request_tool_catalog", MagicMock()
            ),
            patch.object(
                ma_request.computer_use, "_apply_btw_work_loop_prompt", MagicMock()
            ),
        ):
            ok = await ma_request._prepare_request_for_agent(
                mock_event,
                req,
                mock_context,
                config,
                mock_provider,
            )

        assert ok is True
        assert req.tool_history_mode == "compact_consumed"
        assert req.tool_history_placeholder == "[stale]"
        assert req.compress_old_turns is True
        assert req.compress_keep_recent_turns == 1
        assert req.compress_batch_size == 1

    @pytest.mark.asyncio
    async def test_prepare_request_for_agent_defaults_tool_history_policy_off(
        self, mock_event, mock_context, mock_provider
    ):
        req = ProviderRequest(prompt="hello")
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            llm_safety_mode=False,
            computer_use_runtime="none",
            provider_settings={"tool_history_policy": {"compress_old_turns": "true"}},
        )

        with (
            patch.object(ma_request, "_decorate_llm_request", AsyncMock()),
            patch.object(ma_knowledge_base, "_apply_kb", AsyncMock()),
            patch.object(
                ma_request.web_search, "_assemble_request_tool_catalog", MagicMock()
            ),
            patch.object(
                ma_request.computer_use, "_apply_btw_work_loop_prompt", MagicMock()
            ),
        ):
            await ma_request._prepare_request_for_agent(
                mock_event,
                req,
                mock_context,
                config,
                mock_provider,
            )

        assert req.compress_old_turns is False
        assert req.compress_keep_recent_turns == 3
        assert req.compress_batch_size == 5

    @pytest.mark.asyncio
    async def test_build_main_agent_json_card_prompt(
        self, mock_event, mock_context, mock_provider
    ):
        mock_event.message_str = ""
        mock_event.message_obj.message = [
            Json(data={"meta": {"news": {"title": "News"}}})
        ]
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            )

        assert result is not None
        assert "[Shared Card: Title: News]" in result.provider_request.prompt
        assert '{"meta"' not in result.provider_request.prompt

    @pytest.mark.asyncio
    async def test_build_main_agent_apply_reset_false(
        self, mock_event, mock_context, mock_provider
    ):
        """Test building main agent without applying reset."""
        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}

        conv_mgr = mock_context.conversation_manager
        _setup_conversation_for_build(conv_mgr)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
                apply_reset=False,
            )

        assert result is not None
        assert result.reset_coro is not None
        mock_runner.reset.assert_called_once()
        result.reset_coro.close()

    @pytest.mark.asyncio
    async def test_build_main_agent_with_existing_request(
        self, mock_event, mock_context, mock_provider
    ):
        """Test building main agent with existing ProviderRequest."""
        existing_req = ProviderRequest(prompt="Existing prompt")
        mock_event.get_extra.side_effect = lambda k: (
            existing_req if k == "provider_request" else None
        )

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
                provider=mock_provider,
                req=existing_req,
            )

        assert result is not None
        assert existing_req == ProviderRequest(prompt="Existing prompt")
        assert result.provider_request is not existing_req
        assert result.provider_request.prompt == "Existing prompt"

    @pytest.mark.asyncio
    async def test_build_main_agent_refreshes_queued_conversation_history(
        self, mock_event, mock_context, mock_provider
    ):
        """Queued handler requests reload current history before the LLM call."""
        stale_conv = MagicMock(spec=Conversation)
        stale_conv.cid = "conv-id"
        stale_conv.prompt_id = None
        stale_conv.history = json.dumps([{"role": "user", "content": "old"}])
        refreshed_conv = MagicMock(spec=Conversation)
        refreshed_conv.cid = "conv-id"
        refreshed_conv.prompt_id = None
        refreshed_conv.history = json.dumps(
            [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "reply while queued"},
            ]
        )
        queued_req = ProviderRequest(prompt="Hello")
        queued_req.conversation = stale_conv
        mock_event.set_extra("provider_request", queued_req)

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        conv_mgr = mock_context.conversation_manager
        conv_mgr.get_conversation = AsyncMock(return_value=refreshed_conv)

        with (
            patch(
                "astrbot.core.astr_agent_runtime.main_agent.builder.AgentRunner"
            ) as mock_runner_cls,
            patch("astrbot.core.astr_agent_runtime.context.AstrAgentContext"),
        ):
            mock_runner = MagicMock()
            mock_runner.reset = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            result = await ma_builder.build_main_agent(
                event=mock_event,
                plugin_context=mock_context,
                config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
                provider=mock_provider,
            )

        assert result is not None
        conv_mgr.get_conversation.assert_awaited_once_with(
            mock_event.unified_msg_origin, "conv-id"
        )
        stored_contexts = [
            json.dumps(item, ensure_ascii=False)
            for item in result.provider_request.contexts
        ]
        assert any("reply while queued" in item for item in stored_contexts)

    @pytest.mark.asyncio
    async def test_build_main_agent_queued_missing_conversation_sets_error(
        self, mock_event, mock_context, mock_provider
    ):
        """A queued request for a deleted conversation fails with a user error."""
        stale_conv = MagicMock(spec=Conversation)
        stale_conv.cid = "conv-id"
        stale_conv.prompt_id = None
        stale_conv.history = "[]"
        queued_req = ProviderRequest(prompt="Hello")
        queued_req.conversation = stale_conv
        mock_event.set_extra("provider_request", queued_req)

        mock_context.get_provider_by_id.return_value = None
        mock_context.get_using_provider.return_value = mock_provider
        mock_context.get_config.return_value = {}
        mock_context.conversation_manager.get_conversation = AsyncMock(
            return_value=None
        )

        result = await ma_builder.build_main_agent(
            event=mock_event,
            plugin_context=mock_context,
            config=ma_config.MainAgentBuildConfig(tool_call_timeout=60),
            provider=mock_provider,
        )

        assert result is None
        assert mock_event.get_extra(ma_config.LLM_ERROR_MESSAGE_EXTRA_KEY)


class TestHandleWebchat:
    """Tests for _handle_webchat function."""

    @pytest.mark.asyncio
    async def test_handle_webchat_generates_title(self, mock_event):
        """Test generating title for webchat session without display name."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="What is machine learning?")
        prov = MagicMock(spec=Provider)
        llm_response = MagicMock()
        llm_response.completion_text = "Machine Learning Introduction"
        prov.text_chat = AsyncMock(return_value=llm_response)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.get_platform_session_by_id.assert_called_once_with(
            "webchat-session-123"
        )
        mock_db.update_platform_session.assert_called_once_with(
            session_id="webchat-session-123",
            display_name="Machine Learning Introduction",
        )

    @pytest.mark.asyncio
    async def test_handle_webchat_no_user_prompt(self, mock_event):
        """Test that title generation is skipped when no user prompt."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt=None)
        prov = MagicMock(spec=Provider)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        prov.text_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_empty_user_prompt(self, mock_event):
        """Test that title generation is skipped when user prompt is empty."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="")
        prov = MagicMock(spec=Provider)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        prov.text_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_session_already_has_display_name(self, mock_event):
        """Test that title generation is skipped when session already has display name."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="What is AI?")
        prov = MagicMock(spec=Provider)

        mock_session = MagicMock()
        mock_session.display_name = "Existing Title"

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        prov.text_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_no_session_found(self, mock_event):
        """Test that title generation is skipped when session is not found."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="What is AI?")
        prov = MagicMock(spec=Provider)

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=None)

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        prov.text_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_llm_returns_none_title(self, mock_event):
        """Test that title is not updated when LLM returns <None>."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="hi")
        prov = MagicMock(spec=Provider)
        llm_response = MagicMock()
        llm_response.completion_text = "<None>"
        prov.text_chat = AsyncMock(return_value=llm_response)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.update_platform_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_llm_returns_empty_title(self, mock_event):
        """Test that title is not updated when LLM returns empty string."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="hello")
        prov = MagicMock(spec=Provider)
        llm_response = MagicMock()
        llm_response.completion_text = "   "
        prov.text_chat = AsyncMock(return_value=llm_response)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.update_platform_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_llm_returns_none_response(self, mock_event):
        """Test handling when LLM returns None response."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="test question")
        prov = MagicMock(spec=Provider)
        prov.text_chat = AsyncMock(return_value=None)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.update_platform_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_llm_returns_no_completion_text(self, mock_event):
        """Test handling when LLM response has no completion_text."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="test question")
        prov = MagicMock(spec=Provider)
        llm_response = MagicMock()
        llm_response.completion_text = None
        prov.text_chat = AsyncMock(return_value=llm_response)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.update_platform_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_webchat_strips_title_whitespace(self, mock_event):
        """Test that generated title has whitespace stripped."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="What is Python?")
        prov = MagicMock(spec=Provider)
        llm_response = MagicMock()
        llm_response.completion_text = "  Python Programming Guide  "
        prov.text_chat = AsyncMock(return_value=llm_response)

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()

        await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_db.update_platform_session.assert_called_once_with(
            session_id="webchat-session-123",
            display_name="Python Programming Guide",
        )

    @pytest.mark.asyncio
    async def test_handle_webchat_provider_exception_is_handled(self, mock_event):
        """Test that provider exception during title generation is handled."""
        mock_event.session_id = "platform!webchat-session-123"

        req = ProviderRequest(prompt="What is Python?")
        prov = MagicMock(spec=Provider)
        prov.text_chat = AsyncMock(side_effect=RuntimeError("provider failed"))

        mock_session = MagicMock()
        mock_session.display_name = None

        mock_db = MagicMock()
        mock_db.get_platform_session_by_id = AsyncMock(return_value=mock_session)
        mock_db.update_platform_session = AsyncMock()
        with patch(
            "astrbot.core.astr_agent_runtime.main_agent.builder.logger"
        ) as mock_logger:
            await ma_builder._handle_webchat(mock_event, req, prov, mock_db)

        mock_logger.exception.assert_called_once()
        mock_db.update_platform_session.assert_not_called()


class TestApplyLlmSafetyMode:
    """Tests for _apply_llm_safety_mode function."""

    def test_apply_llm_safety_mode_system_prompt_strategy(self):
        """Test applying safety mode with system_prompt strategy."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            llm_safety_mode=True,
            safety_mode_strategy="system_prompt",
        )
        req = ProviderRequest(prompt="Test", system_prompt="Original prompt")

        ma_persona._apply_llm_safety_mode(config, req)

        assert "You are running in Safe Mode" in req.system_prompt
        assert "Original prompt" in req.system_prompt

    def test_apply_llm_safety_mode_prepends_safety_prompt(self):
        """Test that safety prompt is prepended before original system prompt."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            safety_mode_strategy="system_prompt",
        )
        req = ProviderRequest(prompt="Test", system_prompt="My custom prompt")

        ma_persona._apply_llm_safety_mode(config, req)

        assert req.system_prompt.startswith("You are running in Safe Mode")
        assert "My custom prompt" in req.system_prompt

    def test_apply_llm_safety_mode_with_none_system_prompt(self):
        """Test applying safety mode when original system_prompt is None."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            safety_mode_strategy="system_prompt",
        )
        req = ProviderRequest(prompt="Test", system_prompt=None)

        ma_persona._apply_llm_safety_mode(config, req)

        assert "You are running in Safe Mode" in req.system_prompt

    def test_apply_llm_safety_mode_unsupported_strategy(self):
        """Test that unsupported strategy logs warning and does nothing."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            safety_mode_strategy="unsupported_strategy",
        )
        req = ProviderRequest(prompt="Test", system_prompt="Original")

        with patch(
            "astrbot.core.astr_agent_runtime.main_agent.persona.logger"
        ) as mock_logger:
            ma_persona._apply_llm_safety_mode(config, req)

        mock_logger.warning.assert_called_once()
        assert (
            "Unsupported llm_safety_mode strategy"
            in mock_logger.warning.call_args[0][0]
        )
        assert req.system_prompt == "Original"

    def test_apply_llm_safety_mode_empty_system_prompt(self):
        """Test applying safety mode when original system_prompt is empty."""
        config = ma_config.MainAgentBuildConfig(
            tool_call_timeout=60,
            safety_mode_strategy="system_prompt",
        )
        req = ProviderRequest(prompt="Test", system_prompt="")

        ma_persona._apply_llm_safety_mode(config, req)

        assert "You are running in Safe Mode" in req.system_prompt
