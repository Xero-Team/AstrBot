"""Tests for local Computer Use configuration change logging."""

import sys
from unittest.mock import patch

from astrbot.dashboard.services.config_service import (
    _log_computer_config_changes,
    _validate_local_permissions,
)


class TestLogComputerConfigChanges:
    """Test config change detection and logging."""

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logs_runtime_change(self, mock_logger) -> None:
        old = {"provider_settings": {"computer_use_runtime": "none"}}
        new = {"provider_settings": {"computer_use_runtime": "local"}}

        _log_computer_config_changes(old, new)

        call_args = [str(c) for c in mock_logger.info.call_args_list]
        assert any(
            "computer_use_runtime" in c and "none" in c and "local" in c
            for c in call_args
        )

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_no_log_when_runtime_unchanged(self, mock_logger) -> None:
        old = {"provider_settings": {"computer_use_runtime": "local"}}
        new = {"provider_settings": {"computer_use_runtime": "local"}}

        _log_computer_config_changes(old, new)

        mock_logger.info.assert_not_called()

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logs_local_permission_change(self, mock_logger) -> None:
        old = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {"filesystem_scope": "none"}
                }
            }
        }
        new = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {"filesystem_scope": "workspace"}
                }
            }
        }

        _log_computer_config_changes(old, new)

        args = mock_logger.info.call_args.args
        assert args[0] == (
            "[Computer] Config changed: local_permissions.%s.%s %s -> %s"
        )
        assert args[1:5] == ("member", "filesystem_scope", "none", "workspace")

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_handles_missing_provider_settings(self, mock_logger) -> None:
        _log_computer_config_changes(
            {}, {"provider_settings": {"computer_use_runtime": "local"}}
        )

        call_args_str = str(mock_logger.info.call_args_list)
        assert "computer_use_runtime" in call_args_str

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logs_policy_shapes_without_rule_entries(self, mock_logger) -> None:
        old = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "admin": {
                        "network": {
                            "mode": "allowlist",
                            "allowed_domains": ["secret.internal.example"],
                        },
                        "filesystem": {
                            "deny_read": ["/home/operator/.ssh/id_ed25519"],
                        },
                    }
                }
            }
        }
        new = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "admin": {
                        "network": {
                            "mode": "allowlist",
                            "allowed_domains": [
                                "secret.internal.example",
                                "another.internal.example",
                            ],
                        },
                        "filesystem": {
                            "deny_read": [
                                "/home/operator/.ssh/id_ed25519",
                                "/home/operator/.ssh/id_rsa",
                            ],
                        },
                    }
                }
            }
        }

        _log_computer_config_changes(old, new)

        logged = str(mock_logger.info.call_args_list)
        assert "secret.internal.example" not in logged
        assert "id_ed25519" not in logged
        assert "allowed_domains" in logged
        assert "deny_read" in logged

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logs_shell_filter_changes_without_contents(self, mock_logger) -> None:
        old = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "admin": {
                        "shell_command_mode": "blocklist",
                        "shell_command_blocklist": ["old-secret"],
                    }
                }
            }
        }
        new = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "admin": {
                        "shell_command_mode": "allowlist",
                        "shell_command_blocklist": ["old-secret", "new-secret"],
                    }
                }
            }
        }

        _log_computer_config_changes(old, new)

        logged = str(mock_logger.info.call_args_list)
        assert "shell_command_mode" in logged
        assert "allowlist" in logged
        assert "shell_command_blocklist" in logged
        assert "old-secret" not in logged
        assert "new-secret" not in logged

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logs_same_length_shell_filter_replacement_without_contents(
        self, mock_logger
    ) -> None:
        old = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {
                        "shell_command_mode": "blocklist",
                        "shell_command_blocklist": ["rm -rf /"],
                        "shell_command_allowlist": ["safe-old"],
                    }
                }
            }
        }
        new = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {
                        "shell_command_mode": "blocklist",
                        "shell_command_blocklist": ["curl evil.example"],
                        "shell_command_allowlist": ["safe-new"],
                    }
                }
            }
        }

        _log_computer_config_changes(old, new)

        logged = str(mock_logger.info.call_args_list)
        assert "shell_command_blocklist" in logged
        assert "shell_command_allowlist" in logged
        assert "rm -rf" not in logged
        assert "curl evil.example" not in logged
        assert "safe-old" not in logged
        assert "safe-new" not in logged

    @patch("astrbot.dashboard.services.config_service.logger")
    def test_logging_sanitizes_untrusted_policy_values(self, mock_logger) -> None:
        old = {"provider_settings": {}}
        new = {
            "provider_settings": {
                "computer_use_runtime": "local\nforged",
                "computer_use_local_permissions": {
                    "member": {
                        "allow_execution": "yes",
                        "filesystem_scope": "workspace\nforged",
                        "network": {
                            "mode": "off\nforged",
                            "allowed_domains": 5,
                            "allow_loopback": "yes",
                        },
                        "filesystem": {"deny_read": "not-a-list"},
                        "unix_sockets": {
                            "mode": "deny\nforged",
                            "allowed_paths": {},
                        },
                    }
                },
            }
        }

        _log_computer_config_changes(old, new)

        logged = str(mock_logger.info.call_args_list)
        assert "forged" not in logged
        for call in mock_logger.info.call_args_list:
            for value in call.args[1:]:
                assert (
                    value is None or isinstance(value, (bool, int)) or "\n" not in value
                )

    def test_validation_normalizes_nested_policy(self) -> None:
        data = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {
                        "allow_execution": True,
                        "filesystem_scope": "workspace",
                        "network": {
                            "mode": "unrestricted",
                            "allowed_domains": ["stale.example"],
                            "denied_domains": ["blocked.example"],
                            "allow_private_network": True,
                            "allow_loopback": True,
                        },
                        "filesystem": {"deny_read": [], "deny_write": []},
                        "unix_sockets": {"mode": "allow_all", "allowed_paths": []},
                    }
                }
            }
        }
        errors: list[str] = []
        _validate_local_permissions(data, errors)
        assert errors == []
        policy = data["provider_settings"]["computer_use_local_permissions"]["member"]
        assert policy["network"]["allowed_domains"] == []
        assert policy["network"]["denied_domains"] == ["blocked.example"]
        assert policy["shell_command_mode"] == "blocklist"
        assert "rm -rf" in policy["shell_command_blocklist"]
        assert policy["shell_command_allowlist"] == []

    def test_validation_rejects_unknown_keys_and_linux_socket_paths(
        self, tmp_path
    ) -> None:
        data = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {
                        "allow_execution": True,
                        "filesystem_scope": "workspace",
                        "network": {"mode": "off", "unknown": True},
                        "filesystem": {"deny_read": []},
                        "unix_sockets": {
                            "mode": "deny",
                            "allowed_paths": [str(tmp_path / "api.sock")],
                        },
                        "allow_network": True,
                    }
                }
            }
        }
        errors: list[str] = []
        _validate_local_permissions(data, errors)
        joined = "\n".join(errors)
        assert "Unknown network policy key" in joined
        assert "Unknown Local permission key" in joined
        if sys.platform != "darwin":
            assert "supported only on macOS" in joined

    def test_validation_rejects_invalid_shell_filters(self) -> None:
        data = {
            "provider_settings": {
                "computer_use_local_permissions": {
                    "member": {
                        "allow_execution": True,
                        "filesystem_scope": "workspace",
                        "shell_command_mode": "invalid",
                        "shell_command_blocklist": ["rm -rf", " "],
                        "shell_command_allowlist": "pwd",
                    }
                }
            }
        }
        errors: list[str] = []
        _validate_local_permissions(data, errors)
        joined = "\n".join(errors)
        assert "shell_command_mode" in joined
        assert "shell_command_blocklist" in joined
        assert "shell_command_allowlist" in joined
