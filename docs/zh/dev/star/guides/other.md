# 杂项

## 调用 OneBot 能力

```python
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.onebot import OneBotMessageEvent


@filter.command("test")
async def test_(self, event: AstrMessageEvent):
    onebot_event = self.context.onebot.event(event)
    if not isinstance(onebot_event, OneBotMessageEvent):
        return

    client = self.context.onebot.for_event(event)
    if client is not None and self.context.onebot.supports(
        event, "onebot.v11", "delete"
    ):
        await client.messages.delete(message_id=onebot_event.message_id or "")
```

插件不再暴露 `Platform` 实例或 `platform_manager`。常规平台 IO 请优先使用：

- `self.context.messages.send(...)`
- `self.context.bridges.watch(...)` / `send(...)`（跨会话，见 [消息发送](./send-message#跨会话监听与发送)）
- `self.context.platform_actions.invoke(...)`
- `self.context.platform_actions.invoke_for_event(...)`

只有在确实需要构造一条新的平台入站事件时，才使用
`self.context.messages.create_event(...)`。

## Telegram 交互

内联键盘和规范化回调通过事件绑定的 Telegram facade 访问，不会暴露
python-telegram-bot client：

```python
client = self.context.telegram.for_event(event)
if client is not None:
    receipt = await client.messages.send_interactive(
        text="继续吗？",
        buttons=[[{"text": "是", "value": "confirm"}]],
    )
```

使用 `@filter.telegram_callback("confirm")` 注册回调处理器，并通过
`self.context.telegram.event(event)` 读取不可变的 `TelegramCallbackEvent`。
回调只能使用一次并会自动过期，同时校验所属机器人、聊天、原始消息以及可选
的操作者策略。

## 平台原生交互回调

平台原生交互回调（按钮、组件、postback、卡片动作等）通过事件基类的统一接口声明身份，
由 `@filter.callback` 过滤，不进入普通消息路由，也不触发 LLM 或 typing/loading 应答：

- `event.is_callback_event()`：是否为原生交互回调。
- `event.get_callback_data()`：规范化的回调载荷，非回调事件返回 `None`。

```python
@filter.callback("confirm")
async def on_confirm(self, event: AstrMessageEvent):
    ...
```

适配器负责 override 这两个方法；不传 `value` 时匹配任意回调载荷。回调事件在
`WakingCheckStage` 中被路由为 `passthrough`，只激活带 `CallbackFilter` 的处理器，
`wake_reasons` 包含 `callback`。Telegram 的 `@filter.telegram_callback` 等价于
限定 `telegram` 平台的 `@filter.callback`。

## 平台通知事件

平台通知事件（例如飞书的消息撤回、表情回应、已读回执、群成员变更和卡片回调）是
passthrough 事件：不会运行指令或 LLM，也不会写入群消息历史。普通消息处理器不会
收到这些事件，插件必须显式订阅：

```python
@filter.platform_notice("im.message.recalled_v1")
async def on_recalled(self, event: AstrMessageEvent):
    ...
```

不传参数会匹配所有平台通知事件；可通过 `event.get_extra("lark_event_type")` 读取
平台事件类型。

## 调用 QQ 协议端 API

插件侧不要再直接依赖 `event.bot`、`event.client` 或平台 SDK client。

标准 OneBot v11 动作通过 `client.messages`、`client.directory`、`client.groups`、
`client.requests` 和 `client.history` 分组访问。NapCat 专属动作位于
`client.qq`，并应先用 `supports(event, "napcat.qq", action)` 检测。不要访问
`event.bot`、`event.client`，也不要调用任意 raw action。

关于 CQHTTP API，请参考如下文档：

Napcat API 文档：<https://napcat.apifox.cn/>

Lagrange API 文档：<https://lagrange-onebot.apifox.cn/>

## 获取载入的所有插件

```py
plugins = self.context.runtime_info.plugins()  # 返回只读 PluginInfo
```

## 重载插件

```py
success, error = await self.context.runtime_info.reload_plugin(plugin_name)
```

`plugin_name` 必须与插件元数据中的名称完全一致。调用返回插件是否加载成功，
失败时还会返回错误信息。尚未发布的插件会从 `data/plugins/<plugin_name>/`
首次加载，要求存在 `main.py` 且 `metadata.yaml` 中的 `name` 与目录名一致；
其他未知名称返回 `(False, "Plugin <plugin_name> was not found.")`。

## 获取加载的所有平台

插件侧不再提供“枚举所有平台实例”的接口。

如果插件需要对某个平台执行动作，应直接使用明确的平台 ID：

```py
client = self.context.onebot.for_event(event)
status = await client.directory.status() if client else None
```
