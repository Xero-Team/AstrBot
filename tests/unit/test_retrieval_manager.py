import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.db.vec_db import Result
from astrbot.core.knowledge_base.retrieval.manager import RetrievalManager
from astrbot.core.knowledge_base.retrieval.rank_fusion import FusedResult
from astrbot.core.knowledge_base.retrieval.sparse_retriever import SparseResult


def _make_kb_helper(
    *, kb_id: str, kb_name: str, rerank_provider=None, rerank_provider_id=None
):
    kb = SimpleNamespace(
        kb_id=kb_id,
        kb_name=kb_name,
        top_k_dense=3,
        top_k_sparse=2,
        top_m_final=2,
        rerank_provider_id=(
            rerank_provider_id
            or (rerank_provider.meta().id if rerank_provider is not None else None)
        ),
    )
    vec_db = SimpleNamespace(rerank_provider=rerank_provider)
    return SimpleNamespace(
        kb=kb,
        vec_db=vec_db,
        get_rp=AsyncMock(return_value=rerank_provider),
    )


def _make_metadata_map(doc_id: str, doc_name: str, kb_name: str):
    return {
        doc_id: {
            "document": SimpleNamespace(doc_name=doc_name),
            "knowledge_base": SimpleNamespace(kb_name=kb_name),
        }
    }


@pytest.mark.asyncio
async def test_retrieval_manager_skips_missing_kb_helpers():
    sparse_retriever = AsyncMock()
    sparse_retriever.retrieve.return_value = []
    rank_fusion = AsyncMock()
    rank_fusion.fuse.return_value = []
    kb_db = AsyncMock()
    kb_db.get_documents_with_metadata_batch.return_value = {}
    manager = RetrievalManager(
        sparse_retriever=sparse_retriever,
        rank_fusion=rank_fusion,
        kb_db=kb_db,
    )
    kb_helper = _make_kb_helper(kb_id="kb-1", kb_name="Knowledge Base 1")
    dense_result = Result(
        similarity=0.9,
        data={"doc_id": "chunk-1", "metadata": "{}", "text": "dense chunk"},
    )
    manager._dense_retrieve = AsyncMock(return_value=[dense_result])

    await manager.retrieve(
        query="test query",
        kb_ids=["kb-1", "kb-missing"],
        kb_id_helper_map={"kb-1": kb_helper},
    )

    sparse_retriever.retrieve.assert_awaited_once()
    sparse_call = sparse_retriever.retrieve.await_args.kwargs
    assert sparse_call["kb_ids"] == ["kb-1"]
    assert "kb-missing" not in sparse_call["kb_options"]


@pytest.mark.asyncio
async def test_retrieval_manager_reranks_results_when_provider_matches():
    rerank_provider = MagicMock()
    rerank_provider.meta.return_value = SimpleNamespace(id="rerank-1")
    rerank_provider.rerank = AsyncMock(
        return_value=[
            SimpleNamespace(index=1, relevance_score=0.95),
            SimpleNamespace(index=0, relevance_score=0.80),
        ]
    )
    sparse_retriever = AsyncMock()
    sparse_retriever.retrieve.return_value = [
        SparseResult(
            chunk_id="chunk-1",
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            chunk_index=0,
            score=0.4,
        ),
        SparseResult(
            chunk_id="chunk-2",
            doc_id="doc-2",
            kb_id="kb-1",
            content="second result",
            chunk_index=1,
            score=0.3,
        ),
    ]
    rank_fusion = AsyncMock()
    rank_fusion.fuse.return_value = [
        FusedResult(
            chunk_id="chunk-1",
            chunk_index=0,
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            score=0.5,
        ),
        FusedResult(
            chunk_id="chunk-2",
            chunk_index=1,
            doc_id="doc-2",
            kb_id="kb-1",
            content="second result",
            score=0.4,
        ),
    ]
    kb_db = AsyncMock()
    kb_db.get_documents_with_metadata_batch.return_value = {
        **_make_metadata_map("doc-1", "Doc 1", "Knowledge Base 1"),
        **_make_metadata_map("doc-2", "Doc 2", "Knowledge Base 1"),
    }
    manager = RetrievalManager(
        sparse_retriever=sparse_retriever,
        rank_fusion=rank_fusion,
        kb_db=kb_db,
    )
    manager._dense_retrieve = AsyncMock(return_value=[])
    kb_helper = _make_kb_helper(
        kb_id="kb-1",
        kb_name="Knowledge Base 1",
        rerank_provider=rerank_provider,
    )

    results = await manager.retrieve(
        query="test query",
        kb_ids=["kb-1"],
        kb_id_helper_map={"kb-1": kb_helper},
        top_m_final=2,
    )

    assert [result.doc_id for result in results] == ["doc-2", "doc-1"]
    assert [result.score for result in results] == [0.95, 0.80]
    rerank_provider.rerank.assert_awaited_once_with(
        query="test query",
        documents=["first result", "second result"],
    )


@pytest.mark.asyncio
async def test_retrieval_manager_falls_back_when_rerank_fails():
    rerank_provider = MagicMock()
    rerank_provider.rerank = AsyncMock(
        side_effect=RuntimeError("Rerank provider session is terminated")
    )
    sparse_retriever = AsyncMock()
    sparse_retriever.retrieve.return_value = []
    rank_fusion = AsyncMock()
    rank_fusion.fuse.return_value = [
        FusedResult(
            chunk_id="chunk-1",
            chunk_index=0,
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            score=0.5,
        )
    ]
    kb_db = AsyncMock()
    kb_db.get_documents_with_metadata_batch.return_value = _make_metadata_map(
        "doc-1", "Doc 1", "Knowledge Base 1"
    )
    manager = RetrievalManager(
        sparse_retriever=sparse_retriever,
        rank_fusion=rank_fusion,
        kb_db=kb_db,
    )
    manager._dense_retrieve = AsyncMock(return_value=[])
    kb_helper = _make_kb_helper(
        kb_id="kb-1",
        kb_name="Knowledge Base 1",
        rerank_provider=rerank_provider,
    )

    results = await manager.retrieve(
        query="test query",
        kb_ids=["kb-1"],
        kb_id_helper_map={"kb-1": kb_helper},
        top_m_final=2,
    )

    assert [result.doc_id for result in results] == ["doc-1"]
    assert results[0].score == 0.5
    rerank_provider.rerank.assert_awaited_once()


@pytest.mark.asyncio
async def test_retrieval_manager_skips_rerank_when_get_rp_fails():
    rerank_provider = MagicMock()
    sparse_retriever = AsyncMock()
    sparse_retriever.retrieve.return_value = [
        SparseResult(
            chunk_id="chunk-1",
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            chunk_index=0,
            score=0.4,
        )
    ]
    rank_fusion = AsyncMock()
    rank_fusion.fuse.return_value = [
        FusedResult(
            chunk_id="chunk-1",
            chunk_index=0,
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            score=0.5,
        )
    ]
    kb_db = AsyncMock()
    kb_db.get_documents_with_metadata_batch.return_value = _make_metadata_map(
        "doc-1", "Doc 1", "Knowledge Base 1"
    )
    manager = RetrievalManager(
        sparse_retriever=sparse_retriever,
        rank_fusion=rank_fusion,
        kb_db=kb_db,
    )
    manager._dense_retrieve = AsyncMock(return_value=[])
    kb_helper = _make_kb_helper(kb_id="kb-1", kb_name="Knowledge Base 1")
    kb_helper.get_rp = AsyncMock(side_effect=RuntimeError("provider reloaded"))
    kb_helper2 = _make_kb_helper(
        kb_id="kb-2",
        kb_name="Knowledge Base 2",
        rerank_provider=rerank_provider,
    )

    results = await manager.retrieve(
        query="test query",
        kb_ids=["kb-1", "kb-2"],
        kb_id_helper_map={"kb-1": kb_helper, "kb-2": kb_helper2},
        top_m_final=2,
    )

    assert [result.doc_id for result in results] == ["doc-1"]
    kb_helper.get_rp.assert_awaited_once()
    kb_helper2.get_rp.assert_awaited_once()


def _single_fused_result():
    return [
        FusedResult(
            chunk_id="chunk-1",
            chunk_index=0,
            doc_id="doc-1",
            kb_id="kb-1",
            content="first result",
            score=0.5,
        )
    ]


def _make_retrieval_manager(*, retrieval_results=None):
    sparse_retriever = AsyncMock()
    sparse_retriever.retrieve.return_value = retrieval_results or []
    rank_fusion = AsyncMock()
    rank_fusion.fuse.return_value = _single_fused_result()
    kb_db = AsyncMock()
    kb_db.get_documents_with_metadata_batch.return_value = _make_metadata_map(
        "doc-1", "Doc 1", "Knowledge Base 1"
    )
    manager = RetrievalManager(
        sparse_retriever=sparse_retriever,
        rank_fusion=rank_fusion,
        kb_db=kb_db,
    )
    manager._dense_retrieve = AsyncMock(return_value=[])
    return manager


@pytest.mark.asyncio
async def test_retrieval_manager_cooldown_skips_repeated_auth_failures():
    rerank_provider = MagicMock()
    rerank_provider.meta.return_value = SimpleNamespace(id="rerank-1")
    error = RuntimeError("HTTP 403")
    error.response = SimpleNamespace(status_code=403)
    rerank_provider.rerank = AsyncMock(side_effect=error)
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1", kb_name="Knowledge Base 1", rerank_provider=rerank_provider
    )

    for _ in range(2):
        results = await manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )
        assert [result.doc_id for result in results] == ["doc-1"]

    rerank_provider.rerank.assert_awaited_once()
    state = manager._rerank_cooldowns["rerank-1"]
    assert state.status_code == 403
    assert state.cooldown_seconds == 300.0

    replacement = MagicMock()
    replacement.meta.return_value = SimpleNamespace(id="rerank-1")
    replacement.rerank = AsyncMock(
        return_value=[SimpleNamespace(index=0, relevance_score=0.9)]
    )
    kb_helper.get_rp.return_value = replacement

    results = await manager.retrieve(
        query="test query",
        kb_ids=["kb-1"],
        kb_id_helper_map={"kb-1": kb_helper},
        top_m_final=2,
    )

    assert [result.doc_id for result in results] == ["doc-1"]
    assert results[0].score == 0.9
    replacement.rerank.assert_awaited_once()
    assert "rerank-1" not in manager._rerank_cooldowns


@pytest.mark.asyncio
async def test_retrieval_manager_concurrent_success_keeps_newer_auth_cooldown():
    error = RuntimeError("HTTP 401")
    error.response = SimpleNamespace(status_code=401)
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    allow_fail = asyncio.Event()
    allow_success = asyncio.Event()
    call_count = 0

    async def rerank(**_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_entered.set()
            await allow_fail.wait()
            raise error
        second_entered.set()
        await allow_success.wait()
        return [SimpleNamespace(index=0, relevance_score=0.9)]

    rerank_provider = MagicMock()
    rerank_provider.meta.return_value = SimpleNamespace(id="rerank-1")
    rerank_provider.rerank = AsyncMock(side_effect=rerank)
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1", kb_name="Knowledge Base 1", rerank_provider=rerank_provider
    )

    failed_retrieval = asyncio.create_task(
        manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )
    )
    await first_entered.wait()
    in_flight_retrieval = asyncio.create_task(
        manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )
    )
    await second_entered.wait()

    allow_fail.set()
    await failed_retrieval
    assert manager._rerank_cooldowns["rerank-1"].status_code == 401

    allow_success.set()
    results = await in_flight_retrieval

    assert [result.doc_id for result in results] == ["doc-1"]
    assert results[0].score == 0.9
    assert manager._rerank_cooldowns["rerank-1"].status_code == 401


@pytest.mark.asyncio
async def test_retrieval_manager_does_not_cooldown_non_auth_errors():
    rerank_provider = MagicMock()
    rerank_provider.meta.return_value = SimpleNamespace(id="rerank-1")
    rerank_provider.rerank = AsyncMock(side_effect=RuntimeError("HTTP 500"))
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1", kb_name="Knowledge Base 1", rerank_provider=rerank_provider
    )

    for _ in range(2):
        results = await manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )
        assert [result.doc_id for result in results] == ["doc-1"]

    assert rerank_provider.rerank.await_count == 2
    assert manager._rerank_cooldowns == {}


def test_retrieval_manager_extracts_nested_http_status():
    from astrbot.core.knowledge_base.retrieval.manager import _extract_http_status

    cause = RuntimeError("status code: 401")
    try:
        raise RuntimeError("wrapped HTTP 500") from cause
    except RuntimeError as exc:
        assert _extract_http_status(exc) == 401
    assert _extract_http_status(RuntimeError("HTTP 500")) == 500


class _AdapterResponse:
    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status = status
        self.payload = (
            payload
            if payload is not None
            else {"detail": "api_key=adapter-secret Bearer adapter-token"}
        )

    async def json(self) -> dict:
        return self.payload


class _AdapterRequest:
    def __init__(self, response: _AdapterResponse) -> None:
        self.response = response

    async def __aenter__(self) -> _AdapterResponse:
        return self.response

    async def __aexit__(self, *_args: object) -> None:
        return None


class _AdapterClient:
    def __init__(self, status: int, payload: dict | None = None) -> None:
        self.status = status
        self.payload = payload
        self.closed = False
        self.posts = 0

    def post(self, _url: str, *, json: dict, **_kwargs: object) -> _AdapterRequest:
        self.posts += 1
        return _AdapterRequest(_AdapterResponse(self.status, self.payload))


def _make_nvidia_provider(client: _AdapterClient):
    from astrbot.core.provider.sources.nvidia_rerank_source import (
        NvidiaRerankProvider,
    )

    provider = NvidiaRerankProvider.__new__(NvidiaRerankProvider)
    provider.client = client
    provider.base_url = "https://rerank.example.test"
    provider.model = "nvidia/test-reranker"
    provider.model_endpoint = "/reranking"
    provider.truncate = ""
    return provider


def _make_vllm_provider(client: _AdapterClient):
    from astrbot.core.provider.sources.vllm_rerank_source import (
        VLLMRerankProvider,
    )

    provider = VLLMRerankProvider.__new__(VLLMRerankProvider)
    provider.client = client
    provider.base_url = "https://rerank.example.test"
    provider.api_suffix = "/v1/rerank"
    provider.model = "test-reranker"
    return provider


def _make_xinference_provider(client: _AdapterClient):
    from astrbot.core.provider.sources.xinference_rerank_source import (
        XinferenceRerankProvider,
    )

    provider = XinferenceRerankProvider.__new__(XinferenceRerankProvider)
    provider.base_url = "https://rerank.example.test"
    provider.model_uid = "test-reranker"
    provider.model = SimpleNamespace(session=client, auth_headers={})
    return provider


_ADAPTER_PROVIDER_FACTORIES = {
    "nvidia": _make_nvidia_provider,
    "vllm": _make_vllm_provider,
    "xinference": _make_xinference_provider,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403])
@pytest.mark.parametrize("adapter", ["nvidia", "vllm", "xinference"])
async def test_builtin_rerank_adapters_preserve_auth_status_for_cooldown(
    adapter, status, caplog
):
    client = _AdapterClient(status)
    provider = _ADAPTER_PROVIDER_FACTORIES[adapter](client)
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1",
        kb_name="Knowledge Base 1",
        rerank_provider=provider,
        rerank_provider_id=f"{adapter}-rerank",
    )

    with caplog.at_level(logging.ERROR, logger="astrbot"):
        for _ in range(2):
            results = await manager.retrieve(
                query="test query",
                kb_ids=["kb-1"],
                kb_id_helper_map={"kb-1": kb_helper},
                top_m_final=2,
            )
            assert [result.doc_id for result in results] == ["doc-1"]

    assert client.posts == 1
    assert manager._rerank_cooldowns[f"{adapter}-rerank"].status_code == status
    assert "adapter-secret" not in caplog.text
    assert "adapter-token" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403])
async def test_xinference_rerank_cooldown_recovers_after_provider_reload(status):
    client = _AdapterClient(status)
    provider = _make_xinference_provider(client)
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1",
        kb_name="Knowledge Base 1",
        rerank_provider=provider,
        rerank_provider_id="xinference-rerank",
    )

    for _ in range(2):
        results = await manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )
        assert [result.doc_id for result in results] == ["doc-1"]

    assert client.posts == 1
    assert manager._rerank_cooldowns["xinference-rerank"].status_code == status

    replacement_client = _AdapterClient(
        200, payload={"results": [{"index": 0, "relevance_score": 0.9}]}
    )
    replacement = _make_xinference_provider(replacement_client)
    kb_helper.get_rp.return_value = replacement

    results = await manager.retrieve(
        query="test query",
        kb_ids=["kb-1"],
        kb_id_helper_map={"kb-1": kb_helper},
        top_m_final=2,
    )

    assert [result.doc_id for result in results] == ["doc-1"]
    assert results[0].score == 0.9
    assert replacement_client.posts == 1
    assert "xinference-rerank" not in manager._rerank_cooldowns


@pytest.mark.asyncio
async def test_retrieval_manager_non_auth_failure_redacts_caplog(caplog):
    rerank_provider = MagicMock()
    rerank_provider.meta.return_value = SimpleNamespace(id="rerank-1")
    rerank_provider.rerank = AsyncMock(
        side_effect=RuntimeError(
            "https://user:x@example.com/path?api_key=sk-TOP-SECRET "
            "Authorization: Bearer secret-token"
        )
    )
    manager = _make_retrieval_manager()
    kb_helper = _make_kb_helper(
        kb_id="kb-1",
        kb_name="Knowledge Base 1",
        rerank_provider=rerank_provider,
    )

    with caplog.at_level(logging.WARNING, logger="astrbot"):
        results = await manager.retrieve(
            query="test query",
            kb_ids=["kb-1"],
            kb_id_helper_map={"kb-1": kb_helper},
            top_m_final=2,
        )

    assert [result.doc_id for result in results] == ["doc-1"]
    assert "RuntimeError" in caplog.text
    assert "sk-TOP-SECRET" not in caplog.text
    assert "secret-token" not in caplog.text
    assert "example.com/path" not in caplog.text
    assert "Traceback" not in caplog.text
