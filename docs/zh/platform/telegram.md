# 接入 Telegram

## 支持的基本消息类型

| 消息类型 | 是否支持接收 | 是否支持发送 | 备注                                                     |
| -------- | ------------ | ------------ | -------------------------------------------------------- |
| 文本     | 是           | 是           |                                                          |
| 图片     | 是           | 是           |                                                          |
| 动画     | 是           | 是           | GIF/动画媒体单独发送。                                   |
| 语音     | 是           | 是           |                                                          |
| 视频     | 是           | 是           |                                                          |
| 文件     | 是           | 是           |                                                          |
| 位置     | 是           | 是           | 地点会保留标题和地址，并通过 `send_venue` 发送。         |
| 骰子     | 是           | 是           | Telegram `dice` 消息映射为跨平台通用的 `Dice` 消息组件。 |

主动消息推送：支持。

## 交互按钮

插件可以通过 `self.context.telegram` 发送 Telegram 内联键盘。每个按钮只携带
简短的业务值；AstrBot 会隐藏传输 token，并保证回调在有限 TTL 内只能成功使用
一次。回调绑定到原始机器人、目标聊天/主题和消息，也可以限制用户 ID 或
Telegram 角色。无效、过期、重放或越权的回调会被安全应答，不会进入 pipeline。
成功发送会返回包含 `message_ids` 的投递回执。

```python
from astrbot.api.event import AstrMessageEvent, filter


@filter.telegram_callback("confirm")
async def confirm(self, event: AstrMessageEvent):
    callback = self.context.telegram.event(event)
    if callback is not None:
        self.log.info("confirmed by %s", callback.user_id)


async def ask(self, event: AstrMessageEvent):
    client = self.context.telegram.for_event(event)
    if client is not None:
        await client.messages.send_interactive(
            text="继续吗？",
            buttons=[[{"text": "是", "value": "confirm"}]],
        )
```

发送事件的发起者默认是允许操作的用户。如需其他策略，请传入
`allowed_user_ids` 或 `allowed_roles`。按钮值和文字均受 Telegram 的 64 字节
交互限制。

每个按钮只能携带 `value` 或 `url` 之一。URL 按钮仅接受 `http`、`https` 和
`tg` 目标，会渲染为 Telegram 内联 URL 按钮，不会创建回调 token 或绑定。
回调处理器可以通过 `client.callbacks.answer("请注意", show_alert=True)`
显示弹窗提示。

通用的 `ActionRow` 与 `Button` 组件也会渲染为 Telegram 内联键盘。回调按钮使用
跨平台通用的一次性不透明 token，由 `@filter.button_action(...)` 通过
`event.get_button_interaction()` 处理；URL 按钮则直接打开链接。当按钮行附加在
分多条发送的回复上时，内联键盘会落在最后一条实际发送的消息上。过期的通用回调
会通过包含中英双语提示的弹窗应答，不会进入插件处理器。上面的
`self.context.telegram` 专用流程仍保留一次性 token、TTL、防重放以及按用户或
角色限制的语义；两类回调共用同一个 `callback_query` 处理器。

## 更新接入范围

每次启动或重建轮询客户端时，AstrBot 都显式订阅 `message`、`channel_post`、`business_message` 和 `callback_query`，不继承 Telegram 服务端残留的订阅选择。

| Telegram Update 字段                                               | 处理方式                                                                                                                                     |
| ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `message`                                                          | 接入私聊、群组及主题消息，复用上表的内容类型和相册处理。                                                                                     |
| `channel_post`                                                     | 作为群组消息接入，保留频道及主题路由。以 `sender_chat` 作为发送者，避免把匿名发送的兼容用户当成真实用户。是否触发 LLM 仍由群聊访问规则决定。 |
| `business_message`                                                 | 接入带有 `business_connection_id` 的客户入站私聊；忽略账户所有者发出的消息、`sender_business_bot` 标记的机器人外发消息及不完整的路由。       |
| `callback_query`                                                   | 校验 AstrBot 的一次性交互 token，及时应答回调，并将经过身份认证的规范化回调事件交给匹配的插件处理器。                                        |
| `edited_message`、`edited_channel_post`、`edited_business_message` | 不订阅、不触发新消息事件，也不修改已保存的上下文。需要重新执行时请发送新消息。                                                               |
| `guest_message`                                                    | 不接入。Guest Bot 消息需要专用的 `answerGuestQuery` / `InlineQueryResult` 回复协议，不能通过普通聊天发送接口回复。                           |
| 其他更新                                                           | 不订阅、不转换为聊天消息，包括成员变更、反应、投票、支付、Business 连接变更及删除通知、boost 和 managed bot 更新。                           |

即使旧订阅中尚未确认的更新在切换后到达，处理器也只接收上述三类消息。每个适配器保留最近 4096 个已接纳的 Update ID，重复投递不会在缓存有效期内再次执行指令或 agent；缓存随轮询客户端重建保留，但不跨进程重启持久化。编辑更新始终忽略。

适配器实例首次启动轮询时，会丢弃 Telegram 服务器上尚未确认的积压更新，避免离线期间的历史消息在接入后瞬间灌入 pipeline 并触发会话限流。同一进程内因网络错误重建客户端后再轮询时，会保留这段缺口中的更新。进程重启后的积压仍会被丢弃，不会补处理。

### Business 会话与回复

Business 聊天与相同 chat ID 的普通 Bot 聊天相互独立。AstrBot 使用 `business:<经过百分号编码的连接 ID>:<chat_id>` 作为 Business 路由，有主题时追加 `#<message_thread_id>`。请保存完整会话目标用于主动发送；连接、聊天和主题信息都会恢复，相册也按该路由隔离。

文本、媒体、输入状态和流式编辑均携带原始 `business_connection_id`。Business 私聊使用发送后编辑的流式方式，因为 `sendMessageDraft` 不支持 Business 连接；同样不执行不支持连接身份的消息反应操作。回复和主动发送仍受 Telegram 的连接权限及最近 24 小时入站消息要求约束。

## 1. 创建 Telegram Bot

首先，打开 Telegram，搜索 `BotFather`，点击 `Start`，然后发送 `/newbot`，按照提示输入你的机器人名字和用户名。

创建成功后，`BotFather` 会给你一个 `token`，请妥善保存。

如果需要在群聊中使用，需要关闭Bot的 [Privacy mode](https://core.telegram.org/bots/features#privacy-mode)，对 `BotFather` 发送 `/setprivacy` 命令，然后选择bot， 再选择 `Disable`。

## 2. 配置 AstrBot

1. 进入 AstrBot 的管理面板
2. 点击左边栏 `机器人`
3. 然后在右边的界面中，点击 `+ 创建机器人`
4. 选择 `telegram`

弹出的配置项填写：

- ID(id)：随意填写，用于区分不同的消息平台实例。
- 启用(enable): 勾选。
- Bot Token: 你的 Telegram 机器人的 `token`。

请确保你的网络环境可以访问 Telegram。你可能需要在 `设置 -> 网络 -> 代理与依赖源 -> HTTP 代理` 中设置代理。

## 原生指令菜单

启用 Telegram 指令注册后，AstrBot 会将当前已启用的内置和扩展插件根指令、根指令组及根别名同步到 Telegram 的原生指令菜单；不符合 Telegram 名称约束的入口会跳过。Telegram 菜单最多接受 100 项，因此 AstrBot 先保留主指令，再分别按名称排序别名，并记录被省略的本地指令数量。Telegram 菜单本身不支持子指令或具名参数，因此选择 `/prompt`、`/provider`、`/plugin` 等指令组后，具体子指令和参数仍由 Orbit Command Syntax 解析。

插件加载、卸载、重载、启禁，以及 Dashboard 中的指令启禁、重命名或别名修改都会立即请求刷新菜单。非空菜单会直接提交替换，写入失败时不会先清除现有菜单；当期望指令集合为空时才会清除 Telegram 上残留的旧菜单。自动刷新定时任务会始终对账当前菜单，在网络失败或 Telegram 菜单被外部修改后进行恢复。

## 提及处理

正文和媒体说明会保留表情、空白以及对其他用户的提及。对当前机器人的提及会转换为提及组件，并从纯文本中移除，重复提及也会正确处理。无效的实体范围会被忽略，不会删除原文。提及本身不会开启群聊 LLM 回复；是否回复仍由已配置的群聊访问、回复机器人和续聊规则决定。 Telegram `text_mention` 会保留数值用户 ID 和 UTF-16 偏移；语音和动画说明及媒体元数据也会保留。出站数值提及使用 `tg://user?id=` 链接；Telegram 没有通知全体成员的 Bot API 标记，因此投递时会忽略 `MentionAll`。

## 回复与媒体说明

出站回复使用带 `allow_sending_without_reply` 的 Telegram 回复参数，即使原消息被删除也能正常发送；非数字回复 ID 会被忽略。媒体说明受 Telegram 的 1024 字符上限约束：超长说明会先截断后随媒体发送，剩余部分会紧接着作为纯文本消息按顺序发送。

## 媒体相册

Telegram 媒体相册的收集独立于原生指令菜单。关闭指令注册或定时刷新不会关闭相册投递。AstrBot 会在每条相册消息后短暂等待其余消息，但即使持续收到新消息，也会在配置的最长收集截止时间到达后开始处理。

为保持适配器响应性，每个实例最多同时收集或处理 128 个相册，每个相册最多保留 10 条不同消息。超过限制的新相册或额外消息会被丢弃。相册处理最多持续 60 秒；Telegram 适配器重启或停止时，未完成的相册同样会被丢弃。这些是内部安全限制，不是 Dashboard 配置项。

发送由 2–10 个兼容图片、视频和文件组成的消息链时，AstrBot 使用有序媒体相册，并将说明放在第一项。GIF 与动画不会进入相册；包含它们的消息链会按顺序逐项发送。相册请求失败时，已发送的相册会保留，并从失败的批次开始按顺序逐项回退。超过 Telegram 媒体说明上限的 caption 会被截断，余文随后按顺序以文本消息发送。支持位置、地点和骰子组件；contact、poll、paid media 和 live photo 在形成跨平台消费者契约前仍保持不支持。

## 流式输出

Telegram 平台支持流式输出。需要在 **配置文件 -> 选择配置文件 -> AI 配置 -> 通用设置** 中开启「流式输出」开关。

### 私聊流式输出

在普通 Bot 私聊中，AstrBot 使用 Telegram Bot API v9.3 新增的 `sendMessageDraft` API 实现流式输出。这种方式会在私聊界面展示一个「正在输入」的草稿预览动画，体验更接近「打字机」效果，且避免了传统方案的消息闪烁、推送通知干扰和 API 编辑频率限制等问题。

### 群聊流式输出

在群聊中，由于 `sendMessageDraft` API 仅支持私聊，AstrBot 会自动回退到传统的 `send_message` + `edit_message_text` 方案。超过 Telegram 单条 4096 字符限制的回答会按顺序完成并发送为多条消息。若分段提交失败，AstrBot 会停止发送，并在投递回执中记录已接受的前缀、提交失败的片段以及缓冲区中尚未发送的文本，不会自动重试这些文本。若可选的 Markdown 格式化步骤失败，已接受的纯文本分段会保留，流式发送继续进行。

所有 Telegram 出站请求由适配器共享的限流器调度：`telegram_delivery_global_interval` 控制机器人全局间隔，`telegram_delivery_chat_interval` 控制单聊天间隔。草稿、编辑、输入状态和反应遇到 `RetryAfter` 或临时网络错误时，会在 `telegram_delivery_retry_budget` 内最多重试 `telegram_delivery_max_retries` 次。超时后重试的编辑若被 Telegram 以「message is not modified」拒绝，会按已接受处理并继续流式发送。普通消息和媒体发送不会自动重试，以避免网络超时造成重复消息。草稿和过期的流式预览会合并，限流等待可被取消。

## 主题会话与路由

启用 Telegram 私聊主题后，同一私聊中的每个主题都会使用独立的 AstrBot 会话。普通私聊仍使用 chat ID；主题会话使用 `<chat_id>#<message_thread_id>` 作为内部路由标识，因此回复、主动消息、输入状态和流式输出都会回到原主题。向主动消息接口提供从该会话保存的完整目标时，也会保留主题路由。

Telegram 群组主题继续按主题隔离；群组的 General topic 保留父群路由，发送时不会显式传递 General topic 的 thread `1`。私聊 General topic 会保留独立会话身份，但同样不会向 Telegram API 显式传递 thread `1`。

:::warning
`sendMessageDraft` 功能需要 `python-telegram-bot>=22.6`。
:::
