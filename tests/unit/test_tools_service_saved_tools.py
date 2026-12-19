from types import SimpleNamespace

import pytest

from astrbot.dashboard.services.tools_service import ToolsService, ToolsServiceError


class _Preferences:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def global_get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)

    async def global_put(self, key: str, value: object) -> None:
        self.values[key] = value


class _ToolManager:
    def __init__(self, func_list: list[object]) -> None:
        self.func_list = func_list

    def iter_builtin_tools(self) -> list[object]:
        return []

    def is_builtin_tool(self, _tool_name: str) -> bool:
        return False


def _service(
    func_list: list[object],
    preferences: _Preferences,
) -> ToolsService:
    return ToolsService(
        tool_manager=_ToolManager(func_list),  # type: ignore[arg-type]
        preferences=preferences,  # type: ignore[arg-type]
        config_manager=SimpleNamespace(  # type: ignore[arg-type]
            confs={},
            get_conf_list=lambda: [],
        ),
        plugin_catalog=SimpleNamespace(  # type: ignore[arg-type]
            get_by_module=lambda _module: None,
            all=lambda: [],
        ),
    )


def _tool(name: str, *, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description="demo",
        parameters={"type": "object", "properties": {}},
        active=active,
    )


@pytest.mark.asyncio
async def test_get_tool_list_include_saved_reports_unregistered_disabled_tools():
    preferences = _Preferences()
    preferences.values["inactivated_llm_tools"] = [
        "saved-tool",
        "live-tool",
        "",
    ]
    service = _service([_tool("live-tool", active=False)], preferences)

    default_list = await service.get_tool_list()
    saved_list = await service.get_tool_list(include_saved=True)

    assert [entry["name"] for entry in default_list] == ["live-tool"]
    assert "inactive_configured" not in default_list[0]
    assert {entry["name"]: entry for entry in saved_list}["live-tool"][
        "inactive_configured"
    ] is True
    saved = {entry["name"]: entry for entry in saved_list}["saved-tool"]
    assert saved["registered"] is False
    assert saved["active"] is False
    assert saved["inactive_configured"] is True


@pytest.mark.asyncio
async def test_delete_unregistered_tool_settings_removes_only_requested_name():
    preferences = _Preferences()
    preferences.values["inactivated_llm_tools"] = ["saved-tool", "other-tool"]
    service = _service([], preferences)

    message = await service.delete_unregistered_tool_settings("saved-tool")

    assert "saved-tool" in message
    assert preferences.values["inactivated_llm_tools"] == ["other-tool"]


@pytest.mark.asyncio
async def test_delete_unregistered_tool_settings_rejects_registered_tool():
    preferences = _Preferences()
    preferences.values["inactivated_llm_tools"] = ["live-tool"]
    service = _service([_tool("live-tool")], preferences)

    with pytest.raises(ToolsServiceError, match="registered"):
        await service.delete_unregistered_tool_settings("live-tool")

    assert preferences.values["inactivated_llm_tools"] == ["live-tool"]
