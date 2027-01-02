"""Platform adapter configuration metadata."""

from __future__ import annotations

PLATFORM_CONFIG_TEMPLATE = {
    "QQ 官方机器人（Websocket, 推荐）": {
        "id": "default",
        "type": "qq_official",
        "enable": True,
        "appid": "",
        "secret": "",
        "enable_group_c2c": True,
        "enable_guild_direct_message": True,
    },
    "QQ 官方机器人（Webhook）": {
        "id": "default",
        "type": "qq_official_webhook",
        "enable": True,
        "appid": "",
        "secret": "",
        "is_sandbox": False,
        "unified_webhook_mode": True,
        "webhook_uuid": "",
        "callback_server_host": "127.0.0.1",
        "port": 6196,
    },
    "OneBot v11": {
        "id": "default",
        "type": "aiocqhttp",
        "enable": True,
        "ws_reverse_host": "127.0.0.1",
        "ws_reverse_port": 6199,
        "ws_reverse_token": "",
        "forward_message_max_retries": 3,
        "forward_message_fallback_enabled": True,
    },
    "飞书（Lark）": {
        "id": "lark",
        "type": "lark",
        "enable": True,
        "app_id": "",
        "app_secret": "",
        "domain": "https://open.feishu.cn",
        "lark_connection_mode": "socket",  # webhook, socket
        "webhook_uuid": "",
        "lark_encrypt_key": "",
        "lark_verification_token": "",
    },
    "个人微信": {
        "id": "weixin_personal",
        "type": "weixin_oc",
        "enable": True,
        "weixin_oc_base_url": "https://ilinkai.weixin.qq.com",
        "weixin_oc_bot_type": "3",
        "weixin_oc_qr_poll_interval": 1,
        "weixin_oc_long_poll_timeout_ms": 35_000,
        "weixin_oc_api_timeout_ms": 120_000,
    },
    "企业微信智能机器人": {
        "id": "wecom_ai_bot",
        "type": "wecom_ai_bot",
        "hint": "platform_group.platform.wecom_ai_bot.hint",
        "enable": True,
        "wecom_ai_bot_connection_mode": "long_connection",  # long_connection, webhook
        "wecom_ai_bot_name": "",
        "wecomaibot_ws_bot_id": "",
        "wecomaibot_ws_secret": "",
        "wecomaibot_token": "",
        "wecomaibot_encoding_aes_key": "",
        "wecomaibot_init_respond_text": "",
        "wecomaibot_friend_message_welcome_text": "",
        "msg_push_webhook_url": "",
        "only_use_webhook_url_to_send": False,
        "wecomaibot_ws_url": "wss://openws.work.weixin.qq.com",
        "wecomaibot_heartbeat_interval": 30,
        "unified_webhook_mode": True,
        "webhook_uuid": "",
        "callback_server_host": "127.0.0.1",
        "port": 6198,
    },
    "企业微信（含微信客服）": {
        "id": "wecom",
        "type": "wecom",
        "enable": True,
        "corpid": "",
        "secret": "",
        "token": "",
        "encoding_aes_key": "",
        "kf_name": "",
        "api_base_url": "https://qyapi.weixin.qq.com/cgi-bin/",
        "unified_webhook_mode": True,
        "webhook_uuid": "",
        "callback_server_host": "127.0.0.1",
        "port": 6195,
    },
    "微信公众平台": {
        "id": "weixin_official_account",
        "type": "weixin_official_account",
        "enable": True,
        "appid": "",
        "secret": "",
        "token": "",
        "encoding_aes_key": "",
        "api_base_url": "https://api.weixin.qq.com/cgi-bin/",
        "unified_webhook_mode": True,
        "webhook_uuid": "",
        "callback_server_host": "127.0.0.1",
        "port": 6194,
        "active_send_mode": False,
    },
    "钉钉（DingTalk）": {
        "id": "dingtalk",
        "type": "dingtalk",
        "enable": True,
        "client_id": "",
        "client_secret": "",
        "card_template_id": "",
    },
    "Telegram": {
        "id": "telegram",
        "type": "telegram",
        "enable": True,
        "telegram_token": "",
        "start_message": "Hello, I'm AstrBot!",
        "telegram_api_base_url": "https://api.telegram.org/bot",
        "telegram_file_base_url": "https://api.telegram.org/file/bot",
        "telegram_command_register": True,
        "telegram_command_auto_refresh": True,
        "telegram_command_register_interval": 300,
        "telegram_polling_restart_delay": 5.0,
        "telegram_delivery_global_interval": 0.04,
        "telegram_delivery_chat_interval": 0.6,
        "telegram_delivery_max_retries": 2,
        "telegram_delivery_retry_budget": 10.0,
    },
    "Discord": {
        "id": "discord",
        "type": "discord",
        "enable": True,
        "discord_token": "",
        "proxy_mode": "inherit",
        "proxy_url": "",
        "discord_command_register": True,
        "discord_activity_name": "",
        "discord_allow_bot_messages": False,
    },
    "Misskey": {
        "id": "misskey",
        "type": "misskey",
        "enable": True,
        "misskey_instance_url": "https://misskey.example",
        "misskey_token": "",
        "misskey_default_visibility": "public",
        "misskey_local_only": False,
        "misskey_enable_chat": True,
        # download options
        "misskey_download_timeout": 15,
        "misskey_download_chunk_size": 65536,
        "misskey_max_download_bytes": None,
        "misskey_enable_file_upload": True,
        "misskey_upload_concurrency": 3,
        "misskey_upload_folder": "",
    },
    "Slack": {
        "id": "slack",
        "type": "slack",
        "enable": True,
        "bot_token": "",
        "app_token": "",
        "signing_secret": "",
        "slack_connection_mode": "socket",  # webhook, socket
        "unified_webhook_mode": True,
        "webhook_uuid": "",
        "slack_webhook_host": "127.0.0.1",
        "slack_webhook_port": 6197,
        "slack_webhook_path": "/astrbot-slack-webhook/callback",
    },
    "Line": {
        "id": "line",
        "type": "line",
        "enable": True,
        "channel_access_token": "",
        "channel_secret": "",
        "unified_webhook_mode": True,
        "webhook_uuid": "",
    },
    "Satori": {
        "id": "satori",
        "type": "satori",
        "enable": True,
        "satori_api_base_url": "http://localhost:5140/satori/v1",
        "satori_endpoint": "ws://localhost:5140/satori/v1/events",
        "satori_token": "",
        "satori_auto_reconnect": True,
        "satori_heartbeat_interval": 10,
        "satori_reconnect_delay": 5,
    },
    "KOOK": {
        "id": "kook",
        "type": "kook",
        "enable": True,
        "kook_bot_token": "",
        "kook_reconnect_delay": 1,
        "kook_max_reconnect_delay": 60,
        "kook_max_retry_delay": 60,
        "kook_heartbeat_interval": 30,
        "kook_heartbeat_timeout": 6,
        "kook_max_heartbeat_failures": 3,
        "kook_max_consecutive_failures": 5,
    },
    "Mattermost": {
        "id": "mattermost",
        "type": "mattermost",
        "enable": True,
        "mattermost_url": "https://chat.example.com",
        "mattermost_bot_token": "",
        "mattermost_reconnect_delay": 5.0,
        "unified_webhook_mode": True,
        "webhook_uuid": "",
    },
    # "WebChat": {
    #     "id": "webchat",
    #     "type": "webchat",
    #     "enable": False,
    #     "webchat_link_path": "",
    #     "webchat_present_type": "fullscreen",
    # },
}

PLATFORM_SETTINGS_ITEMS = {
    "locale": {
        "type": "string",
        "options": ["zh-CN", "en-US"],
    },
    "unique_session": {
        "type": "bool",
    },
    "group_sender_concurrency": {
        "type": "bool",
    },
    "rate_limit": {
        "type": "object",
        "items": {
            "time": {"type": "int"},
            "count": {"type": "int"},
            "strategy": {
                "type": "string",
                "options": ["stall", "discard"],
            },
        },
    },
    "no_permission_reply": {
        "type": "bool",
        "hint": "启用后，当用户没有权限执行某个操作时，机器人会回复一条消息。",
    },
    "empty_mention_waiting": {
        "type": "bool",
        "hint": "启用后，当消息内容只有指令前缀（例如单独一个 /）时，会等待该用户 60 秒内的下一条消息，并把它当作显式对准内置 AI。单独的前缀不会当成空提示词发给模型。空 @ 不会触发等待。llm_access 为 off 时不等待、不请求模型；llm_access 为 prefix 时，只有该前缀同时命中 llm_access.prefixes 才会发送礼貌询问，否则只等待。",
    },
    "empty_mention_waiting_need_reply": {
        "type": "bool",
        "hint": "在上面一个配置项中，如果启用了触发等待，启用此项后，机器人会使用 LLM 生成一条回复（受 llm_access 前缀策略约束）。否则，将不回复而只是等待。",
    },
    "ignore_bot_self_message": {
        "type": "bool",
        "hint": "某些平台会将自身账号在其他 APP 端发送的消息也当做消息事件下发导致给自己发消息时唤醒机器人",
    },
    "ignore_at_all": {
        "type": "bool",
        "invisible": True,
        "hint": "保留字段。MentionAll 只是消息链标记，不会单独放行或拦截内置 LLM。",
    },
    "segmented_reply": {
        "type": "object",
        "items": {
            "enable": {
                "type": "bool",
            },
            "only_llm_result": {
                "type": "bool",
            },
            "interval_method": {
                "type": "string",
                "options": ["random", "log"],
            },
            "interval": {
                "type": "string",
            },
            "log_base": {
                "type": "float",
            },
            "words_count_threshold": {
                "type": "int",
            },
            "regex": {
                "type": "string",
            },
            "content_cleanup_rule": {
                "type": "string",
            },
        },
    },
    "reply_prefix": {
        "type": "string",
        "hint": "机器人回复消息时带有的前缀。",
    },
    "forward_threshold": {
        "type": "int",
        "hint": "超过一定字数后，机器人会将消息折叠成 QQ 群聊的 “转发消息”，以防止刷屏。目前仅 QQ 平台适配器适用。",
    },
    "reply_with_mention": {
        "type": "bool",
        "hint": "启用后，机器人回复消息时会 @ 发送者。实际效果以具体的平台适配器为准。",
    },
    "reply_with_quote": {
        "type": "bool",
        "hint": "启用后，机器人回复消息时会引用原消息。实际效果以具体的平台适配器为准。",
    },
    "path_mapping": {
        "type": "list",
        "items": {"type": "string"},
        "hint": "此功能解决由于文件系统不一致导致路径不存在的问题。格式为 <原路径>:<映射路径>。如 `/app/.config/QQ:/var/lib/docker/volumes/xxxx/_data`。这样，当消息平台下发的事件中图片和语音路径以 `/app/.config/QQ` 开头时，开头被替换为 `/var/lib/docker/volumes/xxxx/_data`。这在 AstrBot 或者平台协议端使用 Docker 部署时特别有用。",
    },
    "onebot_forward": {
        "type": "object",
        "items": {
            "expand_on_ingress": {"type": "bool"},
            "max_fetch": {"type": "int"},
        },
    },
}

CONTENT_SAFETY_ITEMS = {
    "also_use_in_response": {
        "type": "bool",
        "hint": "启用后，大模型的响应也会通过内容安全审核。",
    },
    "baidu_aip": {
        "type": "object",
        "items": {
            "enable": {
                "type": "bool",
                "hint": "启用此功能前，您需要手动在设备中安装 baidu-aip 库。一般来说，安装指令如下: `pip3 install baidu-aip`",
            },
            "app_id": {"description": "APP ID", "type": "string"},
            "api_key": {
                "description": "API Key",
                "type": "string",
                "secret": True,
            },
            "secret_key": {
                "type": "string",
                "secret": True,
            },
        },
    },
    "internal_keywords": {
        "type": "object",
        "items": {
            "enable": {
                "type": "bool",
            },
            "extra_keywords": {
                "type": "list",
                "items": {"type": "string"},
                "hint": "额外的屏蔽关键词列表，支持正则表达式。",
            },
        },
    },
}

PERSONAL_WECHAT_CONFIG_METADATA = {
    "weixin_oc_base_url": {
        "description": "Base URL",
        "type": "string",
        "hint": "默认值: https://ilinkai.weixin.qq.com",
    },
    "weixin_oc_bot_type": {
        "description": "扫码参数 bot_type",
        "type": "string",
        "hint": "默认值: 3",
        "invisible": True,
    },
    "weixin_oc_qr_poll_interval": {
        "description": "二维码状态轮询间隔（秒）",
        "type": "int",
        "hint": "每隔多少秒轮询一次二维码状态。",
        "invisible": True,
    },
    "weixin_oc_long_poll_timeout_ms": {
        "description": "getUpdates 长轮询超时时间（毫秒）",
        "type": "int",
        "hint": "会话消息拉取接口超时参数。",
    },
    "weixin_oc_api_timeout_ms": {
        "description": "HTTP 请求超时（毫秒）",
        "type": "int",
        "hint": "通用 API 请求超时参数。",
    },
    "weixin_oc_token": {
        "description": "登录后 token（可留空）",
        "type": "string",
        "secret": True,
        "hint": "扫码登录成功后会自动写入；高级场景可手动填写。",
        "invisible": True,
    },
    "weixin_oc_account_id": {"invisible": True},
    "weixin_oc_sync_buf": {"invisible": True},
    "weixin_oc_context_tokens": {"invisible": True},
}

WEBHOOK_SUPPORTED_PLATFORMS = [
    "qq_official_webhook",
    "weixin_official_account",
    "wecom",
    "wecom_ai_bot",
    "slack",
    "lark",
    "line",
    "mattermost",
]
