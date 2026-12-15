from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.auth.models import Role
from astrbot.core.auth.registry import ACTION_ROLE_GRANTS
from astrbot.dashboard.services import stat_service
from astrbot.dashboard.services.auth_service import DashboardTokenValidator
from astrbot.dashboard.services.stat_service import StatServiceError
from tests.unit.dashboard.fastapi_v1_support import (
    JWT_SECRET,
    TEST_DASHBOARD_ACCOUNT_ID,
    _jwt_headers,
)


@pytest.mark.asyncio
async def test_stats_route_selects_sections(asgi_app, asgi_client):
    stats = asgi_app.state.services.stats
    stats.get_stat = AsyncMock(
        return_value={
            "daily_usage": {
                "today": {"tokens": 1, "messages": 2, "active_sessions": 3},
                "yesterday": {"tokens": 0, "messages": 0, "active_sessions": 0},
            }
        }
    )

    response = await asgi_client.get(
        "/api/v1/stats",
        params={"offset_sec": 3600, "sections": "daily_usage,system"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["data"]["daily_usage"]["today"]["tokens"] == 1
    stats.get_stat.assert_awaited_once_with(3600, sections="daily_usage,system")


@pytest.mark.asyncio
async def test_stats_route_returns_service_errors(asgi_app, asgi_client):
    stats = asgi_app.state.services.stats
    stats.get_stat = AsyncMock(
        side_effect=StatServiceError(
            "sections must be a comma-separated list of: "
            "messages, daily_usage, process, system, instances"
        )
    )

    response = await asgi_client.get(
        "/api/v1/stats",
        params={"sections": "unknown"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 400
    assert response.json()["status"] == "error"
    assert "sections must be" in response.json()["message"]


@pytest.mark.asyncio
async def test_stats_route_returns_daily_usage_and_system_resources(
    asgi_app,
    asgi_client,
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    stats = asgi_app.state.services.stats
    stats.db_helper = temp_db
    stats.plugin_catalog = SimpleNamespace(all=lambda: ())
    stats.platform_manager = SimpleNamespace(get_platform_count=lambda: 1)
    monkeypatch.setattr(
        stat_service.psutil,
        "cpu_percent",
        lambda interval=0.1: 0.0,
    )
    monkeypatch.setattr(
        stat_service.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(
            total=2048 << 20,
            available=1536 << 20,
            percent=25.0,
        ),
    )
    monkeypatch.setattr(
        stat_service.psutil,
        "disk_usage",
        lambda _path: SimpleNamespace(used=150, total=300, percent=50.0),
    )
    monkeypatch.setattr(stat_service, "get_astrbot_data_path", lambda: str(tmp_path))

    response = await asgi_client.get(
        "/api/v1/stats",
        params={"sections": "daily_usage,system"},
        headers=_jwt_headers(),
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {"daily_usage", "system"}
    assert data["daily_usage"] == {
        "today": {"tokens": 0, "messages": 0, "active_sessions": 0},
        "yesterday": {"tokens": 0, "messages": 0, "active_sessions": 0},
    }
    assert data["system"]["disk"] == {"used": 150, "total": 300, "percent": 50.0}


@pytest.mark.asyncio
async def test_pypi_index_routes_return_service_results(asgi_app, asgi_client):
    stats = SimpleNamespace(
        test_pypi_index_connection=AsyncMock(return_value={"latency": 12.5}),
        measure_pypi_index_speed=AsyncMock(
            return_value={"speed": 1.5, "bytes": 2048, "duration": 0.25},
        ),
    )
    asgi_app.state.services.stats = stats

    probed = await asgi_client.post(
        "/api/v1/stats/pypi-index/test",
        headers=_jwt_headers(),
        json={"index_url": "https://mirror.example/simple"},
    )
    assert probed.status_code == 200
    assert probed.json()["status"] == "ok"
    assert probed.json()["data"] == {"latency": 12.5}
    stats.test_pypi_index_connection.assert_awaited_once_with(
        "https://mirror.example/simple"
    )

    measured = await asgi_client.post(
        "/api/v1/stats/pypi-index/speed",
        headers=_jwt_headers(),
        json={"index_url": "https://mirror.example/simple"},
    )
    assert measured.status_code == 200
    assert measured.json()["data"] == {
        "speed": 1.5,
        "bytes": 2048,
        "duration": 0.25,
    }
    stats.measure_pypi_index_speed.assert_awaited_once_with(
        "https://mirror.example/simple"
    )


@pytest.mark.asyncio
async def test_pypi_index_routes_require_dashboard_auth(asgi_app, asgi_client):
    stats = SimpleNamespace(
        test_pypi_index_connection=AsyncMock(return_value={"latency": 1.0}),
        measure_pypi_index_speed=AsyncMock(return_value={"speed": 1.0}),
    )
    asgi_app.state.services.stats = stats

    anonymous = await asgi_client.post(
        "/api/v1/stats/pypi-index/test",
        json={"index_url": "https://mirror.example/simple"},
    )
    assert anonymous.status_code in {401, 403}
    stats.test_pypi_index_connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_pypi_index_route_reports_service_errors(asgi_app, asgi_client):
    stats = SimpleNamespace(
        test_pypi_index_connection=AsyncMock(return_value={"latency": 1.0}),
        measure_pypi_index_speed=AsyncMock(
            side_effect=StatServiceError("镜像测速失败"),
        ),
    )
    asgi_app.state.services.stats = stats

    failed = await asgi_client.post(
        "/api/v1/stats/pypi-index/speed",
        headers=_jwt_headers(),
        json={"index_url": "https://mirror.example/simple"},
    )
    assert failed.status_code == 400
    assert failed.json()["status"] == "error"
    assert failed.json()["message"] == "镜像测速失败"


class _RoleAwareAuthorization:
    async def authorize(self, subject, action, resource, context):
        role = (
            Role.OPERATOR
            if subject.id == "dashboard-account:operator-account"
            else Role.ROOT
        )
        return SimpleNamespace(
            allowed=role in ACTION_ROLE_GRANTS[action],
            requires_step_up=False,
        )


@pytest.mark.asyncio
async def test_operator_dashboard_account_can_read_overview_stats_only(
    asgi_app,
    asgi_client,
    monkeypatch: pytest.MonkeyPatch,
):
    stats = asgi_app.state.services.stats
    stats.get_stat = AsyncMock(return_value={"daily_usage": {}})
    asgi_app.state.runtime.services.authorization = _RoleAwareAuthorization()

    async def validate_dashboard_principal(principal) -> bool:
        return principal.account_id in {
            TEST_DASHBOARD_ACCOUNT_ID,
            "operator-account",
        }

    monkeypatch.setattr(
        asgi_app.state.services.auth,
        "validate_dashboard_principal",
        validate_dashboard_principal,
    )
    operator_token = DashboardTokenValidator(JWT_SECRET).issue(
        "operator",
        account_id="operator-account",
    )
    operator_headers = {"Authorization": f"Bearer {operator_token}"}

    overview = await asgi_client.get(
        "/api/v1/stats",
        params={"sections": "daily_usage"},
        headers=operator_headers,
    )
    storage = await asgi_client.get(
        "/api/v1/stats/storage",
        headers=operator_headers,
    )

    assert overview.status_code == 200
    stats.get_stat.assert_awaited_once_with(86400, sections="daily_usage")
    assert storage.status_code == 403
