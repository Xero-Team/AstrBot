from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.dashboard.services.config_service import ConfigProfileService


def test_get_system_config_includes_effective_server_time(tmp_path) -> None:
    fixed_time = datetime(2026, 8, 7, 2, 31, tzinfo=UTC)
    current = AstrBotConfig(str(tmp_path / "settings.json"))
    current["timezone"] = "Asia/Shanghai"
    service = ConfigProfileService(
        config_manager=SimpleNamespace(
            confs={"default": current},
        ),
        config_router=SimpleNamespace(),
        core_control=SimpleNamespace(),
        totp_runtime_state=SimpleNamespace(),
    )

    with patch("astrbot.dashboard.services.config_service.datetime") as mock_datetime:
        mock_datetime.now.return_value = fixed_time
        result = service.get_system_config()

    assert result["server_utc_time"] == "2026-08-07T02:31:00+00:00"
    assert result["server_utc_offset_minutes"] == 480
    assert result["server_timezone"] == "Asia/Shanghai"


def test_restart_hint_compares_saved_settings_with_service_startup(tmp_path) -> None:
    current = AstrBotConfig(str(tmp_path / "settings.json"))
    manager = SimpleNamespace(confs={"default": current})
    service = ConfigProfileService(
        config_manager=manager,
        config_router=SimpleNamespace(),
        core_control=SimpleNamespace(),
        totp_runtime_state=SimpleNamespace(),
    )

    assert not service.get_system_config()["restart_required"]
    current["dashboard"]["ssl"]["enable"] = True
    current["log"]["level"] = "DEBUG"
    assert service.get_system_config()["restart_required"]

    restarted = ConfigProfileService(
        config_manager=manager,
        config_router=SimpleNamespace(),
        core_control=SimpleNamespace(),
        totp_runtime_state=SimpleNamespace(),
    )
    assert not restarted.get_system_config()["restart_required"]

    current["dashboard"]["ssl"]["enable"] = False
    current["log"]["level"] = "INFO"
    assert not service.get_system_config()["restart_required"]
