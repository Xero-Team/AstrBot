"""Agent feature configuration metadata for the WebUI."""

from __future__ import annotations

from .local_permissions import LOCAL_ROLE_METADATA

AI_FEATURE_METADATA = {
    "agent_computer_use": {
        "description": "Agent Computer Use",
        "hint": "让 AstrBot 访问和使用本机环境，以执行更复杂的任务。",
        "docs": "use/computer.html",
        "type": "object",
        "items": {
            "provider_settings.computer_use_runtime": {
                "description": "Computer Use Runtime",
                "type": "string",
                "options": ["none", "local"],
                "labels": [
                    "不允许任何环境",
                    "本机环境",
                ],
                "hint": "选择 Computer Use 运行环境。",
            },
            "provider_settings.computer_use_local_permissions": {
                "description": "本地权限策略",
                "type": "object",
                "_special": "local_permission_matrix",
                "full_width": True,
                "items": {
                    "member": LOCAL_ROLE_METADATA,
                    "admin": LOCAL_ROLE_METADATA,
                },
                "condition": {
                    "provider_settings.computer_use_runtime": "local",
                },
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
    "proactive_capability": {
        "description": "主动型 Agent",
        "hint": "让 AstrBot 能够在某一时刻自动唤醒，帮你完成任务。",
        "docs": "use/proactive-agent.html",
        "type": "object",
        "items": {
            "provider_settings.proactive_capability.add_cron_tools": {
                "description": "启用",
                "type": "bool",
                "hint": "启用后，将会传递给 Agent 相关工具来实现主动型 Agent。你可以告诉 AstrBot 未来某个时间要做的事情，它将被定时触发然后执行任务。",
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
    "truncate_and_compress": {
        "hint": "AstrBot 如何管理工作记忆。",
        "docs": "use/context-compress.html",
        "description": "上下文管理策略",
        "type": "object",
        "items": {
            "agent_runner.config.compression.instruction": {
                "description": "上下文压缩提示词",
                "type": "text",
                "collapsed": True,
                "hint": "如果为空则使用默认提示词。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.compression.keep_recent_ratio": {
                "description": "压缩时保留最近上下文比例",
                "type": "float",
                "collapsed": True,
                "slider": {"min": 0, "max": 0.3, "step": 0.01},
                "hint": "按当前上下文 token 数保留最近内容，范围 0-0.3。0.15 表示保留 15%；比例大于 0 时至少保留最后一轮。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.compression.provider_id": {
                "description": "压缩模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "用于上下文压缩的模型。默认选择当前的对话模型。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.compression.fallback_max_tokens": {
                "description": "上下文窗口兜底值",
                "type": "int",
                "collapsed": True,
                "hint": "当 max_context_tokens 为 0 且模型不在内置元数据中时，使用此值作为上下文窗口大小。默认 128000。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.upkeep.night_compact.enable": {
                "description": "夜间闲置会话压缩",
                "type": "bool",
                "hint": "在设定时刻后台压缩近期活跃、当前闲置且超过上下文阈值的会话历史，结果可通过快照查看。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.upkeep.night_compact.hour": {
                "description": "夜间压缩时刻",
                "type": "int",
                "hint": "本地时间 0-23 点。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.upkeep.night_compact.threshold_ratio": {
                "description": "夜间压缩阈值",
                "type": "float",
                "slider": {"min": 0, "max": 1, "step": 0.05},
                "hint": "上下文 token 占用超过模型上下文窗口该比例时压缩，范围 0-1。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
    "others": {
        "description": "其他配置",
        "type": "object",
        "items": {
            "provider_settings.display_reasoning_text": {
                "description": "显示思考内容",
                "hint": "显示模型的思维链信息到最终回复中。",
                "type": "bool",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "provider_settings.streaming_response": {
                "description": "流式输出",
                "hint": "在受支持的聊天平台中以打字机的形式输出响应。",
                "type": "bool",
            },
            "provider_settings.unsupported_streaming_strategy": {
                "description": "不支持流式回复的平台",
                "type": "string",
                "options": ["realtime_segmenting", "turn_off"],
                "hint": "选择在不支持流式回复的平台上的处理方式。实时分段回复会在系统接收流式响应检测到诸如标点符号等分段点时，立即发送当前已接收的内容",
                "labels": ["实时分段回复", "关闭流式回复"],
                "condition": {
                    "provider_settings.streaming_response": True,
                },
            },
            "provider_settings.identifier": {
                "description": "用户识别",
                "type": "bool",
                "hint": "在用户提示词前带上用户 ID 信息。",
            },
            "provider_settings.group_name_display": {
                "description": "显示群名称",
                "type": "bool",
                "hint": "在受支持的消息平台的群聊中的用户提示词前带上群名称信息。",
            },
            "provider_settings.datetime_system_prompt": {
                "description": "现实世界时间感知",
                "type": "bool",
                "hint": "启用后，会在本轮最后一条用户消息后附加一条临时当前时间提醒，不写入会话历史。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "provider_settings.show_tool_use_status": {
                "description": "输出工具调用信息",
                "hint": "有工具调用时，同时发送带有工具调用名字的消息。",
                "type": "bool",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "provider_settings.show_tool_call_result": {
                "description": "输出工具调用结果",
                "type": "bool",
                "hint": "仅在输出工具调用信息启用时生效，展示结果前 70 个字符。",
                "condition": {
                    "agent_runner.runner_type": "local",
                    "provider_settings.show_tool_use_status": True,
                },
            },
            "provider_settings.buffer_intermediate_messages": {
                "description": "合并 Agent 中间消息",
                "type": "bool",
                "hint": "开启后，非流式模式下多步工具调用过程中产生的中间文本将缓冲，待 Agent 完成后合并为一条回复发送。",
                "condition": {
                    "agent_runner.runner_type": "local",
                    "provider_settings.streaming_response": False,
                },
            },
            "agent_runner.config.misc.sanitize_context_by_modalities": {
                "description": "按模型能力清理历史上下文",
                "type": "bool",
                "hint": "开启后，在每次请求 LLM 前会按当前模型提供商中所选择的模型能力删除对话中不支持的图片/工具调用结构（会改变模型看到的历史）",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.max_steps": {
                "description": "工具调用轮数上限",
                "type": "int",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.tool_call_timeout": {
                "description": "工具调用超时时间（秒）",
                "type": "int",
                "hint": "单次工具调用超时秒数。超时后本地 Agent 不会终止该工具，而是将其作为后台任务继续运行，并提示模型用 `astrbot_tool_task` 等待结果、查看状态或取消。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.tool_schema_mode": {
                "description": "工具调用模式",
                "type": "string",
                "options": ["skills_like", "full"],
                "labels": ["Skills-like（两阶段）", "Full（完整参数）"],
                "hint": "skills-like 先下发工具名称与描述，再下发参数；full 一次性下发完整参数。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.tool_search_threshold": {
                "description": "延迟工具发现阈值",
                "type": "int",
                "hint": "单次请求的活跃工具数超过该值时，仅下发核心工具与 tool_search 发现工具，其余工具由模型按需搜索后使用；设为 0 可禁用延迟发现。仅在工具调用模式为 full 时生效。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.tool_search_max_results": {
                "description": "单次工具发现返回上限",
                "type": "int",
                "hint": "tool_search 单次搜索最多返回并解锁的延迟工具数量。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.tool_search_auto_load_builtin": {
                "description": "内置工具始终常驻",
                "type": "bool",
                "hint": "开启延迟发现时，内置工具仍始终随请求下发；关闭后内置工具也需经 tool_search 发现（交接/Handoff 工具始终常驻）。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.misc.follow_up_mode": {
                "description": "生成中收到消息的处理方式",
                "type": "string",
                "options": ["steer", "queue"],
                "labels": ["插话（Steer）", "排队（Queue）"],
                "hint": "steer 会取消当前请求并将新消息并入当前轮；queue 会等待当前轮结束后再作为新的一轮处理。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "provider_settings.image_compress_enabled": {
                "description": "启用图片压缩",
                "type": "bool",
                "hint": "送给模型的图片会转为 JPEG，且每张输出严格小于 512 KiB。关闭时仍会转 JPEG，但不会按最长边缩小（仍可能为满足 512 KiB 上限而缩小）。动画 GIF/WebP 会按 dhash 抽帧，最多 8 帧。超过 64 MiB 的原图会在解码前跳过。",
            },
            "provider_settings.image_compress_options.max_size": {
                "description": "输入图片最大边长",
                "type": "int",
                "hint": "压缩后图片的最长边，单位为像素。仅缩小、从不放大。系统会在必要时进一步压缩，使每张输出严格小于 512 KiB。",
                "condition": {
                    "provider_settings.image_compress_enabled": True,
                },
                "slider": {"min": 256, "max": 4096, "step": 64},
            },
            "provider_settings.image_compress_options.quality": {
                "description": "压缩质量",
                "type": "int",
                "hint": "JPEG 输出质量，范围为 1-100。送给模型的图片始终是 JPEG。",
                "condition": {
                    "provider_settings.image_compress_enabled": True,
                },
                "slider": {"min": 1, "max": 100, "step": 1},
            },
            "provider_settings.prompt_prefix": {
                "description": "用户提示词",
                "type": "string",
                "hint": "可使用 {{prompt}} 作为用户输入的占位符（无逻辑 {{name}} 语法，不是 Jinja2）。不含占位符时，前缀加在用户输入前面。",
                "collapsed": True,
            },
            "provider_tts_settings.dual_output": {
                "description": "开启 TTS 时同时输出语音和文字内容",
                "type": "bool",
                "collapsed": True,
            },
            "provider_settings.reachability_check": {
                "description": "提供商可达性检测",
                "type": "bool",
                "hint": "/provider 命令列出模型时是否并发检测连通性。开启后会主动调用模型测试连通性，可能产生额外 token 消耗。",
                "collapsed": True,
            },
            "provider_settings.max_quoted_fallback_images": {
                "description": "引用图片回退解析上限",
                "type": "int",
                "hint": "引用/转发消息回退解析图片时的最大注入数量，超出会截断。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
                "collapsed": True,
            },
            "provider_settings.quoted_message_parser.max_component_chain_depth": {
                "description": "引用解析组件链深度",
                "type": "int",
                "hint": "解析 Reply 组件链时允许的最大递归深度。0 仅保留根层，不再解析子层。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
                "collapsed": True,
            },
            "provider_settings.quoted_message_parser.max_forward_node_depth": {
                "description": "引用解析转发节点深度",
                "type": "int",
                "hint": "解析合并转发节点时允许的最大递归深度。0 仅保留根层，不再解析子层。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
                "collapsed": True,
            },
            "provider_settings.quoted_message_parser.max_forward_fetch": {
                "description": "引用解析转发拉取上限",
                "type": "int",
                "hint": "递归拉取 get_forward_msg 的最大次数。0 禁止递归拉取转发内容。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
                "collapsed": True,
            },
            "provider_settings.quoted_message_parser.warn_on_action_failure": {
                "description": "引用解析 action 失败告警",
                "type": "bool",
                "hint": "开启后，get_msg/get_forward_msg 全部尝试失败时输出 warning 日志。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
                "collapsed": True,
            },
        },
        "condition": {
            "provider_settings.enable": True,
        },
    },
    "btw": {
        "description": "BTW 双循环",
        "type": "object",
        "items": {
            "btw.enabled": {
                "description": "启用 BTW 双循环",
                "type": "bool",
                "hint": "实验功能，默认关闭。开启后，普通 AI 请求通过对话循环进入现有 Agent。",
            },
            "btw.conversation_loop.provider_id": {
                "description": "对话循环模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "留空时沿用当前会话的模型选择。配置后优先使用此模型；该模型不可用时自动回退到当前会话或默认模型。",
                "condition": {"btw.enabled": True},
            },
            "btw.classifier.enabled": {
                "description": "实验性自动工作路由",
                "type": "bool",
                "hint": "默认关闭。配置分类器或兜底模型后，将脱敏消息与可用能力摘要发送给模型判定；不确定时留在对话。",
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.classifier.provider_id": {
                "description": "分类器提供商",
                "type": "string",
                "_special": "select_provider_classifier",
                "hint": "选择 JEV System One 分类器。不可用、失败或低置信度时使用对话模型兜底。",
                "condition": {"btw.classifier.enabled": True},
            },
            "btw.classifier.fallback_provider_id": {
                "description": "路由兜底对话模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "留空使用对话循环模型。分类器与此项均为空时不自动分类。兜底只返回结构化判定，不调用工具。",
                "condition": {"btw.classifier.enabled": True},
            },
            "btw.classifier.confidence_threshold": {
                "description": "路由置信度阈值",
                "type": "float",
                "hint": "0 到 1，默认 0.85。分类器低于阈值时调用兜底；兜底仍不确定时保持对话并禁用本次工作转交。",
                "condition": {"btw.classifier.enabled": True},
            },
            "btw.classifier.clarify_on_uncertain": {
                "description": "路由不确定时请求澄清",
                "type": "bool",
                "hint": "开启后，需澄清或判定失败时直接请求补充信息；关闭则继续对话，但不启动工作任务。",
                "condition": {"btw.classifier.enabled": True},
            },
            "btw.work_loop.enabled": {
                "description": "启用工作循环",
                "type": "bool",
                "hint": "默认关闭；允许显式工作请求使用工作执行器。",
                "condition": {"btw.enabled": True},
            },
            "btw.work_loop.provider_id": {
                "description": "工作循环模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "留空时沿用当前会话的模型选择。配置后优先使用此模型；该模型不可用时自动回退到当前会话或默认模型。",
                "condition": {"btw.enabled": True},
            },
            "btw.work_loop.computer_use_runtime": {
                "description": "工作循环 Computer Use 运行时",
                "type": "string",
                "options": ["inherit", "none", "local"],
                "labels": ["继承", "无", "本地"],
                "hint": "inherit 沿用当前 Computer Use 配置。对话循环始终禁用电脑和文件工具；工作循环仍须满足已有角色、路径和沙箱授权规则。",
                "condition": {"btw.enabled": True},
            },
            "btw.work_loop.max_concurrent": {
                "description": "工作任务执行并发",
                "type": "int",
                "hint": "同时执行的工作任务数，默认 2。此值不是等待队列的长度限制。",
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.work_loop.read_only": {
                "description": "工作循环只读",
                "type": "bool",
                "hint": "默认开启。移除 Shell、Python、直接文件写入、浏览器和 MCP 写入工具。满足授权条件时仍可委派写入。此设置不会额外授予权限。",
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.work_loop.report_via_conversation": {
                "description": "由对话循环汇报工作结果",
                "type": "bool",
                "hint": "默认开启。开启后工作成果交由对话循环合成一条含完成标志与产物路径的汇报；关闭后由工作循环直接投递结果。",
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.work_loop.workspace_root": {
                "description": "编码代理任务目录根路径",
                "type": "string",
                "hint": "每个委派任务在此目录下拥有独立文件夹。留空时使用数据目录下的 btw/workspaces。",
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.work_loop.coding_agents": {
                "description": "第三方编码代理",
                "type": "list",
                "hint": "可将写入任务委派给本地 CLI 代理，如 Claude Code、Codex 或 OpenCode。请设置代理 ID、命令、模型、输出上限、权限模式和可写目录。工作循环的 Computer Use 运行时须为 local，并获得 tool.local_exec 和 tool.file_write 授权。Claude Code 以非交互模式运行，遇到需要确认的命令可能超时。全局切换只修改本机 CLI 配置，代理已有的独立预设仍会保留。",
                "_special": "select_coding_agents",
                # The editor is a list of cards, one per agent; half of a row is
                # not enough to lay one out.
                "full_width": True,
                "condition": {"btw.work_loop.enabled": True},
            },
            "btw.work_session.max_age_seconds": {
                "description": "终态工作会话保留秒数",
                "type": "int",
                "hint": "已完成、失败或取消的工作会话保留时间，默认 3600 秒。",
                "condition": {"btw.enabled": True},
            },
            "btw.plugin_routes": {
                "description": "插件工具循环分配",
                "type": "list",
                "hint": "插件 LLM 工具默认仅在工作循环可用；可显式分配给对话循环或两者。插件指令不受此设置影响。",
                "_special": "select_plugin_loop_routes",
                "condition": {"btw.enabled": True},
            },
            "btw.mcp_routes": {
                "description": "MCP 服务器循环分配",
                "type": "list",
                "hint": "MCP 工具默认仅在工作循环可用；可按服务器显式分配给对话循环或两者。",
                "_special": "select_mcp_loop_routes",
                "condition": {"btw.enabled": True},
            },
            "btw.skill_routes": {
                "description": "Skills 循环分配",
                "type": "list",
                "hint": "普通 Skill 默认注入两个循环，可显式限制到单一循环；工作区 Skill 仅在本地工作循环可用。",
                "_special": "select_skill_loop_routes",
                "condition": {"btw.enabled": True},
            },
        },
    },
}
