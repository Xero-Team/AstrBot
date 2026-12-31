# AstrBot 配置参考

AstrBot 的配置会随 Provider、平台适配器和 Agent 能力持续演进。本页记录当前稳定的配置分组、默认行为和运维边界，不维护一份手抄的“完整默认配置”。

当前代码的权威来源是：

- 默认值：`astrbot/core/config/default.py` 中的 `DEFAULT_CONFIG`；
- WebUI 字段元数据：同文件中的 `CONFIG_METADATA_3` 和 `CONFIG_METADATA_3_SYSTEM`；
- 加载、完整性检查和密码迁移：`astrbot/core/config/astrbot_config.py`。

## 配置文件位置与加载行为

默认配置文件是运行根目录下的 `data/cmd_config.json`。设置 `ASTRBOT_ROOT` 后，路径变为 `$ASTRBOT_ROOT/data/cmd_config.json`。

WebUI 创建的其他配置档位于 `data/config/abconf_<uuid>.json`。消息会话与配置档的绑定由配置管理器维护；不要通过重命名文件来移动绑定关系。

配置文件由 Python 标准 JSON 解析器读取，因此必须是**严格 JSON**：

- 布尔值使用 `true` / `false`；
- 不允许注释；
- 不允许尾随逗号；
- 字符串和键必须使用双引号。

启动时，AstrBot 会递归补上缺失的当前默认键、调整顺序，并删除不在当前默认结构中的未知键。手动添加未被当前代码支持的字段并不能扩展配置。

> [!TIP]
> 优先使用 WebUI：配置档相关设置位于 **配置文件**，Provider 和模型位于 **提供商**，平台实例位于 **机器人**，进程级设置按类别位于 **设置**。直接编辑 JSON 后应重启 AstrBot，并先保留一份副本。

## 顶层结构

| 键                                                | 用途                                                                                                                                                               |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `platform_settings`                               | 所有消息平台共用的收发、限流和分段回复行为。                                                                                                                       |
| `provider_sources`                                | API 端点和凭据等 Provider 来源。由“提供商”页面维护。                                                                                                               |
| `provider`                                        | 具体聊天、STT、TTS、Embedding、Rerank 等模型实例。                                                                                                                 |
| `agent_runner`                                    | 当前配置档的 Agent 执行器类型及其内联配置。                                                                                                                        |
| `provider_settings`                               | 当前配置档的 AI 开关、检索、流式输出、Computer Use 等共用行为。                                                                                                    |
| `subagent_orchestrator`                           | 子代理 handoff 编排。                                                                                                                                              |
| `provider_stt_settings` / `provider_tts_settings` | 语音转文本和文本转语音默认模型及开关。                                                                                                                             |
| `provider_ltm_settings`                           | [群聊上下文感知](../use/group-chat-context)（内存群聊上下文、图片转述、持久化群消息历史）。JSON 键仍为历史名称；不是 Alkaid 长期记忆开关。群聊随机主动回复已移除。 |
| `content_safety`                                  | 内置关键词和可选外部内容安全检查。                                                                                                                                 |
| `dashboard`                                       | WebUI 监听、认证、限流和 TLS；账户身份及 TOTP 权威状态由 Dashboard 数据库保存。                                                                                    |
| `platform` / `platform_specific`                  | 平台实例，以及 Lark、Telegram、Discord 等平台特异行为。                                                                                                            |
| `command_prefixes`                                | 指令头前缀，默认 ["/"]。                                                                                                                                           |
| `llm_access`                                      | 当前配置档的私聊和群聊 LLM 访问策略；默认 `private=prefix`、`group=prefix`、`prefixes=["/"]`。                                                                     |
| `admission`                                       | 未列入会话和发送者策略；默认 `unlisted_sessions=allow`、`unlisted_senders=allow`。                                                                                 |
| `permission_rules`                                | 按发送人收紧工具/MCP、滑动窗口限流与定时任务配额的规则列表；默认 `[]`，规则只收紧不授权。规则语法见[授权管理](../use/authorization#按发送人权限规则)。             |
| `inbound_coalesce`                                | 可选的连续私聊 LLM 消息有界合并，默认关闭。                                                                                                                        |
| 其他顶层键                                        | 管理员、T2I、代理、日志、时区、插件、知识库、Trace 和指标等。                                                                                                      |

`provider_sources`、`provider` 和 `platform` 中的对象结构由各类型注册的当前模板决定。不要从旧文档复制对象；在 WebUI 创建后再检查保存结果。模型通过 `provider_source_id` 引用来源，重命名或删除来源时应让 WebUI 同步引用。聊天类连接源支持高级选项 `streaming_request`（布尔值，默认 `true`），用于控制 AstrBot 向上游模型发起请求时是否使用流式接口，与回复给平台的 `provider_settings.streaming_response` 相互独立；对于不支持流式或 SSE 工具调用异常的中转，可将该项设为 `false` 回退到非流式请求。启用了 `gm_resp_image_modal` 的 Gemini 连接源会自动使用非流式上游请求。

未知键（包括旧的 `config_version`）会在加载时删除。没有 `schema_revision` 的配置在首次加载时执行 `astrbot/core/config/migrations/` 中的步骤：旧的扁平键（`log_level`、`t2i_word_threshold`、`kb_names` 等）搬进 `log` / `trace` / `t2i` / `knowledge_base` 分组并保留用户值，随后文档记录 `schema_revision`。未知键仍会被丢弃。步骤读不了的破坏性变更仍需删除 `data/cmd_config.json`（以及 `data/config/abconf_*.json`）后重新配置。见[持久化升级与迁移](./persistence-upgrades)。

## 入站路由

用户向步骤见 [群聊何时会理我](../use/group-wake)。`command_prefixes` 和 `llm_access` 都读取事件实际选中的配置档。`command_prefixes` 只负责指令头，不会与 LLM 前缀自动拼接。`llm_access.prefixes` 的每一项都是用户实际输入的完整字符串，按词边界和最长匹配处理。非空 LLM 前缀会在同一配置档占用其第一个指令根；如果与已启用指令冲突，Dashboard 会拒绝保存。

| 键                                   | 可选值                    | 说明                                                                                             |
| ------------------------------------ | ------------------------- | ------------------------------------------------------------------------------------------------ |
| `llm_access.private`                 | `open` / `prefix` / `off` | 默认 `prefix`。私聊始终允许、必须带 LLM 前缀，或不打开新的 LLM 回合；已有续片仍可继续。          |
| `llm_access.group`                   | `open` / `prefix` / `off` | 群聊 LLM 的基础门禁。提及不是门禁；旧值 `mention` / `prefix_or_mention` 运行时按 `prefix` 处理。 |
| `llm_access.reply_to_bot`            | `true` / `false`          | 将“回复机器人”作为群聊 LLM 访问的额外 OR 条件。                                                  |
| `inbound_coalesce.enable`            | `true` / `false`          | 启用有界回合窗口，默认关闭；当前实现只合并私聊消息。                                             |
| `inbound_coalesce.wait_seconds`      | 数字                      | 缓冲回合的静默等待时间。                                                                         |
| `inbound_coalesce.max_total_seconds` | 数字                      | 缓冲回合的最长生命周期，不因新片段而延长。                                                       |
| `inbound_coalesce.max_typing_wait`   | 数字                      | 输入停止通知丢失时，自动恢复暂停回合的保护时间。                                                 |

路由顺序是先匹配指令，再判断 LLM 访问。命中指令时只执行指令；裸指令组输出帮助；未知子指令输出 Orbit 诊断且不会回落到 LLM。否则事件通过 LLM 门禁或被丢弃。通知和请求属于透传事件。启用合并后，私聊窗口中的后续片段不再要求重复 LLM 前缀；收到指令会丢弃缓冲回合。NapCat 的 `input_status` 只暂停或恢复回合窗口，不会进入消息 Pipeline。

没有 `session_enabled` / `llm_enabled` / `tts_enabled` 覆盖时，IM 群聊和私聊默认关闭，Dashboard WebChat 默认开启。会话关闭后只透传 `/bot status` 和 `/bot enable`；要开 LLM 需先打开会话。

未列入会话由顶层 `admission.unlisted_sessions` 控制，默认 `allow`。`deny` 只放行规范会话键上已有覆盖的群或私聊。未列入发送者由 `admission.unlisted_senders` 控制，同样默认 `allow`。`deny` 只放行已有 `blocked` 或 `llm_enabled` 覆盖的 IM 主体。用 `/user block`、`/user unblock`、`/user llm on|off`，或 Dashboard [自定义规则](../use/custom-rules) 的发送者目标写入这些覆盖。WebChat、OneBot `notice` / `request` 以及当前实例上拥有 `provider.manage` 的发送者会跳过。旧的 `id_whitelist`、`enable_id_white_list` 和 `wl_ignore_admin_*` 已删除，升级时不做转换。

## `platform_settings`

常用字段如下：

| 键                                        | 默认值                      | 说明                                                                                                        |
| ----------------------------------------- | --------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `unique_session`                          | `false`                     | 是否为群内成员拆分独立会话。                                                                                |
| `group_sender_concurrency`                | `false`                     | 实验性。同群不同发送者可并行生成，发送仍按群整轮排队。与 `unique_session` 互斥；会关闭同群流式。            |
| `rate_limit`                              | `60` 秒 / `30` 条 / `stall` | 超限时等待（`stall`）或丢弃（`discard`）。                                                                  |
| `reply_prefix`                            | `""`                        | 所有回复的前缀。                                                                                            |
| `reply_with_mention` / `reply_with_quote` | `false`                     | @ 用户或引用原消息，实际能力取决于适配器。                                                                  |
| `forward_threshold`                       | `1500`                      | OneBot `aiocqhttp` 适配器的长回复转发阈值；其他平台是否支持取决于适配器。                                   |
| `segmented_reply`                         | 见默认配置                  | 非流式结果的分段、间隔、清理规则。                                                                          |
| `path_mapping`                            | `[]`                        | 将平台事件中的容器路径映射到 AstrBot 可访问路径，格式为 `原路径:目标路径`。该功能仍在收发 pipeline 中使用。 |
| `ignore_bot_self_message`                 | `false`                     | 忽略机器人自身消息。`ignore_at_all` 仍会写入磁盘，但不参与内置 LLM 门禁。                                   |

启用 `unique_session` 时，该开关还会改写群消息的会话标识，但**仅对支持隔离的渠道生效**（不支持隔离的渠道不改写）：`session_id` 变为平台相关的复合 ID（例如 QQ 系列 `aiocqhttp`、`napcat`、`qq_official`、`qq_official_webhook` 以及 Slack、钉钉与 Matrix 使用 `发送者ID_群ID`，飞书使用 `发送者ID%群ID`，Misskey 使用 `会话ID_发送者ID`），`unified_msg_origin` 也随之变化。插件如需以群为单位存储或查询数据，应使用 `event.get_group_id()` 获取原始群号，详见[处理消息事件](./star/guides/listen-message-event)。

`path_mapping` 示例：

```json
{
  "platform_settings": {
    "path_mapping": [
      "/app/.config/QQ:/var/lib/docker/volumes/napcat_data/_data"
    ]
  }
}
```

这是局部示意，不应覆盖完整文件。Windows 驱动器号本身含冒号，建议通过 WebUI 配置并在实际平台消息上验证。

## `agent_runner`

配置档的 AI 执行入口。形状为 `{ "runner_type": "local"|"dify"|"coze"|"dashscope"|"deerflow", "config": {...} }`。聊天模型、Prompt、压缩和步数上限都写在这里，不要再放到 `provider_settings`。

### 模型选择与重试

- `agent_runner.config.model.provider_id`：本地 Agent 的默认聊天模型 ID。
- `agent_runner.config.model.fallback_provider_ids`：主模型失败时按顺序尝试的聊天模型 ID。
- `agent_runner.config.model.request_max_retries`：单个模型请求最大重试次数，默认 `5`；fallback 与单模型重试是不同层次。

### Prompt

- 本地与第三方 Runner：`agent_runner.config.prompt_id`。
- 健康模式：`agent_runner.config.safety_mode`。

选择优先级和权限语义见 [Prompt 提示词设定](../use/prompt)。

### 上下文压缩

这些字段位于 `agent_runner.config.compression`：

| 键                    | 默认值              | 说明                                                    |
| --------------------- | ------------------- | ------------------------------------------------------- |
| `keep_recent_ratio`   | `0.15`              | 原样保留最近上下文的 token 比例，范围限制为 `0`–`0.3`。 |
| `provider_id`         | `""`                | 留空时使用当前会话聊天模型。                            |
| `instruction`         | 内置五点指令        | 摘要提示词。                                            |
| `fallback_max_tokens` | 运行时默认 `128000` | 模型未配置窗口且内置元数据无法识别时的兜底值。          |

配置 schema revision 9 会从已保存的 `agent_runner.config.compression` 对象中移除
已废弃的 `max_turns`、`trim_turns` 和 `overflow_strategy`，其余压缩设置保持不变。
配置 schema revision 10 会从已保存的 Provider 条目中移除已废弃的 Gemini 2.x
`gm_thinking_config.budget`，同时保留 `gm_thinking_config.level`。
配置 schema revision 11 会把缺失或非法的 `dashboard.max_content_length_mb`
重置为默认值 `512` MB。
配置 schema revision 12 会为已保存的 OpenAI 兼容 Provider 条目补充
`enable_prompt_cache_key`：官方 OpenAI 来源默认 `true`，其他兼容来源默认 `false`。
配置 schema revision 13 会为已保存的 `provider_settings.tool_history_policy` 补充
`compress_old_turns`（默认 `false`）、`keep_recent_turns`（默认 `3`）与
`compress_batch_size`（默认 `5`），与运行时缺省值一致。
配置 schema revision 14 会为已保存的本地 Runner `agent_runner.config.upkeep.night_compact`
补充 `enable`（默认 `false`）、`hour`（默认 `3`）与 `threshold_ratio`（默认 `0.8`）。
配置 schema revision 15 会为已保存的本地 Runner `agent_runner.config.misc`
补充 `tool_search_threshold`（默认 `25`）、`tool_search_max_results`（默认 `5`）与
`tool_search_auto_load_builtin`（默认 `true`）。
配置 schema revision 16 会为已保存配置补上空的 `permission_rules` 列表，已有规则保持不变。

完整行为见 [自动上下文压缩](../use/context-compress)。

### 步数、工具与代理

- `agent_runner.runner_type`：`local` 使用内置 Agent；也可选择 Dify、Coze、DashScope 或 DeerFlow。第三方 Runner 的密钥和应用 ID 写在 `agent_runner.config` 中。
- `agent_runner.config.misc.max_steps`：本地 Agent 单次运行最大 step，默认 `128`，也适用于当前子代理执行。
- `agent_runner.config.max_steps`：第三方 Runner 的 step 上限，默认 `128`。
- `agent_runner.config.misc.tool_call_timeout`：单次工具调用超时秒数，默认 `120`。本地工具超时后不会终止，而是作为该会话的工具任务继续运行；模型收到提醒而不是结果，并用 `astrbot_tool_task` 等待结果、查看状态或取消。无人等待就完成的任务会通过后台任务唤醒路径把结果发回会话。
- `agent_runner.config.misc.tool_schema_mode`：`full` 发送完整工具 schema；`skills_like` 使用较轻的两阶段 schema，只藏参数，不改变工具目录。
- `agent_runner.config.misc.tool_search_threshold`：延迟工具发现阈值，默认 `25`。仅在 `full` 模式下，单次请求组装出的活跃工具数超过该值时，模型只会直接收到核心工具与 `tool_search` 发现工具，其余工具由模型按需搜索后解锁；设为 `0` 可禁用延迟发现。Handoff 工具始终常驻，MCP 与插件/会话工具默认延迟。
- `agent_runner.config.misc.tool_search_max_results`：单次 `tool_search` 搜索最多返回并解锁的延迟工具数量，默认 `5`。
- `agent_runner.config.misc.tool_search_auto_load_builtin`：延迟发现启用时，内置工具是否仍始终常驻，默认 `true`；关闭后内置工具也需要经 `tool_search` 发现。发现状态在单次运行内保存在消息历史之外，上下文压缩不会丢失已解锁的工具；执行前仍走统一授权判定，发现本身不会扩大请求工具目录。
- `agent_runner.config.misc.sanitize_context_by_modalities`：按当前模型能力清理历史中的不支持模态和工具结构，会改变模型实际看到的上下文。
- `agent_runner.config.misc.follow_up_mode`：选择生成中收到消息的处理方式。`steer`（默认）会把新消息并入当前轮；`queue` 会等当前轮结束后再作为新的一轮处理。排队模式每个会话最多允许 32 个等待轮次，超出后的消息会被跳过并记录 debug 日志。
- `agent_runner.config.proxy_mode` / `proxy_url`：第三方 Runner 的出站代理；`inherit` 跟随全局代理，`direct` 明确直连，`custom` 仅使用 `proxy_url`。
- `agent_runner.config.upkeep.night_compact.enable` / `hour` / `threshold_ratio`：夜间闲置会话压缩，默认关闭，时刻默认 `3` 点，上下文阈值默认 `0.8`，详见 [自动上下文压缩](../use/context-compress)。

## `provider_settings`

### Provider 选择与重试

- `enable`：是否启用 AI Provider 处理，默认 `true`。
- `provider_pool`：本配置档可用 Provider 范围，`["*"]` 表示全部。
- `default_image_caption_provider_id` 和 `image_caption_prompt`：主 Agent 当前请求和引用图片的转述，不受群聊历史限流影响。
- `provider_ltm_settings.image_caption_*`：只作用于[群聊上下文感知](../use/group-chat-context)的历史图片转述。`image_caption_prompt` 默认为空并回退到 `provider_settings.image_caption_prompt`，清空后恢复回退。`image_caption_scope` 为 `all` / `allowlist` / `denylist`；`image_caption_groups` 只接受完整 UMO；`image_caption_min_interval` 和 `image_caption_max_concurrency` 限制间隔与全局并发。`image_caption_cache_ttl` 默认 `0`（关闭），缓存按 UMO+内容隔离。`image_caption_lazy` 默认关闭。
- 群聊 JSON 卡片会进入群聊上下文，并在普通 LLM 请求缺少文本 prompt 时作为 `[Shared Card]` 卡片摘要。

API Key 属于敏感配置。不要把真实 `cmd_config.json`、截图、日志或备份提交到 Git；日志和 Trace 也可能包含 Provider ID、请求错误或工具输出。

### Prompt、提示词与会话

- `prompt_pool`：本配置档可选 Prompt，`["*"]` 表示全部。
- `prompt_prefix`：用户提示词模板。占位符语法是无逻辑的 `{{name}}`，不是 Jinja2。允许的键只有 `prompt`。模板含 `{{prompt}}` 时替换为用户输入；不含该占位符时，把前缀拼在用户输入前面。Prompt `system_prompt` 和 workspace `EXTRA_PROMPT.md` 不是模板。
- 内置 LLM 模板使用同一套 `{{name}}` 语法。cron 唤醒允许 `cron_job`；后台任务唤醒允许 `background_task_result`；tool-loop 通知允许 `tool_names`、`tool_name`、`streak`、`overflow_path`、`read_tool_hint`。未知 `{{name}}` 保持字面量，替换值不会再次扫描。
- `identifier`、`group_name_display`：在本轮最后一条 user 消息后附加用户 ID 或群名的 `<system_reminder>`，并写入会话历史。
- `datetime_system_prompt`：开启后在本轮最后一条 user 消息后附加临时当前时间 `<system_reminder>`，不写入会话历史，也不写入 system prompt。

默认 Prompt ID 在 `agent_runner` 中配置。选择优先级见 [Prompt 提示词设定](../use/prompt)。

### 工具展示

- `show_tool_use_status` / `show_tool_call_result`：向用户显示工具状态及结果摘要。
- `buffer_intermediate_messages`：非流式多 step 运行时合并中间文本。
- `proactive_capability.add_cron_tools`：向本地 Agent 提供主动任务/Cron 工具。

### 流式输出

- `streaming_response`：启用流式回复输出，默认 `false`。该选项仅控制 AstrBot 向平台交付回复的方式，与上游请求的 `provider_sources.streaming_request` 相互独立。
- `unsupported_streaming_strategy`：平台不支持原生流式回复时，使用 `realtime_segmenting` 实时分段，或 `turn_off` 关闭该次流式回复。
- 会话级 `/flow enable|disable|unset|status` 可覆盖全局值。有效优先级为 `event.extra["enable_streaming"]` > 会话覆盖 > `provider_settings.streaming_response`。请求开始时固定有效值，运行中的 Agent 不会因中途执行 `/flow` 改变模式。

旧字段 `provider_settings.streaming_segmented` 已删除，不要重新加入。

### Computer Use 与本地隔离

- `computer_use_runtime`：`none` 或 `local`，默认 `none`。旧值 `sandbox` 和未知运行环境一律按 `none` 处理；已移除的 `provider_settings.sandbox` 配置块会被清理。
- `computer_use_require_admin` 已不再作为运行时授权开关。电脑能力按 `tool.local_exec`、`tool.python_exec`、`tool.file_read`、`tool.file_write` 等动作统一授权。`tool.computer_use` 保留给第三方 computer-use 工具，当前没有内置工具声明它。WebChat 高风险实例工具仍要 step-up；IM 上绑了该配置 `instance_operator` 则免 step-up。
  本地模式直接操作 AstrBot 主机，应仅在可信环境使用。本地进程隔离在 Linux 上依赖 bubblewrap、在 macOS 上依赖 Seatbelt；隔离不可用时受限执行会失败关闭。仍需限制管理员、Prompt 工具和外部网络。
- `computer_use_local_permissions.<role>` 保存嵌套键 `allow_execution`、`filesystem_scope`、`network`、`filesystem` 和 `unix_sockets`。网络对象使用 `mode`（`off`、`allowlist`、`unrestricted`）、`allowed_domains`、`denied_domains`、`allow_private_network` 和 `allow_loopback`。文件系统对象使用 `deny_read` 与 `deny_write`；套接字对象使用 `mode`（`deny`、`allow_all`）和仅 macOS 的字面 `allowed_paths`。
- 配置 schema revision 6 替换扁平 `allow_network` 键，运行时代码不再读取旧键。旧值 `true` 会变为 `unrestricted` 并开启两个地址标志；`false` 或缺失变为 `off`。执行与范围值保持不变。新的受限策略两个地址标志默认关闭。
- 原生执行恰好是 `filesystem_scope=host`、网络 `unrestricted`、两个地址标志均开启、没有文件系统拒绝规则、套接字 `allow_all`。其他组合都需要沙箱后端；后端缺失或内核/架构不受支持时失败关闭。
- 网络允许列表项为精确 IDNA 名称、`*.example.com` 子域规则、规范化 IP 字面量或 `*`，可附加 `:port`。拒绝规则优先。即使开启私有网络或环回访问，元数据、链路本地、组播、未指定、保留、广播和宿主接口地址仍被阻止。
- Linux 在所有授权之后应用文件系统拒绝掩码；通配仅在启动时按固定掩码与遍历上限展开一次。macOS 使用同一套有界展开，在所有授权之后追加字面 Seatbelt 拒绝规则。目标缺失或超限会使启动失败。预先存在的硬链接别名属于已记录限制，而非 inode 级隔离。
- 沙箱联网使用按调用认证的代理。令牌随机生成，仅通过继承环境变量传递，绝不进入启动 argv 或内联 Python 源码。直接 IP/DNS 出站被阻止；DNS 由宿主机解析一次并固定数值地址。支持明文 HTTP 绝对形式和 HTTPS `CONNECT`；不做 TLS 终止。
- 文件工具与本地 grep 在工作区和宿主范围都应用解析后的拒绝策略。缺少沙箱后端、`rg` 或套接字过滤器时会阻止操作，而不是直接执行。

### 搜索与图片

`web_search`、`websearch_route`（有序来源列表）、`websearch_oversample` 及各 Provider Key 控制内置网页搜索；`websearch_searxng_url` 指向自托管 SearXNG；`web_search_link` 控制是否附加链接。密钥应在 WebUI 中填写。

`image_compress_enabled` 和 `image_compress_options.max_size/quality` 控制请求准备卡口 `prepare_provider_request` 中的图片处理，主智能体聊天路径、SDK `llm_generate` 与 `tool_loop_agent` 共用该卡口。送给模型的图片在此处转为 JPEG，最长边只缩小、从不放大；每张 JPEG 在 Base64 编码前严格小于 512 KiB（524,288 字节）。超过 64 MiB 的原图会在解码前跳过。动画 GIF/WebP 会按 dhash 抽帧，最多 8 帧。关闭压缩时仍会转 JPEG，但不按配置的最长边缩放，仍可能为满足 512 KiB 上限而缩小。缓存的工具返回图片在写入上下文时沿用相同的缩放与质量设置：磁盘上的原图保持不变，同样受 64 MiB 输入上限约束，每张预览 JPEG 仍严格小于 512 KiB，且每批工具结果最多附带 2 MiB 解码后图片字节；被省略的图片会在上下文中保留原路径说明。主智能体只把适配器引用物化为本地路径，不在组装附件时预编码 JPEG。`max_quoted_fallback_images` 与 `quoted_message_parser` 限制引用消息和转发消息展开深度，避免无限抓取。对 `quoted_message_parser` 而言，`0` 是有效边界：深度限制会保留根层并停止子层递归，`max_forward_fetch=0` 会禁止递归调用 `get_forward_msg`。负数或无效值会回退为默认值；该设置不会全局禁止引用消息回退路径中的直接 `get_msg` 调用。

## BTW 模型选择

本地 Agent 配置启用 `btw.enabled` 后，`btw.conversation_loop.provider_id` 与 `btw.work_loop.provider_id` 分别选择两个循环的对话模型。已配置的循环模型优先于事件或会话的模型选择；留空则沿用当前选择，包括配置档默认模型。没有显式工作循环标记的消息使用对话循环模型。关闭 BTW 后不应用这两个覆盖项。

所选提供商仍须是已配置的对话模型。不存在或类型不适用的循环提供商将回退到事件或会话的模型选择，并输出警告日志，因此单个失效的设置不会让所有请求失败；它不会静默改用另一个循环的模型。回退只涉及对话模型本身：工作循环的 Computer Use 运行时、只读约束和工具目录仍由各自字段决定，不随模型一起回退。已有模型回退和重试设置继续作用于所选主模型。

### Computer Use 边界

启用 BTW 后，对话循环的 Computer Use 固定为 `none`，并约束其子代理转交与显式传入的工具。宿主机 Shell、Python 和文件系统工具不会进入对话循环工具目录。普通 Skill 手册仍可通过 `read_skill` 阅读。

`btw.work_loop.computer_use_runtime` 支持 `inherit`（默认）、`none` 和 `local`；旧值 `sandbox` 按 `none` 处理。`inherit` 沿用 `provider_settings.computer_use_runtime`。实际运行时同时作用于工作请求及其子代理转交；`none` 也会排除显式声明的电脑工具。关闭 BTW 后沿用现有 Computer Use 配置。这些设置只选择能力，不授予角色，也不绕过授权、WebChat step-up、路径限制或本地隔离检查。

## BTW 循环会话历史与工作交接

启用 BTW 后，工作循环在首次接到任务时创建独立对话。对话循环继续使用会话当前选中的对话，两份记录都可在 Dashboard 查看。平台接受回复后，工作循环将本轮追加到最新记录。提交前清空过的旧内容不会随请求快照写回。

每次工作推理默认从空历史开始。对话循环调用 `submit_work_task` 时需要提供完整的任务提示词。工具立即返回，后台任务执行完后再经结果装饰和发送阶段回复用户。只有同时开启 BTW 和工作循环的对话循环可调用该工具。

对话循环最多接收最近 4 个有最终回答的完整工作回合。交接保留同一轮内的续接消息，跳过工具调用和工具结果，交接内容只供模型使用。若当前选中的正是工作对话，则仅读取一次。关闭 BTW 后，运行只读取所属对话的历史。

## JEV 路由实验（R4）

[#272](https://github.com/Xero-Team/AstrBot/issues/272) 新增默认关闭的实验，仍需在
[#122](https://github.com/Xero-Team/AstrBot/issues/122) 下比较各方案。
先配置 [JEV 分类器](../providers/start.md#jev-system-one-分类器)，然后在
**更多功能 → BTW 双循环** 中开启两个循环并设置：

```json
{
  "btw": {
    "enabled": true,
    "work_loop": { "enabled": true },
    "classifier": {
      "enabled": true,
      "provider_id": "jev_systemone",
      "fallback_provider_id": "",
      "confidence_threshold": 0.85,
      "clarify_on_uncertain": false
    }
  }
}
```

提供商 ID 应与实际配置一致。关闭分类或两个提供商字段都留空时，保留既有的显式提交、
对话模型编写任务后转交的行为。实验仅作用于通过准入与会话 AI 开关检查的本地 Agent
普通文本请求。显式 `/work`、插件提供的请求、附件、引用回复和超过 8,000 字符的消息
保留原有路径。

路由使用 `choice`，选项为 `conversation`、`work`、`clarify`、`unavailable`。
能力来自各循环既有工具目录与冻结的 Skill 快照，遵循 Prompt、插件/MCP/Skill 分配、
运行时与入口权限限制，不维护第二套能力注册表。高置信度的 `work` 还要求存在工作循环
独有的能力；转交复用 WorkLoop 的提交、请求身份、投递和执行授权检查，不授予权限，
也不自行选择或调用编码 CLI。

分类器不存在、失败、超时或低置信度时，使用相同输入调用一次对话兜底模型，要求严格
JSON 判定。兜底 ID 留空时采用对话循环模型及其既有的会话/默认模型回退。分类与兜底
调用各自最多 20 秒，包含重试；兜底不执行工具。兜底模型自报的置信度并非 JEV 的校准
分布统计量，共用数值阈值只是实验设置。

兜底仍不确定或失败时留在对话。`clarify` 也默认留在对话；开启 `clarify_on_uncertain`
后改为直接请求补充任务信息。`unavailable` 提示两个循环都缺少所需能力。凡是留在对话
的判定，本次请求均禁用 `submit_work_task`，包括间接调用。用户仍可发送新的显式
`/work`。工作不会再次分类；重复进入、取消、停止或关闭工作循环不会产生重复转交。

### 第三方数据边界

仅将**当前消息文本、已解析的能力名称及简短摘要**发送给 JEV，必要时也发送给兜底模型。
`state` 不含历史对话、Prompt 系统文本、原始工具 schema、Skill 正文、凭据配置、
本地路径元数据或无关配置。文本在截断前脱敏，移除可识别的凭据、token、URL 与绝对/相对路径。
不要在自由文本中写入秘密：规则无法识别所有任意字符串密钥。路由器不记录原始请求或
远端错误正文；请求内结果只记录判定、模型版本、用量、状态与延迟。

### 复现实验

`tests/fixtures/btw_routing/v1.json` 固定基线
`9bac9db64c7e038652f8af349de5c15a4604a835`、21 条评测用例、成对能力、标签与**提议中的**阈值，
不含调参用例。实现时父 Issue 尚无版本化共享语料；这里提供 R1–R4 可共用的候选语料，
不代表其他方案已在此版本上评测。显式 `/work` 为对照。`contracts.json` 单独保存
脚本化响应，回放只验证路由契约，不代表模型准确率。

```bash
uv run python scripts/evaluate_btw_classifier.py \
  --mode contract --output .tmp/jev-routing-contract.json

# 付费真实评测前设置 TYPESAFE_API_KEY。
uv run python scripts/evaluate_btw_classifier.py \
  --mode live --model jev-1.13.0 --repeats 3 \
  --output .tmp/jev-routing-live.json
```

真实对话兜底还需 `BTW_FALLBACK_API_KEY`，以及指向 OpenAI 兼容服务的
`--fallback-api-base`、`--fallback-model`。可选 `--input-price`/`--output-price`
为 JEV 每百万 token 的美元价格；不含缺失用量、失败调用计费与兜底模型费用。
报告包含模型版本、完整提示词/问题、参数、提交版本、工作区状态、数据集哈希、逐例判定、
错误/遗漏转交、延迟、提供商调用数、token 数与重复运行波动。脚本不执行工具，完成率、
澄清质量与重复副作用结果仍需另行监督式评测；确定性生命周期测试验证执行边界。
回放成功不代表采用 R4，也不代表完成父 Issue 的方案比较。

## BTW 插件工具循环分配

在配置档中启用 BTW 后，可通过 **更多功能 → BTW 双循环 → 插件工具循环分配** 为每个已启用的非系统插件选择对话循环、工作循环或两者。未分配的插件默认仅工作循环可用；选择两者会保存显式覆盖，重新选择工作循环会移除覆盖。关闭 BTW 后保留普通工具可用性。

主 Agent 与其子 Agent handoff 应用相同分配，并继续遵守 Prompt、配置档与授权限制。循环分配不会授予工具执行权限。插件事件处理器和显式命令保留原有执行路径；此设置不会把整个插件转换为后台任务。

## BTW MCP 工具循环分配

启用 BTW 后，可通过 **MCP 服务器循环分配** 为每个已启用服务器选择对话循环、工作循环或两者。服务器的所有工具在主 Agent 和子 Agent handoff 中遵循同一分配。没有覆盖条目的服务器默认仅工作循环可用；选择两者会保存显式覆盖，重新选择工作循环会移除覆盖。关闭 BTW 后保留普通 MCP 工具可用性。

分配按配置档保存，只控制工具可见性，不替代 MCP 读写授权，也不改变现有连接、私网访问和重定向限制。

## BTW Skill 循环可见性

启用 BTW 后，可通过 **Skills 循环分配** 为每个已启用的普通 Skill 选择对话循环、工作循环或两者。普通 Skill 默认在两个循环可见；选择单一循环会保存覆盖，重新选择两者会移除覆盖。工作区 Skill 仅在使用 `local` 运行时的工作循环中可用。关闭 BTW 后保留标准 Skill 选择路径。

循环分配在请求 Skill 快照冻结之前筛选已启用的 Skill，因此提示词、`read_skill` 和 Skill 声明的候选工具使用同一选择结果。Prompt 与插件限制继续生效，包括 Prompt 的空 Skill 列表。循环分配不会授予执行权限：Computer Use 为 `none` 时，`read_skill` 仍可读取允许的 Skill 手册，但 Shell 和 Python 仍不可用。

## 子代理、语音与知识库

- `subagent_orchestrator.main_enable`：启用 handoff。
- `remove_main_duplicate_tools`：只移除主 Agent 与子 Agent 重叠的工具；默认 `false`。
- `router_system_prompt` 和 `agents`：路由提示词与子 Agent 定义。推荐通过专用页面维护，详见 [子代理编排](../use/subagent)。
- `provider_stt_settings`：STT 总开关和默认模型。
- `provider_tts_settings`：TTS 模型、双输出、文件服务和 `0`–`1` 触发概率。
- `knowledge_base.names`、`knowledge_base.fusion_top_k`、`knowledge_base.final_top_k`：默认知识库和检索数量。
- `knowledge_base.dense_weight`（`0`–`1`，默认 `0.9`）：稠密与稀疏检索在融合结果中的权重。
- `knowledge_base.agentic_mode`：将知识库检索作为工具交给模型自主调用。

Alkaid [长期记忆](../use/long-term-memory) 当前没有对应的启停配置；不要把 `provider_ltm_settings` 当作长期记忆开关。群聊近期消息注入见 [群聊上下文感知](../use/group-chat-context)。

## BTW 对话入口

`btw.enabled` 默认为 `false`。开启后，普通且已通过准入的 AI 请求经对话循环进入现有 Agent 执行器，不绕过消息准入、会话 AI 开关或插件请求处理。关闭 BTW 时，流水线直接使用当前 Agent 请求路径，并保留其能力。

创建或更新配置档时，`btw.work_loop.max_concurrent` 和 `btw.work_session.max_age_seconds` 必须是 `1` 至 `2147483647` 的整数。分类阈值 `btw.classifier.confidence_threshold` 必须是 `0` 至 `1` 的数值，含两端。

自动分类器候选将分别评估。开启此入口不会选定自动路由方案。

工作执行器还需要开启 `btw.work_loop.enabled`，默认值为 `false`。同一来源的任务按提交顺序执行，等待前一项时不占用其他来源的并发名额。`btw.work_loop.max_concurrent` 默认允许同时执行 `2` 项任务，等待队列长度不限。`btw.work_session.max_age_seconds` 默认保留终态记录 `3600` 秒，过期后在下一次会话操作时清理。活动任务始终保留。开启追踪后，后台工作使用独立的追踪记录，关联原请求和工作会话，在任务结束或取消后关闭。

后台工作在执行前确认接收，再通过当前回复装饰与发送阶段回送结果，包括回复内容检查；不重复运行入站阶段。WebChat 持续使用原请求标识，确认消息不会结束请求。事件临时文件保留到工作完成、失败或取消后再释放。配置档替换、删除以及运行时关闭会取消并回收其工作任务。

Dashboard 的 `GET /api/v1/btw/work-sessions` 需要登录会话。使用 `config_id` 筛选配置档。该接口使用与 Agent 路径相同的 `btw.enabled` 配置门控：未启用 BTW 的配置档直接返回空会话列表，不读取注册表。`summary=true` 会保留进度和计数，将 `recent_events` 返回为空列表。展开时按 `config_id` 和 `session_id` 读取完整详情。默认返回近期事件，每次委派最多 50 条。开发者 API Key 无法读取此接口。

## BTW 工作循环的只读边界与委派

`btw.work_loop.read_only` 默认为 `true`。开启后工作循环的工具目录只保留读取与搜索能力：`astrbot_file_read_tool`、`astrbot_grep_tool`、网页搜索、记忆与知识库工具照常可用；Shell、Python、文件写入与编辑，以及 `readOnlyHint` 不为真的 MCP 工具都会被移除，`delegate_coding_task` 是唯一的写入途径。判定按语义而非名单：没有声明 `required_actions` 的工具一律视为可写，插件工具也不例外，因为没有东西为它担保。它只收紧能力：文件读取仍要求 `btw.work_loop.computer_use_runtime` 已授予 `local`，角色、路径限制、本地进程隔离、WebChat step-up 与逐项循环分配规则都不变。关闭 `read_only` 恢复原有的写入能力。

`btw.work_loop.coding_agents` 声明可委派的本地 CLI 代理，在 Dashboard 的 **更多功能 → BTW 双循环** 页面配置。每个条目包含 `id`、`type`（`claude_code`、`codex`、`opencode` 或 `custom`）、`command`、`model`、`max_output_chars`、`permission_mode`（Claude Code 权限模式，默认 `acceptEdits`）、`sandbox`（Codex 沙箱，默认 `workspace-write`）、`project_dir`、`extra_args`、`env`、`timeout_seconds` 和 `providers`。`permission_mode` 与 `sandbox` 是交给该 CLI 自己执行的策略，不是操作系统级的隔离：默认值让代理只在任务目录内写入，配置了 `project_dir` 时该目录也会显式加入可写范围；`bypassPermissions` 与 `danger-full-access` 必须显式配置。Claude Code 以 `-p` 非交互方式运行，没有终端可以回答权限询问，而 `acceptEdits` 只自动放行编辑：需要跑 shell 命令（测试、git 等）的任务会一直等到 `timeout_seconds` 超时，这类任务必须显式选择 `bypassPermissions`。OpenCode 没有独立的权限模式或沙箱配置：AstrBot 注入的内联配置会拒绝 `doom_loop`（无头运行无法回答该询问），并通过 `external_directory` 放行配置的 `project_dir`；其余规则沿用操作者自己的 OpenCode 配置。非交互的 `opencode run` 会自动拒绝本应询问的权限请求；只有通过 `extra_args` 显式启用 `--auto`，才会自动批准所有未被显式拒绝的请求。委派会启动本地进程并向文件系统写入，因此 `delegate_coding_task` 按 `tool.local_exec` 与 `tool.file_write` 授权：这项工作循环的 Computer Use 运行时必须是 `local`。`inherit` 在请求构建前等同 `none`，`provider_settings.computer_use_runtime` 默认的 `none` 会同时关闭文件读取和委派；WebChat step-up 等表面提升与逐项循环分配规则照常适用。

`delegate_coding_task` 将任务写入 `<btw.work_loop.workspace_root>/<会话 ID>-<代理 ID>-<运行 ID>/TASK.md`。`workspace_root` 留空时使用数据目录下的 `btw/workspaces`。每次运行创建独立目录。代理输出写入 `output.log`，解析出的事件逐条追加到 `events.jsonl`。`run.json` 汇总状态、有效时限和时限来源，运行中每 32 个事件或满 1 秒后的下一条事件更新，结束时写入最终状态。Trace 记录 `coding_agent_start`、`coding_agent_event`、`coding_agent_end`，`/work status` 可查看代理、最新动作、事件数和工具调用数。

Claude Code、Codex 和 OpenCode 的流式适配器分别将事件转换为统一格式，并保留最后的回答。OpenCode 兼容工具事件的 `callID` 和 `id` 字段。运行结束后，工作循环读取执行状态、退出码、产物路径和代理的最终回答。

执行时限取代理的 `timeout_seconds`（默认 `1800` 秒）与 `agent_runner.config.misc.tool_call_timeout`（默认 `120` 秒）中的较小值。若要允许执行 10 分钟，两项都需至少设为 `600`。达到时限后，系统回收进程并等待日志写完，这一步可能增加返回前的等待时间。代理退出后仍持有输出管道的进程也受时限约束。

产物路径使用 `<任务目录名>/文件` 与 `project/文件` 区分本次任务目录和外部 `project_dir`，即使文件同名也可分别识别。Git 工作树比较运行前后的状态和本次提交。项目包含工作区根目录时，项目清单会跳过当前任务目录和可识别的同级任务目录。普通目录按修改时间筛选，每个普通目录最多检查 20,000 个条目。总共返回至多 50 个产物，达到扫描或结果上限时提示截断。

手写配置可以为 Claude Code、Codex 和 OpenCode 指定 `providers` 和 `active_provider`。若未指定或指定的预设无效，AstrBot 使用首个可用预设。选中含 `base_url` 或 `api_key` 的预设后，AstrBot 为这次委派附加配置层。Claude Code 通过 `--settings` 读取数据目录中的文件，Codex 通过 `--profile` 读取 `$CODEX_HOME/astrbot-btw-<代理标识>-<预设后缀>.config.toml`，OpenCode 从 `OPENCODE_CONFIG_CONTENT` 读取内联配置。如果代理环境变量中的 `CODEX_HOME` 是相对路径，起点为任务目录。文件名会区分中文、大小写转换及被截断的 ID。预设后缀根据生效的非密钥配置生成，同名代理在不同配置档使用不同预设时不会互相覆盖。重复运行或仅更换密钥会复用原有配置层。代理预设的密钥通过子进程环境传递，不写入生成的配置层。代理模型留空时优先使用当前预设的模型，其次沿用 CLI 默认值。自定义命令使用条目中的 `env` 设置。

手动切换使用独立的 `btw.cli_providers` 列表，具体行为见下方的全局配置说明。

`btw.work_loop.report_via_conversation` 默认开启。最终回答末尾附上一次执行状态和产物列表，流式输出在正文结束后追加。工具调用前的说明不会提前宣布完成。关闭后由工作循环直接回复。若平台只接收部分消息或未确认送达，原本成功的任务会标记为 `unconfirmed`，发送失败时标记为 `failed`。

## BTW 编码 CLI 的全局配置切换

`btw.cli_providers` 是 **更多功能 → CLI 全局配置**（`/cli-config`）编辑的 provider 列表。它是普通配置：条目随配置档保存，`api_key` 也存在配置档里，与其他 provider 凭据一样。每个条目包含 `id`、`name`、可选的 `cli`（`claude_code` 或 `codex`；留空表示两个 CLI 都可用，界面上新增的条目总会带上所在分区）、`base_url`、`model`、`note` 和 `api_key`；`id` 在整份列表内唯一。

点击「启用」并确认后，页面会先将本页所有未保存的 provider 变更保存到运行中的配置档，再按所选条目的 `id` 切换 CLI。保存失败或取消验证时不会切换；如果保存需要 TOTP 验证码，完成验证并保存成功后，再点一次「启用」。CLI 文件写入仍需单独的 step-up 验证。

没有可用预设，或生效的预设没有端点也没有密钥时，AstrBot 不附加独立的 provider 配置层。CLI 会按自身规则读取环境变量、登录状态和本机配置。因此手动切换全局配置可能影响这些委派。即使附加了配置层，未指定的选项仍由 CLI 决定。

首次切换前已有配置文件时，AstrBot 保存一份 `.astrbot-backup`，收回时恢复原件，覆盖首次切换后的手工编辑。如果要保留这些编辑，请先另存一份。若文件原本不存在，系统用 `.astrbot-created` 记录这一点，后续切换不会把上次生成的配置当作原件。收回时移除托管内容并保留其他新增设置。写入通过临时文件和原子替换完成，含凭据的文件权限为 `0o600`。响应只说明是否已保存密钥。

Claude Code 的设置写入 `~/.claude/settings.json` 的 `env`，使用 `ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`、`ANTHROPIC_AUTH_TOKEN`。Codex 的设置写入 `~/.codex/config.toml` 的标记区块，密钥写入 `~/.codex/auth.json`。切换前会检查 JSON 对象及 TOML 输入和生成结果。无法解析、重复定义或区块未闭合时停止写入。查看状态需要 `platform.read`，切换与收回需要 `coding_cli.config.write` 和额外验证。

## WebUI 与认证

`dashboard` 的关键默认值：

| 键                       | 默认值        | 说明                                                                                    |
| ------------------------ | ------------- | --------------------------------------------------------------------------------------- |
| `enable`                 | `true`        | 启用 WebUI/API。                                                                        |
| `username`               | `astrbot`     | 初始用户名。                                                                            |
| `host`                   | `127.0.0.1`   | 默认只监听 loopback。远程访问必须显式改为 `0.0.0.0` 或指定接口，并配置防火墙/反向代理。 |
| `port`                   | `6185`        | HTTP(S) 监听端口。                                                                      |
| `max_content_length_mb`  | `512`         | Dashboard API 默认请求体上限（MB）；超过时返回 413 并用 MB 表达上限，修改后需重启。     |
| `trust_proxy_headers`    | `false`       | 是否信任 `X-Forwarded-For` / `X-Real-IP`；只应在受控反向代理后启用。                    |
| `auth_rate_limit.enable` | `true`        | 登录、TOTP 等认证端点限流。                                                             |
| `totp.*`                 | 由 WebUI 管理 | 为配置导出保留的 Dashboard TOTP 快照，不是账户认证的权威来源。                          |
| `ssl.enable`             | `false`       | 由 AstrBot 直接终止 TLS；证书、私钥和可选 CA 使用对应路径字段。                         |

启用 `ssl.enable` 后，如果证书、私钥或已配置的 CA 文件缺失，启动会直接失败。Dashboard 不会回退到明文 HTTP；请修正路径或显式关闭 TLS。

密码以 PBKDF2 哈希存放在 `pbkdf2_password`。新写入会把遗留的 `password` 字段清空。旧版本写入的 MD5 值不再用于登录：启动时会自动生成新的随机密码写入 `pbkdf2_password`，并要求登录后修改。不要在 JSON 中写明文，也不要手工生成或交换哈希。忘记密码时使用：

```bash
uv run astrbot run --reset-password
```

源码入口也支持 `uv run main.py --reset-password`。新生成的临时密码仅显示在连接的运维终端中，并要求登录后修改；非交互启动时请为本次运行设置 `ASTRBOT_DASHBOARD_INITIAL_PASSWORD`。

Dashboard 账户有稳定的 `account_id`，其 TOTP 密钥、恢复码哈希和受信任设备均按账户保存。安全页面会同步 `dashboard.totp` 快照，供配置导出和界面使用，但登录和高风险操作只验证账户记录。不要手工编辑该快照、在账户之间复制 TOTP 字段，或把它当作丢失恢复码后的绕过方式。

## 系统、日志与输出装饰

- `t2i.enable`、`t2i.word_threshold`：将超过阈值的**输出结果**渲染为图片；`t2i.active_template` 由模板管理页面维护。
- `t2i.use_file_service`：用文件 token URL 暴露渲染结果，需要正确设置 `callback_api_base`。
- `http_proxy` / `no_proxy`：全局出站代理和直连名单。它们不再写入进程级 `HTTP_PROXY`。Docker 部署时请填写容器能访问到的地址，见 [Docker 部署](/deploy/astrbot/docker#在-docker-中配置-http-代理)。
- Telegram 会将该显式路由同时用于 Bot API 请求和 `getUpdates` 长轮询。没有适用代理时，两个客户端都会直连且不会继承进程代理变量。
- Provider / Platform 使用三态 `proxy_mode`：`inherit` 跟随全局配置，`direct` 明确直连并忽略环境变量代理，`custom` 只使用本项 `proxy_url`。空字符串不再同时表示继承和直连。
- GitHub 镜像默认不提供。插件 `download_url` 和镜像前缀必须是公开 HTTPS origin，私网和非 HTTPS 会被拒绝。
- `platform_settings.segmented_reply` 仍是默认关闭的体验分段。Telegram / Discord / 企业微信的平台硬限制分段由发送层负责，二者不要混用。
- `log.level`、`log.file_*`：控制台 Loguru sink、根 logger、未单独覆盖的插件 logger，以及轮转文件日志。`log.level` 会同步到终端输出，不只写文件。文件日志走同一脱敏出口：已识别的密钥字段、Bearer、URL 和绝对路径会在写入前替换。Cookie、私聊和自定义 secret 不保证被剥离；分享前仍需人工检查。
- `trace.enable`：Trace 采集总开关；`trace.db_path`、`trace.db_max_mb` 和 `trace.retention_days` 控制有上限的 SQLite 追踪历史。
- `temp_dir_max_size`：`data/temp` 上限（MiB），默认 `1024`；后台定期清理旧文件。
- `timezone`：IANA 时区名称，默认 `Asia/Shanghai`。
- `callback_api_base`：外部服务访问 AstrBot 回调/文件 URL 的公开基地址，不改变监听地址。
- `plugin_set`：配置档可用插件，`["*"]` 为全部，空列表为不使用插件。

## 进程级环境覆盖

少量启动参数可以用环境变量覆盖；它们不是任意配置键到环境变量的通用映射。

| 环境变量                                                                                   | 用途                                                   |
| ------------------------------------------------------------------------------------------ | ------------------------------------------------------ |
| `ASTRBOT_ROOT`                                                                             | 迁移运行根目录。                                       |
| `DASHBOARD_HOST` / `ASTRBOT_DASHBOARD_HOST`                                                | 覆盖 WebUI 监听地址。                                  |
| `DASHBOARD_PORT` / `ASTRBOT_DASHBOARD_PORT`                                                | 覆盖 WebUI 端口。                                      |
| `DASHBOARD_SSL_ENABLE` / `ASTRBOT_DASHBOARD_SSL_ENABLE`                                    | 覆盖 WebUI TLS 开关。                                  |
| `DASHBOARD_SSL_CERT`、`DASHBOARD_SSL_KEY`、`DASHBOARD_SSL_CA_CERTS` 及对应 `ASTRBOT_` 前缀 | 覆盖 TLS 文件。                                        |
| `ASTRBOT_DASHBOARD_INITIAL_PASSWORD`                                                       | 首次初始化或显式重置时提供初始密码；必须满足密码校验。 |

容器中发布 `6185` 端口并不会覆盖默认 loopback 监听，必须同时设置 host。详见 [Docker 部署](../deploy/astrbot/docker)。

## 修改配置时的检查清单

1. 先确认当前 `DEFAULT_CONFIG` 和 WebUI 元数据中确实存在该字段。
2. 通过 WebUI 修改，或停止 AstrBot 后编辑严格 JSON。
3. 不在 Issue、日志或 Git diff 中暴露凭据、TOTP secret、JWT secret 和访问 token。
4. 重启后查看日志是否出现字段被删除、Provider 加载失败或平台重载失败。
5. 修改监听、代理头、TLS、Computer Use、MCP 或回调地址后，重新做网络边界测试。
6. 为多个配置档分别验证默认 Provider、Prompt、插件池和会话绑定；默认配置档的值不会自动代表所有配置档。
