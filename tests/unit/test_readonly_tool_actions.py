from astrbot.core.astr_agent_runtime.tools.knowledge_base_tools import (
    KnowledgeBaseQueryTool,
)
from astrbot.core.astr_agent_runtime.tools.registry import BUILTIN_TOOL_DECLARATION_ATTR
from astrbot.core.auth.models import Role
from astrbot.core.auth.registry import ACTION_POLICIES, ROLE_TO_RELATION
from astrbot.core.memory.tools.memory_tools import QueryEpisodeTool, SearchMemoryTool


def _declared_actions(tool_cls):
    return getattr(tool_cls, BUILTIN_TOOL_DECLARATION_ATTR).required_actions


def test_knowledge_base_query_tool_declares_read_action():
    assert _declared_actions(KnowledgeBaseQueryTool) == ("tool.kb_read",)


def test_memory_search_tools_declare_read_action():
    assert _declared_actions(SearchMemoryTool) == ("tool.memory_read",)
    assert _declared_actions(QueryEpisodeTool) == ("tool.memory_read",)


def test_kb_read_action_is_available_to_members():
    policy = ACTION_POLICIES["tool.kb_read"]

    assert ROLE_TO_RELATION[Role.MEMBER] in policy.relations


def test_schedule_read_action_is_available_to_members():
    """Group members may list scheduled tasks but not change them."""

    read_policy = ACTION_POLICIES["tool.schedule_read"]
    write_policy = ACTION_POLICIES["tool.schedule_write"]

    assert ROLE_TO_RELATION[Role.MEMBER] in read_policy.relations
    assert ROLE_TO_RELATION[Role.MEMBER] not in write_policy.relations
    assert ROLE_TO_RELATION[Role.SESSION_OWNER] in write_policy.relations
