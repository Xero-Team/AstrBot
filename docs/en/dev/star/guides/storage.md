# Plugin Storage

## Simple KV Storage

Plugins persist key-value pairs through `self.context.storage`. Each plugin has
its own store shared across all its sessions. For per-session state, include
`event.unified_msg_origin` in the key.

```python
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star


class Main(Star):
    @filter.command("hello")
    async def hello(self, event: AstrMessageEvent):
        storage = self.context.storage
        key = f"greeted:{event.unified_msg_origin}"
        greeted = await storage.get(key, False)
        await storage.set(key, True)
        yield event.plain_result("Welcome back!" if greeted else "Hello!")
```

| Method                                 | Behavior                                                                  |
| -------------------------------------- | ------------------------------------------------------------------------- |
| `await storage.get(key, default=None)` | Returns the stored value, or `default` only if the key is missing.        |
| `await storage.set(key, value)`        | Stores a JSON value under a string key, replacing any previous value.     |
| `await storage.delete(key)`            | Removes one key-value pair.                                               |
| `await storage.has(key)`               | Returns `True` if the key exists, even when the stored value is `None`.   |
| `await storage.clear()`                | Removes all key-value pairs for this plugin across all its sessions.      |
| `await storage.keys()`                 | Returns a list of strings sorted by key in ascending order.               |
| `await storage.items()`                | Returns a list of `(key, value)` tuples sorted by key in ascending order. |
| `await storage.count()`                | Returns the number of key-value pairs.                                    |

Access `self.context.storage` through a plugin's context, such as in
`initialize()` or a message handler. The storage handle stays bound to its
plugin across awaits and callbacks.

The legacy `self.get_kv_data(key, default)`, `self.put_kv_data(key, value)`, and
`self.delete_kv_data(key)` methods share the same data as
`self.context.storage`, so no migration is needed.

## File Storage

Persistent files belong under `data/plugin_data/{plugin_name}/`, not in the
plugin source directory. The `PluginContext.storage.data_directory()` capability
creates and returns the current plugin's absolute data-directory `Path`:

```python
from astrbot.api.star import Star


class Main(Star):
    async def initialize(self) -> None:
        plugin_data_path = self.context.storage.data_directory()
        cache_path = plugin_data_path / "cache.json"
```

Call the no-argument form from a plugin module or plugin class method so AstrBot
can identify the calling plugin. Code in a shared module that cannot be
identified automatically may pass the plugin name explicitly:

```python
plugin_data_path = self.context.storage.data_directory("astrbot_plugin_example")
```

Plugin updates and reinstalls do not overwrite this directory. If a plugin
opens database connections or files, or starts background writers, close or
stop those resources explicitly in `terminate()`.
