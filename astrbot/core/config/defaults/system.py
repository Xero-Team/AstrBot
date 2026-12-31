"""System configuration metadata for the WebUI."""

from __future__ import annotations

SYSTEM_CONFIG_GROUP = {
    "system_group": {
        "name": "系统配置",
        "metadata": {
            "system": {
                "description": "系统配置",
                "type": "object",
                "items": {
                    "t2i_template": {
                        "description": "本地文转图模板",
                        "type": "bool",
                        "hint": "管理本地 Playwright 渲染使用的 HTML 模板。",
                        "_special": "t2i_template",
                    },
                    "t2i.use_file_service": {
                        "description": "通过文件服务公开本地文转图结果",
                        "type": "bool",
                        "hint": "启用后，文转图结果会优先注册为 AstrBot 文件 token URL。需要正确配置 callback_api_base。",
                    },
                    "t2i.active_template": {
                        "description": "当前应用的文转图渲染模板",
                        "type": "string",
                        "hint": "此处的值由本地文转图模板管理页面进行维护。",
                        "invisible": True,
                    },
                    "t2i.forward_card": {
                        "description": "合并转发渲染为图片卡片",
                        "type": "bool",
                        "hint": "会话桥接投递合并转发时，如果目标平台不支持原生合并转发，则把已展开的转发渲染成一张图片卡片；渲染失败时回退为文字转录。",
                    },
                    "log.level": {
                        "description": "控制台日志级别",
                        "type": "string",
                        "hint": "控制台输出日志的级别。",
                        "options": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
                    },
                    "dashboard.ssl.enable": {
                        "description": "启用 WebUI HTTPS",
                        "type": "bool",
                        "hint": "启用后，WebUI 将直接使用 HTTPS 提供服务。",
                    },
                    "dashboard.trust_proxy_headers": {
                        "description": "信任代理请求头获取客户端 IP",
                        "type": "bool",
                        "hint": "关闭时忽略 X-Forwarded-For/X-Real-IP，仅使用连接地址。",
                    },
                    "dashboard.max_content_length_mb": {
                        "description": "Dashboard 请求体大小上限 (MB)",
                        "type": "int",
                        "hint": "Dashboard API 默认请求体大小上限，单位为 MB，默认 512。超过上限时返回 413 并提示换算后的 MB 上限。修改后需要重启 AstrBot。",
                    },
                    "dashboard.chatui_multi_model.enable": {
                        "description": "启用 ChatUI 多模型并行对话",
                        "type": "bool",
                        "hint": "开启后，ChatUI 可为一个提示词同时选择多个模型，并排查看各自回答。默认关闭。",
                    },
                    "dashboard.chatui_multi_model.max_models": {
                        "description": "多模型并行数量上限",
                        "type": "int",
                        "hint": "一次提示词最多并行运行的模型数量，范围 2-8。",
                        "condition": {"dashboard.chatui_multi_model.enable": True},
                    },
                    "dashboard.oidc.enable": {
                        "description": "启用 OIDC 单点登录",
                        "type": "bool",
                        "hint": "开启后，登录页显示 SSO 按钮，可通过外部身份提供方登录。本地密码与 TOTP 不受影响。",
                    },
                    "dashboard.oidc.issuer": {
                        "description": "OIDC Issuer",
                        "type": "string",
                        "hint": "提供方的 issuer 地址，例如 https://idp.example.com。AstrBot 会读取其 /.well-known/openid-configuration。",
                        "condition": {"dashboard.oidc.enable": True},
                    },
                    "dashboard.oidc.client_id": {
                        "description": "OIDC Client ID",
                        "type": "string",
                        "hint": "在身份提供方注册的客户端 ID。",
                        "condition": {"dashboard.oidc.enable": True},
                    },
                    "dashboard.oidc.client_secret": {
                        "description": "OIDC Client Secret",
                        "type": "string",
                        "hint": "客户端密钥，仅用于服务器端换取 token，不会下发到浏览器。",
                        "condition": {"dashboard.oidc.enable": True},
                    },
                    "dashboard.oidc.redirect_uri": {
                        "description": "OIDC 回调地址",
                        "type": "string",
                        "hint": "固定的服务器回调地址，需与提供方注册一致，例如 https://astrbot.example.com/api/v1/auth/oidc/callback。留空时使用 callback_api_base 拼接。",
                        "condition": {"dashboard.oidc.enable": True},
                    },
                    "dashboard.oidc.auto_create": {
                        "description": "首次登录自动创建账户",
                        "type": "bool",
                        "hint": "开启后，通过身份提供方验证的新用户会自动创建 Dashboard 账户（不授予任何角色）。关闭时仅允许已绑定的身份登录。",
                        "condition": {"dashboard.oidc.enable": True},
                    },
                    "dashboard.auth_rate_limit.enable": {
                        "description": "启用登录验证速率限制",
                        "type": "bool",
                        "hint": "关闭后将不对登录、TOTP 等身份验证接口进行速率限制。",
                    },
                    "dashboard.auth_rate_limit.average_interval": {
                        "description": "验证端点速率限制平均间隔(秒)",
                        "type": "float",
                        "hint": "两次身份验证请求之间的最小平均间隔时间。例如设置为 1.0 表示每秒最多处理 1 个请求。",
                        "condition": {"dashboard.auth_rate_limit.enable": True},
                    },
                    "dashboard.auth_rate_limit.max_burst": {
                        "description": "验证端点速率限制最大突发数",
                        "type": "int",
                        "hint": "允许的瞬时最大突发请求数。例如设置为 3 表示在短时间内最多连续处理 3 个请求。",
                        "condition": {"dashboard.auth_rate_limit.enable": True},
                    },
                    "dashboard.totp.enable": {
                        "description": "启用 WebUI TOTP 双因素认证",
                        "type": "bool",
                        "hint": "启用后，登录 WebUI 需要额外输入验证码。",
                        "_special": "dashboard_totp_manager",
                    },
                    "dashboard.ssl.cert_file": {
                        "description": "SSL 证书文件路径",
                        "type": "string",
                        "hint": "证书文件路径（PEM）。支持绝对路径和相对路径（相对于当前工作目录）。",
                        "condition": {"dashboard.ssl.enable": True},
                    },
                    "dashboard.ssl.key_file": {
                        "description": "SSL 私钥文件路径",
                        "type": "string",
                        "hint": "私钥文件路径（PEM）。支持绝对路径和相对路径（相对于当前工作目录）。",
                        "condition": {"dashboard.ssl.enable": True},
                    },
                    "dashboard.ssl.ca_certs": {
                        "description": "SSL CA 证书文件路径",
                        "type": "string",
                        "hint": "可选。用于指定 CA 证书文件路径。",
                        "condition": {"dashboard.ssl.enable": True},
                    },
                    "log.file_enable": {
                        "description": "启用文件日志",
                        "type": "bool",
                        "hint": "开启后会将日志写入指定文件。",
                    },
                    "log.file_path": {
                        "description": "日志文件路径",
                        "type": "string",
                        "hint": "相对路径以 data 目录为基准，例如 logs/astrbot.log；支持绝对路径。",
                    },
                    "log.file_max_mb": {
                        "description": "日志文件大小上限 (MB)",
                        "type": "int",
                        "hint": "超过大小后自动轮转，默认 20MB。",
                    },
                    "temp_dir_max_size": {
                        "description": "临时目录大小上限 (MB)",
                        "type": "int",
                        "hint": "用于限制 data/temp 目录总大小，单位为 MB。系统每 10 分钟检查一次，超限时按文件修改时间从旧到新删除，释放约 30% 当前体积。",
                    },
                    "trace.enable": {
                        "description": "启用追踪记录",
                        "type": "bool",
                        "hint": "追踪用户的每次指令和 AI 调用。",
                    },
                    "trace.db_path": {
                        "description": "追踪数据库路径",
                        "type": "string",
                        "hint": "相对路径以 data 目录为基准，例如 logs/traces.db；支持绝对路径。",
                    },
                    "trace.db_max_mb": {
                        "description": "追踪数据库容量预算 (MB)",
                        "type": "int",
                        "hint": "默认 80 MB，最小 32 MB，低于最小值时按 32 MB 生效。超出后自动清除旧数据。",
                    },
                    "trace.retention_days": {
                        "description": "追踪保留天数",
                        "type": "int",
                        "hint": "默认 7 天，期限或容量先达到者触发清理。",
                    },
                    "observability.enable": {
                        "description": "启用运行指标与追踪",
                        "type": "bool",
                        "hint": "开启后可选择暴露 Prometheus 指标或 OpenTelemetry 追踪。默认关闭，不影响默认安装。",
                    },
                    "observability.metrics_enable": {
                        "description": "暴露 Prometheus 指标端点",
                        "type": "bool",
                        "hint": "开启后，WebUI 端口的 GET /metrics 返回 Prometheus 文本格式指标。请仅在可信网络中暴露该端点。",
                        "condition": {"observability.enable": True},
                    },
                    "observability.tracing_enable": {
                        "description": "启用 OpenTelemetry 追踪",
                        "type": "bool",
                        "hint": "通过 OpenTelemetry API 生成消息流水线与 Agent 运行的 span。需要自行安装并配置 OpenTelemetry SDK，或使用 opentelemetry-instrument 启动，才会导出追踪数据。",
                        "condition": {"observability.enable": True},
                    },
                    "observability.service_name": {
                        "description": "OpenTelemetry 服务名",
                        "type": "string",
                        "hint": "追踪 span 中使用的服务名，默认为 astrbot。",
                        "condition": {
                            "observability.enable": True,
                            "observability.tracing_enable": True,
                        },
                    },
                    "pip_install_arg": {
                        "description": "pip 安装额外参数",
                        "type": "string",
                        "hint": "安装插件依赖时，会使用 Python 的 pip 工具。这里可以填写额外的参数，如 `--break-system-package` 等。PyPI 镜像的 TLS 证书默认会校验；若使用自签名/私有 CA 镜像，请通过 `--cert <CA 路径>` 指定信任的证书（推荐），或显式添加 `--trusted-host <主机名>`。",
                    },
                    "pypi_index_url": {
                        "description": "PyPI 软件仓库地址",
                        "type": "string",
                        "hint": "安装 Python 依赖时请求的 PyPI 软件仓库地址。默认为 https://mirrors.aliyun.com/pypi/simple/",
                    },
                    "callback_api_base": {
                        "description": "对外可达的回调接口地址",
                        "type": "string",
                        "hint": "外部服务可能会通过 AstrBot 生成的回调链接（如文件下载链接）访问 AstrBot 后端。由于 AstrBot 无法自动判断部署环境中对外可达的主机地址（host），因此需要通过此配置项显式指定 “外部服务如何访问 AstrBot” 的地址。如 http://localhost:6185，https://example.com 等。",
                    },
                    "timezone": {
                        "description": "时区",
                        "type": "string",
                        "hint": "时区设置。请填写 IANA 时区名称, 如 Asia/Shanghai, 为空时使用系统默认时区。所有时区请查看: https://data.iana.org/time-zones/tzdb-2021a/zone1970.tab",
                    },
                    "http_proxy": {
                        "description": "代理",
                        "type": "string",
                        "hint": "启用后，会以添加环境变量的方式设置代理。支持 http://、https://、socks5:// 格式，例如：http://127.0.0.1:7890 或 socks5://127.0.0.1:7891",
                    },
                    "no_proxy": {
                        "description": "直连地址列表",
                        "type": "list",
                        "items": {"type": "string"},
                    },
                },
            },
        },
    },
}
