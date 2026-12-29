"""
Unit tests for knowledge base manager resilience behavior.

Tests the following scenarios:
1. update_kb preserves old instance when re-initialization fails
2. update_kb switches instance only after new instance initializes successfully
3. _ensure_vec_db clears stale init_error after successful initialization

These tests use lazy imports and mocks to avoid circular import issues
in the astrbot core module chain.
"""

import asyncio
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture
def stub_provider_manager_module():
    """Stub provider manager module to avoid circular imports in unit tests."""
    original_module = sys.modules.get("astrbot.core.provider.manager")
    stub_module = types.ModuleType("astrbot.core.provider.manager")

    class ProviderManager: ...

    setattr(stub_module, "ProviderManager", ProviderManager)
    sys.modules["astrbot.core.provider.manager"] = stub_module

    try:
        yield
    finally:
        if original_module is not None:
            sys.modules["astrbot.core.provider.manager"] = original_module
        else:
            sys.modules.pop("astrbot.core.provider.manager", None)


@pytest.fixture
def mock_provider_manager():
    """Create a mock ProviderManager."""
    manager = MagicMock()
    manager.get_provider_by_id = AsyncMock()
    manager.acm = MagicMock()
    manager.acm.default_conf = {}
    return manager


@pytest.fixture
def mock_kb_db():
    """Create a mock KBSQLiteDatabase."""
    db = MagicMock()
    db.get_db = MagicMock()
    db.list_kbs = AsyncMock(return_value=[])
    db.get_kb_by_id = AsyncMock()
    return db


@pytest.fixture
def mock_knowledge_base():
    """Create a mock KnowledgeBase instance."""
    # Use lazy import to avoid circular import
    from astrbot.core.knowledge_base.models import KnowledgeBase

    kb = KnowledgeBase(
        kb_name="test_kb",
        description="Test knowledge base",
        emoji="📚",
        embedding_provider_id="test-embedding-provider",
        rerank_provider_id=None,
        chunk_size=512,
        chunk_overlap=50,
        top_k_dense=50,
        top_k_sparse=50,
        top_m_final=5,
    )
    return kb


@pytest.fixture
def mock_embedding_provider():
    """Create a mock EmbeddingProvider."""
    provider = MagicMock()
    provider.get_embeddings_batch = AsyncMock(return_value=[[0.1, 0.2, 0.3]])
    return provider


@pytest.mark.asyncio
async def test_update_kb_preserves_old_instance_when_reinit_fails(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
    mock_embedding_provider,
):
    """
    Test that update_kb preserves the old KBHelper instance when
    re-initialization fails, ensuring the knowledge base remains available.
    """
    # Lazy import to avoid circular import
    from astrbot.core.knowledge_base.kb_helper import KBHelper
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    # Setup: create an existing KBHelper with working vec_db
    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider

    # Create KBHelper using __new__ to avoid __init__ side effects
    old_helper = KBHelper.__new__(KBHelper)
    old_helper._vec_db_lock = asyncio.Lock()
    old_helper.kb = mock_knowledge_base
    old_helper.prov_mgr = mock_provider_manager
    old_helper.kb_db = mock_kb_db
    old_helper.kb_root_dir = "/tmp/test_kb"
    old_helper.chunker = MagicMock()
    old_helper.init_error = None
    old_helper.vec_db = MagicMock()  # Simulate existing working vec_db
    old_helper.terminate = AsyncMock()

    # Create KBManager and inject the existing helper
    kb_mgr = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    kb_mgr.provider_manager = mock_provider_manager
    kb_mgr.kb_db = mock_kb_db
    kb_mgr.kb_insts = {mock_knowledge_base.kb_id: old_helper}
    kb_mgr.retrieval_manager = MagicMock()

    # Mock KBHelper creation to simulate initialization failure
    with patch.object(KBHelper, "initialize", new_callable=AsyncMock) as mock_init:
        # First call (for new_helper) should fail
        mock_init.side_effect = Exception("Embedding provider unavailable")

        # Execute update_kb with a different embedding provider
        result = await kb_mgr.update_kb(
            kb_id=mock_knowledge_base.kb_id,
            kb_name="updated_kb",
            embedding_provider_id="new-embedding-provider",
        )

        # Verify: the old helper should be returned, not a new one
        assert result is not None
        assert result is old_helper
        assert kb_mgr.kb_insts[mock_knowledge_base.kb_id] is old_helper

        # Verify: old helper's vec_db should still be available
        assert hasattr(result, "vec_db")
        assert result.vec_db is not None

        # Verify: failure does not replace the existing helper state
        assert result.init_error is None
        assert result.kb.kb_name == "test_kb"
        assert result.kb.embedding_provider_id == "test-embedding-provider"


@pytest.mark.asyncio
async def test_load_kbs_redacts_initialization_errors(monkeypatch, caplog):
    """Startup failures keep only a stable availability state in memory/logs."""
    import astrbot.core.knowledge_base.kb_mgr as kb_mgr_module

    sensitive_error = (
        "api_key=api-key-top-secret Bearer bearer-secret-token "
        "password=dashboard-password https://internal.example/private/config "
        "C:\\private\\config\\secret.txt /srv/astrbot/private/config.json"
    )

    class FailingHelper:
        def __init__(self, **_kwargs) -> None:
            self.init_error = None

        async def initialize(self) -> None:
            raise RuntimeError(sensitive_error)

    record = SimpleNamespace(kb_id="kb-1", kb_name="Demo")
    manager = kb_mgr_module.KnowledgeBaseManager.__new__(
        kb_mgr_module.KnowledgeBaseManager
    )
    manager.kb_db = SimpleNamespace(list_kbs=AsyncMock(return_value=[record]))
    manager.provider_manager = MagicMock()
    manager.kb_insts = {}
    monkeypatch.setattr(kb_mgr_module, "KBHelper", FailingHelper)

    with caplog.at_level(logging.ERROR, logger="astrbot"):
        await manager.load_kbs()

    assert manager.kb_insts["kb-1"].init_error == "Knowledge base initialization failed"
    for secret in (
        "api-key-top-secret",
        "bearer-secret-token",
        "dashboard-password",
        "https://internal.example/private/config",
        "C:\\private\\config\\secret.txt",
        "/srv/astrbot/private/config.json",
    ):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_update_kb_switches_instance_only_after_new_reinit_success(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
    mock_embedding_provider,
):
    """
    Test that update_kb only switches to the new KBHelper instance
    after the new instance successfully initializes.
    """
    # Lazy import to avoid circular import
    from astrbot.core.knowledge_base.kb_helper import KBHelper
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    # Setup: create an existing KBHelper
    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider

    old_helper = KBHelper.__new__(KBHelper)
    old_helper._vec_db_lock = asyncio.Lock()
    old_helper.kb = mock_knowledge_base
    old_helper.prov_mgr = mock_provider_manager
    old_helper.kb_db = mock_kb_db
    old_helper.kb_root_dir = "/tmp/test_kb"
    old_helper.chunker = MagicMock()
    old_helper.init_error = None
    old_helper.vec_db = MagicMock()
    old_helper.terminate = AsyncMock()

    kb_mgr = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    kb_mgr.provider_manager = mock_provider_manager
    kb_mgr.kb_db = mock_kb_db
    kb_mgr.kb_insts = {mock_knowledge_base.kb_id: old_helper}
    kb_mgr.retrieval_manager = MagicMock()

    # Mock session context for database operations
    mock_session = MagicMock()
    mock_session.add = MagicMock()
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    mock_db_context = MagicMock()
    mock_db_context.__aenter__ = AsyncMock(return_value=mock_session)
    mock_db_context.__aexit__ = AsyncMock()
    mock_kb_db.get_db.return_value = mock_db_context

    # Mock KBHelper.initialize to succeed
    with patch.object(KBHelper, "initialize", new_callable=AsyncMock) as mock_init:
        mock_init.return_value = None

        # Execute update_kb
        result = await kb_mgr.update_kb(
            kb_id=mock_knowledge_base.kb_id,
            kb_name="updated_kb",
            embedding_provider_id="new-embedding-provider",
        )

        # Verify: a new helper should be returned
        assert result is not None
        assert result is not old_helper
        assert result.init_error is None
        assert kb_mgr.kb_insts[mock_knowledge_base.kb_id] is result

        # Verify: old helper should be terminated
        old_helper.terminate.assert_called_once()


@pytest.mark.asyncio
async def test_ensure_vec_db_clears_stale_init_error(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
    mock_embedding_provider,
):
    """
    Test that _ensure_vec_db clears the init_error attribute
    after successful initialization, removing stale error state.
    """
    # Lazy import to avoid circular import
    from astrbot.core.knowledge_base.kb_helper import KBHelper

    # Setup: create KBHelper with stale init_error
    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider

    helper = KBHelper.__new__(KBHelper)
    helper._vec_db_lock = asyncio.Lock()
    helper.kb = mock_knowledge_base
    helper.prov_mgr = mock_provider_manager
    helper.kb_db = mock_kb_db
    helper.kb_root_dir = "/tmp/test_kb"
    helper.chunker = MagicMock()
    helper.init_error = "Previous initialization failed"
    helper.kb_dir = Path("/tmp/test_kb") / mock_knowledge_base.kb_id
    helper.kb_medias_dir = helper.kb_dir / "medias" / mock_knowledge_base.kb_id
    helper.kb_files_dir = helper.kb_dir / "files" / mock_knowledge_base.kb_id

    mock_vec_db = MagicMock()
    mock_vec_db.initialize = AsyncMock()
    mock_vec_db.close = AsyncMock()

    class FakeFaissVecDB:
        def __new__(cls, *args, **kwargs):
            return mock_vec_db

    with (
        patch(
            "astrbot.core.knowledge_base.kb_helper.importlib.util.find_spec",
            return_value=object(),
        ),
        patch(
            "astrbot.core.db.vec_db.faiss.FaissVecDB",
            FakeFaissVecDB,
        ),
    ):
        await helper._ensure_vec_db()

        assert helper.init_error is None
        assert helper.vec_db is mock_vec_db


@pytest.mark.asyncio
async def test_ensure_vec_db_falls_back_to_exact_without_faiss(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
    mock_embedding_provider,
):
    """Windows has no FAISS wheel for Python 3.15; use the exact backend."""

    from astrbot.core.knowledge_base.kb_helper import KBHelper

    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider

    helper = KBHelper.__new__(KBHelper)
    helper._vec_db_lock = asyncio.Lock()
    helper.kb = mock_knowledge_base
    helper.prov_mgr = mock_provider_manager
    helper.kb_db = mock_kb_db
    helper.kb_root_dir = "/tmp/test_kb"
    helper.chunker = MagicMock()
    helper.kb_dir = Path("/tmp/test_kb") / mock_knowledge_base.kb_id
    helper.kb_medias_dir = helper.kb_dir / "medias" / mock_knowledge_base.kb_id
    helper.kb_files_dir = helper.kb_dir / "files" / mock_knowledge_base.kb_id

    mock_vec_db = MagicMock()
    mock_vec_db.initialize = AsyncMock()

    with (
        patch(
            "astrbot.core.knowledge_base.kb_helper.importlib.util.find_spec",
            return_value=None,
        ),
        patch(
            "astrbot.core.db.vec_db.create_vector_store",
            return_value=mock_vec_db,
        ) as create_vector_store,
    ):
        await helper._ensure_vec_db()

    assert create_vector_store.call_args.args[0] == "exact"
    assert helper.vec_db is mock_vec_db


@pytest.mark.asyncio
async def test_ensure_vec_db_warns_when_existing_faiss_index_is_unreadable(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
    mock_embedding_provider,
    tmp_path,
    caplog,
):
    """Do not silently replace an existing FAISS index with an empty one."""

    from astrbot.core.knowledge_base.kb_helper import KBHelper

    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider

    kb_dir = tmp_path / mock_knowledge_base.kb_id
    kb_dir.mkdir()
    (kb_dir / "index.faiss").write_bytes(b"legacy-index")

    helper = KBHelper.__new__(KBHelper)
    helper._vec_db_lock = asyncio.Lock()
    helper.kb = mock_knowledge_base
    helper.prov_mgr = mock_provider_manager
    helper.kb_db = mock_kb_db
    helper.kb_root_dir = str(tmp_path)
    helper.chunker = MagicMock()
    helper.kb_dir = kb_dir
    helper.kb_medias_dir = kb_dir / "medias" / mock_knowledge_base.kb_id
    helper.kb_files_dir = kb_dir / "files" / mock_knowledge_base.kb_id
    helper.vector_store = "faiss"

    mock_vec_db = MagicMock()
    mock_vec_db.initialize = AsyncMock()

    with (
        patch(
            "astrbot.core.knowledge_base.kb_helper.importlib.util.find_spec",
            return_value=None,
        ),
        patch(
            "astrbot.core.db.vec_db.create_vector_store",
            return_value=mock_vec_db,
        ),
        caplog.at_level(logging.WARNING),
    ):
        await helper._ensure_vec_db()

    assert "existing FAISS index" in caplog.text
    assert "re-index the documents" in caplog.text


@pytest.mark.asyncio
async def test_ensure_vec_db_sets_init_error_on_failure(
    stub_provider_manager_module,
    mock_provider_manager,
    mock_kb_db,
    mock_knowledge_base,
):
    """
    Test that _ensure_vec_db does NOT clear init_error when
    initialization fails, preserving the error state.
    """
    # Lazy import to avoid circular import
    from astrbot.core.knowledge_base.kb_helper import KBHelper

    # Setup: provider unavailable
    mock_provider_manager.get_provider_by_id.return_value = None

    helper = KBHelper.__new__(KBHelper)
    helper._vec_db_lock = asyncio.Lock()
    helper.kb = mock_knowledge_base
    helper.prov_mgr = mock_provider_manager
    helper.kb_db = mock_kb_db
    helper.kb_root_dir = "/tmp/test_kb"
    helper.chunker = MagicMock()
    helper.init_error = "Previous initialization failed"
    helper.kb_dir = Path("/tmp/test_kb") / mock_knowledge_base.kb_id
    helper.kb_medias_dir = helper.kb_dir / "medias" / mock_knowledge_base.kb_id
    helper.kb_files_dir = helper.kb_dir / "files" / mock_knowledge_base.kb_id

    # Execute _ensure_vec_db - should raise exception
    try:
        await helper._ensure_vec_db()
        pytest.fail("Expected exception but none was raised")
    except ValueError as e:
        # Verify: exception should be raised
        assert "无法找到" in str(e) or "未配置" in str(e)

        # Verify: init_error should NOT be cleared (still has previous error)
        # Note: _ensure_vec_db doesn't set init_error; that's done by the caller
        assert helper.init_error is not None


@pytest.mark.asyncio
async def test_init_kb_database_does_not_run_legacy_migration(
    stub_provider_manager_module,
    mock_provider_manager,
):
    """Test KB initialization only creates the current schema."""
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    kb_mgr = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    kb_mgr.provider_manager = mock_provider_manager

    mock_db = MagicMock()
    mock_db.initialize = AsyncMock()
    mock_db.migrate_to_v1 = AsyncMock()

    with patch(
        "astrbot.core.knowledge_base.kb_mgr.KBSQLiteDatabase",
        return_value=mock_db,
    ):
        await KnowledgeBaseManager._init_kb_database(kb_mgr)

    mock_db.initialize.assert_awaited_once()
    mock_db.migrate_to_v1.assert_not_called()
    assert kb_mgr.kb_db is mock_db


@pytest.mark.asyncio
async def test_init_kb_database_uses_current_astrbot_root(
    stub_provider_manager_module,
    mock_provider_manager,
    monkeypatch,
    tmp_path,
):
    from astrbot.core.knowledge_base.kb_db_sqlite import KBSQLiteDatabase
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    kb_mgr = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    kb_mgr.provider_manager = mock_provider_manager
    mock_db = MagicMock()
    mock_db.initialize = AsyncMock()

    with patch(
        "astrbot.core.knowledge_base.kb_mgr.KBSQLiteDatabase",
        return_value=mock_db,
    ) as kb_db_cls:
        await KnowledgeBaseManager._init_kb_database(kb_mgr)

    kb_db_cls.assert_called_once_with()
    real_db = KBSQLiteDatabase()
    try:
        expected = Path(tmp_path).resolve() / "data" / "knowledge_base" / "kb.db"
        assert Path(real_db.db_path).resolve() == expected
    finally:
        await real_db.close()


@pytest.mark.asyncio
async def test_load_kbs_pages_past_first_hundred(
    stub_provider_manager_module,
):
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    manager = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    manager.kb_insts = {}

    records = [SimpleNamespace(kb_id=f"kb-{index}") for index in range(101)]

    async def list_kbs(offset: int = 0, limit: int = 100):
        return records[offset : offset + limit]

    manager.kb_db = SimpleNamespace(list_kbs=AsyncMock(side_effect=list_kbs))

    def build_helper(record):
        return SimpleNamespace(kb=record, initialize=AsyncMock(), init_error=None)

    manager._build_kb_helper = build_helper

    await manager.load_kbs()

    assert len(manager.kb_insts) == 101
    assert "kb-0" in manager.kb_insts
    assert "kb-100" in manager.kb_insts


@pytest.mark.asyncio
async def test_delete_kb_restores_directory_when_metadata_delete_fails(
    tmp_path: Path,
):
    from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager

    kb_dir = tmp_path / "kb-1"
    kb_dir.mkdir()
    (kb_dir / "index.faiss").write_bytes(b"index")
    kb = SimpleNamespace(kb_id="kb-1")

    class FailingSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def delete(self, _obj):
            return None

        async def commit(self):
            raise RuntimeError("database unavailable")

    class FailingDb:
        def get_db(self):
            return FailingSession()

    async def stage_vec_db_deletion():
        from astrbot.core.knowledge_base.kb_helper import KBHelper

        helper = KBHelper.__new__(KBHelper)
        helper._vec_db_lock = asyncio.Lock()
        helper.kb_dir = kb_dir
        helper.terminate = AsyncMock()
        return await KBHelper.stage_vec_db_deletion(helper)

    initialize = AsyncMock()
    helper = SimpleNamespace(
        kb=kb,
        kb_dir=kb_dir,
        init_error=None,
        initialize=initialize,
        stage_vec_db_deletion=stage_vec_db_deletion,
        restore_staged_vec_db=lambda tombstone, path: (
            tombstone.rename(path) if tombstone and tombstone.exists() else None
        ),
        finalize_staged_vec_db=lambda _tombstone: None,
    )
    manager = KnowledgeBaseManager.__new__(KnowledgeBaseManager)
    manager.kb_insts = {"kb-1": helper}
    manager.kb_db = FailingDb()

    with pytest.raises(RuntimeError, match="database unavailable"):
        await manager.delete_kb("kb-1")

    assert kb_dir.is_dir()
    assert (kb_dir / "index.faiss").read_bytes() == b"index"
    assert manager.kb_insts["kb-1"] is helper
    initialize.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_terminate_drops_closed_vector_store():
    from astrbot.core.knowledge_base.kb_helper import KBHelper

    helper = KBHelper.__new__(KBHelper)
    helper._vec_db_lock = asyncio.Lock()
    vec_db = SimpleNamespace(close=AsyncMock())
    helper.vec_db = vec_db

    await helper.terminate()

    vec_db.close.assert_awaited_once_with()
    assert not hasattr(helper, "vec_db")


@pytest.mark.asyncio
async def test_faiss_single_insert_rolls_back_document_on_vector_failure():
    from astrbot.core.db.vec_db.faiss import FaissVecDB

    vec_db = FaissVecDB.__new__(FaissVecDB)
    vec_db.embedding_provider = SimpleNamespace(
        get_embedding=AsyncMock(return_value=[0.1, 0.2])
    )
    vec_db.document_storage = SimpleNamespace(
        insert_document=AsyncMock(return_value=7),
        delete_document_by_doc_id=AsyncMock(),
    )
    vec_db.embedding_storage = SimpleNamespace(
        insert=AsyncMock(side_effect=RuntimeError("index write failed"))
    )

    with pytest.raises(RuntimeError, match="index write failed"):
        await vec_db.insert("content", metadata={}, id="doc-1")

    vec_db.document_storage.delete_document_by_doc_id.assert_awaited_once_with("doc-1")


@pytest.fixture
def vec_db_factory():
    from astrbot.core.db.vec_db.base import VectorStore

    def create(_backend, *, embedding_provider, rerank_provider, **paths):
        db = MagicMock(spec=VectorStore)
        db.embedding_provider = embedding_provider
        db.rerank_provider = rerank_provider
        db.initialize = AsyncMock()
        db.close = AsyncMock()
        return db

    with patch(
        "astrbot.core.db.vec_db.create_vector_store",
        side_effect=create,
    ) as factory:
        yield factory


@pytest.fixture
def vec_db_helper(
    stub_provider_manager_module,
    mock_kb_db,
    mock_knowledge_base,
    mock_provider_manager,
    mock_embedding_provider,
    tmp_path,
):
    from astrbot.core.knowledge_base.kb_helper import KBHelper

    mock_provider_manager.get_provider_by_id.return_value = mock_embedding_provider
    return KBHelper(
        mock_kb_db,
        mock_knowledge_base,
        mock_provider_manager,
        str(tmp_path),
        MagicMock(),
    )


@pytest.mark.asyncio
async def test_failed_initialization_closes_candidate_without_installing_it(
    vec_db_helper, vec_db_factory
):
    helper = vec_db_helper
    candidate = MagicMock(
        initialize=AsyncMock(side_effect=RuntimeError("initialization failed")),
        close=AsyncMock(),
    )
    vec_db_factory.side_effect = [candidate]
    with pytest.raises(RuntimeError, match="initialization failed"):
        await helper.initialize()
    candidate.close.assert_awaited_once()
    assert not hasattr(helper, "vec_db")
    await helper.terminate()


@pytest.mark.asyncio
async def test_ensure_vec_db_reuses_initialized_database(vec_db_helper, vec_db_factory):
    helper = vec_db_helper
    helper.init_error = "Previous initialization failed"
    await helper.initialize()
    db = helper.vec_db
    assert helper.init_error is None
    assert await helper._ensure_vec_db() is db
    vec_db_factory.assert_called_once()
    db.initialize.assert_awaited_once()
    db.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_vec_db_preserves_init_error_when_provider_missing(vec_db_helper):
    helper = vec_db_helper
    helper.init_error = "Previous initialization failed"
    helper.prov_mgr.get_provider_by_id.return_value = None
    with pytest.raises(ValueError, match="无法找到"):
        await helper.initialize()
    assert helper.init_error == "Previous initialization failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["initialize", "terminate"])
async def test_lifecycle_waits_for_in_progress_initialization(
    vec_db_helper, vec_db_factory, operation
):
    helper = vec_db_helper
    started = asyncio.Event()
    release = asyncio.Event()

    async def initialize():
        started.set()
        await release.wait()

    create = vec_db_factory.side_effect

    def create_slow_db(backend, **kwargs):
        db = create(backend, **kwargs)
        db.initialize.side_effect = initialize
        return db

    vec_db_factory.side_effect = create_slow_db
    first = asyncio.create_task(helper._ensure_vec_db())
    await asyncio.wait_for(started.wait(), timeout=5)
    asyncio.get_running_loop().call_soon(release.set)
    if operation == "terminate":
        await helper.terminate()
        db = await first
        db.close.assert_awaited_once()
    else:
        db = await helper._ensure_vec_db()
        assert await first is db
    vec_db_factory.assert_called_once()
    db.initialize.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["embedding", "rerank"])
async def test_replacement_is_installed_before_old_database_closes(
    vec_db_helper, vec_db_factory, mock_embedding_provider, provider
):
    helper = vec_db_helper
    await helper.initialize()
    old = helper.vec_db
    replacement_provider = MagicMock()
    if provider == "embedding":
        helper.prov_mgr.get_provider_by_id.return_value = replacement_provider
    else:
        helper.kb.rerank_provider_id = "rerank"
        helper.prov_mgr.get_provider_by_id.side_effect = {
            helper.kb.embedding_provider_id: mock_embedding_provider,
            "rerank": replacement_provider,
        }.get

    async def close_old():
        assert helper.vec_db is not old
        helper.vec_db.initialize.assert_awaited_once()

    old.close.side_effect = close_old
    await helper.initialize()
    new = helper.vec_db
    assert getattr(new, f"{provider}_provider") is replacement_provider
    assert await helper._ensure_vec_db() is new
    old.close.assert_awaited_once()
    new.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_failed_replacement_closes_candidate_and_preserves_old_database(
    vec_db_helper, vec_db_factory, mock_embedding_provider, error
):
    helper = vec_db_helper
    await helper.initialize()
    old = helper.vec_db
    helper.prov_mgr.get_provider_by_id.return_value = MagicMock()
    candidate = MagicMock(initialize=AsyncMock(side_effect=error), close=AsyncMock())
    vec_db_factory.side_effect = [candidate]
    with pytest.raises(error):
        await helper.initialize()
    candidate.close.assert_awaited_once()
    assert helper.vec_db is old
    helper.prov_mgr.get_provider_by_id.return_value = mock_embedding_provider
    assert await helper._ensure_vec_db() is old
    old.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminate_is_safe_before_and_after_initialization(
    vec_db_helper, vec_db_factory
):
    helper = vec_db_helper
    await helper.terminate()
    await helper.initialize()
    old = helper.vec_db
    await asyncio.gather(helper.terminate(), helper.terminate())
    old.close.assert_awaited_once()
    await helper.initialize()
    new = helper.vec_db
    assert new is not old
    await helper.terminate()
    new.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lookup", "rerank"])
async def test_rerank_failures_do_not_log_credentials(vec_db_helper, failure, caplog):
    from astrbot.core.knowledge_base.retrieval.manager import RetrievalManager
    from astrbot.core.knowledge_base.retrieval.rank_fusion import RankFusion
    from astrbot.core.knowledge_base.retrieval.sparse_retriever import (
        SparseRetriever,
    )
    from astrbot.core.provider.sources.xinference_rerank_source import (
        XinferenceRerankProvider,
    )

    helper = vec_db_helper
    kb, db = helper.kb, helper.kb_db
    kb.kb_id = "kb-1"
    kb.rerank_provider_id = "reranker"
    helper.vec_db = AsyncMock()
    helper.vec_db.retrieve.return_value = []
    helper.vec_db.document_storage.search_sparse = AsyncMock(
        return_value=[
            {
                "doc_id": "chunk",
                "text": "apple",
                "metadata": '{"kb_doc_id":"doc","chunk_index":0}',
                "score": -1.0,
            }
        ]
    )
    db.get_documents_with_metadata_batch = AsyncMock(
        return_value={
            "doc": {"document": MagicMock(doc_name="fruit"), "knowledge_base": kb}
        }
    )
    error = RuntimeError(
        'HTTP 500: {"token": "private-token"} rejected Bearer test=private-suffix'
    )
    lookup = helper.prov_mgr.get_provider_by_id
    if failure == "lookup":
        lookup.side_effect = error
    else:

        class _FailingRequest:
            async def __aenter__(self):
                raise error

            async def __aexit__(self, *_args):
                return None

        class _FailingSession:
            def post(self, *_args, **_kwargs):
                return _FailingRequest()

        provider = XinferenceRerankProvider.__new__(XinferenceRerankProvider)
        provider.base_url = "https://rerank.example.test"
        provider.model_uid = "rerank-model"
        provider.model = SimpleNamespace(session=_FailingSession(), auth_headers={})
        lookup.return_value = provider

    manager = RetrievalManager(SparseRetriever(db), RankFusion(db), db)
    with caplog.at_level(logging.WARNING, logger="astrbot"):
        results = await manager.retrieve("apple", [kb.kb_id], {kb.kb_id: helper})
    assert results[0].content == "apple"
    assert "RuntimeError" in caplog.text
    if failure == "rerank":
        assert "HTTP 500" in caplog.text
    assert "private-token" not in caplog.text
    assert "private-suffix" not in caplog.text
    assert "Traceback" not in caplog.text
