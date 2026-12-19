from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.unit.dashboard.fastapi_v1_support import *  # noqa: F403


@pytest.mark.asyncio
async def test_v1_tool_list_include_saved_returns_unregistered_entries(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    preferences = fake_core_lifecycle.services.preferences
    preferences.values["inactivated_llm_tools"] = ["saved-tool"]

    default_response = await asgi_client.get(
        "/api/v1/tools",
        headers=_jwt_headers(),
    )
    saved_response = await asgi_client.get(
        "/api/v1/tools",
        params={"include_saved": "true"},
        headers=_jwt_headers(),
    )

    assert default_response.status_code == 200
    assert default_response.json()["data"] == []
    assert saved_response.status_code == 200
    assert saved_response.json()["data"] == [
        {
            "name": "saved-tool",
            "description": "",
            "active": False,
            "registered": False,
            "inactive_configured": True,
        }
    ]


@pytest.mark.asyncio
async def test_v1_delete_saved_tool_settings_clears_stored_state(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    preferences = fake_core_lifecycle.services.preferences
    preferences.values["inactivated_llm_tools"] = ["saved-tool", "other-tool"]

    response = await asgi_client.delete(
        "/api/v1/tools/saved",
        params={"tool_name": "saved-tool"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert preferences.values["inactivated_llm_tools"] == ["other-tool"]


@pytest.mark.asyncio
async def test_v1_delete_saved_tool_settings_rejects_registered_tool(
    asgi_client: httpx.AsyncClient,
    fake_core_lifecycle,
):
    fake_tools = fake_core_lifecycle.provider_manager.tool_manager
    fake_tools.func_list = [SimpleNamespace(name="live-tool")]
    preferences = fake_core_lifecycle.services.preferences
    preferences.values["inactivated_llm_tools"] = ["live-tool"]

    response = await asgi_client.delete(
        "/api/v1/tools/saved",
        params={"tool_name": "live-tool"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 400
    assert "registered" in response.json()["message"]
    assert preferences.values["inactivated_llm_tools"] == ["live-tool"]
