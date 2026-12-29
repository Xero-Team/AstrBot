"""Platform, plugin, and extension configuration metadata for the WebUI."""

from __future__ import annotations

UI_PLATFORM_GROUP = {
    "name": "平台配置",
    "docs": "use/group-wake.html",
    "metadata": {
        "general": {
            "description": "基本",
            "docs": "use/group-wake.html",
            "type": "object",
            "items": {
                "platform_settings.locale": {
                    "description": "系统语言",
                    "type": "string",
                    "options": ["zh-CN", "en-US"],
                    "labels": ["🇨🇳 简体中文", "🇺🇸 English"],
                    "hint": "设置系统的语言，用于插件、错误信息回复等地方。不会改变模型回答或 WebUI 的语言。",
                },
                "platform_settings.unique_session": {
                    "description": "隔离会话",
                    "type": "bool",
                    "hint": "启用后，群成员的上下文独立。",
                },
                "platform_settings.group_sender_concurrency": {
                    "description": "群发送者并发（实验性）",
                    "type": "bool",
                    "hint": "实验性，默认关闭。同群不同发送者可并行生成，但整轮发送仍按群排队；与隔离会话互斥；会关闭同群流式，分段/合并转发可能交错。",
                },
                "command_prefixes": {
                    "description": "指令前缀",
                    "type": "list",
                    "items": {"type": "string"},
                },
                "llm_access.prefixes": {
                    "description": "LLM 触发前缀",
                    "type": "list",
                    "items": {"type": "string"},
                },
                "llm_access.private": {
                    "description": "私聊 LLM 访问",
                    "type": "string",
                    "options": ["open", "prefix", "off"],
                },
                "llm_access.group": {
                    "description": "群聊 LLM 访问",
                    "type": "string",
                    "options": [
                        "open",
                        "prefix",
                        "off",
                    ],
                },
                "llm_access.reply_to_bot": {
                    "description": "回复机器人时允许 LLM",
                    "type": "bool",
                },
                "inbound_coalesce.enable": {
                    "description": "启用入站回合合并",
                    "type": "bool",
                },
                "inbound_coalesce.wait_seconds": {
                    "description": "回合等待秒数",
                    "type": "float",
                },
                "inbound_coalesce.max_total_seconds": {
                    "description": "回合最长等待秒数",
                    "type": "float",
                },
                "inbound_coalesce.max_typing_wait": {
                    "description": "最长输入暂停秒数",
                    "type": "float",
                },
                "platform_settings.reply_prefix": {
                    "description": "回复时的文本前缀",
                    "hint": "回复中附带的文本前缀。",
                    "type": "string",
                    "collapsed": True,
                },
                "platform_settings.reply_with_mention": {
                    "description": "回复时 @ 发送人",
                    "hint": "回复时提及发送人。",
                    "type": "bool",
                },
                "platform_settings.reply_with_quote": {
                    "description": "回复时引用发送人消息",
                    "hint": "回复时引用发送人的对应消息。",
                    "type": "bool",
                },
                "platform_settings.forward_threshold": {
                    "description": "转发消息的字数阈值",
                    "hint": "在受支持的平台上，当回复消息过长时，采用 “合并消息转发” 的方式发送消息。",
                    "type": "int",
                    "collapsed": True,
                },
                "platform_settings.empty_mention_waiting": {
                    "description": "只打指令前缀是否触发等待",
                    "hint": "当发送一条只有指令前缀的消息时，是否在接下来的 1 分钟内保持唤醒状态等待用户的第二条消息。单独的前缀不会当成空提示词发给模型；llm_access 为 off 时不等待也不请求模型，为 prefix 时只有该前缀同时命中 llm_access.prefixes 才会发送礼貌询问，为 open 时不做前缀检查直接问候。",
                    "type": "bool",
                    "collapsed": True,
                },
                "platform_settings.onebot_forward.expand_on_ingress": {
                    "description": "入口展开合并转发",
                    "type": "bool",
                    "hint": "OneBot v11 适配器收到未展开的合并转发时，调用 get_forward_msg 回填内容，使桥接能重建卡片或图片。拉取失败时保留占位，不阻塞消息。",
                },
                "platform_settings.onebot_forward.max_fetch": {
                    "description": "入口展开拉取上限",
                    "type": "int",
                    "hint": "单条消息入口展开时递归调用 get_forward_msg 的最大次数。",
                    "condition": {
                        "platform_settings.onebot_forward.expand_on_ingress": True,
                    },
                },
            },
        },
        "admission": {
            "description": "未列入会话和发送者",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "admission.unlisted_sessions": {
                    "description": "未列入会话策略",
                    "type": "string",
                    "options": ["allow", "deny"],
                    "labels": ["允许", "拒绝"],
                    "hint": "allow 放行没有覆盖的会话。deny 只放行规范会话键上已有覆盖的会话。升级迁移按配置档列入；Dashboard 自定义规则和 IM /llm 会写入该覆盖。",
                },
                "admission.unlisted_senders": {
                    "description": "未列入发送者策略",
                    "type": "string",
                    "options": ["allow", "deny"],
                    "labels": ["允许", "拒绝"],
                    "hint": "allow 放行没有覆盖的发送者。deny 只放行已有 blocked 或 llm_enabled 覆盖的发送者。Dashboard 自定义规则的发送者目标和 /user block、/user unblock、/user llm on|off 写入同一份覆盖。",
                },
            },
        },
        "rate_limit": {
            "description": "速率限制",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "platform_settings.rate_limit.time": {
                    "description": "消息速率限制时间(秒)",
                    "type": "int",
                },
                "platform_settings.rate_limit.count": {
                    "description": "消息速率限制计数",
                    "type": "int",
                },
                "platform_settings.rate_limit.strategy": {
                    "description": "速率限制策略",
                    "type": "string",
                    "options": ["stall", "discard"],
                },
            },
        },
        "content_safety": {
            "description": "内容安全",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "content_safety.also_use_in_response": {
                    "description": "同时检查模型的响应内容",
                    "type": "bool",
                },
                "content_safety.baidu_aip.enable": {
                    "description": "使用百度内容安全审核",
                    "type": "bool",
                    "hint": "您需要手动安装 baidu-aip 库。",
                },
                "content_safety.baidu_aip.app_id": {
                    "description": "App ID",
                    "type": "string",
                    "condition": {
                        "content_safety.baidu_aip.enable": True,
                    },
                },
                "content_safety.baidu_aip.api_key": {
                    "description": "API Key",
                    "type": "string",
                    "condition": {
                        "content_safety.baidu_aip.enable": True,
                    },
                },
                "content_safety.baidu_aip.secret_key": {
                    "description": "Secret Key",
                    "type": "string",
                    "condition": {
                        "content_safety.baidu_aip.enable": True,
                    },
                },
                "content_safety.internal_keywords.enable": {
                    "description": "关键词检查",
                    "type": "bool",
                },
                "content_safety.internal_keywords.extra_keywords": {
                    "description": "额外关键词",
                    "type": "list",
                    "items": {"type": "string"},
                    "hint": "额外的屏蔽关键词列表，支持正则表达式。",
                },
            },
        },
        "t2i": {
            "description": "文本转图像",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "t2i.enable": {
                    "description": "文本转图像输出",
                    "hint": "将模型回复转换成图片后再发送，防止刷屏。",
                    "type": "bool",
                },
                "t2i.word_threshold": {
                    "description": "文本转图像字数阈值",
                    "type": "int",
                },
            },
        },
        "others": {
            "description": "其他配置",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "platform_settings.ignore_bot_self_message": {
                    "description": "是否忽略机器人自身的消息",
                    "type": "bool",
                },
                "platform_settings.ignore_at_all": {
                    "description": "是否忽略 @ 全体成员事件",
                    "type": "bool",
                    "invisible": True,
                },
                "platform_settings.no_permission_reply": {
                    "description": "用户权限不足时是否回复",
                    "type": "bool",
                },
                "platform_specific.lark.pre_ack_emoji.enable": {
                    "description": "[飞书] 启用预回应表情",
                    "type": "bool",
                },
                "platform_specific.lark.pre_ack_emoji.emojis": {
                    "description": "表情列表（飞书表情枚举名）",
                    "type": "list",
                    "items": {"type": "string"},
                    "hint": "表情枚举名参考：https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce",
                    "condition": {
                        "platform_specific.lark.pre_ack_emoji.enable": True,
                    },
                },
                "platform_specific.telegram.pre_ack_emoji.enable": {
                    "description": "[Telegram] 启用预回应表情",
                    "type": "bool",
                },
                "platform_specific.telegram.pre_ack_emoji.emojis": {
                    "description": "表情列表（Unicode）",
                    "type": "list",
                    "items": {"type": "string"},
                    "hint": "Telegram 仅支持固定反应集合，参考：https://gist.github.com/Soulter/3f22c8e5f9c7e152e967e8bc28c97fc9",
                    "condition": {
                        "platform_specific.telegram.pre_ack_emoji.enable": True,
                    },
                },
                "platform_specific.discord.pre_ack_emoji.enable": {
                    "description": "[Discord] 启用预回应表情",
                    "type": "bool",
                },
                "platform_specific.discord.pre_ack_emoji.emojis": {
                    "description": "表情列表（Unicode 或自定义表情名）",
                    "type": "list",
                    "items": {"type": "string"},
                    "hint": "填写 Unicode 表情符号，例如：👍、🤔、⏳",
                    "condition": {
                        "platform_specific.discord.pre_ack_emoji.enable": True,
                    },
                },
            },
        },
    },
}

UI_PLUGIN_GROUP = {
    "name": "插件配置",
    "metadata": {
        "plugin": {
            "description": "插件",
            "docs": "use/plugin.html",
            "type": "object",
            "items": {
                "plugin_set": {
                    "description": "可用插件",
                    "type": "bool",
                    "hint": "默认启用全部未被禁用的插件。若插件在插件页面被禁用，则此处的选择不会生效。",
                    "_special": "select_plugin_set",
                },
            },
        },
    },
}

UI_EXT_GROUP = {
    "name": "扩展功能",
    "metadata": {
        "segmented_reply": {
            "description": "分段回复",
            "docs": "use/platform-settings.html",
            "type": "object",
            "items": {
                "platform_settings.segmented_reply.enable": {
                    "description": "启用分段回复",
                    "hint": "以分段输出的方式发送回复消息。",
                    "type": "bool",
                },
                "platform_settings.segmented_reply.only_llm_result": {
                    "description": "仅对 LLM 结果分段",
                    "type": "bool",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                    },
                },
                "platform_settings.segmented_reply.interval_method": {
                    "description": "间隔方法。",
                    "hint": "random 为随机时间，log 为根据消息长度计算，$y=log_<log_base>(x)$，x为字数，y的单位为秒。",
                    "type": "string",
                    "options": ["random", "log"],
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                    },
                },
                "platform_settings.segmented_reply.interval": {
                    "description": "随机间隔时间",
                    "type": "string",
                    "hint": "格式：最小值,最大值（如：1.5,3.5）",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                        "platform_settings.segmented_reply.interval_method": "random",
                    },
                },
                "platform_settings.segmented_reply.log_base": {
                    "description": "对数底数",
                    "type": "float",
                    "hint": "对数间隔的底数，默认为 2.6。取值范围为 1.0-10.0。",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                        "platform_settings.segmented_reply.interval_method": "log",
                    },
                },
                "platform_settings.segmented_reply.words_count_threshold": {
                    "description": "分段回复字数阈值",
                    "hint": "分段回复的字数上限。只有字数小于此值的消息才会被分段，超过此值的长消息将直接发送（不分段）。默认为 150",
                    "type": "int",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                    },
                },
                "platform_settings.segmented_reply.split_mode": {
                    "description": "分段模式",
                    "type": "string",
                    "options": ["regex", "words"],
                    "labels": ["正则表达式", "分段词列表"],
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                    },
                },
                "platform_settings.segmented_reply.regex": {
                    "description": "分段正则表达式",
                    "hint": "用于匹配消息中的各个分段。例如，`[^。]+。?`按中文句号分段。",
                    "type": "string",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                        "platform_settings.segmented_reply.split_mode": "regex",
                    },
                },
                "platform_settings.segmented_reply.split_words": {
                    "description": "分段词列表",
                    "type": "list",
                    "hint": "检测到列表中的任意词时进行分段，如：。、？、！等",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                        "platform_settings.segmented_reply.split_mode": "words",
                    },
                },
                "platform_settings.segmented_reply.content_cleanup_rule": {
                    "description": "内容过滤正则表达式",
                    "type": "string",
                    "hint": "用于移除每段中匹配的内容。例如，`。$`移除段末的中文句号。",
                    "condition": {
                        "platform_settings.segmented_reply.enable": True,
                    },
                },
            },
        },
        "ltm": {
            "description": "群聊上下文感知",
            "docs": "use/group-chat-context.html",
            "type": "object",
            "items": {
                "provider_ltm_settings.group_icl_enable": {
                    "description": "启用群聊上下文感知",
                    "hint": "是否记录群聊非唤醒机器人的消息，并在唤醒机器人时将消息传给模型。",
                    "type": "bool",
                },
                "provider_ltm_settings.group_message_max_cnt": {
                    "description": "最大消息数量",
                    "hint": "传给模型的消息的最大数量。",
                    "type": "int",
                },
                "provider_ltm_settings.group_message_history_enable": {
                    "description": "持久化群消息历史",
                    "hint": "将群内的所有消息都持久化保存，并允许模型通过工具来查询群内消息。",
                    "type": "bool",
                },
                "provider_ltm_settings.group_message_history_max_cnt": {
                    "description": "持久化群消息历史保留数量",
                    "hint": "持久化保存的消息的最大数量，超过后抛弃旧的消息。",
                    "type": "int",
                    "condition": {
                        "provider_ltm_settings.group_message_history_enable": True,
                    },
                },
                "provider_ltm_settings.image_caption": {
                    "description": "自动理解图片",
                    "type": "bool",
                    "hint": "对非唤醒机器人的图片消息启用图片转述，转换成图片描述文本。对于图片消息频繁的群聊，此功能可能造成较大的开销，请慎用。",
                    "condition": {
                        "provider_ltm_settings.group_icl_enable": True,
                    },
                },
                "provider_ltm_settings.image_caption_provider_id": {
                    "description": "群聊图片转述模型",
                    "type": "string",
                    "_special": "select_provider",
                    "hint": "用于群聊上下文感知的图片理解，与图片转述模型分开配置。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_prompt": {
                    "description": "群聊图片转述提示词",
                    "type": "text",
                    "hint": "仅用于自动描述群聊记录中的图片。默认跟随通用图片转述提示词，清空后恢复跟随。",
                    "condition": {
                        "provider_ltm_settings.group_icl_enable": True,
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_scope": {
                    "description": "群聊图片转述范围",
                    "type": "string",
                    "options": ["all", "allowlist", "denylist"],
                    "hint": "all 允许全部群；allowlist 仅完整 UMO 列表；denylist 拒绝列表中的完整 UMO。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_groups": {
                    "description": "群聊图片转述 UMO 列表",
                    "type": "list",
                    "items": {"type": "string"},
                    "hint": "只接受完整 unified_msg_origin，例如 aiocqhttp:GroupMessage:123456:bot_987654。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_min_interval": {
                    "description": "群聊图片转述最小间隔（秒）",
                    "type": "float",
                    "hint": "同一群两次历史图片转述之间的最小间隔。0 表示不限流。通过 claim 后即使转述失败也消耗额度。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_max_concurrency": {
                    "description": "群聊图片转述最大并发",
                    "type": "int",
                    "hint": "限制群聊历史图片转述的全局并发，不影响主 Agent 当前请求或引用图片。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_cache_ttl": {
                    "description": "群聊图片转述缓存 TTL（秒）",
                    "type": "float",
                    "hint": "按 UMO+图片内容缓存转述结果。0 表示关闭，默认关闭且不同会话不共享。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
                "provider_ltm_settings.image_caption_lazy": {
                    "description": "延迟群聊图片转述",
                    "type": "bool",
                    "hint": "开启后先记录占位，仅在真正唤醒 LLM 时转述。默认关闭。",
                    "condition": {
                        "provider_ltm_settings.image_caption": True,
                    },
                },
            },
        },
    },
}
