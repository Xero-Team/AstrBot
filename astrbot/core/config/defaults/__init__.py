"""Domain modules assembled into the public configuration defaults.

The legacy v3 panel metadata (``CONFIG_METADATA_2``) and the WebUI metadata
(``CONFIG_METADATA_3`` and ``CONFIG_METADATA_3_SYSTEM``) are split by domain so
each configuration surface can be reviewed without scanning a single
multi-thousand-line literal. Dictionary insertion order is preserved because
the Dashboard renders groups, templates, and items in declaration order.
"""

from __future__ import annotations

from .ai_config import AI_CONFIG_METADATA
from .ai_features import AI_FEATURE_METADATA
from .ai_runners import AI_RUNNER_METADATA
from .misc import MISC_CONFIG_GROUP
from .platform import (
    CONTENT_SAFETY_ITEMS,
    PLATFORM_CONFIG_TEMPLATE,
    PLATFORM_SETTINGS_ITEMS,
)
from .platform_items import PLATFORM_CONFIG_ITEMS
from .provider_items import PROVIDER_ITEMS
from .provider_items_models import PROVIDER_ITEMS_MODELS
from .provider_settings import (
    AGENT_RUNNER_ITEMS,
    PROVIDER_LTM_ITEMS,
    PROVIDER_SETTINGS_ITEMS,
    PROVIDER_STT_ITEMS,
    PROVIDER_TTS_ITEMS,
)
from .provider_templates_auxiliary import PROVIDER_TEMPLATES_AUXILIARY
from .provider_templates_chat import PROVIDER_TEMPLATES_CHAT
from .ui import UI_EXT_GROUP, UI_PLATFORM_GROUP, UI_PLUGIN_GROUP


def assemble_config_metadata_2() -> dict:
    """Assemble the legacy v3 configuration panel metadata."""
    return {
        "platform_group": {
            "metadata": {
                "platform": {
                    "description": "消息平台适配器",
                    "type": "list",
                    "config_template": PLATFORM_CONFIG_TEMPLATE,
                    "items": PLATFORM_CONFIG_ITEMS,
                },
                "platform_settings": {
                    "type": "object",
                    "items": PLATFORM_SETTINGS_ITEMS,
                },
                "content_safety": {
                    "type": "object",
                    "items": CONTENT_SAFETY_ITEMS,
                },
            },
        },
        "provider_group": {
            "name": "服务提供商",
            "metadata": {
                "provider": {
                    "type": "list",
                    "config_template": {
                        **PROVIDER_TEMPLATES_CHAT,
                        **PROVIDER_TEMPLATES_AUXILIARY,
                    },
                    "items": {
                        **PROVIDER_ITEMS,
                        **PROVIDER_ITEMS_MODELS,
                    },
                },
                "provider_settings": {
                    "type": "object",
                    "items": PROVIDER_SETTINGS_ITEMS,
                },
                "agent_runner": {
                    "type": "object",
                    "items": AGENT_RUNNER_ITEMS,
                },
                "provider_stt_settings": {
                    "type": "object",
                    "items": PROVIDER_STT_ITEMS,
                },
                "provider_tts_settings": {
                    "type": "object",
                    "items": PROVIDER_TTS_ITEMS,
                },
                "provider_ltm_settings": {
                    "type": "object",
                    "items": PROVIDER_LTM_ITEMS,
                },
            },
        },
        "misc_config_group": MISC_CONFIG_GROUP,
    }


def assemble_config_metadata_3() -> dict:
    """Assemble the WebUI configuration metadata."""
    return {
        "ai_group": {
            "name": "AI 配置",
            "metadata": {
                **AI_RUNNER_METADATA,
                **AI_CONFIG_METADATA,
                **AI_FEATURE_METADATA,
            },
        },
        "platform_group": UI_PLATFORM_GROUP,
        "plugin_group": UI_PLUGIN_GROUP,
        "ext_group": UI_EXT_GROUP,
    }
