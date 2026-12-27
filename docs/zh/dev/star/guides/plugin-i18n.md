# 插件国际化

插件可以在自己的目录下提供 `.astrbot-plugin/i18n/*.json`，让 WebUI 根据当前语言显示插件名称、描述和配置项文案。

## 消息回复语言

插件可通过 `await self.context.get_locale(event.unified_msg_origin)` 获取当前会话的系统语言，返回 `zh-CN` 或 `en-US`。原先的 `self.context.locale(...)` 改为异步调用。此接口读取该会话实际生效的配置档；省略 UMO 时使用当前消息的会话，没有当前消息时使用默认配置档。

用户在 **平台配置 → 基本 → 系统语言** 中设置 `platform_settings.locale`。缺失或不支持的语言值回退到 `zh-CN`；此项独立于 WebUI 界面语言。运行时翻译资源和格式化逻辑由插件自己维护，Core 仅提供语言查询接口。内置插件把运行时翻译放在各自的 `i18n.py` 模块或指令目录中。插件需要自行提供回复翻译，例如：

```python
locale = await self.context.get_locale(event.unified_msg_origin)
text = "操作成功。" if locale == "zh-CN" else "Operation successful."
yield event.plain_result(text)
```

## 目录结构

```text
your_plugin/
  metadata.yaml
  config.schema.json
  .astrbot-plugin/
    i18n/
      zh-CN.json
      en-US.json
```

AstrBot 仅支持 `zh-CN.json` 和 `en-US.json`。文件内容必须是 JSON object。

当当前语言没有对应翻译、某个字段缺失，或语言文件不存在时，AstrBot 会回退到默认文案：

- 插件名称、卡片短描述和描述回退到 `metadata.yaml` 中的 `display_name`、`short_desc`、`desc`。
- 配置项文案回退到 `config.schema.json` 中的 `description` 和 `hint`。

## 元数据

`metadata` 用于覆盖插件列表中的名称、卡片短描述和描述。

```json
{
  "metadata": {
    "display_name": "天气助手",
    "short_desc": "一句话天气查询。",
    "desc": "查询天气并提供出行建议。"
  }
}
```

## 配置项

`config` 用于覆盖 `config.schema.json` 中的配置文案。结构按配置项名称嵌套。

例如 `config.schema.json`：

```json
{
  "enable": {
    "description": "Enable",
    "type": "bool",
    "hint": "Whether to enable this plugin.",
    "default": true
  },
  "mode": {
    "description": "Mode",
    "type": "string",
    "options": ["fast", "safe"],
    "labels": ["Fast", "Safe"]
  }
}
```

对应 `.astrbot-plugin/i18n/zh-CN.json`：

```json
{
  "config": {
    "enable": {
      "description": "启用",
      "hint": "是否启用这个插件。"
    },
    "mode": {
      "description": "模式",
      "labels": ["快速", "安全"]
    }
  }
}
```

`options` 是配置保存值，不应翻译。`labels` 和 `subtitles` 可以在语言文件中使用数组，每项按索引对应 `options`。空数组视为未提供，回退到 schema 中的 `labels` / `subtitles`；`labels` 缺失或为空项时回退到保存值，`subtitles` 缺失或为空项时不显示。

## 指令回复

`commands` 用于运行时指令回复。通过 `context.i18n.t(event, message_key, **kwargs)` 读取，locale 顺序为 `event` extra `locale`、会话 preference `locale`、当前生效配置的系统语言，然后默认 `zh-CN`。缺键先回退 `en-US`，再回退到 key 本身。

```json
{
  "commands": {
    "variable.set.ok": "已为当前会话存储 {key}。使用 /variable unset 移除。"
  }
}
```

```python
text = await self.context.i18n.t(event, "variable.set.ok", key=key)
```

Python 源码不要写死用户可见中英混排。指令 handler 回复后应 `stop_event()`。

## 插件 Dashboard Pages

插件 Dashboard Pages（插件在 `pages/` 目录下提供的自定义 Web UI 页面）的标题和描述也可以通过 `pages` 字段翻译，按页面名称嵌套：

```json
{
  "pages": {
    "overview": {
      "title": "总览",
      "description": "查看插件的运行状态和统计信息。"
    }
  }
}
```

## 嵌套配置

如果 `config.schema.json` 中有 `object` 类型配置，翻译也按同样的字段结构继续嵌套。

```json
{
  "config": {
    "sub_config": {
      "name": {
        "description": "名称",
        "hint": "显示在消息中的名称。"
      }
    }
  }
}
```

## 模板列表

`template_list` 的模板名称和模板内字段也可以翻译。模板名称放在 `templates.<模板名>.name`，模板内字段继续往下嵌套。

```json
{
  "config": {
    "rules": {
      "description": "规则",
      "templates": {
        "default": {
          "name": "默认模板",
          "threshold": {
            "description": "阈值",
            "hint": "达到该值后触发规则。"
          }
        }
      }
    }
  }
}
```

## 完整示例

下面是一个真实配置项的英文翻译示例：

```json
{
  "metadata": {
    "display_name": "HAPI Vibe Coding Remote",
    "desc": "Connect to a HAPI service and control coding agent sessions from chat platforms."
  },
  "config": {
    "hapi_endpoint": {
      "description": "HAPI service URL",
      "hint": "Example: http://localhost:3006"
    },
    "output_level": {
      "description": "SSE delivery level",
      "hint": "silence: permission requests only; simple: plain text messages and system events; summary: recent N messages when a task completes; detail: all messages in real time"
    }
  }
}
```

## 约束

插件国际化只读取 `.astrbot-plugin/i18n` 目录。语言文件必须使用嵌套 JSON object，不支持点号扁平 key。只有 `zh-CN`、`en-US` 两种 locale；其他 locale，或单个文件超过 1 MiB、文件名 locale 为空或超过 32 个字符、JSON 无效或顶层不是 object 时，运行时会跳过该文件。

翻译叶子值应使用字符串。例外是 `labels` 和 `subtitles`，它们可以使用与配置 `options` 对齐的数组；其他数组和对象目前仍不是 WebUI 的稳定翻译值。
