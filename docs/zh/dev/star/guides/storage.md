# 插件存储

## 简单 KV 存储

插件通过 `self.context.storage` 持久化键值对。每个插件有独立的存储空间，同一插件的所有会话共享这份数据。如果要按会话保存状态，可以把 `event.unified_msg_origin` 放进键名。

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
        yield event.plain_result("欢迎回来！" if greeted else "你好！")
```

| 方法                                   | 行为                                              |
| -------------------------------------- | ------------------------------------------------- |
| `await storage.get(key, default=None)` | 读取值。只有键不存在时才返回 `default`。          |
| `await storage.set(key, value)`        | 用字符串作为键，写入或覆盖一个 JSON 值。          |
| `await storage.delete(key)`            | 删除指定的键值对。                                |
| `await storage.has(key)`               | 判断键是否存在。已存入 `None` 的键仍返回 `True`。 |
| `await storage.clear()`                | 清空当前插件的全部 KV 数据，涵盖所有会话。        |
| `await storage.keys()`                 | 返回按键名升序排列的字符串列表。                  |
| `await storage.items()`                | 返回按键名升序排列的 `(key, value)` 元组列表。    |
| `await storage.count()`                | 返回键值对总数。                                  |

在插件的 `self.context` 中访问 `storage`，例如在 `initialize()` 或消息处理器中。这个存储句柄会持续绑定所属插件，可跨 `await` 和其他回调使用。

原有的 `self.get_kv_data(key, default)`、`self.put_kv_data(key, value)` 和 `self.delete_kv_data(key)` 与 `self.context.storage` 共用同一份数据，无需迁移。

## 文件存储

持久化文件应写入 `data/plugin_data/{plugin_name}/`，不要写入插件源码目录。通过
`PluginContext.storage.data_directory()` 能力可以创建并返回当前插件的绝对数据目录
`Path`：

```python
from astrbot.api.star import Star


class Main(Star):
    async def initialize(self) -> None:
        plugin_data_path = self.context.storage.data_directory()
        cache_path = plugin_data_path / "cache.json"
```

建议从插件模块或插件类方法中调用无参数版本，以便 AstrBot 根据调用方识别插件。
如果代码位于无法自动识别的共享模块，可以显式传入插件名：

```python
plugin_data_path = self.context.storage.data_directory("astrbot_plugin_example")
```

插件更新或重装不会覆盖该目录。插件若创建数据库连接、打开文件或启动后台写入任务，
应在 `terminate()` 中显式关闭或停止相关资源。
