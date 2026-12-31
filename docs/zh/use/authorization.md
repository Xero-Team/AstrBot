# 授权管理

AstrBot 把 Dashboard 登录、IM 会话管理和高风险操作拆开。把群友加成「管理员」不会让对方登录 WebUI，也不会变成全局 operator。

入口：侧栏 **更多功能 → 授权管理**，打开 `/authorization`。开发模型见 [项目架构](/dev/architecture#统一授权系统)。TOTP 和登录仍在 [WebUI](./webui#双因素认证)。

## 三套身份不要混

| 身份           | 从哪来                                                                        | 能做什么                                                                   |
| -------------- | ----------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| Dashboard 账户 | 首次启动的 bootstrap `root`（用户名通常是 `astrbot`），以及权限页里创建的账户 | 登录 WebUI。`root` / `operator` 只绑定有效 Dashboard 账户                  |
| IM 私聊对端    | 运行时事实 `private_session`，不是 Dashboard 绑定                             | 只当**这一对一会话**的 `session_owner`，例如可以直接 `/conversation reset` |
| `/admin grant` | 当前会话的角色绑定                                                            | 只给本会话 `session_admin`，不能把 IM 用户变成全局 operator                |

不能凭用户名推断 `root`。控制面身份来自账户表和角色绑定。

## 固定角色

| 角色                | 范围            | 典型用途                       |
| ------------------- | --------------- | ------------------------------ |
| `root`              | 全局控制面      | 账户管理、重启、pip 安装       |
| `operator`          | 全局控制面      | 配置、Provider、插件、数据运维 |
| `instance_operator` | 单个配置文件    | 该配置文件的管理动作           |
| `session_owner`     | 当前群/私聊会话 | 会话管理、会话内模型选择       |
| `session_admin`     | 当前会话        | 有限管理，例如停任务、改会话名 |
| `member`            | 当前会话        | 普通对话                       |
| `guest`             | 未认证          | 匿名 WebChat                   |

当前会话的 owner 只能授予或撤销本会话的 `session_admin` / `member`，不能委派 owner。平台群主/管理员事实带 TTL，过期后降级，并且不会写成全局绑定。

## 权限页能做什么

页面有三个标签：

1. **绑定**：查看、授予、撤销角色绑定。可以按主体、角色、作用域筛选。
2. **账户**：创建、编辑、停用 Dashboard 账户。
3. **审计**：查看脱敏后的授权决策。

账户 CRUD、授予 `root` / `operator`、停用账户，都要求当前 `root` 绑定，再加上一次性密码或 TOTP 二次验证（step-up）。最后一个 `root` 不能删掉。

## 群聊里怎么授权

1. 在目标群发送 `/session info`，记下用户 ID（以及需要时的群 ID）。
2. 由当前会话 owner 执行 `/admin grant <用户 ID>`，或在权限页为该会话授予 `session_admin`。
3. `/admin list` 查看本会话可见绑定；`/admin revoke <用户 ID>` 撤销。

这三个子指令需要 `identity.manage`。完整指令见 [内置指令](./command#会话管理员)。

群聊的 `/conversation reset` 等管理指令需要 `session_admin` 及以上。私聊对端已经是 `session_owner`，不必预先绑定 `session_admin`。

配置文件可以按平台、群或私聊分别绑定。改 `default` 不一定改变当前会话的授权范围，见 [配置文件](./config-profiles)。

## 跨会话监听与发送

`session.watch` 和 `session.send` 是独立的跨会话权限，要求 `instance_operator` 或更高角色，且两个会话必须属于同一配置。源会话的群管理员或私聊所有者身份不能用于监听其他会话。已有的 `session.manage`、`session.assign` 跨会话限制保持不变。

`/session watch` 使用可信事件身份创建有期限的监听，不接受命令参数指定身份。`/session connect` 用同一套授权规则创建无期限的一对一连接。`/session pair` 同样需要 `session.watch`，写出两条带本地化来源头的有向边；`/session unpair` 的权限与 `disconnect` 相同（`session.read`）。规则会持久化；启动时用 `Subject.from_id` 重建主体并再次鉴权，权限已无则删除该边，不会静默续转。每次投递前重新检查权限，停止监听、连接或 pair、或撤销权限会阻止后续排队的投递。转发内容对接收会话的所有成员可见。`pair` 不伪造源发送者的平台身份，也不把转发灌进目标入站管道。转发发生在事件进入流水线之前，属于独立的传输平面：`/bot disable`、`/session block`、准入、限流和内容安全不会阻止或撤回转发。规则建好后可用 `/session filter` 按主体、角色或正文限制转发；创建指令不带过滤 flag。本阶段没有 Dashboard 管理面，见 [内置指令](./command#跨会话监听与发送)。

## 二次验证（step-up）

以下操作会弹出密码或 TOTP 确认。凭证只用于当前这一次，不会放进 URL，也不能留给下一次：

- 安装插件
- 写入凭据
- 导出全部对话
- pip 安装
- 重启

对话导出要求精确的 `conversation:export` 资源和 `data.export_all`；普通 `data` scope 的 API Key 会被拒绝。备份下载走已认证 Blob 请求，不会把 Dashboard JWT 放进查询参数。

ChatUI 里的高风险工具（本机 Shell、文件写入、浏览器等）是另一次、只覆盖当前 WebChat 会话的 step-up，说明见 [WebUI](./webui#chatui-中的高风险工具)。它不会把 IM 用户变成全局 operator，也不会授权改账户、装插件或重启。

要在微信等 IM 上使用同一组实例工具，发送 `/session info`，把「授权主体」绑成当前配置的 `instance_operator`。这条路径免 step-up，只覆盖 `WEBCHAT_INSTANCE_TOOL_ACTIONS`，不会继承 Dashboard `root`/`operator`。`/admin grant` 仍然只给本会话 `session_admin`。

读 Skill 手册使用低风险动作 `skill.read`。当前会话的 member 及以上可以调用 `read_skill`。它不授予 Shell、Python 或写文件权限。

## 常见误配

1. 用 `/admin grant` 之后，以为对方可以登录 WebUI，或以为可以用本机 Shell。
2. 把 Dashboard 的 `operator` 当成群管理开关。
3. 在 A 群授权，却在 B 群或另一份配置文件上期望同样生效。
4. 把匿名 WebChat 或 API Key 当成 Dashboard `root`。
5. 绑 `instance_operator` 时填 UID，而不是 `/session info` 里的授权主体。

## 按发送人权限规则

顶层配置键 `permission_rules` 可以按发送人收紧能力与配额，规则只是 `authorize()` 的策略输入，不能授予任何角色本来没有的权限。当前没有 Dashboard 编辑页，直接编辑配置档 JSON；规则在下一轮请求快照，进行中的轮次不会中途漂移。

匹配键按顺序取首个命中的启用规则：

- `<group_id>/<sender_id>`：该群里的该发送人
- `p_<sender_id>`：该发送人（任意会话）
- `g_<group_id>`：该群所有成员
- `role:<member role>`：按可信平台身份事实（`member` / `admin` / `owner`）
- `*`：所有人

规则可声明 `tools_allow` / `tools_deny`、`mcp_allow` / `mcp_deny`、`rate_limit`（`window` 秒与 `count` 次，可多条同时生效）、`rate_limit_reply`、`cron_max_tasks` 和 `cron_min_interval_hours`。deny 永远优先于 allow；被规则拒绝的工具会从模型可见工具集中剪掉，执行期仍有 `authorize()` 兜底。`inherits` 按 id 继承未显式设置的字段（继承层数上限 16 层并检测环）；匹配条件与 `enabled` 不继承。结构非法的配置（非列表、规则数超过上限或存在非对象规则项）会记录日志并 fail-closed 拒绝工具与 MCP 服务器，而不是静默丢弃限制；规则数与窗口数均有上限。

限流按 `<platform_id>:<sender_id>` 跨会话共享，使用 SQLite 表 `permission_usage` 的滑动窗口，重启不清零；被拒请求不计入，每个拒绝周期只提醒一次；定时任务、后台唤醒等合成事件不计数。命中的限额在运行时数据库或计数器不可用时拒绝本轮请求，而不是绕过限额。未设置 `cron_max_tasks` / `cron_min_interval_hours` 时，普通成员默认最多保留 1 个定时任务且最小间隔 6 小时，`admin` / `owner` 默认不限制。定时任务创建的合成事件会携带创建时的 `group_id`，因此 `g_` 与 `<group>/<sender>` 规则在任务运行时仍能匹配。

```json
{
  "permission_rules": [
    {
      "id": "quiet-group",
      "match": ["g_123456"],
      "tools_deny": ["shell", "python", "browser*"],
      "rate_limit": [{ "window": 60, "count": 5 }]
    },
    {
      "id": "limited-member",
      "match": ["role:member"],
      "cron_max_tasks": 2,
      "cron_min_interval_hours": 12
    }
  ]
}
```
