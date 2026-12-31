from __future__ import annotations

import pytest

from tests.unit.dashboard.fastapi_v1_support import *  # noqa: F403


@pytest.mark.asyncio
async def test_v1_bot_stats_match_platform_manager(asgi_client: httpx.AsyncClient):
    response = await asgi_client.get("/api/v1/bots/stats", headers=_jwt_headers())

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["data"]["platforms"] == [{"id": "webchat-main", "status": "running"}]


@pytest.mark.asyncio
async def test_v1_config_routes_can_replace_all_routes(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    routing = {
        "webchat-main:private:*": "default",
        "webchat-main:group:demo": "group-conf",
    }

    response = await asgi_client.put(
        "/api/v1/config-routes",
        headers=_jwt_headers(),
        json={"routing": routing},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing

    list_response = await asgi_client.get(
        "/api/v1/config-routes",
        headers=_jwt_headers(),
    )
    assert list_response.status_code == 200
    assert list_response.json()["data"]["routing"] == routing


@pytest.mark.asyncio
async def test_v1_active_umos_uses_session_service(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.get(
        "/api/v1/sessions/active-umos",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["data"]["umos"] == ["webchat:FriendMessage:webchat!user!session-1"]
    assert data["data"]["umo_infos"][0]["platform"] == "webchat"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("classifier", "confidence_threshold", 2),
        ("work_loop", "max_concurrent", 1.5),
        ("work_session", "max_age_seconds", 0),
    ],
)
async def test_invalid_btw_policy_does_not_consume_the_profile_revision(
    asgi_client, fake_core_lifecycle, tmp_path, section, key, value
):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    current = AstrBotConfig(str(tmp_path / "settings.json"))
    fake_core_lifecycle.astrbot_config_mgr.confs["btw"] = current
    url = "/api/v1/config-profiles/btw"
    read = (await asgi_client.get(url, headers=_jwt_headers())).json()["data"]
    headers = {**_jwt_headers(), "X-Config-Revision": read["revision"]}
    read["config"]["btw"][section][key] = value
    result = await asgi_client.put(url, headers=headers, json=read["config"])
    assert result.status_code == 400
    assert f"btw.{section}.{key}" in result.json()["message"]
    assert current.edit_snapshot()[1] == read["revision"]
    assert not fake_core_lifecycle.reloaded_config_ids


@pytest.mark.asyncio
async def test_v1_profile_rejects_a_stale_edit_and_returns_its_own_revision(
    asgi_client,
    fake_core_lifecycle,
    tmp_path,
):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    path = tmp_path / "settings.json"
    current = AstrBotConfig(str(path))
    fake_core_lifecycle.astrbot_config_mgr.confs["btw"] = current
    url = "/api/v1/config-profiles/btw"
    read = (await asgi_client.get(url, headers=_jwt_headers())).json()["data"]
    headers = {**_jwt_headers(), "X-Config-Revision": read["revision"]}
    original = read["config"]
    first = copy.deepcopy(original)
    first["btw"]["cli_providers"] = [
        {"id": "sample", "name": "Test", "model": "example"}
    ]
    saved = await asgi_client.put(url, headers=headers, json=first)
    assert saved.status_code == 200, saved.text
    version = saved.json()["data"]["revision"]
    assert version != read["revision"]
    stored = path.read_bytes()

    original["btw"]["enabled"] = True
    stale = await asgi_client.put(url, headers=headers, json=original)
    assert stale.status_code == 409
    assert stale.json()["data"]["revision_conflict"] is True
    assert path.read_bytes() == stored
    assert current["btw"]["cli_providers"] == first["btw"]["cli_providers"]
    assert fake_core_lifecycle.reloaded_config_ids == ["btw"]

    headers["X-Config-Revision"] = version
    first["btw"]["enabled"] = True
    retry = await asgi_client.put(url, headers=headers, json=first)
    assert retry.status_code == 200
    assert current["btw"]["enabled"]
    assert fake_core_lifecycle.reloaded_config_ids == ["btw", "btw"]


@pytest.mark.asyncio
@pytest.mark.parametrize("system_first", [True, False])
async def test_system_and_default_profile_use_the_same_revision(
    asgi_client, fake_core_lifecycle, tmp_path, system_first
):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    current = AstrBotConfig(str(tmp_path / "default.json"))
    fake_core_lifecycle.astrbot_config_mgr.confs["default"] = current
    first, second = "/api/v1/system-config", "/api/v1/config-profiles/default"
    if not system_first:
        first, second = second, first
    a = (await asgi_client.get(first, headers=_jwt_headers())).json()["data"]
    b = (await asgi_client.get(second, headers=_jwt_headers())).json()["data"]
    assert a["revision"] == b["revision"]
    headers = {**_jwt_headers(), "X-Config-Revision": a["revision"]}
    a["config"]["btw"]["enabled"] = True
    result = await asgi_client.put(first, headers=headers, json=a["config"])
    assert result.status_code == 200, result.text
    assert result.json()["data"]["revision"] != a["revision"]
    b["config"]["timezone"] = "UTC"
    stale = await asgi_client.put(second, headers=headers, json=b["config"])
    assert stale.status_code == 409
    assert stale.json()["data"]["revision_conflict"] is True
    assert current["btw"]["enabled"]


@pytest.mark.asyncio
async def test_v1_system_config_update_preserves_independent_bot_provider_sections(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_save_config_async(
        post_config: dict,
        config: FakeAstrBotConfig,
        is_core=False,
        **kwargs,
    ) -> bool:
        _ = is_core
        return await config.save_config_async(post_config, **kwargs)

    monkeypatch.setattr(config_service, "save_config_async", fake_save_config_async)

    original_platform = copy.deepcopy(fake_core_lifecycle.astrbot_config["platform"])
    original_provider_sources = copy.deepcopy(
        fake_core_lifecycle.astrbot_config["provider_sources"]
    )
    original_providers = copy.deepcopy(fake_core_lifecycle.astrbot_config["provider"])
    payload = copy.deepcopy(fake_core_lifecycle.astrbot_config)
    payload["platform"] = []
    payload["provider_sources"] = []
    payload["provider"] = []
    payload["provider_settings"] = {}
    payload["agent_runner"] = {
        "runner_type": "local",
        "config": {"model": {"provider_id": "gpt-mini"}},
    }

    response = await asgi_client.put(
        "/api/v1/system-config",
        headers=_jwt_headers(),
        json=payload,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert fake_core_lifecycle.astrbot_config["platform"] == original_platform
    assert (
        fake_core_lifecycle.astrbot_config["provider_sources"]
        == original_provider_sources
    )
    assert fake_core_lifecycle.astrbot_config["provider"] == original_providers
    assert (
        fake_core_lifecycle.astrbot_config["agent_runner"]["config"]["model"][
            "provider_id"
        ]
        == "gpt-mini"
    )
    assert fake_core_lifecycle.reloaded_config_ids == ["default"]


@pytest.mark.asyncio
async def test_v1_system_config_save_returns_clock_and_persistent_restart_hint(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    url = "/api/v1/system-config"
    headers = _jwt_headers()
    config = fake_core_lifecycle.astrbot_config
    loaded = await asgi_client.get(url, headers=headers)
    assert loaded.json()["data"]["restart_required"] is False
    save_headers = {**headers, "X-Config-Revision": loaded.json()["data"]["revision"]}
    payload = copy.deepcopy(config)
    payload["http_proxy"] = "http://127.0.0.1:7890"
    payload["timezone"] = "UTC"
    response = await asgi_client.put(url, headers=save_headers, json=payload)
    assert response.status_code == 200, response.text
    status = response.json()["data"]
    assert "server_utc_time" in status
    assert status["server_utc_offset_minutes"] == 0
    assert status["restart_required"] is True
    assert status["revision"]
    assert "config" not in status

    reloaded = await asgi_client.get(url, headers=headers)
    assert reloaded.json()["data"]["restart_required"] is True


@pytest.mark.asyncio
async def test_v1_system_config_returns_system_metadata(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.get(
        "/api/v1/system-config",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "system_group" in data["data"]["metadata"]
    assert "platform_group" not in data["data"]["metadata"]


@pytest.mark.asyncio
async def test_v1_provider_schema_keeps_reasoning_in_model_metadata(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    fake_core_lifecycle.astrbot_config["provider"][0]["reasoning"] = True
    model_metadata = {
        "id": "gpt-4o-mini",
        "reasoning": True,
        "tool_call": True,
        "knowledge": "2023-10",
        "release_date": "2024-07-18",
        "modalities": {"input": ["text"], "output": ["text"]},
        "open_weights": False,
        "limit": {"context": 128000, "output": 16384},
    }
    fake_core_lifecycle.services.llm_metadata_catalog.replace(
        {"gpt-4o-mini": model_metadata}
    )

    response = await asgi_client.get(
        "/api/v1/providers/schema",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()["data"]
    provider = next(item for item in data["providers"] if item["id"] == "gpt-mini")
    assert "reasoning" not in provider
    assert data["model_metadata"]["gpt-4o-mini"] == model_metadata


@pytest.mark.asyncio
async def test_v1_provider_source_rename_updates_provider_refs(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_save_config_async(
        post_config: dict,
        config: FakeAstrBotConfig,
        **_kwargs,
    ) -> bool:
        return await config.save_config_async(post_config)

    monkeypatch.setattr(
        "astrbot.dashboard.services.config_service.save_config_async",
        fake_save_config_async,
    )

    response = await asgi_client.put(
        "/api/v1/provider-sources/openai-source",
        json={
            "config": {
                "id": "openai-renamed",
                "type": "openai_chat_completions",
                "provider_type": "chat_completion",
                "api_base": "https://api.example.test/v1",
                "key": ["test-key"],
            }
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    config = fake_core_lifecycle.astrbot_config
    assert config["provider_sources"][0]["id"] == "openai-renamed"
    assert config["provider"][0]["provider_source_id"] == "openai-renamed"
    assert (
        fake_core_lifecycle.provider_manager.provider_sources_config[0]["id"]
        == "openai-renamed"
    )
    assert fake_core_lifecycle.provider_manager.reloaded_providers == [
        config["provider"][0]
    ]


@pytest.mark.asyncio
async def test_v1_provider_source_rejects_legacy_top_level_id_field(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.put(
        "/api/v1/provider-sources/openai-source",
        json={
            "id": "openai-renamed",
            "config": {
                "id": "openai-renamed",
                "type": "openai_chat_completions",
                "provider_type": "chat_completion",
            },
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_v1_provider_update_keeps_dashboard_id_rename_behavior(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    response = await asgi_client.put(
        "/api/v1/providers/gpt-mini",
        json={
            "config": {
                "id": "gpt-renamed",
                "provider_source_id": "openai-source",
                "model": "gpt-4o-mini",
                "enable": True,
                "reasoning": True,
            }
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    config = fake_core_lifecycle.astrbot_config
    assert config["provider"][0]["id"] == "gpt-renamed"
    assert "reasoning" not in config["provider"][0]
    assert fake_core_lifecycle.provider_manager.reloaded_providers == [
        config["provider"][0]
    ]


@pytest.mark.asyncio
async def test_v1_create_source_provider_accepts_unicode_model_ids(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    provider_id = "openai-source/gcli-假流式/gemini-2.5-flash"
    response = await asgi_client.post(
        "/api/v1/provider-sources/openai-source/providers",
        json={
            "config": {
                "id": provider_id,
                "provider_source_id": "openai-source",
                "model": "gcli-假流式/gemini-2.5-flash",
                "enable": True,
            }
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert fake_core_lifecycle.astrbot_config["provider"][-1]["id"] == provider_id


@pytest.mark.asyncio
async def test_v1_create_source_provider_strips_reasoning_metadata(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    response = await asgi_client.post(
        "/api/v1/providers",
        json={
            "config": {
                "id": "gpt-source-model",
                "provider_source_id": "openai-source",
                "model": "gpt-4o-mini",
                "enable": True,
                "reasoning": True,
            }
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    provider = fake_core_lifecycle.astrbot_config["provider"][-1]
    assert provider["id"] == "gpt-source-model"
    assert "reasoning" not in provider


@pytest.mark.asyncio
async def test_v1_create_standalone_provider_keeps_reasoning_field(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    response = await asgi_client.post(
        "/api/v1/providers",
        json={
            "config": {
                "id": "standalone-agent-runner",
                "type": "dify",
                "provider_type": "agent_runner",
                "enable": True,
                "reasoning": True,
            }
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert fake_core_lifecycle.astrbot_config["provider"][-1] == {
        "id": "standalone-agent-runner",
        "type": "dify",
        "provider_type": "agent_runner",
        "enable": True,
        "reasoning": True,
    }


@pytest.mark.asyncio
async def test_v1_provider_update_rejects_legacy_top_level_fields(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.put(
        "/api/v1/providers/gpt-mini",
        json={
            "provider_source_id": "openai-source",
            "enabled": False,
            "config": {
                "id": "gpt-mini",
                "provider_source_id": "openai-source",
                "model": "gpt-4o-mini",
                "enable": False,
            },
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_v1_safe_provider_routes_accept_slash_ids(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_save_config_async(
        post_config: dict,
        config: FakeAstrBotConfig,
        **_kwargs,
    ) -> bool:
        return await config.save_config_async(post_config)

    monkeypatch.setattr(config_service, "save_config_async", fake_save_config_async)

    source_id = "https://example.com/source"
    provider_id = "qianxun/kimi-k2-0905-preview"
    config = fake_core_lifecycle.astrbot_config
    config["provider_sources"].append(
        {
            "id": source_id,
            "type": "openai_chat_completions",
            "provider_type": "chat_completion",
            "api_base": "https://api.example.test/v1",
            "key": ["test-key"],
        }
    )
    config["provider"].append(
        {
            "id": provider_id,
            "provider_source_id": source_id,
            "model": "kimi-k2-0905-preview",
            "enable": True,
        }
    )
    provider_instance = FakeProviderInstance(provider_id)
    fake_core_lifecycle.provider_manager.inst_map[provider_id] = provider_instance

    async def fake_list_models(_service, requested_source_id: str):
        return {"provider_source_id": requested_source_id, "models": ["model/a"]}

    monkeypatch.setattr(
        config_service.ProviderConfigService,
        "list_provider_source_models",
        fake_list_models,
    )

    headers = _jwt_headers()
    get_response = await asgi_client.get(
        "/api/v1/providers/qianxun%2Fkimi-k2-0905-preview",
        params={"merged": True},
        headers=headers,
    )
    schema_response = await asgi_client.get(
        "/api/v1/providers/schema",
        headers=headers,
    )
    path_test_response = await asgi_client.post(
        "/api/v1/providers/qianxun%2Fkimi-k2-0905-preview/test",
        headers=headers,
    )
    enabled_response = await asgi_client.patch(
        "/api/v1/providers/qianxun%2Fkimi-k2-0905-preview/enabled",
        json={"enabled": False},
        headers=headers,
    )
    embedding_response = await asgi_client.post(
        "/api/v1/providers/qianxun%2Fkimi-k2-0905-preview/embedding-dimension",
        json={"config": {"model": "model/a"}},
        headers=headers,
    )
    source_models_response = await asgi_client.get(
        "/api/v1/provider-sources/https:%2F%2Fexample.com%2Fsource/models",
        headers=headers,
    )
    source_providers_response = await asgi_client.get(
        "/api/v1/provider-sources/https:%2F%2Fexample.com%2Fsource/providers",
        params={"provider_type": "chat_completion"},
        headers=headers,
    )
    legacy_get_response = await asgi_client.get(
        "/api/v1/providers/by-id",
        params={"provider_id": provider_id},
        headers=headers,
    )
    filtered_list_response = await asgi_client.get(
        "/api/v1/providers",
        params={
            "provider_type": "chat_completion",
            "provider_source_id": source_id,
            "enabled": "false",
        },
        headers=headers,
    )
    legacy_list_response = await asgi_client.get(
        "/api/v1/providers",
        params={"capability": "chat"},
        headers=headers,
    )
    legacy_source_list_response = await asgi_client.get(
        "/api/v1/provider-sources/https:%2F%2Fexample.com%2Fsource/providers",
        params={"capability": "chat"},
        headers=headers,
    )

    assert get_response.status_code == 200
    assert get_response.json()["data"]["provider"]["id"] == provider_id
    assert schema_response.status_code == 200
    config_schema = schema_response.json()["data"]["config_schema"]
    provider_fields = config_schema["provider"]["items"]
    thinking_config = provider_fields["gm_thinking_config"]
    assert thinking_config["type"] == "object"
    assert "invisible" not in thinking_config
    assert "budget" not in thinking_config["items"]
    assert thinking_config["items"]["level"]["options"] == [
        "AUTO",
        "MINIMAL",
        "LOW",
        "MEDIUM",
        "HIGH",
        "XHIGH",
    ]
    reasoning_effort_preset = provider_fields["custom_extra_body"]["template_schema"][
        "reasoning_effort"
    ]
    assert reasoning_effort_preset["type"] == "string"
    assert reasoning_effort_preset["default"] == "high"
    assert path_test_response.status_code == 200
    assert path_test_response.json()["data"]["status"] == "available"
    assert provider_instance.tested is True
    assert enabled_response.status_code == 200
    assert config["provider"][-1]["enable"] is False
    assert embedding_response.status_code == 400
    assert embedding_response.json()["status"] == "error"
    assert embedding_response.json()["message"] in {
        "提供商适配器加载失败，请检查提供商类型配置或查看服务端日志",
        "提供商不是 EmbeddingProvider 类型",
    }
    assert source_models_response.status_code == 200
    assert source_models_response.json()["data"]["provider_source_id"] == source_id
    assert source_providers_response.status_code == 200
    assert source_providers_response.json()["data"]["providers"][0]["id"] == provider_id
    assert filtered_list_response.status_code == 200
    assert filtered_list_response.json()["data"]["providers"] == [
        source_providers_response.json()["data"]["providers"][0]
    ]
    assert legacy_get_response.status_code == 400
    assert legacy_list_response.status_code == 400
    assert legacy_source_list_response.status_code == 400


@pytest.mark.asyncio
async def test_v1_provider_api_normalizes_provider_type_from_adapter_metadata(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        config_service.ProviderConfigService,
        "_resolve_provider_type_value",
        lambda _self, adapter_type: {
            "openai_chat_completions": "chat_completion",
            "dify": "agent_runner",
        }.get(adapter_type),
    )
    fake_core_lifecycle.astrbot_config["provider_sources"][0].pop("provider_type", None)
    fake_core_lifecycle.astrbot_config["provider"][1].pop("provider_type", None)

    schema_response = await asgi_client.get(
        "/api/v1/providers/schema",
        headers=_jwt_headers(),
    )
    filtered_response = await asgi_client.get(
        "/api/v1/providers",
        params={"provider_type": "agent_runner"},
        headers=_jwt_headers(),
    )

    assert schema_response.status_code == 200
    schema_payload = schema_response.json()["data"]
    assert schema_payload["provider_sources"][0]["provider_type"] == "chat_completion"
    assert schema_payload["providers"][0]["provider_type"] == "chat_completion"
    assert schema_payload["providers"][1]["provider_type"] == "agent_runner"

    assert filtered_response.status_code == 200
    filtered_providers = filtered_response.json()["data"]["providers"]
    assert [provider["id"] for provider in filtered_providers] == ["agent-runner"]
    assert filtered_providers[0]["provider_type"] == "agent_runner"


@pytest.mark.asyncio
async def test_v1_bot_create_rejects_legacy_top_level_fields(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.post(
        "/api/v1/bots",
        json={
            "id": "demo-bot",
            "type": "webchat",
            "enabled": True,
            "config": {
                "id": "demo-bot",
                "type": "webchat",
                "enable": True,
            },
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_v1_bot_types_include_napcat_schema_and_actions(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.get(
        "/api/v1/bot-types",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"

    napcat = next(
        item for item in data["data"]["bot_types"] if item["type"] == "napcat"
    )
    assert napcat["display_name"] == "NapCat"
    assert napcat["default_config"]["type"] == "napcat"
    assert napcat["default_config"]["ws_url"] == "ws://127.0.0.1:3001"
    assert "send_poke" in napcat["supported_actions"]
    assert "send_group_notice" in napcat["supported_actions"]
    assert napcat["schema"]["timeout_seconds"]["type"] == "float"
    assert napcat["schema"]["timeout_seconds"]["collapsed"] is True
    assert napcat["schema"]["reconnect_interval_seconds"]["type"] == "float"
    assert napcat["schema"]["max_frame_size_mb"]["type"] == "int"


@pytest.mark.asyncio
async def test_v1_bot_types_include_platform_logo_tokens(
    asgi_client: httpx.AsyncClient,
    asgi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_logo_tokens() -> dict[str, str]:
        return {"napcat": "logo-token"}

    monkeypatch.setattr(
        asgi_app.state.services.config_display,
        "get_platform_logo_tokens",
        fake_logo_tokens,
    )

    response = await asgi_client.get(
        "/api/v1/bot-types",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    napcat = next(
        item
        for item in response.json()["data"]["bot_types"]
        if item["type"] == "napcat"
    )
    assert napcat["logo_token"] == "logo-token"


@pytest.mark.asyncio
async def test_v1_safe_bot_routes_accept_slash_ids(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_save_config_async(
        post_config: dict,
        config: FakeAstrBotConfig,
        **_kwargs,
    ) -> bool:
        return await config.save_config_async(post_config)

    monkeypatch.setattr(config_service, "save_config_async", fake_save_config_async)

    bot_id = "group/a"
    fake_core_lifecycle.astrbot_config["platform"].append(
        {"id": bot_id, "type": "webchat", "enable": True}
    )
    headers = _jwt_headers()

    get_response = await asgi_client.get(
        "/api/v1/bots/group%2Fa",
        headers=headers,
    )
    enabled_response = await asgi_client.patch(
        "/api/v1/bots/group%2Fa/enabled",
        json={"enabled": False},
        headers=headers,
    )
    test_response = await asgi_client.post(
        "/api/v1/bots/group%2Fa/test",
        headers=headers,
    )
    delete_response = await asgi_client.delete(
        "/api/v1/bots/group%2Fa",
        headers=headers,
    )
    legacy_get_response = await asgi_client.get(
        "/api/v1/bots/by-id",
        params={"bot_id": bot_id},
        headers=headers,
    )

    assert get_response.status_code == 200
    assert get_response.json()["data"]["bot"]["id"] == bot_id
    assert enabled_response.status_code == 200
    assert fake_core_lifecycle.platform_reload_configs[-1]["id"] == bot_id
    assert fake_core_lifecycle.platform_reload_configs[-1]["enable"] is False
    assert test_response.status_code == 200
    assert test_response.json()["data"] == {"id": bot_id, "status": "unsupported"}
    assert delete_response.status_code == 200
    assert fake_core_lifecycle.terminated_platform_ids == [bot_id]
    assert legacy_get_response.status_code == 400


@pytest.mark.asyncio
async def test_v1_bot_action_route_uses_platform_service(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_invoke(platform_id: str, action_name: str, payload: dict | None):
        return {
            "platform_id": platform_id,
            "action_name": action_name,
            "payload": payload,
        }

    monkeypatch.setattr(
        asgi_app.state.services.platforms,
        "invoke_platform_action",
        fake_invoke,
    )

    response = await asgi_client.post(
        "/api/v1/bots/group%2Fa/actions",
        json={
            "action_name": "send_poke",
            "payload": {"user_id": "123456", "target_id": "654321"},
        },
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["data"] == {
        "platform_id": "group/a",
        "action_name": "send_poke",
        "payload": {"user_id": "123456", "target_id": "654321"},
    }


@pytest.mark.asyncio
async def test_v1_bot_action_route_maps_platform_service_errors(
    asgi_app: FastAPI,
    asgi_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_invoke(_platform_id: str, _action_name: str, _payload: dict | None):
        raise PlatformServiceError("group_id is required", 400)

    monkeypatch.setattr(
        asgi_app.state.services.platforms,
        "invoke_platform_action",
        fake_invoke,
    )

    response = await asgi_client.post(
        "/api/v1/bots/napcat-main/actions",
        json={"action_name": "send_group_notice", "payload": {}},
        headers=_jwt_headers(),
    )

    assert response.status_code == 400
    data = response.json()
    assert data["status"] == "error"
    assert data["message"] == "group_id is required"


@pytest.mark.asyncio
async def test_v1_config_scope_includes_bot_and_provider(
    asgi_client: httpx.AsyncClient,
    fake_db: FakeDb,
):
    config_key = "abk_fastapi_v1_config"
    fake_db.add_api_key(config_key, scopes=["config"])

    bot_response = await asgi_client.get(
        "/api/v1/bots",
        headers={"X-API-Key": config_key},
    )
    provider_response = await asgi_client.get(
        "/api/v1/providers/schema",
        headers={"X-API-Key": config_key},
    )

    assert bot_response.status_code == 200
    assert provider_response.status_code == 200

    bot_key = "abk_fastapi_v1_bot"
    fake_db.add_api_key(bot_key, scopes=["bot"])

    response = await asgi_client.get(
        "/api/v1/bots",
        headers={"X-API-Key": bot_key},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert isinstance(data["data"]["bots"], list)
    assert fake_db.touched_key_ids == [
        "key-abk_fastapi_v1_config",
        "key-abk_fastapi_v1_config",
        "key-abk_fastapi_v1_bot",
    ]


@pytest.mark.asyncio
async def test_v1_config_route_mutations_require_collection_capability(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    fake_db: FakeDb,
):
    raw_key = "config-route-collection-key"
    fake_db.add_api_key(raw_key, ["config"])
    headers = {"X-API-Key": raw_key}

    routing = {"webchat-main:private:*": "default"}
    allowed = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": routing},
    )
    assert allowed.status_code == 200

    fake_db.capabilities = {
        capability
        for capability in fake_db.capabilities
        if capability[2] != "config-route"
    }
    denied = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": routing},
    )
    assert denied.status_code == 403

    denied_clear = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": {}},
    )
    assert denied_clear.status_code == 403
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing


@pytest.mark.asyncio
async def test_v1_config_route_mutations_require_target_config_capability(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    fake_db: FakeDb,
):
    from astrbot.core.auth.models import Resource

    raw_key = "config-route-target-key"
    fake_db.add_api_key(raw_key, ["config"])
    subject_id = f"api-key:key-{raw_key}"
    headers = {"X-API-Key": raw_key}
    routing = {"webchat-main:private:*": "group-conf"}

    denied = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": routing},
    )
    assert denied.status_code == 403
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {}

    target = Resource.instance("group-conf")
    fake_db.capabilities.add((subject_id, "platform.manage", target.type, target.id))

    allowed = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": routing},
    )
    assert allowed.status_code == 200
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing


@pytest.mark.asyncio
async def test_v1_config_route_removal_requires_current_target_capability(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    fake_db: FakeDb,
):
    from astrbot.core.auth.models import Resource

    raw_key = "config-route-removal-key"
    fake_db.add_api_key(raw_key, ["config"])
    subject_id = f"api-key:key-{raw_key}"
    headers = {"X-API-Key": raw_key}
    umo = "webchat-main:private:*"
    routing = {umo: "group-conf"}
    fake_core_lifecycle.umop_config_router.umop_to_conf_id = dict(routing)

    denied_clear = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": {}},
    )
    assert denied_clear.status_code == 403
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing

    denied_rebind = await asgi_client.put(
        f"/api/v1/config-routes/{umo}",
        headers=headers,
        json={"config_id": "default"},
    )
    assert denied_rebind.status_code == 403
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing

    target = Resource.instance("group-conf")
    fake_db.capabilities.add((subject_id, "platform.manage", target.type, target.id))

    allowed_clear = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": {}},
    )
    assert allowed_clear.status_code == 200
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {}


@pytest.mark.asyncio
async def test_v1_default_operator_can_replace_and_clear_config_routes(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    routing = {"webchat-main:private:*": "group-conf"}
    replaced = await asgi_client.put(
        "/api/v1/config-routes",
        headers=_jwt_headers(),
        json={"routing": routing},
    )
    assert replaced.status_code == 200
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == routing

    cleared = await asgi_client.put(
        "/api/v1/config-routes",
        headers=_jwt_headers(),
        json={"routing": {}},
    )
    assert cleared.status_code == 200
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {}


@pytest.mark.asyncio
async def test_v1_config_route_mutations_reject_invalid_config_ids(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    headers = _jwt_headers()
    invalid_routing = {"webchat-main:private:*": "bad id"}

    replaced = await asgi_client.put(
        "/api/v1/config-routes",
        headers=headers,
        json={"routing": invalid_routing},
    )
    assert replaced.status_code == 400
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {}

    upserted = await asgi_client.put(
        "/api/v1/config-routes/webchat-main:private:*",
        headers=headers,
        json={"config_id": "bad id"},
    )
    assert upserted.status_code == 400
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {}


@pytest.mark.asyncio
async def test_v1_config_route_list_ignores_malformed_persisted_ids(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    fake_core_lifecycle.umop_config_router.umop_to_conf_id = {
        "webchat-main:private:*": "bad id",
        "webchat-main:group:demo": "default",
    }

    response = await asgi_client.get("/api/v1/config-routes", headers=_jwt_headers())

    assert response.status_code == 200
    assert response.json()["data"]["routing"] == {"webchat-main:group:demo": "default"}


@pytest.mark.asyncio
async def test_v1_config_route_delete_tolerates_malformed_persisted_target(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    fake_core_lifecycle.umop_config_router.umop_to_conf_id = {
        "webchat-main:private:*": "bad id",
        "webchat-main:group:demo": "default",
    }

    response = await asgi_client.delete(
        "/api/v1/config-routes/webchat-main:private:*",
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert fake_core_lifecycle.umop_config_router.umop_to_conf_id == {
        "webchat-main:group:demo": "default",
    }


@pytest.mark.asyncio
async def test_v1_provider_embedding_dimension_requires_write_capability(
    asgi_client: httpx.AsyncClient,
    asgi_app: FastAPI,
    fake_core_lifecycle,
    fake_db: FakeDb,
    monkeypatch: pytest.MonkeyPatch,
):
    from astrbot.dashboard.api.auth import object_resource

    calls: list[dict] = []

    async def fake_get_embedding_dimension(config):
        calls.append(config)
        return {"embedding_dimensions": 3}

    monkeypatch.setattr(
        asgi_app.state.services.providers,
        "get_embedding_dimension",
        fake_get_embedding_dimension,
    )

    provider_id = "demo-embed"
    fake_core_lifecycle.astrbot_config["provider"].append(
        {
            "id": provider_id,
            "type": "openai_embedding",
            "enable": True,
        }
    )
    raw_key = "provider-embedding-read-key"
    fake_db.add_api_key(raw_key, ["provider"])
    subject_id = f"api-key:key-{raw_key}"
    resource = object_resource("provider", provider_id, config_id="default")
    fake_db.capabilities.add((subject_id, "provider.read", resource.type, resource.id))

    response = await asgi_client.post(
        f"/api/v1/providers/{provider_id}/embedding-dimension",
        json={"config": {"model": "example"}},
        headers={"X-API-Key": raw_key},
    )

    assert response.status_code == 403
    assert calls == []


@pytest.mark.asyncio
async def test_v1_provider_embedding_dimension_allows_manage_without_credentials_write(
    asgi_client: httpx.AsyncClient,
    asgi_app: FastAPI,
    fake_core_lifecycle,
    fake_db: FakeDb,
    monkeypatch: pytest.MonkeyPatch,
):
    from astrbot.dashboard.api.auth import object_resource

    calls: list[dict] = []

    async def fake_get_embedding_dimension(config):
        calls.append(config)
        return {"embedding_dimensions": 3}

    monkeypatch.setattr(
        asgi_app.state.services.providers,
        "get_embedding_dimension",
        fake_get_embedding_dimension,
    )

    provider_id = "demo-embed-managed"
    fake_core_lifecycle.astrbot_config["provider"].append(
        {
            "id": provider_id,
            "type": "openai_embedding",
            "enable": True,
            "api_key": "secret-api-key",
            "model": "text-embedding-3-small",
        }
    )
    raw_key = "provider-embedding-manage-key"
    fake_db.add_api_key(raw_key, ["provider"])
    subject_id = f"api-key:key-{raw_key}"
    resource = object_resource("provider", provider_id, config_id="default")
    fake_db.capabilities.add(
        (subject_id, "provider.manage", resource.type, resource.id)
    )

    response = await asgi_client.post(
        f"/api/v1/providers/{provider_id}/embedding-dimension",
        json={"config": {"model": "text-embedding-3-large"}},
        headers={"X-API-Key": raw_key},
    )

    assert response.status_code == 200
    assert calls[0]["model"] == "text-embedding-3-large"
    assert calls[0]["api_key"] == "secret-api-key"


@pytest.mark.asyncio
async def test_provider_routes_ignore_caller_config_scope(
    asgi_client: httpx.AsyncClient,
    asgi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
):
    from astrbot.dashboard.api import providers as providers_api

    captured: list[str | None] = []

    async def fake_authorize(_request, _auth, *, action, resource):
        _ = action
        captured.append(resource.config_id)

    async def fake_test_provider(_provider_id):
        return {"ok": True}

    monkeypatch.setattr(providers_api, "require_resource_action", fake_authorize)
    monkeypatch.setattr(
        asgi_app.state.services.providers,
        "test_provider",
        fake_test_provider,
    )

    response = await asgi_client.post(
        "/api/v1/providers/gpt-mini/test",
        params={"config_id": "group-conf"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert captured == ["default"]


@pytest.mark.asyncio
async def test_v1_bot_delete_forwards_cleanup_categories(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_save_config_async(post_config, config, **_kwargs) -> bool:
        return await config.save_config_async(post_config)

    cleanup = AsyncMock()
    monkeypatch.setattr(config_service, "save_config_async", fake_save_config_async)
    monkeypatch.setattr(config_service, "delete_bot_data", cleanup)
    fake_core_lifecycle.astrbot_config["platform"].append(
        {"id": "bot-cleanup", "type": "webchat", "enable": True}
    )

    response = await asgi_client.delete(
        "/api/v1/bots/bot-cleanup",
        params=[("cleanup", "custom_rules"), ("cleanup", "traces")],
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    cleanup.assert_awaited_once()
    assert cleanup.await_args.args[1] == "bot-cleanup"
    assert cleanup.await_args.args[2] == {"custom_rules", "traces"}


@pytest.mark.asyncio
async def test_v1_bot_delete_rejects_unknown_cleanup_and_requires_auth(
    asgi_client: httpx.AsyncClient,
):
    unauthorized = await asgi_client.delete("/api/v1/bots/bot-cleanup")
    invalid = await asgi_client.delete(
        "/api/v1/bots/bot-cleanup",
        params={"cleanup": "unknown"},
        headers=_jwt_headers(),
    )

    assert unauthorized.status_code == 401
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_v1_bot_delete_reports_missing_bot_as_a_client_error(
    asgi_client: httpx.AsyncClient,
):
    response = await asgi_client.delete(
        "/api/v1/bots/missing-bot",
        headers=_jwt_headers(),
    )

    assert response.status_code == 400
    assert response.json()["status"] == "error"
