"""Agent runner configuration metadata for the WebUI."""

from __future__ import annotations

from astrbot.core.config.agent_runner import get_agent_runner_config_default

AI_RUNNER_METADATA = {
    "agent_runner": {
        "description": "Agent 执行方式",
        "hint": "选择 AI 对话的执行器。切换执行器会使用新类型的默认配置，不保留上一类型的参数。",
        "docs": "use/agent-runner.html",
        "type": "object",
        "items": {
            "provider_settings.enable": {
                "description": "启用",
                "type": "bool",
                "hint": "AI 对话总开关",
            },
            "agent_runner.runner_type": {
                "description": "执行器",
                "type": "string",
                "options": ["local", "dify", "coze", "dashscope", "deerflow"],
                "labels": [
                    "内置 Agent",
                    "Dify",
                    "Coze",
                    "阿里云百炼应用",
                    "DeerFlow",
                ],
                "_special": "agent_runner_type",
                "runner_defaults": {
                    runner_type: get_agent_runner_config_default(runner_type)
                    for runner_type in (
                        "local",
                        "dify",
                        "coze",
                        "dashscope",
                        "deerflow",
                    )
                },
                "condition": {
                    "provider_settings.enable": True,
                },
            },
        },
    },
    "dify_runner": {
        "description": "Dify 配置",
        "type": "object",
        "condition": {
            "provider_settings.enable": True,
            "agent_runner.runner_type": "dify",
        },
        "items": {
            "agent_runner.config.dify_api_type": {
                "description": "应用类型",
                "type": "string",
                "options": ["chat", "chatflow", "agent", "workflow"],
            },
            "agent_runner.config.dify_api_key": {
                "description": "API Key",
                "type": "string",
                "secret": True,
            },
            "agent_runner.config.dify_api_base": {
                "description": "API Base URL",
                "type": "string",
            },
            "agent_runner.config.dify_workflow_output_key": {
                "description": "Workflow 输出变量名",
                "type": "string",
            },
            "agent_runner.config.dify_query_input_key": {
                "description": "Prompt 输入变量名",
                "type": "string",
            },
            "agent_runner.config.variables": {
                "description": "变量",
                "type": "dict",
            },
            "agent_runner.config.timeout": {
                "description": "超时时间（秒）",
                "type": "int",
            },
            "agent_runner.config.max_steps": {
                "description": "工具调用轮数上限",
                "type": "int",
            },
            "agent_runner.config.prompt_id": {
                "description": "默认采用的提示词",
                "type": "string",
                "_special": "select_prompt",
            },
            "agent_runner.config.proxy_mode": {
                "description": "代理模式",
                "type": "string",
                "hint": "inherit 跟随全局代理；direct 明确直连并忽略环境变量；custom 仅使用本项 proxy_url。",
            },
            "agent_runner.config.proxy_url": {
                "description": "自定义代理 URL",
                "type": "string",
                "hint": "仅在 proxy_mode=custom 时使用，例如 http://127.0.0.1:7890",
            },
        },
    },
    "coze_runner": {
        "description": "Coze 配置",
        "type": "object",
        "condition": {
            "provider_settings.enable": True,
            "agent_runner.runner_type": "coze",
        },
        "items": {
            "agent_runner.config.coze_api_key": {
                "description": "API Key",
                "type": "string",
                "secret": True,
            },
            "agent_runner.config.bot_id": {
                "description": "Bot ID",
                "type": "string",
            },
            "agent_runner.config.coze_api_base": {
                "description": "API Base URL",
                "type": "string",
            },
            "agent_runner.config.auto_save_history": {
                "description": "由 Coze 管理对话记录",
                "type": "bool",
            },
            "agent_runner.config.timeout": {
                "description": "超时时间（秒）",
                "type": "int",
            },
            "agent_runner.config.max_steps": {
                "description": "工具调用轮数上限",
                "type": "int",
            },
            "agent_runner.config.prompt_id": {
                "description": "默认采用的提示词",
                "type": "string",
                "_special": "select_prompt",
            },
            "agent_runner.config.proxy_mode": {
                "description": "代理模式",
                "type": "string",
                "hint": "inherit 跟随全局代理；direct 明确直连并忽略环境变量；custom 仅使用本项 proxy_url。",
            },
            "agent_runner.config.proxy_url": {
                "description": "自定义代理 URL",
                "type": "string",
                "hint": "仅在 proxy_mode=custom 时使用，例如 http://127.0.0.1:7890",
            },
        },
    },
    "dashscope_runner": {
        "description": "阿里云百炼应用配置",
        "type": "object",
        "condition": {
            "provider_settings.enable": True,
            "agent_runner.runner_type": "dashscope",
        },
        "items": {
            "agent_runner.config.dashscope_app_type": {
                "description": "应用类型",
                "type": "string",
                "options": ["agent", "workflow"],
            },
            "agent_runner.config.dashscope_api_key": {
                "description": "API Key",
                "type": "string",
                "secret": True,
            },
            "agent_runner.config.dashscope_app_id": {
                "description": "应用 ID",
                "type": "string",
            },
            "agent_runner.config.rag_options.pipeline_ids": {
                "description": "知识库 Pipeline ID",
                "type": "list",
                "items": {"type": "string"},
            },
            "agent_runner.config.rag_options.file_ids": {
                "description": "文件 ID",
                "type": "list",
                "items": {"type": "string"},
            },
            "agent_runner.config.rag_options.output_reference": {
                "description": "输出引用",
                "type": "bool",
            },
            "agent_runner.config.variables": {
                "description": "变量",
                "type": "dict",
            },
            "agent_runner.config.timeout": {
                "description": "超时时间（秒）",
                "type": "int",
            },
            "agent_runner.config.max_steps": {
                "description": "工具调用轮数上限",
                "type": "int",
            },
            "agent_runner.config.prompt_id": {
                "description": "默认采用的提示词",
                "type": "string",
                "_special": "select_prompt",
            },
            "agent_runner.config.proxy_mode": {
                "description": "代理模式",
                "type": "string",
                "hint": "inherit 跟随全局代理；direct 明确直连并忽略环境变量；custom 仅使用本项 proxy_url。",
            },
            "agent_runner.config.proxy_url": {
                "description": "自定义代理 URL",
                "type": "string",
                "hint": "仅在 proxy_mode=custom 时使用，例如 http://127.0.0.1:7890",
            },
        },
    },
    "deerflow_runner": {
        "description": "DeerFlow 配置",
        "type": "object",
        "condition": {
            "provider_settings.enable": True,
            "agent_runner.runner_type": "deerflow",
        },
        "items": {
            "agent_runner.config.deerflow_api_base": {
                "description": "API Base URL",
                "type": "string",
            },
            "agent_runner.config.deerflow_api_key": {
                "description": "API Key",
                "type": "string",
                "secret": True,
            },
            "agent_runner.config.deerflow_auth_header": {
                "description": "Authorization Header",
                "type": "string",
                "secret": True,
            },
            "agent_runner.config.deerflow_assistant_id": {
                "description": "Assistant ID",
                "type": "string",
            },
            "agent_runner.config.deerflow_model_name": {
                "description": "模型名称覆盖",
                "type": "string",
            },
            "agent_runner.config.deerflow_thinking_enabled": {
                "description": "启用思考模式",
                "type": "bool",
            },
            "agent_runner.config.deerflow_plan_mode": {
                "description": "启用计划模式",
                "type": "bool",
            },
            "agent_runner.config.deerflow_subagent_enabled": {
                "description": "启用子智能体",
                "type": "bool",
            },
            "agent_runner.config.deerflow_max_concurrent_subagents": {
                "description": "子智能体最大并发数",
                "type": "int",
            },
            "agent_runner.config.deerflow_recursion_limit": {
                "description": "递归深度上限",
                "type": "int",
            },
            "agent_runner.config.timeout": {
                "description": "超时时间（秒）",
                "type": "int",
            },
            "agent_runner.config.max_steps": {
                "description": "工具调用轮数上限",
                "type": "int",
            },
            "agent_runner.config.prompt_id": {
                "description": "默认采用的提示词",
                "type": "string",
                "_special": "select_prompt",
            },
            "agent_runner.config.proxy_mode": {
                "description": "代理模式",
                "type": "string",
                "hint": "inherit 跟随全局代理；direct 明确直连并忽略环境变量；custom 仅使用本项 proxy_url。",
            },
            "agent_runner.config.proxy_url": {
                "description": "自定义代理 URL",
                "type": "string",
                "hint": "仅在 proxy_mode=custom 时使用，例如 http://127.0.0.1:7890",
            },
        },
    },
}
