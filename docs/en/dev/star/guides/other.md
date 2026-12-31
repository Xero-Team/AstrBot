# Miscellaneous

## Call OneBot capabilities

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

Plugins no longer expose a `Platform` instance or `platform_manager`. Prefer these for ordinary platform IO:

- `self.context.messages.send(...)`
- `self.context.bridges.watch(...)` / `send(...)` (cross-session; see [Send Messages](./send-message#cross-session-watches-and-sending))
- `self.context.platform_actions.invoke(...)`
- `self.context.platform_actions.invoke_for_event(...)`

Use `self.context.messages.create_event(...)` only when you truly need to construct a new inbound platform event.

## Telegram interactions

Use the event-bound Telegram facade for inline keyboards and normalized
callbacks. It never exposes a python-telegram-bot client:

```python
client = self.context.telegram.for_event(event)
if client is not None:
    receipt = await client.messages.send_interactive(
        text="Continue?",
        buttons=[[{"text": "Yes", "value": "confirm"}]],
    )
```

Register callback handlers with `@filter.telegram_callback("confirm")` and read
the immutable `TelegramCallbackEvent` from
`self.context.telegram.event(event)`. Callbacks are one-shot, expire
automatically, and are checked against their originating bot, chat, message,
and optional actor policy.

## Platform-native interaction callbacks

Platform-native interaction callbacks (buttons, components, postbacks, card
actions) declare their identity through the shared event base interface and are
filtered with `@filter.callback`. They never enter ordinary message routing and
never trigger LLM calls or typing/loading acknowledgements:

- `event.is_callback_event()`: whether this event is a native callback.
- `event.get_callback_data()`: the normalized callback payload, or `None` for
  non-callback events.

```python
@filter.callback("confirm")
async def on_confirm(self, event: AstrMessageEvent):
    ...
```

Adapters override these two methods. Omitting `value` matches any callback
payload. `WakingCheckStage` routes callback events as `passthrough`, activates
only handlers carrying `CallbackFilter`, and sets `wake_reasons` to include
`callback`. Telegram's `@filter.telegram_callback` is equivalent to
`@filter.callback` restricted to the `telegram` platform.

## Platform notification events

Platform notification events (for example Lark message recall, reactions,
read receipts, chat membership changes, and card callbacks) are passthrough
events: they never run commands or LLM turns and are not persisted to group
message history. Ordinary message handlers do not receive them; plugins must
opt in explicitly:

```python
@filter.platform_notice("im.message.recalled_v1")
async def on_recalled(self, event: AstrMessageEvent):
    ...
```

Omitting the argument matches every platform notification event. Read the
platform event type with `event.get_extra("lark_event_type")`.

## Call QQ protocol APIs

Do not depend on `event.bot`, `event.client`, or a platform SDK client from plugin code.

Standard OneBot v11 actions go through `client.messages`, `client.directory`, `client.groups`, `client.requests`, and `client.history`. NapCat-specific actions live on `client.qq` and should be probed with `supports(event, "napcat.qq", action)` first. Do not access `event.bot` or `event.client`, and do not call arbitrary raw actions.

CQHTTP API references:

NapCat API: <https://napcat.apifox.cn/>

Lagrange API: <https://lagrange-onebot.apifox.cn/>

## List loaded plugins

```py
plugins = self.context.runtime_info.plugins()  # read-only PluginInfo
```

## Reload a plugin

```py
success, error = await self.context.runtime_info.reload_plugin(plugin_name)
```

`plugin_name` is the exact plugin metadata name. The call returns whether the
plugin loaded successfully and an error message on failure. A plugin that is
not published yet is first-loaded from `data/plugins/<plugin_name>/`, which
requires `main.py` and a matching `name` in `metadata.yaml`; any other unknown
name returns `(False, "Plugin <plugin_name> was not found.")`.

## List loaded platforms

Plugins no longer get an API that enumerates every platform instance.

If a plugin must act on a platform, use an explicit platform ID:

```py
client = self.context.onebot.for_event(event)
status = await client.directory.status() if client else None
```
