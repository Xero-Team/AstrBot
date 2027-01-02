---
outline: deep
---

# 插件可视化视图

插件可以通过交互式消息视图在聊天卡片中提供自定义界面，并通过 `@filter.ui_action`
将用户操作交回 Python 处理。当前 Xero-Team fork 只支持 `chat_message` 目标：视图出现在
WebChat 消息流中的卡片里，其他平台使用文字回退。

| 界面                                | `target`       | 适用场景                   | 打开方式                                             |
| ----------------------------------- | -------------- | -------------------------- | ---------------------------------------------------- |
| [交互式消息组件](./chat-message.md) | `chat_message` | 结果列表、选择器、确认表单 | 命令、消息处理器或本地工具返回 `event.view_result()` |

独立插件页面（设置面板、管理页、日志页）使用
[Plugin Dashboard Extension 开发指南](../../plugin-dashboard-extension.md)。本 fork 不提供
工作台、常驻页面或插件 Bridge Web API。

## 注册视图

在 `metadata.yaml` 顶层用 `views` 声明视图。`name` 在插件内唯一；入口是显式声明的 ES
module，不需要 `index.html`。Python 只负责创建卡片、处理 action 和提供显示数据。

```yaml
views:
  - name: counter
    target: chat_message
    title: Counter
    description: 示例交互计数器
    version: 1
    actions:
      - view_demo.increment
    module: views/counter/app.js
    styles:
      - views/counter/style.css
    assets_manifest: views/counter/assets.v1.json
```

### 字段约束

- `name` 必须匹配 `^[a-z][a-z0-9-]{0,47}$`，同一插件内不能重复。
- `target` 目前只接受 `chat_message`，默认值也是 `chat_message`。
- `title` 可选，最长 80 个字符；`description` 可选，最长 500 个字符。两者是视图默认文案。
- `version` 默认为 `1`，必须是大于等于 `1` 的整数。它表示数据和 action 契约版本；
  不兼容升级后旧卡片回退到文字，不自动迁移；仅样式调整不需要递增。
- `actions` 声明该视图允许调用的 action，默认为空。action ID 不能重复，必须匹配
  `^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$`；冒号不在允许字符内，建议使用插件前缀加点号，
  例如 `view_demo.increment`。
- `module` 是相对于插件根目录的 `.js` 或 `.mjs` 入口；`styles` 是可选的 `.css` 列表，
  不能重复。`icon` 是可选字段，当前消息卡片不渲染图标。
- `assets_manifest` 指向 Protocol v1 资产清单，例如 `views/counter/assets.v1.json`，格式为
  `{"version":1,"files":[{"path","sha256","size"}]}`。`module` 和 `styles` 都必须出现在
  清单中。
- 视图前端沿用 [Plugin Dashboard Extension 开发指南](../../plugin-dashboard-extension.md)
  中 Protocol v1 的资产规则：路径必须是普通相对路径；单文件上限 16 MiB，每个视图总计
  32 MiB、最多 256 个文件；允许的后缀为
  `.js .mjs .css .json .png .jpg .jpeg .gif .webp .ico .woff .woff2 .ttf`；SVG、WASM 和
  source map 不会被服务；插件加载和每次读取都会校验 `size` 与 `sha256`，不一致即 fail
  closed。
- `views` 不要求同时声明 `requires.dashboard_extension: 1` 或 `dashboard`。如果插件还声明了
  `requires`，仍必须按 Protocol v1 规则同时声明 `dashboard`。声明出现未知字段、重复名称、
  非法 action 或不合法的资源清单时，插件加载失败。

## 选择交互方式

- **消息内卡片**：前端通过宿主注入的 `window.AstrBotChatView` 调用 action，Python 端用
  `@filter.ui_action` 接收，并用 `event.view_result(data=...)` 完整替换快照。详见
  [交互式消息组件](./chat-message.md)。
- **便携按钮**：`ActionRow`、`Button` 和 `@filter.button_action` 是独立的消息组件与回调机制，
  不经过视图宿主。详见[交互按钮](../send-message.md#交互按钮)。
- **Dashboard 独立页面**：使用
  [Plugin Dashboard Extension](../../plugin-dashboard-extension.md)。

::: details 文档入口调整

| 原入口                               | 当前入口                   |
| ------------------------------------ | -------------------------- |
| ChatUI 交互卡片（`chatui-views.md`） | 本节下的「交互式消息组件」 |

旧链接保留跳转。
:::
