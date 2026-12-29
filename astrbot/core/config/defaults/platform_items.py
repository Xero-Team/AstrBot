"""Platform adapter config item metadata."""

from __future__ import annotations

from .platform import PERSONAL_WECHAT_CONFIG_METADATA

PLATFORM_CONFIG_ITEMS = {
    # "webchat_link_path": {
    #     "description": "链接路径",
    #     "_special": "webchat_link_path",
    #     "type": "string",
    # },
    # "webchat_present_type": {
    #     "_special": "webchat_present_type",
    #     "description": "展现形式",
    #     "type": "string",
    #     "options": ["fullscreen", "embedded"],
    # },
    "app_secret": {
        "description": "应用密钥",
        "type": "string",
        "secret": True,
        "show_key": True,
    },
    "token": {
        "description": "回调 Token",
        "type": "string",
        "secret": True,
    },
    "encoding_aes_key": {
        "description": "消息加密密钥",
        "type": "string",
        "secret": True,
    },
    "corpid": {
        "description": "企业 ID",
        "type": "string",
        "hint": "企业微信的企业 ID（Corpid）。可在企业微信管理后台的企业信息中获取。",
    },
    "client_secret": {
        "description": "客户端密钥",
        "type": "string",
        "secret": True,
    },
    "client_id": {
        "description": "Client ID",
        "type": "string",
        "hint": "钉钉应用的 Client ID。可在钉钉开放平台的凭证与基础信息中获取。",
    },
    "bot_token": {
        "description": "Slack Bot Token",
        "type": "string",
        "secret": True,
    },
    "app_token": {
        "description": "Slack App Token",
        "type": "string",
        "condition": {
            "slack_connection_mode": "socket",
        },
        "secret": True,
    },
    "signing_secret": {
        "description": "Slack Signing Secret",
        "type": "string",
        "condition": {
            "slack_connection_mode": "webhook",
        },
        "secret": True,
    },
    "channel_access_token": {
        "description": "LINE Channel Access Token",
        "type": "string",
        "secret": True,
    },
    "channel_secret": {
        "description": "LINE Channel Secret",
        "type": "string",
        "secret": True,
    },
    "lark_connection_mode": {
        "description": "订阅方式",
        "type": "string",
        "options": ["socket", "webhook"],
        "labels": ["长连接模式", "推送至服务器模式"],
    },
    "lark_encrypt_key": {
        "description": "Encrypt Key",
        "type": "string",
        "secret": True,
        "hint": "用于解密飞书回调数据的加密密钥",
        "condition": {
            "lark_connection_mode": "webhook",
        },
    },
    "lark_verification_token": {
        "description": "Verification Token",
        "type": "string",
        "secret": True,
        "hint": "用于验证飞书回调请求的令牌",
        "condition": {
            "lark_connection_mode": "webhook",
        },
    },
    "app_id": {
        "description": "App ID",
        "type": "string",
        "hint": "飞书应用的 App ID。可在飞书开放平台的凭证与基础信息中获取。",
    },
    "domain": {
        "description": "开放平台域名",
        "type": "string",
        "hint": "国内版飞书保持默认 https://open.feishu.cn；国际版请使用 https://open.larksuite.com；自建飞书填写实例域名。",
    },
    "is_sandbox": {
        "description": "沙箱模式",
        "type": "bool",
    },
    "satori_api_base_url": {
        "description": "Satori API 终结点",
        "type": "string",
        "hint": "Satori API 的基础地址。",
    },
    "satori_endpoint": {
        "description": "Satori WebSocket 终结点",
        "type": "string",
        "hint": "Satori 事件的 WebSocket 端点。",
    },
    "satori_token": {
        "description": "Satori 令牌",
        "type": "string",
        "secret": True,
        "hint": "用于 Satori API 身份验证的令牌。",
    },
    "satori_auto_reconnect": {
        "description": "启用自动重连",
        "type": "bool",
        "hint": "断开连接时是否自动重新连接 WebSocket。",
    },
    "satori_heartbeat_interval": {
        "description": "Satori 心跳间隔",
        "type": "int",
        "hint": "发送心跳消息的间隔（秒）。",
    },
    "satori_reconnect_delay": {
        "description": "Satori 重连延迟",
        "type": "int",
        "hint": "尝试重新连接前的延迟时间（秒）。",
    },
    "slack_connection_mode": {
        "description": "Slack Connection Mode",
        "type": "string",
        "options": ["webhook", "socket"],
        "hint": "The connection mode for Slack. `webhook` uses a webhook server, `socket` uses Slack's Socket Mode.",
    },
    "slack_webhook_host": {
        "description": "Slack Webhook Host",
        "type": "string",
        "hint": "Only valid when Slack connection mode is `webhook`.",
        "condition": {
            "slack_connection_mode": "webhook",
            "unified_webhook_mode": False,
        },
    },
    "slack_webhook_port": {
        "description": "Slack Webhook Port",
        "type": "int",
        "hint": "Only valid when Slack connection mode is `webhook`.",
        "condition": {
            "slack_connection_mode": "webhook",
            "unified_webhook_mode": False,
        },
    },
    "slack_webhook_path": {
        "description": "Slack Webhook Path",
        "type": "string",
        "hint": "Only valid when Slack connection mode is `webhook`.",
        "condition": {
            "slack_connection_mode": "webhook",
            "unified_webhook_mode": False,
        },
    },
    "active_send_mode": {
        "description": "是否换用主动发送接口",
        "type": "bool",
        "desc": "只有企业认证的公众号才能主动发送。主动发送接口的限制会少一些。",
    },
    "wpp_active_message_poll": {
        "description": "是否启用主动消息轮询",
        "type": "bool",
        "hint": "只有当你发现微信消息没有按时同步到 AstrBot 时，才需要启用这个功能，默认不启用。",
    },
    "wpp_active_message_poll_interval": {
        "description": "主动消息轮询间隔",
        "type": "int",
        "hint": "主动消息轮询间隔，单位为秒，默认 3 秒，最大不要超过 60 秒，否则可能被认为是旧消息。",
    },
    "kf_name": {
        "description": "微信客服账号名",
        "type": "string",
        "hint": "可选。微信客服账号名(不是 ID)。可在 https://kf.weixin.qq.com/kf/frame#/accounts 获取",
    },
    "api_base_url": {
        "description": "API 基础 URL",
        "type": "string",
        "hint": "向消息平台发起出站 API 请求时使用的基础地址。仅在使用可信 API 网关或代理时修改。不要填入回调 URL。",
    },
    "telegram_token": {
        "description": "Bot Token",
        "type": "string",
        "secret": True,
        "hint": "如果你的网络环境为中国大陆，请设置代理或更改 Telegram API 基础 URL。",
    },
    "start_message": {
        "description": "启动消息",
        "type": "string",
        "hint": "Telegram 机器人启动时发送的消息。",
    },
    "telegram_api_base_url": {
        "description": "Telegram API 基础 URL",
        "type": "string",
        "hint": "Telegram Bot API 请求地址前缀，例如 https://api.telegram.org/bot。",
    },
    "telegram_file_base_url": {
        "description": "Telegram 文件 API 基础 URL",
        "type": "string",
        "hint": "Telegram 文件下载地址前缀，例如 https://api.telegram.org/file/bot。",
    },
    "mattermost_url": {
        "description": "Mattermost URL",
        "type": "string",
        "hint": "Mattermost 服务地址，例如 https://chat.example.com。",
    },
    "mattermost_bot_token": {
        "description": "Mattermost Bot Token",
        "type": "string",
        "secret": True,
        "hint": "在 Mattermost 中创建 Bot 账户后生成的访问令牌。",
    },
    "mattermost_reconnect_delay": {
        "description": "Mattermost 重连延迟",
        "type": "float",
        "hint": "WebSocket 断开后的重连等待时间，单位为秒。默认 5 秒。",
    },
    "misskey_instance_url": {
        "description": "Misskey 实例 URL",
        "type": "string",
        "hint": "例如 https://misskey.example，填写 Bot 账号所在的 Misskey 实例地址",
    },
    "misskey_token": {
        "description": "Misskey Access Token",
        "type": "string",
        "secret": True,
        "hint": "连接服务设置生成的 API 鉴权访问令牌（Access token）",
    },
    "misskey_default_visibility": {
        "description": "默认帖子可见性",
        "type": "string",
        "options": ["public", "home", "followers"],
        "hint": "机器人发帖时的默认可见性设置。public：公开，home：主页时间线，followers：仅关注者。",
    },
    "misskey_local_only": {
        "description": "仅限本站（不参与联合）",
        "type": "bool",
        "hint": "启用后，机器人发出的帖子将仅在本实例可见，不会联合到其他实例",
    },
    "misskey_enable_chat": {
        "description": "启用聊天消息响应",
        "type": "bool",
        "hint": "启用后，机器人将会监听和响应私信聊天消息",
    },
    "misskey_enable_file_upload": {
        "description": "启用文件上传到 Misskey",
        "type": "bool",
        "hint": "启用后，适配器会尝试将消息链中的文件上传到 Misskey。URL 文件会先尝试服务器端上传，异步上传失败时会回退到下载后本地上传。",
    },
    "misskey_download_timeout": {
        "description": "远端下载超时时间（秒）",
        "type": "int",
        "hint": "下载远程文件时的超时时间（秒），用于异步上传回退到本地上传的场景。",
    },
    "misskey_download_chunk_size": {
        "description": "流式下载分块大小（字节）",
        "type": "int",
        "hint": "流式下载和计算 MD5 时使用的每次读取字节数，过小会增加开销，过大会占用内存。",
    },
    "misskey_max_download_bytes": {
        "description": "最大允许下载字节数（超出则中止）",
        "type": "int",
        "hint": "如果希望限制下载文件的最大大小以防止 OOM，请填写最大字节数；留空或 null 表示不限制。",
    },
    "misskey_upload_concurrency": {
        "description": "并发上传限制",
        "type": "int",
        "hint": "同时进行的文件上传任务上限（整数，默认 3）。",
    },
    "misskey_upload_folder": {
        "description": "上传到网盘的目标文件夹 ID",
        "type": "string",
        "hint": "可选：填写 Misskey 网盘中目标文件夹的 ID，上传的文件将放置到该文件夹内。留空则使用账号网盘根目录。",
    },
    "card_template_id": {
        "description": "卡片模板 ID",
        "type": "string",
        "hint": "可选。钉钉互动卡片模板 ID。启用后将使用互动卡片进行流式回复。",
    },
    "telegram_command_register": {
        "description": "Telegram 命令注册",
        "type": "bool",
        "hint": "启用后，AstrBot 将会自动注册 Telegram 命令。",
    },
    "telegram_command_auto_refresh": {
        "description": "Telegram 命令自动刷新",
        "type": "bool",
        "hint": "启用后，AstrBot 将会在运行时自动刷新 Telegram 命令。(单独设置此项无效)",
    },
    "telegram_command_register_interval": {
        "description": "Telegram 命令自动刷新间隔",
        "type": "int",
        "hint": "Telegram 命令自动刷新间隔，单位为秒。",
    },
    "telegram_polling_restart_delay": {
        "description": "Telegram 轮询重启延迟",
        "type": "float",
        "hint": "当轮询意外结束尝试自动重启时的延迟时间，理论上越短恢复越快，但过短（<0.1s）可能导致死循环针对 API 服务器的请求阻断。单位为秒。默认为 5s。",
    },
    "telegram_delivery_global_interval": {
        "description": "Telegram 全局发送间隔",
        "type": "float",
        "hint": "所有聊天共享的最小发送间隔，单位为秒，默认 0.04 秒。",
    },
    "telegram_delivery_chat_interval": {
        "description": "Telegram 单聊天发送间隔",
        "type": "float",
        "hint": "同一聊天的最小发送间隔，单位为秒，默认 0.6 秒。",
    },
    "telegram_delivery_max_retries": {
        "description": "Telegram 限流最大重试次数",
        "type": "int",
        "hint": "幂等的草稿、编辑和状态请求遇到 RetryAfter 或临时网络错误时的最大重试次数，默认 2 次。普通发送和媒体不会自动重试。",
    },
    "telegram_delivery_retry_budget": {
        "description": "Telegram 限流重试预算",
        "type": "float",
        "hint": "幂等请求处理 RetryAfter 或临时网络错误的最长总等待时间，单位为秒，默认 10 秒。",
    },
    "id": {
        "description": "机器人名称",
        "type": "string",
        "hint": "机器人名称",
    },
    "type": {
        "description": "适配器类型",
        "type": "string",
        "invisible": True,
    },
    "enable": {
        "description": "启用",
        "type": "bool",
        "hint": "是否启用该适配器。未启用的适配器对应的消息平台将不会接收到消息。",
    },
    "appid": {
        "description": "appid",
        "type": "string",
        "hint": "必填项。当前消息平台的 AppID。如何获取请参考对应平台接入文档。",
    },
    "secret": {
        "description": "secret",
        "type": "string",
        "secret": True,
        "hint": "必填项。",
    },
    "enable_group_c2c": {
        "description": "启用消息列表单聊",
        "type": "bool",
        "hint": "启用后，机器人可以接收到 QQ 消息列表中的私聊消息。你可能需要在 QQ 机器人平台上通过扫描二维码的方式添加机器人为你的好友。详见文档。",
    },
    "enable_guild_direct_message": {
        "description": "启用频道私聊",
        "type": "bool",
        "hint": "启用后，机器人可以接收到频道的私聊消息。",
    },
    "ws_reverse_host": {
        "description": "反向 Websocket 主机",
        "type": "string",
        "hint": "AstrBot 将作为服务器端。",
    },
    "ws_reverse_port": {
        "description": "反向 Websocket 端口",
        "type": "int",
    },
    "ws_reverse_token": {
        "description": "反向 Websocket Token",
        "type": "string",
        "secret": True,
        "hint": "反向 Websocket Token。未设置则不启用 Token 验证。",
    },
    "forward_message_max_retries": {
        "description": "转发消息最大重试次数",
        "type": "int",
        "hint": "OneBot 合并转发因体积过大失败时，拆分重试的最大次数，默认 3 次。",
    },
    "forward_message_fallback_enabled": {
        "description": "转发失败时回退为普通消息",
        "type": "bool",
        "hint": "启用后，合并转发因体积过大多次拆分仍失败时，会回退为普通文本发送。",
    },
    "wecom_ai_bot_name": {
        "description": "企业微信智能机器人的名字",
        "type": "string",
        "hint": "请务必填写正确，否则无法使用一些指令。",
    },
    "wecom_ai_bot_connection_mode": {
        "description": "企业微信智能机器人连接模式",
        "type": "string",
        "options": ["webhook", "long_connection"],
        "labels": ["Webhook 回调", "长连接"],
        "hint": "Webhook 回调模式需要配置 Token/EncodingAESKey。长连接模式需要配置 BotID/Secret。",
    },
    "wecomaibot_init_respond_text": {
        "description": "企业微信智能机器人初始响应文本",
        "type": "string",
        "hint": "当机器人收到消息时，首先回复的文本内容。留空则不设置。",
    },
    "wecomaibot_friend_message_welcome_text": {
        "description": "企业微信智能机器人私聊欢迎语",
        "type": "string",
        "hint": "当用户当天进入智能机器人单聊会话，回复欢迎语，留空则不回复。",
    },
    "wecomaibot_token": {
        "description": "企业微信智能机器人 Token",
        "type": "string",
        "secret": True,
        "hint": "用于 Webhook 回调模式的身份验证。",
        "condition": {
            "wecom_ai_bot_connection_mode": "webhook",
        },
    },
    "wecomaibot_encoding_aes_key": {
        "description": "企业微信智能机器人 EncodingAESKey",
        "type": "string",
        "secret": True,
        "hint": "用于 Webhook 回调模式的消息加密解密。",
        "condition": {
            "wecom_ai_bot_connection_mode": "webhook",
        },
    },
    "msg_push_webhook_url": {
        "description": "企业微信消息推送 Webhook URL",
        "type": "string",
        "secret": True,
        "hint": "用于 send_by_session 主动消息推送。格式示例: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx",
    },
    "only_use_webhook_url_to_send": {
        "description": "仅使用 Webhook 发送消息",
        "type": "bool",
        "hint": "启用后，企业微信智能机器人的所有回复都改为通过消息推送 Webhook 发送。消息推送 Webhook 支持更多的消息类型（如图片、文件等）。",
    },
    "wecomaibot_ws_bot_id": {
        "description": "长连接 BotID",
        "type": "string",
        "hint": "企业微信智能机器人长连接模式凭证 BotID。",
        "condition": {
            "wecom_ai_bot_connection_mode": "long_connection",
        },
    },
    "wecomaibot_ws_secret": {
        "description": "长连接 Secret",
        "type": "string",
        "secret": True,
        "hint": "企业微信智能机器人长连接模式凭证 Secret。",
        "condition": {
            "wecom_ai_bot_connection_mode": "long_connection",
        },
    },
    "wecomaibot_ws_url": {
        "description": "长连接 WebSocket 地址",
        "type": "string",
        "invisible": True,
        "hint": "默认值为 wss://openws.work.weixin.qq.com，一般无需修改。",
        "condition": {
            "wecom_ai_bot_connection_mode": "long_connection",
        },
    },
    "wecomaibot_heartbeat_interval": {
        "description": "长连接心跳间隔",
        "type": "int",
        "invisible": True,
        "hint": "长连接模式心跳间隔（秒），建议 30 秒。",
        "condition": {
            "wecom_ai_bot_connection_mode": "long_connection",
        },
    },
    "discord_token": {
        "description": "Discord Bot Token",
        "type": "string",
        "secret": True,
        "hint": "在此处填入你的Discord Bot Token",
    },
    "proxy_mode": {
        "description": "代理模式",
        "type": "string",
        "hint": "inherit 跟随全局代理；direct 明确直连并忽略环境变量；custom 仅使用本项 proxy_url。",
    },
    "proxy_url": {
        "description": "自定义代理 URL",
        "type": "string",
        "hint": "仅在 proxy_mode=custom 时使用，例如 http://127.0.0.1:7890",
    },
    "discord_command_register": {
        "description": "注册 Discord 指令",
        "hint": "启用后，自动将插件指令注册为 Discord 斜杠指令",
        "type": "bool",
    },
    "discord_activity_name": {
        "description": "Discord 活动名称",
        "type": "string",
        "hint": "可选的 Discord 活动名称。留空则不设置活动。",
    },
    "discord_allow_bot_messages": {
        "description": "允许接收机器人消息",
        "type": "bool",
        "hint": "启用后，AstrBot 将接收来自其他 Discord 机器人的消息。适用于机器人间通信场景（如消息转发）。默认关闭。",
    },
    "port": {
        "description": "回调服务器端口",
        "type": "int",
        "hint": "回调服务器端口。留空则不启用回调服务器。",
        "condition": {
            "unified_webhook_mode": False,
        },
    },
    "callback_server_host": {
        "description": "回调服务器主机",
        "type": "string",
        "hint": "回调服务器主机。留空则不启用回调服务器。",
        "condition": {
            "unified_webhook_mode": False,
        },
    },
    "unified_webhook_mode": {
        "description": "统一 Webhook 模式",
        "type": "bool",
        "hint": "Webhook 模式下使用 AstrBot 统一 Webhook 入口，无需单独开启端口。回调地址为 /api/v1/webhooks/platforms/{webhook_uuid}。",
    },
    **PERSONAL_WECHAT_CONFIG_METADATA,
    "webhook_uuid": {
        "invisible": True,
        "description": "Webhook UUID",
        "type": "string",
        "hint": "统一 Webhook 模式下的唯一标识符，创建平台时自动生成。",
    },
    "kook_bot_token": {
        "description": "机器人 Token",
        "type": "string",
        "hint": "必填项。从 KOOK 开发者平台获取的机器人 Token。",
    },
    "kook_reconnect_delay": {
        "description": "重连延迟",
        "type": "int",
        "hint": "重连延迟时间（秒），使用指数退避策略。",
    },
    "kook_max_reconnect_delay": {
        "description": "最大重连延迟",
        "type": "int",
        "hint": "重连延迟的最大值（秒）。",
    },
    "kook_max_retry_delay": {
        "description": "最大重试延迟",
        "type": "int",
        "hint": "重试的最大延迟时间（秒）。",
    },
    "kook_heartbeat_interval": {
        "description": "心跳间隔",
        "type": "int",
        "hint": "心跳检测间隔时间（秒）。",
    },
    "kook_heartbeat_timeout": {
        "description": "心跳超时时间",
        "type": "int",
        "hint": "心跳检测超时时间（秒）。",
    },
    "kook_max_heartbeat_failures": {
        "description": "最大心跳失败次数",
        "type": "int",
        "hint": "允许的最大心跳失败次数，超过后断开连接。",
    },
    "kook_max_consecutive_failures": {
        "description": "最大连续失败次数",
        "type": "int",
        "hint": "允许的最大连续失败次数，超过后停止重试。",
    },
}
