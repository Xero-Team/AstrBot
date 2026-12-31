"""Default runtime configuration document."""

from __future__ import annotations

import os

from astrbot.core.config.agent_runner import get_agent_runner_config_default
from astrbot.core.config.migrations import CONFIG_SCHEMA_REVISION

from .local_permissions import get_local_permission_defaults

DEFAULT_CONFIG = {
    "schema_revision": CONFIG_SCHEMA_REVISION,
    "platform_settings": {
        "locale": "zh-CN",
        "unique_session": False,
        "group_sender_concurrency": False,
        "rate_limit": {
            "time": 60,
            "count": 30,
            "strategy": "stall",  # stall, discard
        },
        "reply_prefix": "",
        "forward_threshold": 1500,
        "reply_with_mention": False,
        "reply_with_quote": False,
        "path_mapping": [],
        "segmented_reply": {
            "enable": False,
            "only_llm_result": True,
            "interval_method": "random",
            "interval": "1.5,3.5",
            "log_base": 2.6,
            "words_count_threshold": 150,
            "split_mode": "regex",  # regex 或 words
            # Match a complete pair atomically, but allow an unmatched opener as plain text.
            "regex": r"(?>“[^”]*”|\[[^\]]*\]|「[^」]*」|（[^）]*）|[^。])*?。|[\s\S]+\Z",
            "split_words": [
                "。",
                "？",
                "！",
                "~",
                "…",
            ],  # 当 split_mode 为 words 时使用
            "content_cleanup_rule": r"[。.]+(?=\s*\Z)",
        },
        "no_permission_reply": True,
        "empty_mention_waiting": True,
        "empty_mention_waiting_need_reply": True,
        "ignore_bot_self_message": False,
        "ignore_at_all": False,
        "onebot_forward": {
            "expand_on_ingress": True,
            "max_fetch": 8,
        },
    },
    "provider_sources": [],  # provider sources
    "provider": [],  # models from provider_sources
    "provider_settings": {
        "enable": True,
        "default_image_caption_provider_id": "",
        "image_caption_prompt": "Please describe the image using Chinese.",
        "provider_pool": ["*"],  # "*" 表示使用所有可用的提供者
        "web_search": False,
        "websearch_route": ["searxng", "duckduckgo"],
        "websearch_oversample": 8,
        "websearch_searxng_url": "",
        "websearch_tavily_key": [],
        "websearch_bocha_key": [],
        "websearch_brave_key": [],
        "websearch_exa_key": [],
        "websearch_anysearch_key": [],
        "websearch_deepseek_key": [],
        "websearch_serpapi_key": [],
        "websearch_baidu_app_builder_key": "",
        "websearch_firecrawl_key": [],
        "web_search_link": False,
        "display_reasoning_text": False,
        "identifier": False,
        "group_name_display": False,
        "datetime_system_prompt": True,
        "prompt_pool": ["*"],
        "prompt_prefix": "{{prompt}}",
        "streaming_response": False,
        "show_tool_use_status": False,
        "show_tool_call_result": False,
        "buffer_intermediate_messages": False,
        "max_quoted_fallback_images": 20,
        "tool_history_policy": {
            "mode": "full",
            "placeholder": "[Stale tool result omitted, call the tool again if needed]",
            "compress_old_turns": False,
            "keep_recent_turns": 3,
            "compress_batch_size": 5,
        },
        "quoted_message_parser": {
            "max_component_chain_depth": 4,
            "max_forward_node_depth": 6,
            "max_forward_fetch": 32,
            "warn_on_action_failure": False,
        },
        "unsupported_streaming_strategy": "realtime_segmenting",
        "reachability_check": False,
        "proactive_capability": {
            "add_cron_tools": True,
        },
        "computer_use_runtime": "none",
        "computer_use_local_permissions": get_local_permission_defaults(),
        "image_compress_enabled": True,
        "image_compress_options": {
            "max_size": 1024,
            "quality": 85,
        },
    },
    "agent_runner": {
        "runner_type": "local",
        "config": get_agent_runner_config_default("local"),
    },
    # SubAgent orchestrator mode:
    # - main_enable = False: disabled; main LLM mounts tools normally (prompt selection).
    # - main_enable = True: enabled; main LLM keeps its own tools and includes handoff
    #   tools (transfer_to_*). remove_main_duplicate_tools can remove tools that are
    #   duplicated on subagents from the main LLM toolset.
    "subagent_orchestrator": {
        "main_enable": False,
        "remove_main_duplicate_tools": False,
        "router_system_prompt": (
            "You are a task router. Your job is to chat naturally, recognize user intent, "
            "and delegate work to the most suitable subagent using transfer_to_* tools. "
            "Do not try to use domain tools yourself. If no subagent fits, respond directly."
        ),
        "agents": [],
    },
    "btw": {
        "enabled": False,
        "classifier": {
            "enabled": False,
            "provider_id": "",
            "fallback_provider_id": "",
            "confidence_threshold": 0.85,
            "clarify_on_uncertain": False,
        },
        "conversation_loop": {"provider_id": ""},
        "work_loop": {
            "enabled": False,
            "provider_id": "",
            "computer_use_runtime": "inherit",
            "max_concurrent": 2,
            "read_only": True,
            "report_via_conversation": True,
            "workspace_root": "",
            "coding_agents": [],
        },
        "work_session": {"max_age_seconds": 3600},
        "plugin_routes": [],
        "mcp_routes": [],
        "skill_routes": [],
        # Provider presets the operator manages for the coding CLIs themselves.
        # Separate from a coding agent's own `providers`: this list is what the
        # CLI's global configuration is switched between, not what a delegated
        # run is layered with.
        "cli_providers": [],
    },
    "provider_stt_settings": {
        "enable": False,
        "provider_id": "",
    },
    "provider_tts_settings": {
        "enable": False,
        "provider_id": "",
        "dual_output": False,
        "use_file_service": False,
        "trigger_probability": 1.0,
    },
    "provider_ltm_settings": {
        "group_icl_enable": False,
        "group_message_max_cnt": 300,
        "group_message_history_enable": False,
        "group_message_history_max_cnt": 700,
        "image_caption": False,
        "image_caption_provider_id": "",
        "image_caption_prompt": "",
        "image_caption_scope": "all",
        "image_caption_groups": [],
        "image_caption_min_interval": 0,
        "image_caption_max_concurrency": 2,
        "image_caption_cache_ttl": 0,
        "image_caption_lazy": False,
    },
    "content_safety": {
        "also_use_in_response": False,
        "internal_keywords": {"enable": True, "extra_keywords": []},
        "baidu_aip": {"enable": False, "app_id": "", "api_key": "", "secret_key": ""},
    },
    "t2i": {
        "enable": False,
        "word_threshold": 150,
        "use_file_service": False,
        "active_template": "base",
        "forward_card": True,
    },
    "http_proxy": "",
    "no_proxy": ["localhost", "127.0.0.1", "::1", "10.*", "192.168.*"],
    "dashboard": {
        "enable": True,
        "username": "astrbot",
        "password": "",
        "pbkdf2_password": "",
        "password_storage_upgraded": False,
        "password_change_required": False,
        "jwt_secret": "",
        "host": "127.0.0.1",
        "port": 6185,
        "disable_access_log": True,
        "max_content_length_mb": 512,
        "trust_proxy_headers": False,
        "chatui_multi_model": {
            "enable": False,
            "max_models": 3,
        },
        "oidc": {
            "enable": False,
            "issuer": "",
            "client_id": "",
            "client_secret": "",
            "redirect_uri": "",
            "scopes": "openid profile email",
            "auto_create": True,
            "button_label": "SSO",
        },
        "auth_rate_limit": {
            "enable": True,
            "average_interval": 1.0,
            "max_burst": 3,
        },
        "totp": {
            "enable": False,
            "secret": "",
            "recovery_code_hash": "",
        },
        "ssl": {
            "enable": False,
            "cert_file": "",
            "key_file": "",
            "ca_certs": "",
        },
    },
    "platform": [],
    "platform_specific": {
        # 平台特异配置：按平台分类，平台下按功能分组
        "lark": {
            "pre_ack_emoji": {"enable": False, "emojis": ["Typing"]},
        },
        "telegram": {
            "pre_ack_emoji": {"enable": False, "emojis": ["✍️"]},
        },
        "discord": {
            "pre_ack_emoji": {"enable": False, "emojis": ["🤔"]},
        },
    },
    "command_prefixes": ["/"],
    "llm_access": {
        "prefixes": ["/"],
        "private": "prefix",
        "group": "prefix",
        "reply_to_bot": False,
    },
    "admission": {
        "unlisted_sessions": "allow",
        "unlisted_senders": "allow",
    },
    "permission_rules": [],
    "inbound_coalesce": {
        "enable": False,
        "private": True,
        "group": False,
        "wait_seconds": 2.0,
        "max_total_seconds": 12.0,
        "max_typing_wait": 30.0,
    },
    "log": {
        "level": "INFO",
        "file_enable": False,
        "file_path": "logs/astrbot.log",
        "file_max_mb": 20,
    },
    "temp_dir_max_size": 1024,
    "trace": {
        "enable": False,
        "db_path": "logs/traces.db",
        "db_max_mb": 80,
        "retention_days": 7,
    },
    "observability": {
        "enable": False,
        "metrics_enable": False,
        "tracing_enable": False,
        "service_name": "astrbot",
    },
    "pip_install_arg": "",
    "pypi_index_url": "https://mirrors.aliyun.com/pypi/simple/",
    "timezone": "Asia/Shanghai",
    "callback_api_base": "",
    "plugin_set": ["*"],  # "*" 表示使用所有可用的插件, 空列表表示不使用任何插件
    "knowledge_base": {
        "names": [],  # 默认知识库名称列表
        "fusion_top_k": 20,  # 知识库检索融合阶段返回结果数量
        "dense_weight": 0.9,  # 知识库检索稠密权重, 稀疏权重为 1 - 该值
        "final_top_k": 5,  # 知识库检索最终返回结果数量
        "agentic_mode": False,
        "extraction": {
            "ocr_enable": False,
            "ocr_languages": "eng",
            "tika_url": "",
        },
        "vector_store": "exact" if os.name == "nt" else "faiss",
    },
}
