import asyncio
import copy
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig, ConfigRevisionConflict
from astrbot.core.platform.catalog import PlatformAdapterDescriptor, PlatformCatalog
from astrbot.core.platform.sources.napcat.napcat_platform_adapter import (
    NAPCAT_CONFIG_METADATA,
)
from astrbot.core.provider.catalog import ProviderCatalog
from astrbot.core.utils.llm_metadata import LLMMetadataCatalog
from astrbot.core.utils.totp import TotpRuntimeState
from astrbot.dashboard.responses import ApiError, DashboardValidationError
from astrbot.dashboard.services import config_service


def _runtime(
    *,
    config: dict,
    provider_manager: object | None = None,
    platform_catalog: PlatformCatalog | None = None,
    provider_catalog: ProviderCatalog | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        astrbot_config=config,
        provider_manager=provider_manager
        or SimpleNamespace(dynamic_import_provider=lambda _provider_type: None),
        catalogs=SimpleNamespace(
            platforms=platform_catalog or PlatformCatalog(),
            providers=provider_catalog or ProviderCatalog(),
            plugins=SimpleNamespace(all=lambda: ()),
        ),
    )


def test_ensure_dashboard_platform_metadata_loaded_imports_napcat_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported: list[str] = []
    catalog = PlatformCatalog()

    monkeypatch.setattr(
        config_service,
        "discover_platform_adapter",
        lambda adapter_type, _catalog: imported.append(adapter_type),
    )

    config_service._ensure_dashboard_platform_metadata_loaded(catalog)

    assert imported == ["napcat"]


def test_ensure_dashboard_platform_metadata_loaded_skips_import_when_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = PlatformCatalog()
    adapter = type("NapCatAdapter", (), {})
    catalog.register(
        PlatformAdapterDescriptor.create(
            name="napcat",
            description="NapCat",
            default_config_tmpl=None,
            adapter_display_name=None,
            logo_path=None,
            support_streaming_message=True,
            i18n_resources=None,
            config_metadata=None,
        ),
        adapter,
    )

    def _unexpected_discovery(_: str, __: PlatformCatalog) -> None:
        raise AssertionError("discovery should not be called")

    monkeypatch.setattr(
        config_service,
        "discover_platform_adapter",
        _unexpected_discovery,
    )

    config_service._ensure_dashboard_platform_metadata_loaded(catalog)


def test_sensitive_config_changed_ignores_redacted_placeholders() -> None:
    current = {
        "provider": [{"id": "demo", "api_key": "secret"}],
        "plain": "before",
    }
    posted = {
        "provider": [
            {"id": "demo", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER}
        ],
        "plain": "after",
    }

    assert not config_service.sensitive_config_changed(
        current, posted, missing_is_change=False
    )
    posted["provider"][0]["api_key"] = "new-secret"
    assert config_service.sensitive_config_changed(
        current, posted, missing_is_change=False
    )

    list_current = {"key": ["secret-1", "secret-2"]}
    list_redacted = {
        "key": [
            config_service.REDACTED_SECRET_PLACEHOLDER,
            config_service.REDACTED_SECRET_PLACEHOLDER,
        ]
    }
    assert not config_service.sensitive_config_changed(
        list_current, list_redacted, missing_is_change=False
    )
    list_redacted["key"][1] = "new-secret"
    assert config_service.sensitive_config_changed(
        list_current, list_redacted, missing_is_change=False
    )


def test_restore_matches_list_entries_by_id_not_position() -> None:
    current = {
        "coding_agents": [
            {"id": "a", "providers": [{"id": "p1", "api_key": "key-a"}]},
            {"id": "b", "providers": [{"id": "p2", "api_key": "key-b"}]},
        ]
    }
    posted = copy.deepcopy(current)
    posted["coding_agents"].reverse()
    for agent in posted["coding_agents"]:
        for provider in agent["providers"]:
            provider["api_key"] = config_service.REDACTED_SECRET_PLACEHOLDER

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    moved = restored["coding_agents"]
    assert [agent["id"] for agent in moved] == ["b", "a"]
    assert [agent["providers"][0]["api_key"] for agent in moved] == [
        "key-b",
        "key-a",
    ]


def test_sensitive_config_changed_matches_list_entries_by_id() -> None:
    current = {
        "providers": [
            {"id": "a", "api_key": "key-a"},
            {"id": "b", "api_key": "key-b"},
        ]
    }
    posted = {
        "providers": [
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "a", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }

    assert not config_service.sensitive_config_changed(
        current, posted, missing_is_change=False
    )

    posted["providers"][0]["api_key"] = "replacement"
    assert config_service.sensitive_config_changed(
        current, posted, missing_is_change=False
    )


def test_restore_blanks_a_placeholder_with_nothing_to_restore_from() -> None:
    current = {"providers": [{"id": "p1", "api_key": "key-a"}]}
    posted = {
        "providers": [
            {"id": "p1", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "p1-copy", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert restored["providers"][0]["api_key"] == "key-a"
    assert restored["providers"][1]["api_key"] == ""


def test_restore_follows_an_entry_the_client_renamed() -> None:
    current = {"providers": [{"id": "p1", "api_key": "key-a"}]}
    posted = {
        "providers": [
            {"id": "p1-renamed", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER}
        ]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert restored["providers"][0]["api_key"] == "key-a"


def test_restore_never_hands_one_stored_key_to_two_entries() -> None:
    current = {
        "providers": [
            {"id": "a", "api_key": "key-a"},
            {"id": "b", "api_key": "key-b"},
        ]
    }
    posted = {
        "providers": [
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "new", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert [item["api_key"] for item in restored["providers"]] == ["key-b", ""]


def test_restore_never_hands_one_stored_key_to_a_duplicate_id() -> None:
    current = {
        "providers": [
            {"id": "a", "api_key": "key-a"},
            {"id": "b", "api_key": "key-b"},
        ]
    }
    posted = {
        "providers": [
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert [item["api_key"] for item in restored["providers"]] == ["key-b", ""]


def test_restore_never_pairs_a_duplicate_id_with_the_next_stored_entry() -> None:
    current = {
        "providers": [
            {"id": "a", "api_key": "key-a"},
            {"id": "b", "api_key": "key-b"},
            {"id": "c", "api_key": "key-c"},
        ]
    }
    posted = {
        "providers": [
            {"id": "a", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "b", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert [item["api_key"] for item in restored["providers"]] == [
        "key-a",
        "key-b",
        "",
    ]


def test_restore_keeps_position_when_ids_do_not_name_the_entries() -> None:
    current = {"items": [{"name": "x", "api_key": "key-a"}]}
    posted = {
        "items": [{"name": "x", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER}]
    }

    restored = config_service._restore_redacted_sensitive_config(posted, current)

    assert restored["items"][0]["api_key"] == "key-a"

    repeated = {
        "items": [
            {"id": "same", "api_key": "key-a"},
            {"id": "same", "api_key": "key-b"},
        ]
    }
    repeated_posted = {
        "items": [
            {"id": "same", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
            {"id": "same", "api_key": config_service.REDACTED_SECRET_PLACEHOLDER},
        ]
    }
    restored_repeated = config_service._restore_redacted_sensitive_config(
        repeated_posted, repeated
    )

    assert [item["api_key"] for item in restored_repeated["items"]] == [
        "key-a",
        "key-b",
    ]


def test_profile_and_system_config_responses_redact_secrets(tmp_path) -> None:
    current = AstrBotConfig(str(tmp_path / "profile.json"))
    current.update(
        {
            "dashboard": {"jwt_secret": "jwt-secret"},
            "provider": [{"id": "demo", "api_key": "provider-secret"}],
            "provider_sources": [],
            "platform": [],
        }
    )
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )

    assert (
        service.get_profile("default")["config"]["provider"][0]["api_key"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert (
        service.get_system_config()["config"]["dashboard"]["jwt_secret"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    before = service.get_profile("default")
    current["dashboard"]["jwt_secret"] = "changed"
    after = service.get_profile("default")
    assert before["config"] == after["config"]
    assert before["revision"] != after["revision"]


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("classifier", "confidence_threshold", -0.1),
        ("classifier", "confidence_threshold", 2),
        ("classifier", "confidence_threshold", False),
        ("classifier", "confidence_threshold", float("nan")),
        ("work_loop", "max_concurrent", 1.5),
        ("work_loop", "max_concurrent", True),
        ("work_loop", "max_concurrent", 0),
        ("work_session", "max_age_seconds", 0),
        ("work_session", "max_age_seconds", 10**12),
        ("work_session", "max_age_seconds", "60"),
    ],
)
@pytest.mark.asyncio
async def test_bad_btw_settings_cannot_be_persisted(tmp_path, section, key, value):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    before = path.read_bytes()
    candidate, _ = current.edit_snapshot()
    candidate["btw"][section][key] = value
    with pytest.raises(DashboardValidationError, match=rf"btw\.{section}\.{key}"):
        await config_service.save_config_async(candidate, current, is_core=True)
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_failed_save_does_not_publish_settings_or_revision(tmp_path, monkeypatch):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    before = path.read_bytes()
    initial, revision = current.edit_snapshot()

    def failing_dump(*args, **kwargs):
        raise OSError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("astrbot.core.config.astrbot_config.json.dump", failing_dump)
        with pytest.raises(OSError, match="disk unavailable"):
            await current.save_config_async({"btw": {"enabled": True}})

    assert path.read_bytes() == before
    assert current["btw"]["enabled"] is False
    assert current.edit_snapshot() == (initial, revision)

    # A later background save must not persist the failed settings.
    assert await current.save_config_async()
    stored = AstrBotConfig._load_config_dict(str(path))
    assert stored["btw"]["enabled"] is False
    assert current.edit_snapshot()[1] == revision


@pytest.mark.asyncio
async def test_failed_conditional_save_keeps_draft_revision_and_allows_retry(
    tmp_path, monkeypatch
):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    before = path.read_bytes()
    initial, revision = current.edit_snapshot()

    def failing_dump(*args, **kwargs):
        raise OSError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("astrbot.core.config.astrbot_config.json.dump", failing_dump)
        with pytest.raises(OSError, match="disk unavailable"):
            await current.save_config_revision(
                {"btw": {"enabled": True}},
                expected_revision=revision,
            )

    assert path.read_bytes() == before
    assert current["btw"]["enabled"] is False
    assert current.edit_snapshot() == (initial, revision)

    retried = await current.save_config_revision(
        {"btw": {"enabled": True}},
        expected_revision=revision,
    )
    assert retried is not None
    assert retried != revision
    assert current["btw"]["enabled"] is True


@pytest.mark.asyncio
async def test_reverted_edit_does_not_revive_stale_revision(tmp_path):
    current = AstrBotConfig(str(tmp_path / "profile.json"))
    original, stale_revision = current.edit_snapshot()
    assert original["btw"]["enabled"] is False

    changed = copy.deepcopy(original)
    changed["btw"]["enabled"] = True
    after_change = await current.save_config_revision(
        changed,
        expected_revision=stale_revision,
    )
    assert after_change is not None
    assert after_change != stale_revision

    reverted = copy.deepcopy(original)
    after_revert = await current.save_config_revision(
        reverted,
        expected_revision=after_change,
    )
    assert after_revert is not None
    assert current["btw"]["enabled"] is False
    assert after_revert != stale_revision

    stale_edit = copy.deepcopy(original)
    stale_edit["timezone"] = "UTC"
    with pytest.raises(ConfigRevisionConflict):
        await current.save_config_revision(
            stale_edit,
            expected_revision=stale_revision,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "key", "legacy_value", "corrected_value"),
    [
        ("classifier", "confidence_threshold", 1.5, 0.5),
        ("work_loop", "max_concurrent", 0, 2),
        ("work_session", "max_age_seconds", 0, 60),
    ],
)
async def test_legacy_invalid_btw_values_save_unrelated_and_can_be_corrected(
    tmp_path, section, key, legacy_value, corrected_value
):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["btw"][section][key] = legacy_value
    assert await current.save_config_async()
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )

    profile = service.get_profile("default")
    profile["config"]["timezone"] = "UTC"
    await service.update_profile(
        "default",
        profile["config"],
        subject="test",
        expected_revision=profile["revision"],
    )
    stored = AstrBotConfig._load_config_dict(str(path))
    assert stored["timezone"] == "UTC"
    assert stored["btw"][section][key] == legacy_value

    reloaded = service.get_profile("default")
    corrected = copy.deepcopy(reloaded["config"])
    corrected["btw"][section][key] = corrected_value
    await service.update_profile(
        "default",
        corrected,
        subject="test",
        expected_revision=reloaded["revision"],
    )
    stored = AstrBotConfig._load_config_dict(str(path))
    assert stored["btw"][section][key] == corrected_value

    invalid = service.get_profile("default")
    invalid["config"]["btw"][section][key] = legacy_value
    with pytest.raises(
        DashboardValidationError,
        match=rf"btw\.{section}\.{key}",
    ):
        await service.update_profile(
            "default",
            invalid["config"],
            subject="test",
            expected_revision=invalid["revision"],
        )


@pytest.mark.asyncio
async def test_profile_revision_is_bound_to_one_snapshot_and_config_object(tmp_path):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    first, revision = current.edit_snapshot()
    first["btw"]["enabled"] = True
    same_read = await asyncio.gather(
        current.save_config_revision(first, expected_revision=revision),
        current.save_config_revision(first, expected_revision=revision),
        return_exceptions=True,
    )
    saved = [value for value in same_read if isinstance(value, str)]
    assert len(saved) == 1
    assert sum(isinstance(value, ConfigRevisionConflict) for value in same_read) == 1
    assert current.edit_snapshot()[1] == saved[0]
    reloaded = AstrBotConfig(str(path))
    with pytest.raises(ConfigRevisionConflict):
        await reloaded.save_config_revision(first, expected_revision=saved[0])
    await current.save_config_async()
    assert current.edit_snapshot()[1] == saved[0]
    await current.save_config_async({"timezone": "Europe/Paris"})
    with pytest.raises(ConfigRevisionConflict):
        await current.save_config_revision(first, expected_revision=saved[0])


@pytest.fixture
def default_profile(tmp_path):
    current = AstrBotConfig(str(tmp_path / "profile.json"))
    current["platform"] = [{"id": "demo", "weixin_oc_sync_buf": "first"}]
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )
    return current, service


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["first", "next"])
async def test_background_platform_saves_leave_default_profile_editable(
    default_profile, cursor
):
    current, service = default_profile
    draft = service.get_profile("default")
    draft["config"]["btw"]["work_session"]["max_age_seconds"] = 90
    current["platform"][0]["weixin_oc_sync_buf"] = cursor
    await current.save_config_async()
    assert service.get_system_config()["revision"] == draft["revision"]
    revision = await service.update_profile(
        "default", draft["config"], subject="test", expected_revision=draft["revision"]
    )
    assert revision == service.get_profile("default")["revision"]
    stored = AstrBotConfig._load_config_dict(current.config_path)
    assert stored["platform"][0]["weixin_oc_sync_buf"] == cursor
    assert stored["btw"]["work_session"]["max_age_seconds"] == 90
    service.core_control.reload_pipeline_scheduler.assert_awaited_once_with("default")


@pytest.mark.asyncio
async def test_conditional_edit_keeps_managed_fields_changed_during_validation(
    default_profile,
):
    current, _ = default_profile
    managed = frozenset({"provider_sources", "provider", "platform"})
    draft, revision = current.edit_snapshot(managed_fields=managed)
    draft["btw"]["enabled"] = True
    # The service may have copied these fields before awaiting a step-up.
    for field in managed:
        current[field] = [{"id": "new"}]
    await current.save_config_async()
    await current.save_config_revision(
        draft, expected_revision=revision, managed_fields=managed
    )
    stored = AstrBotConfig._load_config_dict(current.config_path)
    for field in managed:
        assert stored[field] == [{"id": "new"}]
    assert stored["btw"]["enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("competing_edit", [False, True])
async def test_overtaken_save_reloads_only_if_the_edit_was_persisted(
    default_profile, monkeypatch, competing_edit
):
    current, service = default_profile
    draft = service.get_profile("default")
    draft["config"]["btw"]["work_session"]["max_age_seconds"] = 90
    started = threading.Event()
    release = threading.Event()
    write = AstrBotConfig._write_config_snapshot

    def block_first_write(self, snapshot, revision, indent):
        if not started.is_set():
            started.set()
            assert release.wait(timeout=5)
        return write(self, snapshot, revision, indent)

    monkeypatch.setattr(AstrBotConfig, "_write_config_snapshot", block_first_write)
    pending = asyncio.create_task(
        service.update_profile(
            "default",
            draft["config"],
            subject="test",
            expected_revision=draft["revision"],
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        current["platform"][0]["weixin_oc_sync_buf"] = "next"
        if competing_edit:
            current["btw"]["work_session"]["max_age_seconds"] = 120
        assert await current.save_config_async()
    finally:
        release.set()
    reload = service.core_control.reload_pipeline_scheduler
    if competing_edit:
        with pytest.raises(ApiError) as conflict:
            await pending
        assert conflict.value.status_code == 409
        assert conflict.value.data == {"revision_conflict": True}
        reload.assert_not_awaited()
    else:
        assert await pending == service.get_system_config()["revision"]
        reload.assert_awaited_once_with("default")
    stored = AstrBotConfig._load_config_dict(current.config_path)
    assert stored["platform"][0]["weixin_oc_sync_buf"] == "next"
    assert stored["btw"]["work_session"]["max_age_seconds"] == (
        120 if competing_edit else 90
    )


def test_provider_source_response_strips_removed_responses_web_search_fields():
    runtime = _runtime(config={})
    service = config_service.ProviderConfigService(
        runtime.astrbot_config,
        runtime.provider_manager,
        runtime.catalogs.providers,
        LLMMetadataCatalog(),
    )

    normalized = service._ensure_provider_type(
        {
            "type": "openai_responses",
            "web_search": {
                "enable": True,
                "allowed_domains": ["example.com"],
                "blocked_domains": ["removed.example"],
                "external_web_access": True,
                "return_token_budget": "unlimited",
            },
        }
    )

    assert normalized["web_search"] == {
        "enable": True,
        "allowed_domains": ["example.com"],
    }


@pytest.mark.asyncio
async def test_get_astrbot_config_loads_dashboard_platform_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[bool] = []

    monkeypatch.setattr(
        config_service,
        "_ensure_dashboard_platform_metadata_loaded",
        lambda _catalog: called.append(True),
    )
    runtime = _runtime(config={})
    service = config_service.ConfigDisplayService(
        runtime.astrbot_config,
        runtime.catalogs.platforms,
        runtime.catalogs.providers,
        runtime.catalogs.plugins,
        SimpleNamespace(register_file=AsyncMock()),
    )

    result = await service.get_astrbot_config()

    assert called == [True]
    assert "metadata" in result
    assert "config" in result
    assert (
        result["metadata"]["platform_group"]["metadata"]["platform"]["logo_tokens"]
        == {}
    )


@pytest.mark.asyncio
async def test_platform_logo_refreshes_expired_cached_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    logo = tmp_path / "logo.svg"
    logo.write_text("<svg/>", encoding="utf-8")
    token_service = SimpleNamespace(
        check_token_expired=AsyncMock(side_effect=[True, False, False]),
        register_snapshot=AsyncMock(return_value="new-token"),
    )
    registration = SimpleNamespace(cls_type=object)
    platform = SimpleNamespace(name="demo", logo_path=logo.name)
    catalog = SimpleNamespace(
        get=lambda _name: registration,
        metadata=lambda: [platform, SimpleNamespace(name="no-logo", logo_path=None)],
    )
    service = config_service.ConfigDisplayService(
        SimpleNamespace(),
        catalog,
        SimpleNamespace(),
        SimpleNamespace(),
        token_service,
    )
    service._logo_token_cache[f"{platform.name}:{platform.logo_path}"] = "old-token"
    monkeypatch.setattr(
        config_service.inspect, "getfile", lambda _cls: str(tmp_path / "adapter.py")
    )

    assert await service.resolve_platform_logo_token(platform) == "new-token"
    token_service.register_snapshot.assert_awaited_once_with(
        str(logo),
        ttl_seconds=3600,
    )
    cache_key = f"{platform.name}:{platform.logo_path}"
    assert service._logo_token_cache[cache_key] == "new-token"

    assert await service.resolve_platform_logo_token(platform) == "new-token"
    token_service.register_snapshot.assert_awaited_once()
    assert (
        await service.resolve_platform_logo_token(
            SimpleNamespace(name="no-logo", logo_path=None)
        )
        is None
    )
    assert await service.get_platform_logo_tokens() == {"demo": "new-token"}

    empty_catalog_service = config_service.ConfigDisplayService(
        SimpleNamespace(),
        SimpleNamespace(metadata=lambda: []),
        SimpleNamespace(),
        SimpleNamespace(),
        token_service,
    )
    assert await empty_catalog_service.get_platform_logo_tokens() == {}


@pytest.mark.asyncio
async def test_get_astrbot_config_places_logo_tokens_in_platform_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    logo = tmp_path / "logo.svg"
    logo.write_text("<svg/>", encoding="utf-8")
    catalog = PlatformCatalog()
    catalog.register(
        PlatformAdapterDescriptor.create(
            name="demo",
            description="Demo adapter",
            default_config_tmpl={"type": "demo"},
            adapter_display_name="Demo",
            logo_path=logo.name,
            support_streaming_message=False,
            i18n_resources=None,
            config_metadata=None,
        ),
        object,
    )
    token_service = SimpleNamespace(
        check_token_expired=AsyncMock(return_value=False),
        register_snapshot=AsyncMock(return_value="logo-token"),
    )
    monkeypatch.setattr(
        config_service,
        "_ensure_dashboard_platform_metadata_loaded",
        lambda _catalog: None,
    )
    monkeypatch.setattr(
        config_service.inspect, "getfile", lambda _cls: str(tmp_path / "adapter.py")
    )
    service = config_service.ConfigDisplayService(
        {},
        catalog,
        ProviderCatalog(),
        SimpleNamespace(),
        token_service,
    )

    result = await service.get_astrbot_config()

    platform_metadata = result["metadata"]["platform_group"]["metadata"]["platform"]
    assert platform_metadata["logo_tokens"] == {"demo": "logo-token"}
    assert "logo_token" not in platform_metadata["config_template"]["demo"]


@pytest.mark.asyncio
async def test_get_astrbot_config_redacts_sensitive_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_service,
        "_ensure_dashboard_platform_metadata_loaded",
        lambda _catalog: None,
    )
    runtime = _runtime(
        config={
            "dashboard": {
                "jwt_secret": "jwt-secret",
                "pbkdf2_password": "pbkdf2-hash",
                "totp": {
                    "enable": True,
                    "secret": "totp-secret",
                    "recovery_code_hash": "recovery-hash",
                },
            },
            "provider": [
                {"id": "demo", "key": ["sk-live-1", "sk-live-2"]},
                {"id": "embed", "embedding_api_key": "embed-secret"},
            ],
            "provider_settings": {},
            "agent_runner": {
                "runner_type": "local",
                "config": {"model": {"provider_id": "demo"}},
            },
        },
    )
    service = config_service.ConfigDisplayService(
        runtime.astrbot_config,
        runtime.catalogs.platforms,
        runtime.catalogs.providers,
        runtime.catalogs.plugins,
        SimpleNamespace(register_file=AsyncMock()),
    )

    result = await service.get_astrbot_config()
    redacted = result["config"]

    assert (
        redacted["dashboard"]["jwt_secret"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert (
        redacted["dashboard"]["pbkdf2_password"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert (
        redacted["dashboard"]["totp"]["secret"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert (
        redacted["dashboard"]["totp"]["recovery_code_hash"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert redacted["provider"][0]["key"] == [
        config_service.REDACTED_SECRET_PLACEHOLDER,
        config_service.REDACTED_SECRET_PLACEHOLDER,
    ]
    assert (
        redacted["provider"][1]["embedding_api_key"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert redacted["agent_runner"]["config"]["model"]["provider_id"] == "demo"


def test_inject_platform_metadata_with_i18n_rewrites_field_labels() -> None:
    metadata = {
        "platform_group": {
            "metadata": {
                "platform": {
                    "items": {},
                }
            }
        }
    }
    translations: dict = {}
    platform = SimpleNamespace(
        name="napcat",
        config_metadata={
            "ws_url": {
                "description": "NapCat WebSocket URL",
                "hint": "NapCat OneBot v11 forward WebSocket URL.",
            },
            "max_frame_size_mb": {
                "description": "Max Frame Size MB",
                "hint": "Maximum inbound WebSocket frame size in megabytes.",
                "collapsed": True,
            },
        },
        i18n_resources={
            "zh-CN": {
                "ws_url": {
                    "description": "NapCat WebSocket 地址",
                    "hint": "NapCat OneBot v11 正向 WebSocket 地址。",
                },
                "max_frame_size_mb": {
                    "description": "最大帧大小(MB)",
                    "hint": "允许接收的单个 WebSocket 帧的最大大小，单位 MB。",
                },
            },
            "ru-RU": {
                "ws_url": {
                    "description": "Russian URL",
                    "hint": "Russian hint",
                }
            },
        },
    )

    config_service.ConfigDisplayService.inject_platform_metadata_with_i18n(
        platform,
        metadata,
        translations,
    )

    assert metadata["platform_group"]["metadata"]["platform"]["items"]["ws_url"] == {
        "description": "platform_group.platform.napcat.ws_url.description",
        "hint": "platform_group.platform.napcat.ws_url.hint",
    }
    assert metadata["platform_group"]["metadata"]["platform"]["items"][
        "max_frame_size_mb"
    ] == {
        "description": "platform_group.platform.napcat.max_frame_size_mb.description",
        "hint": "platform_group.platform.napcat.max_frame_size_mb.hint",
        "collapsed": True,
    }
    assert translations["zh-CN"]["platform_group"]["platform"]["napcat"] == {
        "ws_url": {
            "description": "NapCat WebSocket 地址",
            "hint": "NapCat OneBot v11 正向 WebSocket 地址。",
        },
        "max_frame_size_mb": {
            "description": "最大帧大小(MB)",
            "hint": "允许接收的单个 WebSocket 帧的最大大小，单位 MB。",
        },
    }
    assert "ru-RU" not in translations


def test_list_bot_types_includes_supported_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakePlatformClass:
        @classmethod
        def declared_supported_actions(cls) -> list[str]:
            return ["send_poke", "send_like"]

    catalog = PlatformCatalog()
    catalog.register(
        PlatformAdapterDescriptor.create(
            name="napcat",
            description="NapCat platform adapter",
            default_config_tmpl={"type": "napcat"},
            adapter_display_name="NapCat",
            logo_path=None,
            support_streaming_message=False,
            i18n_resources=None,
            config_metadata={"ws_url": {"type": "string"}},
        ),
        _FakePlatformClass,
    )
    monkeypatch.setattr(
        config_service,
        "_ensure_dashboard_platform_metadata_loaded",
        lambda _catalog: None,
    )

    runtime = _runtime(config={}, platform_catalog=catalog)
    service = config_service.BotConfigService(
        runtime.astrbot_config,
        runtime.catalogs.platforms,
        SimpleNamespace(),
    )

    result = service.list_bot_types()

    assert result["bot_types"][0]["supported_actions"] == ["send_poke", "send_like"]
    assert "logo_token" not in result["bot_types"][0]

    with_logo = service.list_bot_types(logo_tokens={"napcat": "logo-token"})

    assert with_logo["bot_types"][0]["logo_token"] == "logo-token"


def test_napcat_config_metadata_uses_supported_numeric_types() -> None:
    assert NAPCAT_CONFIG_METADATA["timeout_seconds"]["type"] == "float"
    assert NAPCAT_CONFIG_METADATA["reconnect_interval_seconds"]["type"] == "float"
    assert NAPCAT_CONFIG_METADATA["max_frame_size_mb"]["type"] == "int"


def test_napcat_config_metadata_hides_advanced_ws_fields_by_default() -> None:
    assert NAPCAT_CONFIG_METADATA["token"]["collapsed"] is True
    assert NAPCAT_CONFIG_METADATA["verify_ssl"]["collapsed"] is True
    assert NAPCAT_CONFIG_METADATA["timeout_seconds"]["collapsed"] is True
    assert NAPCAT_CONFIG_METADATA["reconnect_interval_seconds"]["collapsed"] is True
    assert NAPCAT_CONFIG_METADATA["max_frame_size_mb"]["collapsed"] is True


@pytest.mark.asyncio
async def test_save_config_async_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda *args, **kwargs: (_ for _ in ()).throw(asyncio.CancelledError()),
    )

    with pytest.raises(asyncio.CancelledError):
        await config_service.save_config_async(
            {},
            SimpleNamespace(save_config_async=AsyncMock()),
        )


@pytest.mark.asyncio
async def test_save_config_async_restores_redacted_sensitive_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda post_config, _schema, _is_core, **_kwargs: ([], post_config),
    )

    class FakeConfig(dict):
        def __init__(self, initial: dict) -> None:
            super().__init__(copy.deepcopy(initial))
            self.saved = None

        async def save_config_async(
            self,
            post_config=None,
            *,
            indent: int = 2,
        ) -> None:  # noqa: ARG002
            self.saved = copy.deepcopy(post_config)
            self.clear()
            self.update(post_config)

    current = FakeConfig(
        {
            "dashboard": {
                "jwt_secret": "jwt-secret",
                "pbkdf2_password": "pbkdf2-hash",
                "totp": {
                    "enable": True,
                    "secret": "totp-secret",
                    "recovery_code_hash": "recovery-hash",
                },
            },
            "provider": [
                {"id": "demo", "key": ["sk-live-1", "sk-live-2"]},
                {"id": "embed", "embedding_api_key": "embed-secret"},
            ],
            "provider_settings": {},
            "agent_runner": {
                "runner_type": "local",
                "config": {"model": {"provider_id": "demo"}},
            },
        }
    )
    posted = {
        "dashboard": {
            "jwt_secret": config_service.REDACTED_SECRET_PLACEHOLDER,
            "pbkdf2_password": config_service.REDACTED_SECRET_PLACEHOLDER,
            "totp": {
                "enable": True,
                "secret": config_service.REDACTED_SECRET_PLACEHOLDER,
                "recovery_code_hash": config_service.REDACTED_SECRET_PLACEHOLDER,
            },
        },
        "provider": [
            {
                "id": "demo",
                "key": [
                    config_service.REDACTED_SECRET_PLACEHOLDER,
                    config_service.REDACTED_SECRET_PLACEHOLDER,
                ],
            },
            {
                "id": "embed",
                "embedding_api_key": config_service.REDACTED_SECRET_PLACEHOLDER,
            },
        ],
        "provider_settings": {},
        "agent_runner": {
            "runner_type": "local",
            "config": {"model": {"provider_id": "embed"}},
        },
    }

    await config_service.save_config_async(posted, current, is_core=True)

    assert current.saved["dashboard"]["jwt_secret"] == "jwt-secret"
    assert current.saved["dashboard"]["pbkdf2_password"] == "pbkdf2-hash"
    assert current.saved["dashboard"]["totp"]["secret"] == "totp-secret"
    assert current.saved["dashboard"]["totp"]["recovery_code_hash"] == "recovery-hash"
    assert current.saved["provider"][0]["key"] == ["sk-live-1", "sk-live-2"]
    assert current.saved["provider"][1]["embedding_api_key"] == "embed-secret"
    assert current.saved["agent_runner"]["config"]["model"]["provider_id"] == "embed"


@pytest.mark.asyncio
async def test_save_config_async_validates_grouped_sections() -> None:
    class FakeConfig(dict):
        def __init__(self, initial: dict) -> None:
            super().__init__(copy.deepcopy(initial))
            self.saved = None

        async def save_config_async(
            self,
            post_config=None,
            *,
            indent: int = 2,
        ) -> bool:  # noqa: ARG002
            self.saved = copy.deepcopy(post_config)
            self.clear()
            self.update(post_config)
            return True

    current = FakeConfig(
        {
            "knowledge_base": {
                "names": [],
                "fusion_top_k": 20,
                "final_top_k": 5,
                "agentic_mode": False,
            }
        }
    )

    posted = copy.deepcopy(dict(current))
    posted["knowledge_base"]["final_top_k"] = "7"
    await config_service.save_config_async(posted, current, is_core=True)
    assert current.saved["knowledge_base"]["final_top_k"] == 7

    posted["knowledge_base"]["agentic_mode"] = "false"
    with pytest.raises(DashboardValidationError):
        await config_service.save_config_async(posted, current, is_core=True)


@pytest.mark.asyncio
async def test_save_config_async_preserves_nullable_gemini_thinking_budget() -> None:
    class FakeConfig(dict):
        def __init__(self, initial: dict) -> None:
            super().__init__(copy.deepcopy(initial))
            self.saved = None

        async def save_config_async(
            self,
            post_config=None,
            *,
            indent: int = 2,
        ) -> bool:  # noqa: ARG002
            self.saved = copy.deepcopy(post_config)
            self.clear()
            self.update(post_config)
            return True

    current = FakeConfig({"provider": []})
    posted = {
        "provider": [
            {
                "id": "gemini",
                "type": "googlegenai_chat_completion",
                "provider_type": "chat_completion",
                "gm_thinking_config": {"budget": None, "level": "AUTO"},
            }
        ]
    }

    await config_service.save_config_async(posted, current, is_core=True)

    assert current.saved["provider"][0]["gm_thinking_config"]["budget"] is None


@pytest.mark.asyncio
async def test_save_config_async_uses_plain_dict_snapshot_for_live_config(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda post_config, _schema, _is_core, **_kwargs: ([], post_config),
    )

    config_path = tmp_path / "cmd_config.json"
    config_path.write_text('{"config_version": 2}', encoding="utf-8")

    config = AstrBotConfig(config_path=str(config_path), default_config={})
    object.__setattr__(config, "_runtime_lock", threading.Lock())
    config["provider_sources"] = [{"id": "demo", "type": "openai_chat_completions"}]

    await config_service.save_config_async(config, config, is_core=True)

    saved = AstrBotConfig._load_config_dict(str(config_path))
    assert "_runtime_lock" not in saved
    assert saved["provider_sources"][0]["id"] == "demo"


@pytest.mark.asyncio
async def test_plugin_config_does_not_reload_when_save_is_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = SimpleNamespace(
        schema={},
        save_config_async=AsyncMock(return_value=False),
    )
    plugin_lifecycle = SimpleNamespace(reload=AsyncMock(return_value=(True, None)))
    service = config_service.ConfigFileService(
        SimpleNamespace(
            get_by_name=lambda _name: SimpleNamespace(config=plugin_config)
        ),
        plugin_lifecycle,
    )
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(ApiError) as exc_info:
        await service.save_plugin_configs({"enabled": True}, "example-plugin")

    assert exc_info.value.status_code == 409
    plugin_lifecycle.reload.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_config_does_not_change_runtime_when_save_is_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save = AsyncMock(return_value=False)
    monkeypatch.setattr(config_service, "save_config_async", save)
    platform_manager = SimpleNamespace(
        load_platform=AsyncMock(),
        reload=AsyncMock(),
        terminate_platform=AsyncMock(),
    )
    service = config_service.BotConfigService(
        {
            "platform": [
                {"id": "existing", "type": "webchat", "enable": True},
            ],
        },
        PlatformCatalog(),
        platform_manager,
    )

    with pytest.raises(ApiError) as create_exc:
        await service.create_bot({"id": "new", "type": "webchat", "enable": True})
    with pytest.raises(ApiError) as update_exc:
        await service.update_bot(
            "existing",
            {"id": "existing", "type": "webchat", "enable": False},
        )
    with pytest.raises(ApiError) as delete_exc:
        await service.delete_bot("existing")

    assert create_exc.value.status_code == 409
    assert update_exc.value.status_code == 409
    assert delete_exc.value.status_code == 409
    assert save.await_count == 3
    # A superseded delete still terminates and restores the adapter.
    platform_manager.load_platform.assert_awaited_once()
    platform_manager.reload.assert_not_awaited()
    platform_manager.terminate_platform.assert_awaited_once_with("existing")


@pytest.mark.asyncio
async def test_provider_source_config_does_not_change_runtime_when_save_is_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save = AsyncMock(return_value=False)
    monkeypatch.setattr(config_service, "save_config_async", save)
    runtime_sources = [{"id": "runtime-source"}]
    provider_manager = SimpleNamespace(
        provider_sources_config=runtime_sources,
        reload=AsyncMock(),
        delete_provider=AsyncMock(),
    )
    service = config_service.ProviderConfigService(
        {
            "provider_sources": [
                {
                    "id": "source-a",
                    "type": "openai_chat_completions",
                    "provider_type": "chat_completion",
                },
            ],
            "provider": [
                {"id": "provider-a", "provider_source_id": "source-a"},
            ],
        },
        provider_manager,
        ProviderCatalog(),
        LLMMetadataCatalog(),
    )

    with pytest.raises(ApiError) as create_exc:
        await service.upsert_provider_source(
            "source-new",
            {
                "id": "source-new",
                "type": "openai_chat_completions",
                "provider_type": "chat_completion",
            },
        )
    with pytest.raises(ApiError) as upsert_exc:
        await service.upsert_provider_source(
            "source-a",
            {
                "id": "source-b",
                "type": "openai_chat_completions",
                "provider_type": "chat_completion",
            },
        )
    with pytest.raises(ApiError) as delete_exc:
        await service.delete_provider_source("source-a")

    assert create_exc.value.status_code == 409
    assert upsert_exc.value.status_code == 409
    assert delete_exc.value.status_code == 409
    assert save.await_count == 3
    assert provider_manager.provider_sources_config is runtime_sources
    provider_manager.reload.assert_not_awaited()
    provider_manager.delete_provider.assert_not_awaited()


def _totp_enabled_config() -> dict:
    return {
        "dashboard": {
            "totp": {
                "enable": True,
                "secret": "totp-secret",
                "recovery_code_hash": "recovery-hash",
            }
        },
        "provider_sources": [],
        "provider": [],
        "platform": [],
    }


@pytest.mark.asyncio
async def test_failed_totp_config_persistence_keeps_runtime_rotation_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = _totp_enabled_config()
    updated = copy.deepcopy(current)
    updated["dashboard"]["totp"] = {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }
    state = SimpleNamespace(
        verify_configured_2fa_code=AsyncMock(return_value=True),
        clear_all=AsyncMock(),
    )
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        state,
    )
    monkeypatch.setattr(
        config_service,
        "save_config_async",
        AsyncMock(side_effect=OSError("disk unavailable")),
    )

    with pytest.raises(OSError, match="disk unavailable"):
        await service.update_profile(
            "default",
            updated,
            subject="dashboard-session:one",
            two_factor_code="123456",
        )

    state.verify_configured_2fa_code.assert_awaited_once_with(
        current,
        "123456",
        subject="dashboard-session:one",
        include_pending=True,
        allow_recovery=False,
    )
    state.clear_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_totp_config_persistence_clears_runtime_rotation_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = _totp_enabled_config()
    updated = copy.deepcopy(current)
    updated["dashboard"]["totp"] = {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }
    state = SimpleNamespace(
        verify_configured_2fa_code=AsyncMock(return_value=True),
        clear_all=AsyncMock(),
    )
    core_control = SimpleNamespace(reload_pipeline_scheduler=AsyncMock())
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        core_control,
        state,
    )
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(config_service, "save_config_async", save)

    await service.update_profile(
        "default",
        updated,
        subject="dashboard-session:one",
        two_factor_code="123456",
    )

    save.assert_awaited_once()
    state.clear_all.assert_awaited_once()
    core_control.reload_pipeline_scheduler.assert_awaited_once_with("default")


@pytest.mark.asyncio
async def test_superseded_totp_config_persistence_keeps_runtime_rotation_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = _totp_enabled_config()
    updated = copy.deepcopy(current)
    updated["dashboard"]["totp"] = {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }
    state = SimpleNamespace(
        verify_configured_2fa_code=AsyncMock(return_value=True),
        clear_all=AsyncMock(),
    )
    core_control = SimpleNamespace(reload_pipeline_scheduler=AsyncMock())
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        core_control,
        state,
    )
    monkeypatch.setattr(
        config_service,
        "save_config_async",
        AsyncMock(return_value=False),
    )

    with pytest.raises(ApiError) as exc_info:
        await service.update_profile(
            "default",
            updated,
            subject="dashboard-session:one",
            two_factor_code="123456",
        )

    assert exc_info.value.status_code == 409
    state.clear_all.assert_not_awaited()
    core_control.reload_pipeline_scheduler.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_profile_clears_routing_entries_for_deleted_config() -> None:
    acm = SimpleNamespace(
        delete_conf=AsyncMock(return_value=True), confs={"default": {}}
    )
    ucr = SimpleNamespace(
        umop_to_conf_id={
            "onebot:group:123": "conf-a",
            "onebot:friend:456": "conf-b",
        },
        update_routing_data=AsyncMock(),
    )
    core_control = SimpleNamespace(remove_pipeline_scheduler=AsyncMock())
    service = config_service.ConfigProfileService(
        acm,
        ucr,
        core_control,
        TotpRuntimeState(),
    )

    await service.delete_profile("conf-a")

    acm.delete_conf.assert_awaited_once_with("conf-a")
    core_control.remove_pipeline_scheduler.assert_awaited_once_with("conf-a")
    ucr.update_routing_data.assert_awaited_once_with({"onebot:friend:456": "conf-b"})


@pytest.mark.asyncio
async def test_delete_profile_preserves_more_specific_routes_for_other_profiles() -> (
    None
):
    acm = SimpleNamespace(
        delete_conf=AsyncMock(return_value=True), confs={"default": {}}
    )
    ucr = SimpleNamespace(
        umop_to_conf_id={
            "::": "conf-a",
            "telegram::": "conf-b",
            "telegram:group:room-*": "conf-b",
            "telegram:group:room-123": "conf-c",
        },
        update_routing_data=AsyncMock(),
    )
    core_control = SimpleNamespace(remove_pipeline_scheduler=AsyncMock())
    service = config_service.ConfigProfileService(
        acm,
        ucr,
        core_control,
        TotpRuntimeState(),
    )

    await service.delete_profile("conf-a")

    core_control.remove_pipeline_scheduler.assert_awaited_once_with("conf-a")
    ucr.update_routing_data.assert_awaited_once_with(
        {
            "telegram::": "conf-b",
            "telegram:group:room-*": "conf-b",
            "telegram:group:room-123": "conf-c",
        }
    )


def test_bot_reads_redact_sensitive_fields() -> None:
    config = {
        "platform": [
            {
                "id": "bot-1",
                "type": "webchat",
                "token": "secret-token",
                "bot_token": "secret-bot-token",
                "api_key": "secret-api-key",
            }
        ]
    }
    runtime = _runtime(config=config)
    service = config_service.BotConfigService(
        runtime.astrbot_config,
        runtime.catalogs.platforms,
        SimpleNamespace(),
    )

    listed = service.list_bots()["bots"][0]
    detail = service.get_bot("bot-1")["bot"]

    for payload in (listed, detail):
        assert payload["token"] == config_service.REDACTED_SECRET_PLACEHOLDER
        assert payload["bot_token"] == config_service.REDACTED_SECRET_PLACEHOLDER
        assert payload["api_key"] == config_service.REDACTED_SECRET_PLACEHOLDER

    assert config["platform"][0]["token"] == "secret-token"
    assert config["platform"][0]["bot_token"] == "secret-bot-token"
    assert config["platform"][0]["api_key"] == "secret-api-key"


@pytest.mark.asyncio
async def test_bot_update_restores_redacted_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[dict] = []

    async def fake_save(post_config, current_config, is_core=False):
        _ = is_core
        saved.append(copy.deepcopy(post_config))
        current_config.clear()
        current_config.update(copy.deepcopy(post_config))
        return True

    monkeypatch.setattr(config_service, "save_config_async", fake_save)
    platform_manager = SimpleNamespace(
        load_platform=AsyncMock(),
        reload=AsyncMock(),
        terminate_platform=AsyncMock(),
    )
    config = {
        "platform": [
            {
                "id": "bot-1",
                "type": "webchat",
                "enable": True,
                "token": "secret-token",
                "bot_token": "secret-bot-token",
            }
        ]
    }
    service = config_service.BotConfigService(
        config,
        PlatformCatalog(),
        platform_manager,
    )

    await service.update_bot(
        "bot-1",
        {
            "id": "bot-1",
            "type": "webchat",
            "enable": False,
            "token": config_service.REDACTED_SECRET_PLACEHOLDER,
            "bot_token": config_service.REDACTED_SECRET_PLACEHOLDER,
        },
    )

    assert saved[0]["platform"][0]["token"] == "secret-token"
    assert saved[0]["platform"][0]["bot_token"] == "secret-bot-token"
    assert saved[0]["platform"][0]["enable"] is False
    reloaded = platform_manager.reload.await_args.args[0]
    assert reloaded["token"] == "secret-token"
    assert reloaded["bot_token"] == "secret-bot-token"


@pytest.mark.asyncio
async def test_bot_save_drops_ui_logo_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[dict] = []

    async def fake_save(post_config, current_config, is_core=False):
        _ = is_core
        saved.append(copy.deepcopy(post_config))
        current_config.clear()
        current_config.update(copy.deepcopy(post_config))
        return True

    monkeypatch.setattr(config_service, "save_config_async", fake_save)
    platform_manager = SimpleNamespace(
        load_platform=AsyncMock(),
        reload=AsyncMock(),
        terminate_platform=AsyncMock(),
    )
    service = config_service.BotConfigService(
        {
            "platform": [
                {"id": "bot-1", "type": "webchat", "enable": True},
            ],
        },
        PlatformCatalog(),
        platform_manager,
    )

    await service.create_bot(
        {"id": "bot-2", "type": "webchat", "enable": True, "logo_token": "tok"}
    )
    await service.update_bot(
        "bot-1",
        {"id": "bot-1", "type": "webchat", "enable": False, "logo_token": "tok"},
    )

    assert "logo_token" not in saved[0]["platform"][1]
    assert "logo_token" not in saved[1]["platform"][0]
    assert "logo_token" not in platform_manager.load_platform.await_args.args[0]
    assert "logo_token" not in platform_manager.reload.await_args.args[0]


@pytest.mark.asyncio
async def test_bot_save_loads_adapter_with_committed_config_row(tmp_path) -> None:
    current = AstrBotConfig(str(tmp_path / "cmd_config.json"))
    current["platform"] = [{"id": "existing", "type": "webchat", "enable": True}]
    assert await current.save_config_async()
    platform_manager = SimpleNamespace(
        load_platform=AsyncMock(),
        reload=AsyncMock(),
        terminate_platform=AsyncMock(),
    )
    service = config_service.BotConfigService(
        current,
        PlatformCatalog(),
        platform_manager,
    )

    created = {"id": "new", "type": "webchat", "enable": True}
    await service.create_bot(created)

    created_row = next(row for row in current["platform"] if row["id"] == "new")
    assert platform_manager.load_platform.await_args.args[0] is created_row
    assert created_row is not created

    await service.update_bot(
        "new",
        {"id": "new", "type": "webchat", "enable": False},
    )

    updated_row = next(row for row in current["platform"] if row["id"] == "new")
    assert platform_manager.reload.await_args.args[0] is updated_row


def test_get_plugin_config_redacts_and_copies() -> None:
    class PluginConfig(dict):
        schema = {}

    plugin_config = PluginConfig(
        {
            "api_key": "stored-secret",
            "nested": {"token": "nested-secret"},
            "plain": "visible",
        }
    )
    metadata = SimpleNamespace(
        name="example-plugin",
        config=plugin_config,
        schema={},
        i18n={},
    )
    service = config_service.ConfigDisplayService.__new__(
        config_service.ConfigDisplayService
    )
    service.plugin_catalog = SimpleNamespace(all=lambda: [metadata])

    result = service.get_plugin_config("example-plugin")

    assert result["config"]["api_key"] == config_service.REDACTED_SECRET_PLACEHOLDER
    assert (
        result["config"]["nested"]["token"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert result["config"]["plain"] == "visible"
    assert plugin_config["api_key"] == "stored-secret"
    assert plugin_config["nested"]["token"] == "nested-secret"


@pytest.mark.asyncio
async def test_save_plugin_configs_restores_redacted_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PluginConfig(dict):
        schema = {}

        def __init__(self, values):
            super().__init__(values)
            self.saved = None

        async def save_config_async(self, posted):
            self.saved = copy.deepcopy(posted)
            return True

    plugin_config = PluginConfig({"api_key": "stored-secret", "plain": "old"})
    metadata = SimpleNamespace(config=plugin_config, schema={})
    plugin_lifecycle = SimpleNamespace(reload=AsyncMock(return_value=(True, None)))
    service = config_service.ConfigFileService(
        SimpleNamespace(get_by_name=lambda _name: metadata),
        plugin_lifecycle,
    )
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    await service.save_plugin_configs(
        {
            "api_key": config_service.REDACTED_SECRET_PLACEHOLDER,
            "plain": "new",
        },
        "example-plugin",
    )

    assert plugin_config.saved["api_key"] == "stored-secret"
    assert plugin_config.saved["plain"] == "new"
    plugin_lifecycle.reload.assert_awaited_once_with("example-plugin")


class _RecordingPluginConfig(dict):
    schema = {}

    def __init__(self, values):
        super().__init__(values)
        self.saved: list[dict] = []

    async def save_config_async(self, posted):
        self.saved.append(copy.deepcopy(posted))
        return True


def _plugin_config_service(plugin_config, reload):
    metadata = SimpleNamespace(config=plugin_config, schema={})
    return config_service.ConfigFileService(
        SimpleNamespace(get_by_name=lambda _name: metadata),
        SimpleNamespace(reload=reload),
    )


@pytest.mark.asyncio
async def test_save_plugin_configs_reports_failed_reload_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = _RecordingPluginConfig({"plain": "old"})
    reload = AsyncMock(side_effect=[(False, "Initialization failed"), (True, None)])
    service = _plugin_config_service(plugin_config, reload)
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(DashboardValidationError) as exc_info:
        await service.save_plugin_configs({"plain": "new"}, "example-plugin")

    message = str(exc_info.value)
    assert "example-plugin" in message
    assert "配置重载失败" in message
    assert "Initialization failed" in message
    assert "已回滚到上一次配置" in message
    assert plugin_config.saved == [{"plain": "new"}, {"plain": "old"}]
    assert reload.await_count == 2


@pytest.mark.asyncio
async def test_save_plugin_configs_reports_reload_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = _RecordingPluginConfig({"plain": "old"})
    reload = AsyncMock(side_effect=[RuntimeError("loader crashed"), (True, None)])
    service = _plugin_config_service(plugin_config, reload)
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(DashboardValidationError) as exc_info:
        await service.save_plugin_configs({"plain": "new"}, "example-plugin")

    message = str(exc_info.value)
    assert "loader crashed" in message
    assert "已回滚到上一次配置" in message
    assert plugin_config.saved == [{"plain": "new"}, {"plain": "old"}]


@pytest.mark.asyncio
async def test_save_plugin_configs_redacts_reload_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = _RecordingPluginConfig({"plain": "old"})
    reload = AsyncMock(
        side_effect=[
            (False, "failed at /home/operator/secret/plugin.py"),
            (True, None),
        ]
    )
    service = _plugin_config_service(plugin_config, reload)
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(DashboardValidationError) as exc_info:
        await service.save_plugin_configs({"plain": "new"}, "example-plugin")

    message = str(exc_info.value)
    assert "/home/operator" not in message
    assert "[REDACTED_PATH]" in message


@pytest.mark.asyncio
async def test_save_plugin_configs_reports_failed_reload_without_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = _RecordingPluginConfig({"plain": "old"})
    reload = AsyncMock(side_effect=[(False, None), (True, None)])
    service = _plugin_config_service(plugin_config, reload)
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(DashboardValidationError) as exc_info:
        await service.save_plugin_configs({"plain": "new"}, "example-plugin")

    message = str(exc_info.value)
    assert "配置重载失败" in message
    assert "未知错误，请查看日志" in message
    assert "已回滚到上一次配置" in message
    assert plugin_config.saved == [{"plain": "new"}, {"plain": "old"}]
    assert reload.await_count == 2


@pytest.mark.asyncio
async def test_save_plugin_configs_does_not_claim_rollback_when_restore_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_config = _RecordingPluginConfig({"plain": "old"})
    reload = AsyncMock(side_effect=[(False, "bad config"), (False, "still bad")])
    service = _plugin_config_service(plugin_config, reload)
    monkeypatch.setattr(
        config_service,
        "validate_config",
        lambda posted, _schema, **_kwargs: ([], posted),
    )

    with pytest.raises(DashboardValidationError) as exc_info:
        await service.save_plugin_configs({"plain": "new"}, "example-plugin")

    message = str(exc_info.value)
    assert "配置重载失败" in message
    assert "已回滚到上一次配置" not in message
    assert plugin_config.saved == [{"plain": "new"}, {"plain": "old"}]


@pytest.mark.asyncio
async def test_api_key_profile_update_cannot_change_dashboard_settings(tmp_path):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["dashboard"]["jwt_secret"] = "jwt-secret"
    assert await current.save_config_async()
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )

    profile = service.get_profile("default")
    assert (
        profile["config"]["dashboard"]["jwt_secret"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    await service.update_profile(
        "default",
        profile["config"],
        subject="api-key:test",
        expected_revision=profile["revision"],
        allow_dashboard_edit=False,
    )
    stored = AstrBotConfig._load_config_dict(str(path))
    assert stored["dashboard"]["jwt_secret"] == "jwt-secret"

    changed = service.get_profile("default")
    changed["config"]["dashboard"]["host"] = "0.0.0.0"
    with pytest.raises(ApiError) as exc_info:
        await service.update_profile(
            "default",
            changed["config"],
            subject="api-key:test",
            expected_revision=changed["revision"],
            allow_dashboard_edit=False,
        )
    assert exc_info.value.status_code == 403
    assert (
        AstrBotConfig._load_config_dict(str(path))["dashboard"]["host"]
        == current["dashboard"]["host"]
    )


@pytest.mark.asyncio
async def test_jwt_profile_update_restores_preserved_dashboard_fields(tmp_path):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["dashboard"]["jwt_secret"] = "jwt-secret"
    assert await current.save_config_async()
    stored_dashboard = copy.deepcopy(
        AstrBotConfig._load_config_dict(str(path))["dashboard"]
    )
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )

    draft = service.get_profile("default")
    draft["config"]["dashboard"].update(
        jwt_secret="attacker",
        password="attacker",
        pbkdf2_password="attacker",
        username="root",
        password_change_required=False,
        host="0.0.0.0",
    )
    await service.update_profile(
        "default",
        draft["config"],
        subject="dashboard-session:test",
        expected_revision=draft["revision"],
        allow_dashboard_edit=True,
    )
    stored = AstrBotConfig._load_config_dict(str(path))["dashboard"]
    for key in config_service._PRESERVED_DASHBOARD_STATE_KEYS:
        if key in stored_dashboard:
            assert stored[key] == stored_dashboard[key]
    assert stored["host"] == "0.0.0.0"


@pytest.mark.asyncio
async def test_jwt_profile_update_preserves_partial_oidc_client_secret(tmp_path):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["dashboard"]["oidc"].update(
        enable=True,
        issuer="https://idp.example.com",
        client_id="client-id",
        client_secret="stored-oidc-secret",
    )
    assert await current.save_config_async()
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )

    draft = service.get_profile("default")
    draft["config"]["dashboard"]["oidc"].pop("client_secret")
    draft["config"]["dashboard"]["oidc"]["button_label"] = "SSO Login"
    await service.update_profile(
        "default",
        draft["config"],
        subject="dashboard-session:test",
        expected_revision=draft["revision"],
        allow_dashboard_edit=True,
    )
    stored = AstrBotConfig._load_config_dict(str(path))["dashboard"]["oidc"]
    assert stored["client_secret"] == "stored-oidc-secret"
    assert stored["button_label"] == "SSO Login"


@pytest.mark.asyncio
async def test_totp_profile_update_keeps_concurrent_preserved_dashboard_rotation(
    tmp_path,
):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["dashboard"]["pbkdf2_password"] = "old-password-hash"
    current["dashboard"]["totp"] = {
        "enable": True,
        "secret": "totp-secret",
        "recovery_code_hash": "recovery-hash",
    }
    assert await current.save_config_async()

    async def verify_and_rotate(*_args, **_kwargs):
        current["dashboard"]["pbkdf2_password"] = "rotated-password-hash"
        assert await current.save_config_async()
        return True

    state = SimpleNamespace(
        verify_configured_2fa_code=AsyncMock(side_effect=verify_and_rotate),
        clear_all=AsyncMock(),
    )
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        state,
    )
    profile = service.get_profile("default")
    assert (
        profile["config"]["dashboard"]["pbkdf2_password"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    profile["config"]["dashboard"]["totp"] = {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }

    await service.update_profile(
        "default",
        profile["config"],
        subject="dashboard-session:one",
        two_factor_code="123456",
    )

    stored = AstrBotConfig._load_config_dict(str(path))["dashboard"]
    assert stored["pbkdf2_password"] == "rotated-password-hash"
    assert stored["totp"]["enable"] is False


@pytest.mark.asyncio
async def test_totp_profile_update_rejects_stale_revision_after_rotation(
    tmp_path,
):
    path = tmp_path / "profile.json"
    current = AstrBotConfig(str(path))
    current["dashboard"]["pbkdf2_password"] = "old-password-hash"
    current["dashboard"]["totp"] = {
        "enable": True,
        "secret": "totp-secret",
        "recovery_code_hash": "recovery-hash",
    }
    assert await current.save_config_async()

    async def verify_and_rotate(*_args, **_kwargs):
        current["dashboard"]["pbkdf2_password"] = "rotated-password-hash"
        assert await current.save_config_async()
        return True

    state = SimpleNamespace(
        verify_configured_2fa_code=AsyncMock(side_effect=verify_and_rotate),
        clear_all=AsyncMock(),
    )
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": current}, default_conf=current),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        state,
    )
    profile = service.get_profile("default")
    profile["config"]["dashboard"]["totp"] = {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }

    with pytest.raises(ApiError) as exc_info:
        await service.update_profile(
            "default",
            profile["config"],
            subject="dashboard-session:one",
            two_factor_code="123456",
            expected_revision=profile["revision"],
            allow_dashboard_edit=True,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.data == {"revision_conflict": True}
    stored = AstrBotConfig._load_config_dict(str(path))["dashboard"]
    assert stored["pbkdf2_password"] == "rotated-password-hash"


@pytest.mark.asyncio
async def test_create_profile_blanks_dashboard_secrets_and_disables_totp():
    create_conf = AsyncMock(return_value="new-profile")
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": {}}, create_conf=create_conf),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )
    profile_config = copy.deepcopy(config_service.DEFAULT_CONFIG)
    profile_config["dashboard"].update(
        jwt_secret="copied-secret",
        password="copied-password",
        pbkdf2_password="copied-hash",
        totp={
            "enable": True,
            "secret": "totp-secret",
            "recovery_code_hash": "recovery-hash",
        },
    )
    profile_config["dashboard"]["oidc"].update(
        enable=True,
        client_secret="copied-oidc-secret",
    )

    await service.create_profile("copied", profile_config)

    created = create_conf.await_args.kwargs["config"]
    dashboard = created["dashboard"]
    assert dashboard["jwt_secret"] == ""
    assert dashboard["password"] == ""
    assert dashboard["pbkdf2_password"] == ""
    assert dashboard["oidc"]["client_secret"] == ""
    assert dashboard["totp"] == {
        "enable": False,
        "secret": "",
        "recovery_code_hash": "",
    }


@pytest.mark.asyncio
async def test_create_profile_blanks_redacted_get_payload_secrets():
    create_conf = AsyncMock(return_value="new-profile")
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": {}}, create_conf=create_conf),
        SimpleNamespace(),
        SimpleNamespace(reload_pipeline_scheduler=AsyncMock()),
        SimpleNamespace(),
    )
    source = copy.deepcopy(config_service.DEFAULT_CONFIG)
    source["dashboard"]["oidc"]["client_secret"] = "source-oidc-secret"
    source["provider_sources"] = [
        {
            "id": "source-a",
            "type": "openai_chat_completions",
            "provider_type": "chat_completion",
            "api_key": "source-api-key",
        }
    ]
    redacted = config_service._redact_sensitive_config(source)
    assert (
        redacted["dashboard"]["oidc"]["client_secret"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )
    assert (
        redacted["provider_sources"][0]["api_key"]
        == config_service.REDACTED_SECRET_PLACEHOLDER
    )

    await service.create_profile("copied", redacted)

    created = create_conf.await_args.kwargs["config"]
    assert created["dashboard"]["oidc"]["client_secret"] == ""
    assert created["provider_sources"][0]["api_key"] == ""


def test_profile_schema_returns_detached_redacted_default_config():
    service = config_service.ConfigProfileService(
        SimpleNamespace(confs={"default": {}}),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )

    schema = service.get_profile_schema()

    assert schema["config"] is not config_service.DEFAULT_CONFIG
    assert schema["config"] == config_service.DEFAULT_CONFIG
    schema["config"]["dashboard"]["host"] = "0.0.0.0"
    assert config_service.DEFAULT_CONFIG["dashboard"]["host"] == "127.0.0.1"
