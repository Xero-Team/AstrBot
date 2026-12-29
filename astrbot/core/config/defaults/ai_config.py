"""Model, prompt, knowledge base, and web search configuration metadata."""

from __future__ import annotations

AI_CONFIG_METADATA = {
    "ai": {
        "description": "模型",
        "hint": "配置内置 Agent 使用的对话模型，以及通用的图片转述、语音模型。",
        "type": "object",
        "items": {
            "agent_runner.config.model.provider_id": {
                "description": "对话模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "留空时使用第一个模型",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.model.fallback_provider_ids": {
                "description": "回退对话模型",
                "type": "list",
                "items": {"type": "string"},
                "_special": "select_providers",
                "hint": "主聊天模型请求失败时，按顺序切换到这些模型。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "agent_runner.config.model.request_max_retries": {
                "description": "异常重试次数",
                "type": "int",
                "hint": "单次模型请求遇到可重试错误时的最大尝试次数。",
                "condition": {
                    "agent_runner.runner_type": "local",
                },
            },
            "provider_settings.default_image_caption_provider_id": {
                "description": "图片转述模型",
                "type": "string",
                "_special": "select_provider",
                "hint": "当对话模型不支持图片输入时，调用图片转述模型来获得图片描述。留空代表不使用。",
            },
            "provider_stt_settings.enable": {
                "description": "语音识别",
                "type": "bool",
                "hint": "使用语音转文字模型将用户语音转述为文本，方便模型理解。",
                "docs": "use/speech.html",
            },
            "provider_stt_settings.provider_id": {
                "description": "默认语音转文本模型",
                "type": "string",
                "hint": "也可使用 /provider 指令单独选择会话的模型。",
                "_special": "select_provider_stt",
                "condition": {
                    "provider_stt_settings.enable": True,
                },
            },
            "provider_tts_settings.enable": {
                "description": "语音回复",
                "type": "bool",
                "hint": "使用文字转语音模型将文字转为语音回复。",
                "docs": "use/speech.html",
            },
            "provider_tts_settings.provider_id": {
                "description": "默认文本转语音模型",
                "hint": "也可使用 /provider 指令单独选择会话的模型。",
                "type": "string",
                "_special": "select_provider_tts",
                "condition": {
                    "provider_tts_settings.enable": True,
                },
            },
            "provider_tts_settings.trigger_probability": {
                "description": "TTS 触发概率",
                "hint": "采用随机概率触发语音回复。",
                "type": "float",
                "slider": {"min": 0, "max": 1, "step": 0.05},
                "condition": {
                    "provider_tts_settings.enable": True,
                },
            },
            "provider_settings.image_caption_prompt": {
                "description": "图片转述提示词",
                "hint": "用于图片转述模型的提示词。",
                "type": "text",
                "collapsed": True,
            },
        },
        "condition": {
            "provider_settings.enable": True,
        },
    },
    "prompt": {
        "description": "提示词",
        "hint": "",
        "docs": "use/prompt.html",
        "type": "object",
        "items": {
            "agent_runner.config.prompt_id": {
                "description": "默认采用的提示词",
                "type": "string",
                "_special": "select_prompt",
            },
            "agent_runner.config.safety_mode": {
                "description": "健康模式",
                "type": "bool",
                "hint": "引导模型输出健康、安全的内容，避免有害或敏感话题。",
            },
            "agent_runner.config.safety_mode_strategy": {
                "description": "健康模式策略",
                "type": "string",
                "invisible": True,
                "options": ["system_prompt"],
                "hint": "选择健康模式的实现策略。",
                "condition": {
                    "agent_runner.config.safety_mode": True,
                },
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
    "knowledgebase": {
        "description": "知识库",
        "hint": "",
        "docs": "use/knowledge-base.html",
        "type": "object",
        "items": {
            "knowledge_base.names": {
                "description": "知识库列表",
                "type": "list",
                "items": {"type": "string"},
                "_special": "select_knowledgebase",
                "hint": "支持多选",
            },
            "knowledge_base.fusion_top_k": {
                "description": "融合检索结果数",
                "type": "int",
                "hint": "多个知识库检索结果融合后的返回结果数量",
            },
            "knowledge_base.dense_weight": {
                "description": "稠密检索权重",
                "type": "float",
                "slider": {"min": 0, "max": 1, "step": 0.05},
                "hint": "稠密与稀疏检索结果的融合权重，取值 0~1，默认 0.9。知识库以精确专名（人名、技能名、型号）为主时，可调低至 0.4~0.5 以提升关键词精确命中率。",
            },
            "knowledge_base.final_top_k": {
                "description": "最终返回结果数",
                "type": "int",
                "hint": "从知识库中检索到的结果数量，越大可能获得越多相关信息，但也可能引入噪音。建议根据实际需求调整",
            },
            "knowledge_base.agentic_mode": {
                "description": "Agentic 知识库检索",
                "type": "bool",
                "hint": "启用后，知识库检索将作为 LLM Tool，由模型自主决定何时调用知识库进行查询。需要模型支持函数调用能力。",
            },
            "knowledge_base.extraction.tika_url": {
                "description": "外部 Tika 提取服务地址",
                "type": "string",
                "hint": "填写后，知识库文档解析改为调用该 Apache Tika（或兼容）服务，可处理更多格式与扫描件。留空则使用内置解析器。",
            },
            "knowledge_base.extraction.ocr_enable": {
                "description": "启用 OCR 提取扫描件文本",
                "type": "bool",
                "hint": "开启后，图片与无文本的扫描 PDF 会尝试使用 Tesseract OCR 提取文字。需要自行安装 pytesseract 与 Tesseract。",
            },
            "knowledge_base.extraction.ocr_languages": {
                "description": "OCR 语言",
                "type": "string",
                "hint": "Tesseract 语言参数，例如 eng、chi_sim 或 eng+chi_sim。",
                "condition": {"knowledge_base.extraction.ocr_enable": True},
            },
            "knowledge_base.vector_store": {
                "description": "向量存储后端",
                "type": "string",
                "options": ["faiss", "exact"],
                "hint": "Linux/macOS 默认 faiss 单节点本地索引；Windows 因 FAISS 暂无 Python 3.15 轮子而默认 exact。exact 使用纯 NumPy 精确检索，无需安装 FAISS，适合小型知识库。更改后端不会自动迁移已有索引。",
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
    "websearch": {
        "description": "网页搜索",
        "hint": "",
        "docs": "use/websearch.html",
        "type": "object",
        "items": {
            "provider_settings.web_search": {
                "description": "启用网页搜索",
                "type": "bool",
            },
            "provider_settings.websearch_route": {
                "description": "网页搜索来源（按优先级排序，可多选）",
                "type": "list",
                "options": [
                    "searxng",
                    "duckduckgo",
                    "serpapi",
                    "deepseek",
                    "tavily",
                    "bocha",
                    "brave",
                    "exa",
                    "firecrawl",
                    "baidu_ai_search",
                    "anysearch",
                ],
                "labels": [
                    "SearXNG",
                    "DuckDuckGo",
                    "SerpApi",
                    "DeepSeek Search API",
                    "Tavily",
                    "BoCha",
                    "Brave",
                    "Exa",
                    "Firecrawl",
                    "Baidu AI Search",
                    "AnySearch",
                ],
                "subtitles": [
                    "",
                    "",
                    "Google 网页、新闻、图片、学术和财经搜索",
                    "DeepSeek 官方搜索接口",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                ],
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_oversample": {
                "description": "每来源候选倍数",
                "type": "int",
                "hint": "每个来源按 目标结果数 × 该倍数 取候选，再经 canonical 去重与 RRF 融合。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_searxng_url": {
                "description": "SearXNG 实例地址",
                "type": "string",
                "hint": "自托管 SearXNG 需在实例 settings.yml 的 search.formats 中启用 json，否则返回 403。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_tavily_key": {
                "description": "Tavily API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_bocha_key": {
                "description": "BoCha API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_brave_key": {
                "description": "Brave Search API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_firecrawl_key": {
                "description": "Firecrawl API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_baidu_app_builder_key": {
                "description": "百度千帆智能云 APP Builder API Key",
                "type": "string",
                "hint": "参考：https://console.bce.baidu.com/iam/#/iam/apikey/list",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_exa_key": {
                "description": "Exa API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。Get a key at https://dashboard.exa.ai",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_anysearch_key": {
                "description": "AnySearch API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "可添加多个 Key 进行轮询。留空则使用匿名模式（每日免费额度）。申请地址：https://anysearch.com/console/api-keys",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_deepseek_key": {
                "description": "DeepSeek API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "用于 DeepSeek 搜索和网页正文提取。可使用与对话模型相同的 Key，但需独立填写。可添加多个 Key 轮询，同账号共享 QPS 限制。申请地址：https://platform.deepseek.com/api_keys",
                "secret": True,
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.websearch_serpapi_key": {
                "description": "SerpApi API Key",
                "type": "list",
                "items": {"type": "string"},
                "hint": "支持 Google 网页、新闻、图片、学术和财经搜索。可添加多个 Key 轮询。获取 Key：https://serpapi.com/manage-api-key",
                "secret": True,
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
            "provider_settings.web_search_link": {
                "description": "显示来源引用",
                "type": "bool",
                "condition": {
                    "provider_settings.web_search": True,
                },
            },
        },
        "condition": {
            "agent_runner.runner_type": "local",
            "provider_settings.enable": True,
        },
    },
}
