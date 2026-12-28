from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.runners.base import AgentState
from astrbot.core.agent.runners.dify.dify_agent_runner import DifyAgentRunner
from astrbot.core.astr_agent_runtime.tools.knowledge_base_tools import (
    retrieve_knowledge_base,
)
from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager
from astrbot.core.knowledge_base.retrieval.manager import RetrievalResult
from astrbot.core.star.plugin_context import KnowledgeCapability


class _Preferences:
    async def get_async(self, **kwargs):
        return kwargs.get("default")

    async def put_async(self, **kwargs):
        return None


class _ChatClient:
    def __init__(self):
        self.calls: list[dict] = []

    async def chat_messages(self, **kwargs):
        self.calls.append(kwargs)
        if False:
            yield kwargs


def _retrieval_result() -> RetrievalResult:
    return RetrievalResult(
        chunk_id="chunk",
        doc_id="doc",
        doc_name="doc.md",
        kb_id="kb",
        kb_name="KB",
        content="body",
        score=0.5,
        metadata={},
    )


def test_kb_context_format_uses_requested_locale():
    manager = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    result = _retrieval_result()

    assert manager._format_context([result], locale="en-US") == (
        "Here is the relevant knowledge base content. Please refer to this "
        "information when answering the user's question:\n\n"
        "[Knowledge 1]\nSource: KB / doc.md\nContent: body\nRelevance: 0.50\n"
    )
    assert manager._format_context([result]) == (
        "以下是相关的知识库内容,请参考这些信息回答用户的问题:\n\n"
        "【知识 1】\n来源: KB / doc.md\n内容: body\n相关度: 0.50\n"
    )


@pytest.mark.asyncio
async def test_knowledge_capability_retrieves_with_execution_locale():
    manager = SimpleNamespace(retrieve=AsyncMock(return_value=None))
    execution = SimpleNamespace(
        kb_manager=manager, get_locale=AsyncMock(return_value="en-US")
    )
    capability = KnowledgeCapability(execution)

    await capability.retrieve("query", ["KB"], top_m_final=3)

    manager.retrieve.assert_awaited_once_with(
        "query",
        ["KB"],
        top_k_fusion=20,
        top_m_final=3,
        locale="en-US",
    )


@pytest.mark.asyncio
async def test_agent_kb_tool_passes_session_locale(monkeypatch):
    helper = SimpleNamespace(
        kb=SimpleNamespace(
            kb_name="KB",
            doc_count=1,
            chunk_count=1,
        )
    )
    kb_mgr = SimpleNamespace(
        get_kb_by_name=AsyncMock(return_value=helper),
        retrieve=AsyncMock(return_value={"context_text": "ctx", "results": [{}]}),
    )
    context = SimpleNamespace(
        kb_manager=kb_mgr,
        get_config=MagicMock(
            return_value={
                "knowledge_base": {
                    "names": ["KB"],
                    "fusion_top_k": 20,
                    "final_top_k": 5,
                    "dense_weight": 0.7,
                }
            }
        ),
        preferences=SimpleNamespace(session_get=AsyncMock(return_value=None)),
        get_locale=AsyncMock(return_value="en-US"),
    )

    result = await retrieve_knowledge_base("query", "umo", context)

    assert result == "ctx"
    kb_mgr.retrieve.assert_awaited_once_with(
        query="query",
        kb_names=["KB"],
        top_k_fusion=20,
        top_m_final=5,
        locale="en-US",
        dense_weight=0.7,
    )


@pytest.mark.asyncio
async def test_dify_default_image_prompt_uses_effective_locale():
    client = _ChatClient()
    execution = SimpleNamespace(
        get_config=MagicMock(return_value={"platform_settings": {"locale": "en-US"}})
    )
    runner = DifyAgentRunner.__new__(DifyAgentRunner)
    runner._state = AgentState.IDLE
    runner.req = SimpleNamespace(
        prompt="",
        session_id="session",
        image_urls=[],
        system_prompt="system",
    )
    runner.streaming = False
    runner.preferences = _Preferences()
    runner.api_type = "chat"
    runner.variables = {}
    runner.timeout = 5
    runner.api_client = client
    runner.run_context = SimpleNamespace(
        context=SimpleNamespace(
            context=execution,
            event=SimpleNamespace(unified_msg_origin="umo"),
        )
    )

    async for _ in runner._execute_dify_request():
        pass

    execution.get_config.assert_called_once_with("umo")
    assert client.calls[0]["query"] == "Please describe this image."
