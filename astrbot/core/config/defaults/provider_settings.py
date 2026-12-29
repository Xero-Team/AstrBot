"""Provider settings group config item metadata."""

from __future__ import annotations

PROVIDER_SETTINGS_ITEMS = {
    "enable": {
        "type": "bool",
    },
    "web_search": {
        "type": "bool",
    },
    "web_search_link": {
        "type": "bool",
    },
    "display_reasoning_text": {
        "type": "bool",
    },
    "identifier": {
        "type": "bool",
    },
    "group_name_display": {
        "type": "bool",
    },
    "datetime_system_prompt": {
        "type": "bool",
    },
    "prompt_prefix": {
        "type": "string",
    },
    "streaming_response": {
        "type": "bool",
    },
    "show_tool_use_status": {
        "type": "bool",
    },
    "show_tool_call_result": {
        "type": "bool",
    },
    "buffer_intermediate_messages": {
        "type": "bool",
    },
    "unsupported_streaming_strategy": {
        "type": "string",
    },
    "proactive_capability": {
        "type": "object",
        "items": {
            "add_cron_tools": {
                "type": "bool",
            },
        },
    },
}

AGENT_RUNNER_ITEMS = {
    "runner_type": {"type": "string"},
    "config": {"type": "dict"},
}

PROVIDER_STT_ITEMS = {
    "enable": {
        "type": "bool",
    },
    "provider_id": {
        "type": "string",
    },
}

PROVIDER_TTS_ITEMS = {
    "enable": {
        "type": "bool",
    },
    "provider_id": {
        "type": "string",
    },
    "dual_output": {
        "type": "bool",
    },
    "use_file_service": {
        "type": "bool",
    },
    "trigger_probability": {
        "type": "float",
    },
}

PROVIDER_LTM_ITEMS = {
    "group_icl_enable": {
        "type": "bool",
    },
    "group_message_max_cnt": {
        "type": "int",
    },
    "group_message_history_enable": {
        "type": "bool",
    },
    "group_message_history_max_cnt": {
        "type": "int",
    },
    "image_caption": {
        "type": "bool",
    },
    "image_caption_provider_id": {
        "type": "string",
    },
    "image_caption_scope": {
        "type": "string",
    },
    "image_caption_groups": {
        "type": "list",
        "items": {"type": "string"},
    },
    "image_caption_min_interval": {
        "type": "float",
    },
    "image_caption_max_concurrency": {
        "type": "int",
    },
    "image_caption_cache_ttl": {
        "type": "float",
    },
    "image_caption_lazy": {
        "type": "bool",
    },
    "image_caption_prompt": {
        "type": "string",
    },
}
