# 消息发送

## 被动回复

事件处理器可以通过 `yield` 返回一个或多个消息结果：

```python
from astrbot.api.event import AstrMessageEvent, filter


@filter.command("hello")
async def hello(self, event: AstrMessageEvent):
    yield event.plain_result("Hello!")
    yield event.image_result("path/to/image.jpg")
    yield event.image_result("https://example.com/image.jpg")
```

本地路径由 AstrBot 进程所在的主机或容器解析；URL 图片必须以 `http://` 或
`https://` 开头。具体消息类型是否可用仍取决于平台适配器。

## 主动发送

定时任务或其他延迟流程可以保存 `event.unified_msg_origin`，之后通过
`PluginContext.messages.send()` 向同一会话发送消息：

```python
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter


@filter.command("remember-me")
async def remember_me(self, event: AstrMessageEvent):
    session = event.unified_msg_origin
    chain = MessageChain().message("Hello!").file_image("path/to/image.jpg")

    send_result = await self.context.messages.send(session, chain)
    if not send_result.success:
        logger.warning(
            "Message delivery failed: %s",
            send_result.error_message or "unknown error",
        )

    yield event.plain_result("已尝试主动发送消息。")
```

`PluginContext.messages.send()` 返回 `PlatformSendResult`，其中包含 `platform_id`、
`success`、`target`、`message_count` 和 `error_message`。平台不存在、平台发送
抛出异常等情况会返回 `success=False`；格式非法的会话字符串会抛出 `ValueError`。
并非所有平台都支持主动发送。QQ 官方机器人需要仍可用的本地缓存会话状态；微信公众号适配器目前会明确拒绝主动发送。插件应检查 `send_result`，并为平台限制准备降级行为。

`unified_msg_origin` 是 AstrBot 的统一会话标识，包含定位平台实例和会话所需的信息。
持久化它时应按用户数据处理，不要把它公开到日志或不受信任的客户端。

> [!WARNING]
> unified_msg_origin 中包含了 `session_id`，而群消息的 `session_id` 会随**隔离对话**（`platform_settings.unique_session`）的开启而改变格式。长期存储 unified_msg_origin 前，请确认插件是否依赖它跨隔离对话开关保持稳定；需要识别群或按群存储数据时，改用 `event.get_group_id()` 获取原始群号。详细格式见[处理消息事件](./listen-message-event)。上述改写仅对支持隔离的渠道生效。
> `event.get_group_id()` 仅用于识别群，**不能**作为 `PluginContext.messages.send()` 的会话目标；该参数必须是 `unified_msg_origin` 或 `MessageSession` 对象，传入裸群号会抛出 `ValueError`。

## 跨会话监听与发送

向**另一个**会话转发或投递时，不要自己保存观察者，也不要绕过授权去调用
`messages.send()`。使用 `PluginContext.bridges`：

```python
from astrbot.api.event import AstrMessageEvent, filter


@filter.permission("session.watch")
@filter.command("watch-room")
async def watch_room(self, event: AstrMessageEvent, target_umo: str):
    watch = await self.context.bridges.watch(event, target_umo)
    yield event.plain_result(f"watching {watch.target_umo}")
```

- `watch(event, target_umo, *, source_umo=None, ttl_seconds=None)`：用事件上的可信主体创建有期限监听，返回 `SessionWatch`。`source_umo` 是接收转发的监听会话，缺省为当前会话；`ttl_seconds` 范围 1–864000，缺省 43200。`expires_at` 是墙钟 UTC unix 秒。`rule_id` 是 12 位小写十六进制稳定 id。到期后会向监听会话发送结束通知。
- `unwatch(event, target_umo, *, source_umo=None)`：停止当前主体创建的对应监听。
- `list(event, *, source_umo=None)`：列出当前主体的有效监听（不含 connect）。`source_umo` 是监听会话，缺省为当前会话。
- `connect(event, target_umo)`：从当前会话创建无期限的一对一连接，返回 `expires_at is None` 的 `SessionWatch`。没有 `ttl_seconds` 参数。
- `disconnect(event)`：断开该连接。
- `connection(event)`：返回当前无期限连接，没有则是 `None`。
- `send(event, target_umo, *, target_in_header=True)`：把当前消息去掉指令头后的正文和附件投递到目标会话，返回 `DeliveryReceipt`。已连接且不带 UMO 的 `/send` 传 `target_in_header=False`。
- `pair(event, target_umo)`：在当前会话与目标之间创建一对共享 `pair_id` 的反向边，返回两个 `SessionWatch`。两侧都要求 `session.watch`。
- `unpair(event, target_umo=None)`：移除当前主体拥有的整对边。省略 `target_umo` 时要求当前会话只涉及一对。
- `list_links(event)`：列出当前主体可见的 watch、connect 和 pair 边，返回 `(SessionWatch, kind)` 元组，`kind` 为 `watch`/`connect`/`pair`，可见范围遵循 operator 角色。
- `unlink(event, rule_id)`：按公开 id 删除 watch 或 connect；pair 边不能这样删除，必须用 `unpair`。支持创建者与 operator 规则。
- `get_filter(event, rule_id)`：读取一条边可见的 `match`/`except` 过滤，返回 `(match, except)`；无权访问或规则不存在时返回 `None`。
- `append_filter(event, rule_id, side, dimension, value)`：向一条边追加一个 `match` 或 `except` 值，返回更新后的 `(match, except)`。`side` 为 `match`/`except`，`dimension` 为 `subjects`/`roles`/`text`。
- `clear_filter(event, rule_id, side)`：清空一条边的一侧或全部过滤，`side` 为 `match`/`except`/`all`。
- `quota_usage(event)`：返回当前主体各类别的用量与上限，类型是 `dict[str, SessionBridgeQuota]`；`SessionBridgeQuota` 可从 `astrbot.api.platform` 导入。
- `health(event)`：返回当前主体可见的投递健康快照 `SessionBridgeHealth`，包含运行时累计的接受/部分/失败/未知/跳过/撤权计数、当前排队待转发数，以及有界的每规则最近失败记录。计数器是运行时范围的；每规则记录只保留当前主体可见的规则。`SessionBridgeHealth` 可从 `astrbot.api.platform` 导入。

跨会话的创建与投递（`watch`、`connect`、`send`、`pair`）会再次调用 `authorize()`，要求 `session.watch` 或 `session.send`，且两个会话属于同一配置；其余读写操作只作用于当前主体拥有或 operator 可见的规则，不要求目标侧权限。监听、连接和 pair 会持久化，重启后未过期的规则仍在。`remaining_seconds` 按墙钟计算，无期限返回 `0`。不要自己构造 `SessionBridgeManager`。`SessionWatch`、`SessionBridgeQuota`、`SessionBridgeHealth` 和时长常量可从 `astrbot.api.platform` 导入。`pair` 是两条共享 `pair_id` 的有向边：对岸看到的是目标侧 Bot 账号，并带上与 watch 相同的本地化来源头，不伪造源平台身份，不绑定 `/send`，拆对只能 `unpair`。转发在入口处、流水线之外完成，因此 `/bot disable`、`/session block`、准入、限流和内容安全都不会阻止或撤回它；边界由桥接自身的逐次重新鉴权、同配置、跳过 Bot 自身消息、`match`/`except` 与目标适配器能力承担。当前没有 Dashboard 管理面，插件也不应假设存在对应 HTTP API。

## 富媒体消息链

使用公开的消息组件构建有序消息链：

```python
import astrbot.api.message_components as Comp
from astrbot.api.event import AstrMessageEvent, filter


@filter.command("picture")
async def picture(self, event: AstrMessageEvent):
    chain = [
        Comp.Mention(
            target=event.get_sender_id(),
            name=event.get_sender_name(),
        ),
        Comp.Plain("来看这张图片："),
        Comp.Image.fromURL("https://example.com/image.jpg"),
        Comp.Image.fromFileSystem("path/to/image.jpg"),
        Comp.Plain("消息组件会按列表顺序发送。"),
    ]
    yield event.chain_result(chain)
```

也可以用 `MessageEventResult.mention()` / `mention_all()`：

```python
yield (
    event.make_result()
    .mention(event.get_sender_name(), event.get_sender_id())
    .message("你好")
)
yield event.make_result().mention_all().message("全体注意")
```

`MentionAll` 是独立类型，不要写 `Mention(target="all")`。部分平台会把全体提及降级成文本，例如 LINE、Mattermost；Telegram 没有 Bot API 的全体通知标记，因此投递时会忽略 `MentionAll`；QQ 官方机器人在支持的群与频道发送中会把 `MentionAll` 映射为其 `@everyone` 标记，在私聊中则忽略它。出站时 `Mention(target="all")` 也不是全体：OneBot、NapCat、飞书、Satori、KOOK 会把它降级成普通文本 `@all`，不会发平台的全体标记。部分适配器只用 `name` 渲染 `@`，构造 `Mention` 时请同时写 `name` 和 `target`。

部分平台会拆分或降级不支持的组件。OneBot 适配器还可能清理纯文本首尾空白；确实
需要保留时，可以在文本边界加入零宽空格 `\u200b`。OneBot v11 与 NapCat 把文件、
语音、视频和合并转发拆成独立消息，连续拆分发送之间间隔 0.5 秒。

### 文件

```python
Comp.File(name="file.txt", file="path/to/file.txt")
```

文件消息并非所有平台都支持。OneBot v11 与 NapCat 会把文件拆成单独一条发送，
不会和图文混排段放在同一条消息里。

### 语音

```python
Comp.Record.fromFileSystem("path/to/record.wav")
Comp.Record.fromURL("https://example.com/record.mp3")
Comp.Record.fromBase64(encoded_audio)
```

`Record` 组件本身并非全局仅接受 WAV。AstrBot 会在需要时解析或转换音频，但实际
可用格式取决于目标适配器以及运行环境的媒体工具链；WAV 通常是跨平台最稳妥的输入。
OneBot v11 与 NapCat 会把语音拆成单独一条发送，不会和图文混排段放在同一条消息里。

### 视频

```python
Comp.Video.fromFileSystem("path/to/video.mp4")
Comp.Video.fromURL("https://example.com/video.mp4")
```

本地文件必须存在于 AstrBot 运行环境中。URL 与视频格式还需要目标平台支持。
OneBot v11 与 NapCat 会把视频拆成单独一条发送，不会和图文混排段放在同一条消息里。

## 交互按钮

使用 `ActionRow` 包装 `Button`，并通过 `@filter.button_action("按钮 ID")` 接收点击。按钮动作和样式分别通过 `Button.CallbackAction`、`Button.UrlAction` 和 `Button.Style` 创建；`ActionRow` 是独立的消息组件。下面的方法可以添加到现有的 `Star` 插件类中。

目前的平台支持情况：

| 支持方式                         | 平台                                                                                                                              |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| 回调按钮和链接按钮               | QQ 官方机器人、Telegram、飞书（Lark）、钉钉、Discord、Slack、LINE、KOOK、Satori、企业微信（含微信客服）、企业微信 AI Bot、WebChat |
| 回调按钮，URL 动作显示为普通链接 | Mattermost                                                                                                                        |
| 文字或链接回退，不触发按钮回调   | OneBot v11（aiocqhttp）、Misskey、微信公众号、微信个人号（weixin_oc）                                                             |

Satori 的按钮支持取决于所连接的平台和客户端。Mattermost 的回调按钮需要配置可由 Mattermost 服务访问的回调地址。对于使用文字回退的平台，建议设置 `fallback_text`，说明可用的文字指令。

```python
from astrbot.api.event import AstrMessageEvent, filter
import astrbot.api.message_components as Comp


@filter.command("buttons")
async def buttons(self, event: AstrMessageEvent):
    yield event.chain_result([
        Comp.Plain("请选择操作："),
        Comp.ActionRow(
            buttons=[
                Comp.Button(
                    id="my_plugin:confirm",
                    label="确认",
                    action=Comp.Button.CallbackAction(data={"item_id": 42}),
                    style=Comp.Button.Style.PRIMARY,
                ),
                Comp.Button(
                    id="my_plugin:docs",
                    label="文档",
                    action=Comp.Button.UrlAction(
                        url="https://github.com/Xero-Team/AstrBot"
                    ),
                ),
            ],
            action_timeout=60,
            fallback_text="当前平台不支持按钮，请使用文字指令。",
        ),
    ])


@filter.button_action("my_plugin:confirm")
async def confirm(self, event: AstrMessageEvent):
    interaction = event.get_button_interaction()
    if interaction is None:
        return
    yield event.plain_result(f"已确认项目：{interaction.data['item_id']}")
```

- `action_timeout` 是这一行回调按钮的有效期，单位为秒，必须是有限正数；默认 `None`，表示不限时。从这行按钮首次渲染发送时开始计时，同一行共享截止时间。复用同一个 `ActionRow` 实例不会刷新有效期；要重新计时，请创建新的实例。
- 截止时间会随回调数据持久化，重启不会重置。到期后的点击会提示“按钮已过期，请重新发起操作。 / This button has expired. Please start again.”，不会执行插件处理器。Telegram 使用弹窗，Discord 和 Slack 使用仅点击者可见的回复，其余平台通过消息回复（企业微信 AI Bot 更新卡片）。重复点击仍会提示。已经受理的操作可以继续执行，按钮可能仍显示在原消息中。
- `Button.CallbackAction.data` 必须可以 JSON 序列化，点击后通过 `interaction.data` 读取；按钮 ID 对应 `interaction.action_id`。建议给 ID 加插件名前缀。
- `Button.UrlAction` 只打开链接，不触发插件回调，也不受 `action_timeout` 限制。`fallback_text` 用于不支持按钮的平台，不是过期提示。
- `@filter.button_action()` 不指定 ID 时匹配所有按钮回调。通过 `event.get_button_interaction()` 获取 `ButtonInteraction` 事件组件。

## 发送群合并转发消息

合并转发不是通用组件，目前主要用于 OneBot v11：

```python
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Node, Plain


@filter.command("forward-demo")
async def forward_demo(self, event: AstrMessageEvent):
    node = Node(
        uin="10001",
        name="示例用户",
        content=[
            Plain("Hello"),
            Image.fromFileSystem("test.jpg"),
        ],
    )
    yield event.chain_result([node])
```

在其他平台使用前，应先检查适配器是否支持该组件，并为不支持的情况准备纯文本等
降级结果。
