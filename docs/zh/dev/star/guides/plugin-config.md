# 插件配置

Star 可以在插件根目录提供 `config.schema.json`。AstrBot 会根据 schema 创建插件配置文件、在 WebUI 渲染表单，并在插件实例化时注入 `AstrBotConfig`。

旧插件仍可使用 `_conf_schema.json`。两个文件同时存在时，AstrBot 只读取 `config.schema.json`。改名不会改变用户配置的保存位置；需要兼容仅支持旧文件名的 AstrBot 版本时，保留旧文件名即可。

Schema 文件必须是**严格 JSON**，不能包含注释、尾随逗号或 Python 的 `True` / `False`。

## 最小 schema

```json
{
  "token": {
    "description": "Service token",
    "type": "string",
    "obvious_hint": true
  },
  "timeout": {
    "description": "Request timeout in seconds",
    "type": "int",
    "default": 30,
    "slider": {
      "min": 1,
      "max": 120,
      "step": 1
    }
  },
  "advanced": {
    "description": "Advanced settings",
    "type": "object",
    "items": {
      "enabled": {
        "type": "bool",
        "default": false
      }
    }
  }
}
```

## 支持的类型

当前运行时支持：

| `type`          | 默认值  | WebUI / 存储语义                           |
| --------------- | ------- | ------------------------------------------ |
| `string`        | `""`    | 单行字符串。                               |
| `text`          | `""`    | 多行文本。                                 |
| `int`           | `0`     | 整数；可配 `slider`。                      |
| `float`         | `0.0`   | 浮点数；可配 `slider`。                    |
| `bool`          | `false` | 开关。                                     |
| `list`          | `[]`    | JSON 数组；可用 `items` 描述对象数组元素。 |
| `file`          | `[]`    | 上传文件后保存相对路径字符串列表。         |
| `object`        | `{}`    | 嵌套对象，必须提供 `items`。               |
| `dict`          | `{}`    | 开放式键值对象，可在 WebUI 中编辑。        |
| `template_list` | `[]`    | 从预定义模板创建的对象列表。               |

`dict` 是开放式键值对象。WebUI 会提供键值编辑器；使用 `items: {}` 可编辑任意键值，需要预置字段和类型时可以增加 `template_schema`。如果插件需要固定的结构化 schema，应使用明确 `items` 的 `object`。除编辑器元数据外的值校验仍由插件负责。

## 通用元数据

- `description`：字段名称或简短说明。
- `hint`：补充帮助文本。
- `obvious_hint`：让 hint 在表单中醒目显示。
- `default`：明确默认值；类型必须与 `type` 一致。
- `invisible`：从 WebUI 隐藏，但仍存在于配置中。
- `collapsed`：仅对 `object` 字段生效。插件配置页中每个 `object` 分组都可以从标题展开或折叠；`collapsed: true` 让分组默认折叠（只显示标题和 hint），省略则默认展开。详见[可折叠配置分组](#可折叠配置分组)。
- `secret`：仅对 `string` 和字符串 `list` 生效。为 `true` 时，管理面板会遮罩该值，并允许用户临时显示。此选项只影响界面，不会加密配置文件。
- `options`：字符串/数值选项列表，渲染为选择器。
- `labels`：与 `options` 一一对应的显示文本；可通过[插件国际化](./plugin-i18n)中的 `labels` 数组翻译。
- `subtitles`：与 `options` 一一对应的副标题文本；可通过[插件国际化](./plugin-i18n)中的 `subtitles` 数组翻译。
- `slider`：只用于 `int` / `float`，对象包含 `min`、`max`、`step`。
- `editor_mode`、`editor_language`、`editor_theme`：为文本/结构化输入启用代码编辑器。
- `_special`：使用 AstrBot 提供的动态选择器。

在 WebUI 编辑插件配置时，已修改且可写的字段可恢复为此 schema 默认值。该控件只用于插件配置，不会出现在 Core 设置中。`object` 类型会从 `items` 递归构造恢复值，object 自身的 `default` 不会覆盖这一结构；未知类型和 `readonly` 字段不会显示恢复控件。

### 可折叠配置分组

插件配置页中每个 `object` 分组都可以从标题折叠：点击标题即可展开或折叠（聚焦后按 Enter / 空格也可以）。折叠状态只按分组记忆在当前页面实例中：切换配置、重新打开对话框或在页面内跳转时保留，刷新或重新打开页面后重新按 schema 默认值显示。嵌套分组各自独立折叠。

分组默认**展开**。对于子项较多或属于“通常不需要改动”的高级设置，可以加 `"collapsed": true` 让它默认折叠，只保留标题和 hint：

```json
{
  "advanced": {
    "description": "高级设置",
    "hint": "保持默认通常即可。",
    "type": "object",
    "collapsed": true,
    "items": {
      "concurrency": {
        "description": "并发数",
        "type": "int",
        "default": 4
      },
      "timeout": {
        "description": "超时（秒）",
        "type": "int",
        "default": 30
      }
    }
  }
}
```

没有 `collapsed` 的分组同样可以折叠，只是默认展开。注意最外层的插件配置对象本身不可折叠，需要在嵌套分组上设置 `collapsed` 才能看到效果。

插件可稳定使用的常见 `_special` 值包括：

- `select_provider`（对话）、`select_provider_stt`、`select_provider_tts`、`select_provider_classifier`、`select_provider_embedding`、`select_provider_rerank`：返回 Provider ID 字符串；
- `select_prompt`：返回 Prompt ID 字符串；
- `select_knowledgebase`：返回知识库 ID 列表，对应字段应为 `list`；
- `sender_id`：打开可搜索的用户选择器并返回用户 ID，使用 `type: list`、`default: []`；
- `umo`：打开可搜索的会话来源选择器，单个 UMO 使用 `type: string`，多个使用 `type: list`。

例如：

```json
{
  "users": {
    "description": "选中的用户",
    "type": "list",
    "default": [],
    "_special": "sender_id"
  },
  "sources": {
    "description": "会话来源",
    "type": "list",
    "default": [],
    "_special": "umo"
  }
}
```

只有唤醒机器人时记录过的用户可被搜索，历史消息不会回填。会话来源按最近一次对话、别名或发送者更新时间排序。两个选择器都支持 `readonly`，并允许手动填写未记录的 ID。`umo` 选择器接受宿主组件传入的可选平台实例过滤，但插件配置暂不开放该过滤。

Core 内部还使用其他 `_special` 值，但它们不是插件 SDK 契约，不要从核心配置复制。

## 敏感配置项

API Key、访问令牌和密码等敏感字符串应设置 `"secret": true`。管理面板会默认遮罩输入内容，并提供临时显示或隐藏的按钮。字符串列表同样支持该字段：

```json
{
  "api_key": {
    "description": "API Key",
    "type": "string",
    "default": "",
    "secret": true
  },
  "backup_api_keys": {
    "description": "备用 API Key",
    "type": "list",
    "default": [],
    "secret": true
  }
}
```

`secret` 不会改变插件读取到的数据类型或内容。它只负责管理面板中的显示遮罩，配置值仍会原样保存在插件配置文件中，因此插件不应记录、回显或主动暴露这些值。

## 文件上传字段

```json
{
  "reference_files": {
    "type": "file",
    "description": "Reference documents",
    "default": [],
    "file_types": ["pdf", "txt", "md"]
  }
}
```

上传结果不是绝对路径，而是类似下面的字符串列表：

```json
{
  "reference_files": ["files/reference_files/guide.pdf"]
}
```

文件保存在 `data/plugin_data/<plugin-root>/files/<config-key>/`。路径会经过目录和扩展名校验，单文件上限当前为 500 MiB。插件中用公开存储入口解析：

```python
absolute_path = self.context.storage.data_directory() / config["reference_files"][0]
```

不要把上传路径当作 URL，也不要绕过相对路径校验访问其他插件的数据。

## `template_list`

`template_list` 适合让用户从多个固定结构中添加任意数量的条目：

```json
{
  "endpoints": {
    "type": "template_list",
    "description": "Endpoints",
    "templates": {
      "http": {
        "name": "HTTP endpoint",
        "display_item": "name",
        "items": {
          "name": {
            "type": "string",
            "default": ""
          },
          "url": {
            "type": "string",
            "default": "https://example.com"
          },
          "timeout": {
            "type": "int",
            "default": 30
          }
        }
      }
    }
  }
}
```

保存值包含模板标识：

```json
{
  "endpoints": [
    {
      "__template_key": "http",
      "name": "primary",
      "url": "https://example.com",
      "timeout": 30
    }
  ]
}
```

- `display_item` 指向一个用于折叠列表标题的字段，也支持 `meta.name` 形式的嵌套路径。
- `hide_hint_in_list: true` 只隐藏条目折叠列表中的模板 hint。
- 每个模板都必须有 `items`，保存值会按所选模板递归校验。

## 在插件中接收配置

```python
from astrbot.api import AstrBotConfig
from astrbot.api.star import PluginContext, Star


class Main(Star):
    def __init__(self, context: PluginContext, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config

    async def initialize(self) -> None:
        timeout = int(self.config["timeout"])
        # Initialize clients with validated configuration.
        _ = timeout
```

插件配置文件名取自插件目录的 root name，保存为 `data/config/<root-name>_config.json`，不是 metadata 中任意显示名称。WebUI 保存后会校验数据、写入配置并重载插件；因此所有 client、任务和文件都必须在 `terminate()` 中正确清理。

插件确实需要在异步处理器中更新配置时，可以修改 `self.config` 后 `await self.config.save_config_async()`。不要在每条消息中频繁写盘，也不要把运行状态、缓存或用户数据塞进配置；这些数据应放入 [插件存储](./storage)。

## Schema 更新规则

加载新版本时，AstrBot 会按 schema 补齐缺失默认值、调整结构，并移除已经不存在的字段。发布 schema 变更时：

1. 保持同一键的类型稳定，或在插件初始化中执行明确迁移；
2. 不要依赖已经从 schema 删除的隐藏字段继续保存数据；
3. 用真实 JSON 解析 `config.schema.json`；
4. 在空配置、旧配置和 WebUI 保存/重载三条路径上测试；
5. secret 字段不要写入日志、示例或错误详情。
