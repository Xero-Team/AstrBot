import asyncio
from types import SimpleNamespace

import pytest

from astrbot.core.agent.mcp_wire_types import CallToolResult, TextContent
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.astr_agent_runtime.tools.message_tools import (
    GetGroupMessageHistoryTool,
)
from astrbot.core.content_moderation import (
    TOOL_RESULT_REMOVED_NOTICE,
    ContentModerator,
    get_content_moderator,
)
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager


def _content_safety_config(*keywords: str) -> dict:
    return {
        "content_safety": {
            "internal_keywords": {"enable": True, "extra_keywords": list(keywords)},
            "baidu_aip": {
                "enable": False,
                "app_id": "",
                "api_key": "",
                "secret_key": "",
            },
        }
    }


class _BlockingSelector:
    def __init__(self) -> None:
        self.enabled_strategies = [object()]
        self.unavailable = False

    async def check(self, content: str) -> tuple[bool, str]:
        if "badword" in content:
            return False, "matched badword"
        return True, ""


@pytest.mark.asyncio
async def test_moderator_filters_each_item_independently():
    moderator = get_content_moderator(_content_safety_config("badword"))
    assert moderator is not None

    filtered, removed = await moderator.filter_texts(
        ["safe one", "badword here", "safe two"]
    )

    assert filtered == ["safe one", None, "safe two"]
    assert removed == 1


@pytest.mark.asyncio
async def test_moderator_times_out_to_explicit_fail_closed_verdict():
    class _SlowSelector:
        enabled_strategies = [object()]
        unavailable = False

        async def check(self, content: str) -> tuple[bool, str]:
            await asyncio.sleep(10)
            return True, ""

    moderator = ContentModerator(_SlowSelector(), timeout=0.01)

    verdict = await moderator.check_text("safe")

    assert verdict.blocked is True
    assert verdict.failed is True


@pytest.mark.asyncio
async def test_moderator_check_failure_applies_fail_closed_policy():
    class _BrokenSelector:
        enabled_strategies = [object()]
        unavailable = False

        async def check(self, content: str) -> tuple[bool, str]:
            raise RuntimeError("moderation backend down")

    moderator = ContentModerator(_BrokenSelector())

    verdict = await moderator.check_text("safe")

    assert verdict.blocked is True
    assert verdict.failed is True


@pytest.mark.asyncio
async def test_moderator_skips_checks_when_no_strategy_enabled():
    moderator = get_content_moderator(
        {
            "content_safety": {
                "internal_keywords": {"enable": False, "extra_keywords": ["badword"]},
                "baidu_aip": {"enable": False},
            }
        }
    )
    assert moderator is not None
    assert moderator.enabled is False

    verdict = await moderator.check_text("badword")

    assert verdict.blocked is False


@pytest.mark.asyncio
async def test_tool_executor_drops_blocked_text_part_and_keeps_error_flag():
    tool_result = CallToolResult(
        content=[
            TextContent(type="text", text="safe output"),
            TextContent(type="text", text="leaks badword"),
        ],
        is_error=True,
    )
    context = SimpleNamespace(
        context=SimpleNamespace(
            event=SimpleNamespace(unified_msg_origin="webchat:FriendMessage:s"),
            context=SimpleNamespace(
                get_config=lambda umo=None: _content_safety_config("badword")
            ),
        )
    )

    moderated = await FunctionToolExecutor._moderate_result(context, tool_result)

    texts = [getattr(part, "text", None) for part in moderated.content]
    assert "safe output" in texts
    assert "leaks badword" not in texts
    assert TOOL_RESULT_REMOVED_NOTICE.format(count=1) in texts
    assert moderated.is_error is True


@pytest.mark.asyncio
async def test_tool_executor_does_not_moderate_when_disabled():
    tool_result = CallToolResult(
        content=[TextContent(type="text", text="leaks badword")],
    )
    context = SimpleNamespace(
        context=SimpleNamespace(
            event=SimpleNamespace(unified_msg_origin="webchat:FriendMessage:s"),
            context=SimpleNamespace(
                get_config=lambda umo=None: {
                    "content_safety": {
                        "internal_keywords": {"enable": False, "extra_keywords": []},
                        "baidu_aip": {"enable": False},
                    }
                }
            ),
        )
    )

    moderated = await FunctionToolExecutor._moderate_result(context, tool_result)

    assert moderated is tool_result


@pytest.mark.asyncio
async def test_group_history_filters_blocked_records_and_keeps_paging(temp_db):
    manager = PlatformMessageHistoryManager(temp_db)
    group_id = "telegram:GroupMessage:group-1"
    for text in ("first safe", "badword message", "last safe"):
        await manager.insert_message_chain(
            platform_id="telegram",
            user_id=group_id,
            message_chain=MessageChain([Plain(text)]),
            role="user",
            is_group=True,
            sender_id="alice",
            sender_name="Alice",
        )
    event = type(
        "Event",
        (),
        {
            "unified_msg_origin": group_id,
            "get_message_type": lambda self: MessageType.GROUP_MESSAGE,
            "get_platform_id": lambda self: "telegram",
            "get_extra": lambda self, key, default=None: default,
        },
    )()
    config = {
        "provider_ltm_settings": {"group_message_history_enable": True},
        "content_safety": {
            "internal_keywords": {"enable": True, "extra_keywords": ["badword"]},
            "baidu_aip": {"enable": False},
        },
    }
    context = SimpleNamespace(
        context=SimpleNamespace(
            event=event,
            context=SimpleNamespace(
                get_config=lambda umo=None: config,
                message_history_manager=manager,
            ),
        )
    )

    result = await GetGroupMessageHistoryTool().call(context, limit=3)

    assert "first safe" in result
    assert "last safe" in result
    assert "badword" not in result
    assert "content_safety=Removed 1 unsafe group history message(s)." in result
    assert "has_more=false" in result


@pytest.mark.asyncio
async def test_tool_executor_checks_unsafe_suffix_beyond_first_chunk():
    long_text = ("safe " * 1000) + "badword"
    assert len(long_text) > 4000
    tool_result = CallToolResult(
        content=[
            TextContent(type="text", text="safe output"),
            TextContent(type="text", text=long_text),
        ],
    )
    context = SimpleNamespace(
        context=SimpleNamespace(
            event=SimpleNamespace(unified_msg_origin="webchat:FriendMessage:s"),
            context=SimpleNamespace(
                get_config=lambda umo=None: _content_safety_config("badword")
            ),
        )
    )

    moderated = await FunctionToolExecutor._moderate_result(context, tool_result)

    texts = [getattr(part, "text", None) for part in moderated.content]
    assert "safe output" in texts
    assert long_text not in texts
    assert "badword" not in str(texts)
    assert TOOL_RESULT_REMOVED_NOTICE.format(count=1) in texts


@pytest.mark.asyncio
async def test_group_history_checks_unsafe_suffix_beyond_first_chunk(temp_db):
    manager = PlatformMessageHistoryManager(temp_db)
    group_id = "telegram:GroupMessage:group-1"
    long_text = ("a" * 4005) + "badword"
    for text in ("safe row", long_text):
        await manager.insert_message_chain(
            platform_id="telegram",
            user_id=group_id,
            message_chain=MessageChain([Plain(text)]),
            role="user",
            is_group=True,
            sender_id="alice",
            sender_name="Alice",
        )
    event = type(
        "Event",
        (),
        {
            "unified_msg_origin": group_id,
            "get_message_type": lambda self: MessageType.GROUP_MESSAGE,
            "get_platform_id": lambda self: "telegram",
            "get_extra": lambda self, key, default=None: default,
        },
    )()
    config = {
        "provider_ltm_settings": {"group_message_history_enable": True},
        "content_safety": {
            "internal_keywords": {"enable": True, "extra_keywords": ["badword"]},
            "baidu_aip": {"enable": False},
        },
    }
    context = SimpleNamespace(
        context=SimpleNamespace(
            event=event,
            context=SimpleNamespace(
                get_config=lambda umo=None: config,
                message_history_manager=manager,
            ),
        )
    )

    result = await GetGroupMessageHistoryTool().call(context, limit=3)

    assert "safe row" in result
    assert "badword" not in result
    assert "content_safety=Removed 1 unsafe group history message(s)." in result
