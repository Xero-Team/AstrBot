import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.utils.outbound_http import OutboundRequestError
from astrbot.dashboard.services import plugin_service
from astrbot.dashboard.services.plugin_service import PluginService, RegistrySource


def _write_cache(cache_path: Path, data: dict, md5: str = "abc123") -> None:
    cache_path.write_text(
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:00",
                "data": data,
                "md5": md5,
            }
        ),
        encoding="utf-8",
    )


def _spy_json_load(monkeypatch) -> list[int]:
    calls: list[int] = []
    real_load = json.load

    def tracked_load(fp, *args, **kwargs):
        calls.append(1)
        return real_load(fp, *args, **kwargs)

    monkeypatch.setattr(
        plugin_service,
        "json",
        SimpleNamespace(load=tracked_load, loads=json.loads, dump=json.dump),
    )
    return calls


def _registry_source(monkeypatch, tmp_path: Path, *, md5_url: str | None) -> None:
    monkeypatch.setattr(plugin_service, "get_astrbot_data_path", lambda: str(tmp_path))
    monkeypatch.setattr(
        PluginService,
        "build_registry_source",
        staticmethod(
            lambda custom_url: RegistrySource(
                urls=[custom_url or "https://market.example/plugins.json"],
                cache_file=str(tmp_path / "plugins.json"),
                md5_url=md5_url,
            )
        ),
    )


@pytest.mark.asyncio
async def test_online_plugins_valid_cache_reads_once(tmp_path, monkeypatch):
    """A matching remote MD5 serves the cached payload after a single parse."""
    _registry_source(
        monkeypatch, tmp_path, md5_url="https://market.example/plugins-md5.json"
    )
    expected = {"demo": {"name": "demo"}}
    _write_cache(tmp_path / "plugins.json", expected, md5="same-md5")

    load_calls = _spy_json_load(monkeypatch)
    service = PluginService.__new__(PluginService)
    fetch_md5 = AsyncMock(return_value="same-md5")
    monkeypatch.setattr(service, "fetch_remote_md5", fetch_md5)

    data, warning = await service.get_online_plugins(
        custom_registry="https://market.example/plugins.json",
        force_refresh=False,
    )

    assert data == expected
    assert warning is None
    assert len(load_calls) == 1
    fetch_md5.assert_awaited_once()


@pytest.mark.asyncio
async def test_online_plugins_md5_mismatch_fetches_remote_data(tmp_path, monkeypatch):
    """A mismatched MD5 bypasses the cached payload and fetches fresh data."""
    _registry_source(
        monkeypatch, tmp_path, md5_url="https://market.example/plugins-md5.json"
    )
    _write_cache(tmp_path / "plugins.json", {"old": {"name": "old"}}, md5="old-md5")
    fresh = {"fresh": {"name": "fresh"}}

    fetch_calls: list[str] = []

    async def fake_fetch_json(url, policy, **kwargs):
        del policy, kwargs
        fetch_calls.append(url)
        return fresh

    monkeypatch.setattr(plugin_service, "fetch_json", fake_fetch_json)
    service = PluginService.__new__(PluginService)
    fetch_md5 = AsyncMock(return_value="new-md5")
    monkeypatch.setattr(service, "fetch_remote_md5", fetch_md5)

    data, warning = await service.get_online_plugins(
        custom_registry="https://market.example/plugins.json",
        force_refresh=False,
    )

    assert data == fresh
    assert warning is None
    assert fetch_calls == ["https://market.example/plugins.json"]
    assert fetch_md5.await_count == 2


@pytest.mark.asyncio
async def test_online_plugins_stale_cache_fallback_reloads_latest_cache(
    tmp_path, monkeypatch
):
    """A failed remote refresh reloads the latest on-disk cache."""
    _registry_source(monkeypatch, tmp_path, md5_url=None)
    cache_path = tmp_path / "plugins.json"
    _write_cache(cache_path, {"old": {"name": "old"}}, md5="old-md5")
    newer = {"newer": {"name": "newer"}}

    async def failing_fetch_json(url, policy, **kwargs):
        del url, policy, kwargs
        _write_cache(cache_path, newer, md5="new-md5")
        raise OutboundRequestError("offline")

    monkeypatch.setattr(plugin_service, "fetch_json", failing_fetch_json)
    service = PluginService.__new__(PluginService)
    fetch_md5 = AsyncMock(return_value="new-md5")
    monkeypatch.setattr(service, "fetch_remote_md5", fetch_md5)

    load_calls = _spy_json_load(monkeypatch)
    data, warning = await service.get_online_plugins(
        custom_registry=None,
        force_refresh=False,
    )

    assert data == newer
    assert warning is not None
    assert len(load_calls) == 1
    fetch_md5.assert_not_awaited()
