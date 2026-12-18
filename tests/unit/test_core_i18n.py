from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.astrbot.i18n import MESSAGES as ASTRBOT_MESSAGES
from astrbot.builtin_stars.builtin_commands.commands.help import HelpCommand
from astrbot.core.execution_context import CoreExecutionContext
from astrbot.core.i18n import CORE_MESSAGES, get_config_locale, translate
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.runtime_catalogs import RuntimeCatalogs
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.plugin_context import (
    ConfigurationCapability,
    I18nCapability,
    PluginContext,
)
from astrbot.core.star.star import StarMetadata
from tests.unit.builtin_command_fakes import FakeI18n
from tests.unit.test_builtin_command_extensions import DummyEvent


class _FakePreferences:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], object] = {}

    async def session_get(self, umo, key, default=None):
        return self.values.get((umo, key), default)


def test_get_config_locale_accepts_supported_and_falls_back():
    assert get_config_locale({"platform_settings": {"locale": "en-US"}}) == "en-US"
    assert get_config_locale({"platform_settings": {"locale": "zh-CN"}}) == "zh-CN"
    assert get_config_locale({}) == "zh-CN"
    assert get_config_locale({"platform_settings": None}) == "zh-CN"
    assert get_config_locale({"platform_settings": {"locale": "ja-JP"}}) == "zh-CN"
    assert get_config_locale({"platform_settings": {"locale": 1}}) == "zh-CN"


def test_translate_formats_localized_core_messages():
    assert translate("tool_call", "zh-CN", name="search") == "🔨 调用工具: search"
    assert translate("tool_call_pending", "zh-CN") == "🔨 调用工具..."
    assert translate("tool_result", "en-US", result="ok") == "📎 Result: ok"
    assert (
        translate("llm_response_error", "en-US", detail="boom")
        == "LLM response error: boom"
    )
    assert translate("reasoning", "en-US", content="step") == (
        "🤔 Thinking: step\n\n────\n"
    )
    assert translate("command_failed", "unknown") == "指令处理失败，请稍后重试。"
    assert translate("kb_context_header", "en-US") == (
        "Here is the relevant knowledge base content. Please refer to this "
        "information when answering the user's question:\n"
    )
    assert (
        translate(
            "kb_context_item",
            "zh-CN",
            index=1,
            kb_name="KB",
            doc_name="doc.md",
            content="body",
            score=0.5,
        )
        == "【知识 1】\n来源: KB / doc.md\n内容: body\n相关度: 0.50\n"
    )
    assert translate("dify_image_default_prompt", "en-US") == (
        "Please describe this image."
    )
    assert translate("gemini_image_fallback", "en-US") == "Here is the image."
    assert set(CORE_MESSAGES["en-US"]) == set(CORE_MESSAGES["zh-CN"])


@pytest.mark.asyncio
async def test_execution_context_locale_uses_default_and_profile():
    context = CoreExecutionContext.__new__(CoreExecutionContext)
    context._config = {"platform_settings": {"locale": "en-US"}}
    context.astrbot_config_mgr = SimpleNamespace(
        get_conf=lambda umo: {"platform_settings": {"locale": "zh-CN"}}
    )

    assert await context.get_locale() == "en-US"
    assert await context.get_locale("napcat:FriendMessage:1") == "zh-CN"


@pytest.mark.asyncio
async def test_execution_context_locale_uses_active_message_session():
    context = CoreExecutionContext.__new__(CoreExecutionContext)
    context._config = {"platform_settings": {"locale": "en-US"}}
    context.astrbot_config_mgr = SimpleNamespace(
        get_conf=lambda umo: {"platform_settings": {"locale": "zh-CN"}}
    )
    event = SimpleNamespace(
        _execution_active=True,
        unified_msg_origin="napcat:FriendMessage:1",
    )
    token = current_message_event.set(event)
    try:
        assert await context.get_locale() == "zh-CN"
    finally:
        current_message_event.reset(token)


@pytest.mark.asyncio
async def test_execution_session_locale_uses_preference_then_config():
    context = CoreExecutionContext.__new__(CoreExecutionContext)
    context._config = {"platform_settings": {"locale": "en-US"}}
    context.astrbot_config_mgr = SimpleNamespace(
        get_conf=lambda umo: {"platform_settings": {"locale": "zh-CN"}}
    )
    context.preferences = SimpleNamespace(session_get=AsyncMock(return_value=None))

    assert await context._session_locale("umo") == "zh-CN"

    context.preferences.session_get = AsyncMock(return_value="en-US")
    assert await context._session_locale("umo") == "en-US"


@pytest.mark.asyncio
async def test_plugin_context_locale_uses_default_and_profile():
    context = PluginContext.__new__(PluginContext)
    context.config = ConfigurationCapability(
        {"platform_settings": {"locale": "en-US"}},
        SimpleNamespace(
            get_conf=lambda umo: {"platform_settings": {"locale": "zh-CN"}}
        ),
    )

    assert await context.get_locale() == "en-US"
    assert await context.get_locale("napcat:FriendMessage:1") == "zh-CN"


@pytest.mark.asyncio
async def test_plugin_context_locale_uses_active_message_session():
    context = PluginContext.__new__(PluginContext)
    context.config = ConfigurationCapability(
        {"platform_settings": {"locale": "en-US"}},
        SimpleNamespace(
            get_conf=lambda umo: {"platform_settings": {"locale": "zh-CN"}}
        ),
    )
    event = SimpleNamespace(
        _execution_active=True,
        unified_msg_origin="napcat:FriendMessage:1",
    )
    token = current_message_event.set(event)
    try:
        assert await context.get_locale() == "zh-CN"
    finally:
        current_message_event.reset(token)


@pytest.mark.asyncio
async def test_i18n_capability_uses_config_locale_and_preserves_it_for_plugin():
    catalogs = RuntimeCatalogs()
    catalogs.plugins.publish(
        StarMetadata(
            name="demo",
            author="tester",
            module_path="plugin.demo",
            i18n={
                "zh-CN": {"commands": {"hello": "你好"}},
                "en-US": {"commands": {"hello": "Hello"}},
            },
        )
    )
    config = ConfigurationCapability(
        {"platform_settings": {"locale": "zh-CN"}},
        SimpleNamespace(
            get_conf=lambda umo: {"platform_settings": {"locale": "en-US"}}
        ),
    )
    preferences = _FakePreferences()
    capability = I18nCapability(catalogs, preferences, "tester/demo", config=config)
    event = DummyEvent(message_str="x")

    assert await capability.t(None, "hello") == "你好"
    assert await capability.t(event, "hello") == "Hello"

    scoped = capability.for_plugin("tester/demo")
    assert await scoped.t(None, "hello") == "你好"
    assert await scoped.t(event, "hello") == "Hello"

    event.extras["locale"] = "zh-CN"
    assert await capability.t(event, "hello") == "你好"
    preferences.values[(event.unified_msg_origin, "locale")] = "en-US"
    event.extras.pop("locale")
    assert await capability.t(event, "hello") == "Hello"


@pytest.mark.asyncio
async def test_help_command_localizes_builtin_descriptions():
    async def list_commands():
        return [
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "name",
                "module_path": "astrbot.builtin_stars.builtin_commands.main",
                "handler_name": "session_name",
                "description": "raw description",
                "sub_commands": [
                    {
                        "enabled": True,
                        "effective_command": "name set",
                        "module_path": "astrbot.builtin_stars.builtin_commands.main",
                        "handler_name": "session_info",
                        "description": "raw sub description",
                    }
                ],
            },
            {
                "reserved": True,
                "enabled": True,
                "type": "command",
                "parent_signature": None,
                "effective_command": "custom",
                "module_path": "data.plugins.custom.main",
                "handler_name": "custom",
                "description": "Plugin description",
            },
        ]

    command = HelpCommand(
        SimpleNamespace(
            i18n=FakeI18n(),
            runtime_info=SimpleNamespace(commands=list_commands),
        )
    )
    event = SimpleNamespace(extras={}, get_extra=lambda key: event.extras.get(key))

    lines = await command._build_reserved_commands(event)

    assert lines == [
        (
            "/name",
            " - Show, set, or clear the display name for a session",
        ),
        (
            "  /name set",
            " - Show IDs and metadata for the current or selected session",
        ),
        ("/custom", " - Plugin description"),
    ]

    event.extras["locale"] = "zh-CN"
    lines = await command._build_reserved_commands(event)
    assert lines[0][1] == " - 查看、设置或清除会话显示名称"
    assert lines[2][1] == " - Plugin description"


def test_command_group_tree_localizes_no_parameters():
    group = CommandGroupFilter("demo")
    group.add_sub_command_filter(CommandFilter("ping"))

    assert "(无参数指令)" in group.print_cmd_tree(
        group.sub_command_filters,
        cfg={"platform_settings": {"locale": "zh-CN"}},
    )
    assert "(No parameters)" in group.print_cmd_tree(
        group.sub_command_filters,
        cfg={"platform_settings": {"locale": "en-US"}},
    )


def test_builtin_astrbot_messages_are_bilingual():
    assert ASTRBOT_MESSAGES["zh-CN"]["empty_mention"] == "想要问什么呢？😄"
    assert ASTRBOT_MESSAGES["en-US"]["empty_mention"] == (
        "What would you like to ask? 😄"
    )
    assert ASTRBOT_MESSAGES["en-US"]["error"].format(detail="boom") == (
        "An error occurred. Please contact an administrator: boom"
    )
    assert "指令前缀" in ASTRBOT_MESSAGES["zh-CN"]["empty_mention_prompt"]
    assert ASTRBOT_MESSAGES["en-US"]["empty_mention_prompt"].startswith(
        "Note: You are chatting with a user on social media."
    )
    assert ASTRBOT_MESSAGES["en-US"]["empty_mention_prompt"].endswith(
        "Output only your reply to the user and nothing else."
    )
