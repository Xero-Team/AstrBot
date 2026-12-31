"""Tests for the forward-only configuration migrations."""

from __future__ import annotations

import copy
import json

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.config.migrations import (
    CONFIG_SCHEMA_REVISION,
    ConfigMigrationError,
    migrate_config_dict,
)


def test_flat_keys_move_to_groups_without_losing_values():
    conf = {
        "log_level": "DEBUG",
        "log_file_enable": True,
        "t2i": True,
        "t2i_word_threshold": 42,
        "t2i_active_template": "custom",
        "kb_names": ["docs"],
        "kb_fusion_top_k": 3,
        "dashboard": {"host": "127.0.0.1"},
    }

    assert migrate_config_dict(conf) is True

    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["log"]["level"] == "DEBUG"
    assert conf["log"]["file_enable"] is True
    assert conf["t2i"]["enable"] is True
    assert conf["t2i"]["word_threshold"] == 42
    assert conf["t2i"]["active_template"] == "custom"
    assert conf["knowledge_base"]["names"] == ["docs"]
    assert conf["knowledge_base"]["fusion_top_k"] == 3
    assert conf["dashboard"] == {"host": "127.0.0.1", "max_content_length_mb": 512}
    assert "log_level" not in conf
    assert "t2i_word_threshold" not in conf
    assert "kb_names" not in conf


def test_grouped_values_win_over_flat_legacy_keys():
    conf = {
        "log_level": "DEBUG",
        "log": {"level": "WARNING"},
    }

    assert migrate_config_dict(conf) is True
    assert conf["log"]["level"] == "WARNING"
    assert "log_level" not in conf


def test_null_grouped_value_keeps_flat_legacy_value():
    conf = {
        "log_level": "DEBUG",
        "log": {"level": None},
    }

    assert migrate_config_dict(conf) is True
    assert conf["log"]["level"] == "DEBUG"
    assert "log_level" not in conf


def test_boolean_schema_revision_is_treated_as_unset():
    conf = {
        "schema_revision": True,
        "log_level": "DEBUG",
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert type(conf["schema_revision"]) is int
    assert conf["log"]["level"] == "DEBUG"
    assert "log_level" not in conf


def test_revision_ahead_of_code_is_refused():
    conf = {"schema_revision": CONFIG_SCHEMA_REVISION + 1}

    with pytest.raises(ConfigMigrationError):
        migrate_config_dict(conf)


def test_migration_is_idempotent():
    conf = {"log_level": "DEBUG"}
    assert migrate_config_dict(conf) is True
    snapshot = json.dumps(conf, sort_keys=True)

    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_retired_gemini_embedding_model_is_migrated_without_changing_others():
    conf = {
        "schema_revision": 1,
        "provider": [
            {
                "type": "gemini_embedding",
                "embedding_model": "gemini-embedding-exp-03-07",
            },
            {
                "type": "gemini_embedding",
                "embedding_model": "custom-embedding-model",
            },
            {"type": "openai_embedding", "embedding_model": "text-embedding-3"},
        ],
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["provider"] == [
        {"type": "gemini_embedding", "embedding_model": "gemini-embedding-001"},
        {"type": "gemini_embedding", "embedding_model": "custom-embedding-model"},
        {"type": "openai_embedding", "embedding_model": "text-embedding-3"},
    ]


def _nested_policy(
    *,
    allow_execution: bool,
    filesystem_scope: str,
    mode: str,
    private: bool,
    loopback: bool,
    socket_mode: str,
) -> dict:
    return {
        "allow_execution": allow_execution,
        "filesystem_scope": filesystem_scope,
        "network": {
            "mode": mode,
            "allowed_domains": [],
            "denied_domains": [],
            "allow_private_network": private,
            "allow_loopback": loopback,
        },
        "filesystem": {"deny_read": [], "deny_write": []},
        "unix_sockets": {"mode": socket_mode, "allowed_paths": []},
    }


def test_revision_six_migrates_saved_flat_local_permission_policies():
    permissions = {
        "member": {
            "allow_execution": False,
            "allow_network": False,
            "filesystem_scope": "none",
        },
        "admin": {
            "allow_execution": True,
            "allow_network": True,
            "filesystem_scope": "host",
        },
    }
    conf = {
        "schema_revision": 2,
        "provider_settings": {
            "computer_use_local_permissions": copy.deepcopy(permissions)
        },
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["provider_settings"]["computer_use_local_permissions"] == {
        "member": _nested_policy(
            allow_execution=False,
            filesystem_scope="none",
            mode="off",
            private=False,
            loopback=False,
            socket_mode="deny",
        ),
        "admin": _nested_policy(
            allow_execution=True,
            filesystem_scope="host",
            mode="unrestricted",
            private=True,
            loopback=True,
            socket_mode="allow_all",
        ),
    }
    assert (
        "allow_network"
        not in conf["provider_settings"]["computer_use_local_permissions"]["member"]
    )


def test_local_permission_migration_preserves_partial_roles():
    member = {
        "allow_execution": True,
        "allow_network": False,
        "filesystem_scope": "workspace",
    }
    conf = {
        "schema_revision": 2,
        "provider_settings": {
            "computer_use_local_permissions": {"member": member.copy()}
        },
    }

    assert migrate_config_dict(conf) is True
    migrated = conf["provider_settings"]["computer_use_local_permissions"]["member"]
    assert migrated == _nested_policy(
        allow_execution=True,
        filesystem_scope="workspace",
        mode="off",
        private=False,
        loopback=False,
        socket_mode="deny",
    )


def test_local_permission_migration_handles_missing_flat_value():
    conf = {
        "schema_revision": 2,
        "provider_settings": {
            "computer_use_local_permissions": {
                "member": {"filesystem_scope": "workspace"}
            }
        },
    }

    assert migrate_config_dict(conf) is True
    migrated = conf["provider_settings"]["computer_use_local_permissions"]["member"]
    assert migrated["network"]["mode"] == "off"
    assert migrated["network"]["allow_private_network"] is False
    assert migrated["network"]["allow_loopback"] is False
    assert migrated["unix_sockets"] == {"mode": "deny", "allowed_paths": []}


def test_local_permission_migration_is_idempotent():
    conf = {
        "schema_revision": 5,
        "provider_settings": {
            "computer_use_local_permissions": {
                "admin": {"allow_execution": True, "allow_network": True}
            }
        },
    }
    assert migrate_config_dict(conf) is True
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_seven_drops_qqofficial_use_markdown_only():
    conf = {
        "schema_revision": 6,
        "platform": [
            {"type": "qq_official", "use_markdown": False},
            {"type": "qq_official_webhook", "use_markdown": True},
            {"type": "aiocqhttp", "use_markdown": True},
        ],
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert "use_markdown" not in conf["platform"][0]
    assert "use_markdown" not in conf["platform"][1]
    assert conf["platform"][2]["use_markdown"] is True
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_eight_drops_persisted_platform_logo_token():
    conf = {
        "schema_revision": 7,
        "platform": [
            {"id": "qq", "type": "aiocqhttp", "logo_token": "stale-token"},
            {"id": "tg", "type": "telegram"},
        ],
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["platform"] == [
        {"id": "qq", "type": "aiocqhttp"},
        {"id": "tg", "type": "telegram"},
    ]
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_config_load_persists_removed_platform_logo_token(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_revision": 7,
                "platform": [
                    {
                        "id": "qq",
                        "type": "aiocqhttp",
                        "logo_token": "stale-token",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    AstrBotConfig(config_path=str(config_path))

    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert stored["platform"][0]["id"] == "qq"
    assert "logo_token" not in stored["platform"][0]


def test_local_sandbox_migration_round_trips_through_config_store(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_revision": 5,
                "provider_settings": {
                    "computer_use_local_permissions": {
                        "admin": {
                            "allow_execution": True,
                            "allow_network": True,
                            "filesystem_scope": "host",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    AstrBotConfig(config_path=str(config_path))
    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    policy = stored["provider_settings"]["computer_use_local_permissions"]["admin"]
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert "allow_network" not in policy
    assert policy["network"]["mode"] == "unrestricted"
    assert policy["network"]["allow_private_network"] is True
    assert policy["network"]["allow_loopback"] is True
    assert policy["unix_sockets"] == {"mode": "allow_all", "allowed_paths": []}


def test_retired_sandbox_runtime_fails_closed_to_none():
    conf = {
        "schema_revision": 4,
        "provider_settings": {
            "computer_use_runtime": "sandbox",
            "sandbox": {"booter": "shipyard_neo"},
            "computer_use_local_permissions": {},
        },
        "btw": {"work_loop": {"computer_use_runtime": "sandbox"}},
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["provider_settings"]["computer_use_runtime"] == "none"
    assert "sandbox" not in conf["provider_settings"]
    assert conf["btw"]["work_loop"]["computer_use_runtime"] == "none"


def test_retired_sandbox_runtime_preserves_local_and_none():
    conf = {
        "schema_revision": 4,
        "provider_settings": {"computer_use_runtime": "local"},
        "btw": {"work_loop": {"computer_use_runtime": "inherit"}},
    }

    assert migrate_config_dict(conf) is True
    assert conf["provider_settings"]["computer_use_runtime"] == "local"
    assert conf["btw"]["work_loop"]["computer_use_runtime"] == "inherit"


def test_config_load_migrates_and_persists_flat_file(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "log_level": "DEBUG",
                "t2i_word_threshold": 7,
                "kb_names": ["legacy-kb"],
                "dashboard": {"host": "127.0.0.1"},
            },
        ),
        encoding="utf-8",
    )

    config = AstrBotConfig(config_path=str(config_path))

    assert config["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert config["log"]["level"] == "DEBUG"
    assert config["t2i"]["word_threshold"] == 7
    assert config["knowledge_base"]["names"] == ["legacy-kb"]

    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert stored["log"]["level"] == "DEBUG"
    assert stored["t2i"]["word_threshold"] == 7
    assert "log_level" not in stored
    assert "t2i_word_threshold" not in stored


def test_revision_nine_drops_retired_runner_compression_options():
    conf = {
        "schema_revision": 8,
        "agent_runner": {
            "runner_type": "local",
            "config": {
                "compression": {
                    "instruction": "custom summary",
                    "keep_recent_ratio": 0.2,
                    "provider_id": "compress-provider",
                    "fallback_max_tokens": 64000,
                    "max_turns": 20,
                    "trim_turns": 5,
                    "overflow_strategy": "truncate",
                }
            },
        },
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["agent_runner"]["config"]["compression"] == {
        "instruction": "custom summary",
        "keep_recent_ratio": 0.2,
        "provider_id": "compress-provider",
        "fallback_max_tokens": 64000,
    }
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_config_load_persists_removed_runner_compression_options(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_revision": 8,
                "agent_runner": {
                    "runner_type": "local",
                    "config": {
                        "compression": {
                            "instruction": "custom summary",
                            "keep_recent_ratio": 0.25,
                            "provider_id": "compress-provider",
                            "fallback_max_tokens": 64000,
                            "max_turns": 20,
                            "trim_turns": 5,
                            "overflow_strategy": "truncate",
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    AstrBotConfig(config_path=str(config_path))

    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert stored["agent_runner"]["config"]["compression"] == {
        "instruction": "custom summary",
        "keep_recent_ratio": 0.25,
        "provider_id": "compress-provider",
        "fallback_max_tokens": 64000,
    }


def test_revision_ten_drops_retired_gemini_thinking_budget():
    conf = {
        "schema_revision": 9,
        "provider": [
            {
                "id": "gemini",
                "type": "googlegenai_chat_completion",
                "gm_thinking_config": {"budget": 128, "level": "HIGH"},
            },
            {
                "id": "gemini-level-only",
                "type": "googlegenai_chat_completion",
                "gm_thinking_config": {"level": "AUTO"},
            },
            {"id": "openai", "type": "openai_chat_completions"},
            "not-a-provider",
        ],
        "provider_sources": [
            {
                "id": "google_gemini",
                "type": "googlegenai_chat_completion",
                "gm_thinking_config": {"budget": None, "level": "AUTO"},
            },
            {"id": "openai", "type": "openai_chat_completions"},
            "not-a-source",
        ],
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["provider"][0]["gm_thinking_config"] == {"level": "HIGH"}
    assert conf["provider"][1]["gm_thinking_config"] == {"level": "AUTO"}
    # Revision 12 later materializes the prompt-cache switch on chat sources.
    assert conf["provider"][2] == {
        "id": "openai",
        "type": "openai_chat_completions",
        "enable_prompt_cache_key": False,
    }
    assert conf["provider"][3] == "not-a-provider"
    assert conf["provider_sources"][0]["gm_thinking_config"] == {"level": "AUTO"}
    assert conf["provider_sources"][1] == {
        "id": "openai",
        "type": "openai_chat_completions",
        "enable_prompt_cache_key": False,
    }
    assert conf["provider_sources"][2] == "not-a-source"
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_eleven_sets_invalid_dashboard_body_limit():
    conf = {
        "schema_revision": 10,
        "dashboard": {"host": "127.0.0.1", "max_content_length_mb": "128"},
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["dashboard"]["max_content_length_mb"] == 512
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_eleven_adds_missing_dashboard_body_limit():
    conf = {
        "schema_revision": 10,
        "dashboard": {"host": "127.0.0.1"},
    }

    assert migrate_config_dict(conf) is True
    assert conf["dashboard"]["max_content_length_mb"] == 512


def test_revision_eleven_preserves_valid_dashboard_body_limit():
    conf = {
        "schema_revision": 10,
        "dashboard": {"max_content_length_mb": 256},
    }

    assert migrate_config_dict(conf) is True
    assert conf["dashboard"]["max_content_length_mb"] == 256


def test_revision_eleven_rejects_boolean_and_non_positive_body_limit():
    for value in (True, 0, -5, None, 1.5):
        conf = {
            "schema_revision": 10,
            "dashboard": {"max_content_length_mb": value},
        }

        assert migrate_config_dict(conf) is True
        assert conf["dashboard"]["max_content_length_mb"] == 512


def test_config_load_persists_removed_gemini_thinking_budget(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_revision": 9,
                "provider": [
                    {
                        "id": "gemini",
                        "type": "googlegenai_chat_completion",
                        "gm_thinking_config": {"budget": 128, "level": "HIGH"},
                    }
                ],
                "provider_sources": [
                    {
                        "id": "google_gemini",
                        "type": "googlegenai_chat_completion",
                        "gm_thinking_config": {"budget": 128, "level": "AUTO"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    AstrBotConfig(config_path=str(config_path))

    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert stored["provider"][0]["gm_thinking_config"] == {"level": "HIGH"}
    assert stored["provider_sources"][0]["gm_thinking_config"] == {"level": "AUTO"}


def test_revision_twelve_materializes_prompt_cache_key_opt_in():
    conf = {
        "schema_revision": 11,
        "provider": [
            {
                "id": "openai",
                "type": "openai_chat_completions",
                "provider": "openai",
            },
            {
                "id": "compatible",
                "type": "openai_chat_completions",
                "provider": "custom",
            },
            {"id": "unset", "type": "openai_chat_completions"},
            {
                "id": "explicit-off",
                "type": "openai_chat_completions",
                "provider": "openai",
                "enable_prompt_cache_key": False,
            },
            {
                "id": "explicit-on",
                "type": "openai_chat_completions",
                "provider": "custom",
                "enable_prompt_cache_key": True,
            },
            {"id": "responses", "type": "openai_responses", "provider": "openai"},
            "not-a-provider",
        ],
        "provider_sources": [
            {
                "id": "openai-source",
                "type": "openai_chat_completions",
                "provider": "openai",
            },
            {
                "id": "azure-source",
                "type": "openai_chat_completions",
                "provider": "azure",
            },
            "not-a-source",
        ],
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["provider"][0]["enable_prompt_cache_key"] is True
    assert conf["provider"][1]["enable_prompt_cache_key"] is False
    assert conf["provider"][2]["enable_prompt_cache_key"] is False
    assert conf["provider"][3]["enable_prompt_cache_key"] is False
    assert conf["provider"][4]["enable_prompt_cache_key"] is True
    assert "enable_prompt_cache_key" not in conf["provider"][5]
    assert conf["provider"][6] == "not-a-provider"
    assert conf["provider_sources"][0]["enable_prompt_cache_key"] is True
    assert conf["provider_sources"][1]["enable_prompt_cache_key"] is False
    assert conf["provider_sources"][2] == "not-a-source"
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_config_load_persists_prompt_cache_key_opt_in(tmp_path):
    config_path = tmp_path / "cmd_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_revision": 11,
                "provider": [
                    {
                        "id": "openai",
                        "type": "openai_chat_completions",
                        "provider": "openai",
                    }
                ],
                "provider_sources": [
                    {
                        "id": "compatible",
                        "type": "openai_chat_completions",
                        "provider": "custom",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    AstrBotConfig(config_path=str(config_path))

    stored = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert stored["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert stored["provider"][0]["enable_prompt_cache_key"] is True
    assert stored["provider_sources"][0]["enable_prompt_cache_key"] is False


def test_revision_thirteen_materializes_tool_history_compress_defaults():
    conf = {
        "schema_revision": 12,
        "provider_settings": {
            "tool_history_policy": {
                "mode": "compact_consumed",
                "placeholder": "[stale]",
                "keep_recent_turns": 4,
            }
        },
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    policy = conf["provider_settings"]["tool_history_policy"]
    assert policy == {
        "mode": "compact_consumed",
        "placeholder": "[stale]",
        "keep_recent_turns": 4,
        "compress_old_turns": False,
        "compress_batch_size": 5,
    }
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_thirteen_skips_missing_or_malformed_tool_history_policy():
    conf = {"schema_revision": 12, "provider_settings": {}}
    assert migrate_config_dict(conf) is True
    assert "tool_history_policy" not in conf["provider_settings"]


def test_revision_fourteen_materializes_night_compact_defaults():
    conf = {
        "schema_revision": 13,
        "agent_runner": {
            "runner_type": "local",
            "config": {
                "compression": {"keep_recent_ratio": 0.15},
                "upkeep": {"night_compact": {"enable": True, "hour": 4}},
            },
        },
    }

    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["agent_runner"]["config"]["upkeep"]["night_compact"] == {
        "enable": True,
        "hour": 4,
        "threshold_ratio": 0.8,
    }
    snapshot = json.dumps(conf, sort_keys=True)
    assert migrate_config_dict(conf) is False
    assert json.dumps(conf, sort_keys=True) == snapshot


def test_revision_fourteen_skips_third_party_and_malformed_runners():
    third_party = {
        "schema_revision": 13,
        "agent_runner": {"runner_type": "dify", "config": {}},
    }
    assert migrate_config_dict(third_party) is True
    assert "upkeep" not in third_party["agent_runner"]["config"]

    missing_config = {
        "schema_revision": 13,
        "agent_runner": {"runner_type": "local"},
    }
    assert migrate_config_dict(missing_config) is True
    assert "config" not in missing_config["agent_runner"]

    missing_runner = {"schema_revision": 12}
    assert migrate_config_dict(missing_runner) is True
    assert "agent_runner" not in missing_runner


def test_revision_sixteen_adds_empty_permission_rules_and_preserves_existing():
    conf = {"schema_revision": 15, "timezone": "UTC"}
    assert migrate_config_dict(conf) is True
    assert conf["schema_revision"] == CONFIG_SCHEMA_REVISION
    assert conf["permission_rules"] == []
    assert conf["timezone"] == "UTC"

    existing = {
        "schema_revision": 15,
        "permission_rules": [{"id": "kept", "match": "p_user-1", "tools_deny": ["x"]}],
    }
    assert migrate_config_dict(existing) is True
    assert existing["permission_rules"] == [
        {"id": "kept", "match": "p_user-1", "tools_deny": ["x"]}
    ]
