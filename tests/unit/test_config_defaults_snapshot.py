"""Snapshot test locking the assembled configuration default surface.

The snapshot keeps insertion order because the Dashboard renders metadata
groups, provider/platform templates, and config items in declaration order.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from astrbot.core.config import default as config_default
from astrbot.core.config.agent_runner import (
    AGENT_RUNNER_TYPES,
    get_agent_runner_config_default,
)

SNAPSHOT_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "config_defaults_snapshot.json"
)


def _normalized_surface() -> dict[str, object]:
    surface = _assembled_surface()
    default_config = copy.deepcopy(surface["default_config"])
    assert isinstance(default_config, dict)
    knowledge_base = default_config["knowledge_base"]
    assert isinstance(knowledge_base, dict)
    knowledge_base["vector_store"] = "<platform-default>"
    surface["default_config"] = default_config
    return surface


def _assembled_surface() -> dict[str, object]:
    return {
        "default_config": config_default.DEFAULT_CONFIG,
        "local_permission_defaults": config_default.get_local_permission_defaults(),
        "agent_runner_configs": {
            runner_type: get_agent_runner_config_default(runner_type)
            for runner_type in AGENT_RUNNER_TYPES
        },
        "config_metadata_2": config_default.CONFIG_METADATA_2,
        "config_metadata_3": config_default.CONFIG_METADATA_3,
        "config_metadata_3_system": config_default.CONFIG_METADATA_3_SYSTEM,
        "default_value_map": config_default.DEFAULT_VALUE_MAP,
        "personal_wechat_config_metadata": (
            config_default.PERSONAL_WECHAT_CONFIG_METADATA
        ),
        "webhook_supported_platforms": config_default.WEBHOOK_SUPPORTED_PLATFORMS,
        "jev_systemone_template": config_default.JEV_SYSTEMONE_TEMPLATE,
    }


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def test_vector_store_default_follows_platform():
    expected = "exact" if os.name == "nt" else "faiss"
    assert config_default.DEFAULT_CONFIG["knowledge_base"]["vector_store"] == expected


def test_assembled_config_defaults_match_snapshot():
    expected = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    assembled = _normalized_surface()

    assert assembled.keys() == expected.keys()
    for section, value in assembled.items():
        assert _canonical(value) == _canonical(expected[section]), (
            f"assembled {section!r} no longer matches its snapshot"
        )
