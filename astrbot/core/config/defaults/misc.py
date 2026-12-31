"""Miscellaneous configuration metadata for the legacy config panel."""

from __future__ import annotations

MISC_CONFIG_GROUP = {
    "metadata": {
        "command_prefixes": {
            "type": "list",
            "items": {"type": "string"},
        },
        "llm_access": {
            "type": "object",
            "items": {
                "prefixes": {"type": "list", "items": {"type": "string"}},
                "private": {
                    "type": "string",
                    "options": ["open", "prefix", "off"],
                },
                "group": {
                    "type": "string",
                    "options": [
                        "open",
                        "prefix",
                        "off",
                    ],
                },
                "reply_to_bot": {"type": "bool"},
            },
        },
        "admission": {
            "type": "object",
            "items": {
                "unlisted_sessions": {
                    "type": "string",
                    "options": ["allow", "deny"],
                },
                "unlisted_senders": {
                    "type": "string",
                    "options": ["allow", "deny"],
                },
            },
        },
        "inbound_coalesce": {
            "type": "object",
            "items": {
                "enable": {"type": "bool"},
                "private": {"type": "bool"},
                "group": {"type": "bool"},
                "wait_seconds": {"type": "float"},
                "max_total_seconds": {"type": "float"},
                "max_typing_wait": {"type": "float"},
            },
        },
        "t2i": {
            "type": "object",
            "items": {
                "enable": {"type": "bool"},
                "word_threshold": {"type": "int"},
                "use_file_service": {"type": "bool"},
            },
        },
        "http_proxy": {
            "type": "string",
        },
        "no_proxy": {
            "description": "直连地址列表",
            "type": "list",
            "items": {"type": "string"},
            "hint": "在此处添加不希望通过代理访问的地址，例如内部服务地址。回车添加，可添加多个，如未设置代理请忽略此配置",
        },
        "timezone": {
            "type": "string",
        },
        "callback_api_base": {
            "type": "string",
        },
        "log": {
            "type": "object",
            "items": {
                "level": {
                    "type": "string",
                    "options": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
                },
                "file_enable": {"type": "bool"},
                "file_path": {"type": "string"},
                "file_max_mb": {"type": "int"},
            },
        },
        "dashboard.ssl.enable": {"type": "bool"},
        "dashboard.trust_proxy_headers": {"type": "bool"},
        "dashboard.max_content_length_mb": {"type": "int"},
        "dashboard.auth_rate_limit.enable": {"type": "bool"},
        "dashboard.auth_rate_limit.average_interval": {"type": "float"},
        "dashboard.auth_rate_limit.max_burst": {"type": "int"},
        "dashboard.ssl.cert_file": {
            "type": "string",
            "condition": {"dashboard.ssl.enable": True},
        },
        "dashboard.ssl.key_file": {
            "type": "string",
            "condition": {"dashboard.ssl.enable": True},
        },
        "dashboard.ssl.ca_certs": {
            "type": "string",
            "condition": {"dashboard.ssl.enable": True},
        },
        "temp_dir_max_size": {"type": "int"},
        "trace": {
            "type": "object",
            "items": {
                "enable": {"type": "bool"},
                "db_path": {"type": "string"},
                "db_max_mb": {"type": "int"},
                "retention_days": {"type": "int"},
            },
        },
        "pip_install_arg": {
            "type": "string",
        },
        "pypi_index_url": {
            "type": "string",
        },
        "knowledge_base": {
            "type": "object",
            "items": {
                "names": {"type": "list", "items": {"type": "string"}},
                "fusion_top_k": {"type": "int", "default": 20},
                "dense_weight": {"type": "float", "default": 0.9},
                "final_top_k": {"type": "int", "default": 5},
                "agentic_mode": {"type": "bool"},
            },
        },
    },
}
