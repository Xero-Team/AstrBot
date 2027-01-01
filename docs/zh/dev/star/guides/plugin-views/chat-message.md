---
outline: deep
---

# 交互式消息组件

> [!NOTE]
> 本 fork 的消息卡片只在 WebChat 中渲染，不支持工作台、常驻页面或插件 Bridge Web API。

插件可以在 WebChat 消息流中创建自定义卡片，并通过受限 iframe 内的前端脚本渲染界面。命令、消息事件处理器、UI 回调和本地 LLM 工具都可以返回 `event.view_result()`，不要求先经过 tool call。

当前只有 WebChat 平台适配器启用卡片渲染（`support_ui_interaction`）。其他平台会收到 `text` 文字回退，卡片状态不会写入持久化存储。

## 注册并创建组件 {#register-and-create}

目录结构：

```text
astrbot_plugin_view_demo/
├── metadata.yaml
├── main.py
└── views/
    └── counter/
        ├── app.js
        ├── style.css
        └── assets.v1.json
```

在 `metadata.yaml` 的顶层 `views` 中声明视图，并把 `module`、`styles` 列进 Protocol v1 资产清单：

```yaml
name: astrbot_plugin_view_demo
display_name: View Demo
author: Xero-Team
version: 1.0.0
desc: Example interactive message view plugin
astrbot_version: '>=4.26.6'
views:
  - name: counter
    target: chat_message
    title: Counter
    description: Example interactive counter
    version: 1
    actions:
      - view_demo.increment
    module: views/counter/app.js
    styles:
      - views/counter/style.css
    assets_manifest: views/counter/assets.v1.json
```

`assets.v1.json` 是该视图可访问静态文件的完整清单：

```json
{
  "version": 1,
  "files": [
    {
      "path": "views/counter/app.js",
      "sha256": "fe0511cf358cb7b0aed98d9c03a926576077d364331bff4cf0e4c3d3821bce72",
      "size": 925
    },
    {
      "path": "views/counter/style.css",
      "sha256": "7a485b17b3e282d37fe687df4392bd92e82f364322de9b4f836b0ea5b1a90221",
      "size": 86
    }
  ]
}
```

`sha256` 必须是文件原始字节的 64 位小写十六进制摘要，`size` 必须是精确字节数；每次修改前端文件后都要重新生成清单。路径、后缀、单文件和总大小限制沿用 [Plugin Dashboard Extension 开发指南](../../plugin-dashboard-extension.md) 中 Protocol v1 的资产规则。字段约束见[插件可视化视图](./index.md)。

`main.py`：

```python
from pydantic import BaseModel, ConfigDict, Field

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star


class IncrementInput(BaseModel):
    """Validated increment submitted by the user."""

    model_config = ConfigDict(extra="forbid", strict=True)
    amount: int = Field(ge=1, le=10)


class ViewDemo(Star):
    """Demonstrate a card created directly from a command."""

    @filter.command("counter")
    async def counter(self, event: AstrMessageEvent):
        """Create a counter card.

        Args:
            event: Incoming command event.

        Yields:
            A newly created card.
        """
        yield event.view_result(
            name="counter",
            data={"count": 0},
            text="计数器已创建，当前值为 0。",
        )

    @filter.ui_action("view_demo.increment")
    async def increment(self, event: AstrMessageEvent):
        """Increment the card without calling the model.

        Args:
            event: Authenticated interaction event.

        Yields:
            A replacement snapshot for the current card.
        """
        interaction = event.get_ui_interaction()
        if interaction is None:
            return
        payload = IncrementInput.model_validate(interaction.data)
        yield event.view_result(
            data={"count": interaction.view.data["count"] + payload.amount},
        )
```

`event.view_result()` 的参数：

| 参数    | 含义                                                       |
| ------- | ---------------------------------------------------------- |
| `data`  | 完整的显示快照，必须是可 JSON 序列化的对象，最大 1 MiB     |
| `name`  | 创建卡片时传入已注册的视图名；省略表示更新当前回调所属卡片 |
| `text`  | 新建卡片的文字回退，也是工具返回给模型的文本               |
| `title` | 新建卡片的显示标题，最长 200 个字符                        |

每次提供 `name` 都创建一张新卡片，必须同时提供非空 `text`，用于不支持卡片的平台及加载失败时的文字回退。省略 `name` 只更新当前 UI 回调所属的卡片，不能携带 `text` 或 `title`，普通事件也不能省略 `name`。更新是整体替换快照，不能依赖对旧 `data` 的原地修改。

本地 LLM 工具也可以直接返回相同结果：

```python
@filter.llm_tool(name="open_counter")
async def open_counter(self, event: AstrMessageEvent):
    """Open an interactive counter.

    Returns:
        A new card and a text result for the model.
    """
    return event.view_result(
        name="counter",
        data={"count": 0},
        text="计数器已创建。",
    )
```

工具只能创建具名卡片，不能更新已有 UI 交互，否则会报错。工具返回的 `text` 进入模型上下文，`data` 默认不进入。普通事件创建卡片时不会因此触发模型调用。

核心把新卡片转为出站 `InteractiveView`，把经过认证的用户操作转为入站 `UIInteraction`；两者都可以从 `astrbot.api.message_components` 导入。需要在 Python 中引用声明和结果类型时，从 `astrbot.api.interactive_ui` 导入 `ViewSpec` 和 `ViewResult`。自定义平台适配器若要支持卡片渲染，需在注册参数和事件元数据中声明 `support_ui_interaction`，并自行实现该平台的渲染与操作认证；本 fork 只有 WebChat 实现。未启用的平台使用文字回退。

## 显示数据并提交操作 {#frontend}

AstrBot 为卡片生成固定安全 Shell，加载 `window.AstrBotChatView` SDK、视图 `module` 和 `styles`，再把 Shell 放入 `sandbox="allow-scripts"` 的 iframe。Shell 的 CSP 禁止外部网络、内联脚本、表单提交和子 frame，插件前端不能读取 Dashboard DOM、Cookie、浏览器存储或认证信息。所有脚本、样式、图片和字体都必须通过 `assets_manifest` 随插件分发。

`app.js`：

```javascript
const view = window.AstrBotChatView;
const context = await view.ready();

const root = document.querySelector('#astrbot-chat-view-root');
const output = document.createElement('p');
const button = document.createElement('button');
button.type = 'button';
button.textContent = 'Add one';
const error = document.createElement('p');
error.setAttribute('role', 'alert');
root.append(output, button, error);

function render(current) {
  output.textContent = `Count: ${current.data.count}`;
  document.documentElement.lang = current.locale;
  document.documentElement.dataset.theme = current.theme.mode;
}

render(context);
view.onUpdate(render);

button.addEventListener('click', async () => {
  button.disabled = true;
  error.textContent = '';
  try {
    await view.invoke('view_demo.increment', { amount: 1 });
  } catch (failure) {
    error.textContent = failure.message;
  } finally {
    button.disabled = false;
  }
});
```

`views/counter/style.css`：

```css
body {
  padding: 12px;
  background: transparent;
}

button {
  padding: 6px 12px;
}
```

SDK 冻结暴露以下方法：

| 方法                     | 说明                                                                     |
| ------------------------ | ------------------------------------------------------------------------ |
| `ready()`                | 等待宿主握手和第一次上下文，返回当前上下文；协议失败或视图销毁时 reject  |
| `getContext()`           | 读取当前上下文，尚未连接时为 `null`                                      |
| `invoke(actionId, data)` | 调用已声明的 action，回调完成并提交状态后 resolve 回执                   |
| `onUpdate(listener)`     | 监听快照和上下文更新；注册时如果已有上下文会立即调用一次，并返回取消函数 |
| `dispose()`              | 主动关闭当前视图连接                                                     |

上下文固定包含这些字段：

| 字段                                  | 含义                                                         |
| ------------------------------------- | ------------------------------------------------------------ |
| `protocol_version`                    | 当前为 `1`                                                   |
| `view_id` / `instance_id`             | 卡片实例 ID 与本次宿主连接 ID                                |
| `plugin_name` / `plugin_display_name` | 插件标识与显示名                                             |
| `view_name` / `title`                 | 视图注册名与当前标题                                         |
| `revision` / `data`                   | 当前修订号与显示快照                                         |
| `text`                                | 卡片的文字回退                                               |
| `expires_at`                          | 宿主会话的绝对过期时间                                       |
| `locale`                              | 当前 Dashboard 语言                                          |
| `theme`                               | 主题对象，固定包含 `mode`、`is_dark`、`primary`、`secondary` |
| `actions`                             | 视图声明允许调用的 action ID 列表                            |

宿主不会注入 `--astrbot-color-*` CSS 变量；请从 `context.theme` 读取颜色并自行设置样式。语言和主题变化会通过 `onUpdate` 重新发送上下文，不改变 `revision`，也不会触发聊天生成。

`invoke()` 返回的 Promise 在回调结束、状态提交后 resolve 为回执。回执带有 `snapshot` 时，SDK 会先应用新的 `data` 和 `revision` 再 resolve；错误时 reject 的 `Error` 带有 `code`、`message` 和 `retryable` 字段。SDK 最多同时保留 8 个待处理请求，action 参数 JSON 最大 64 KiB，请求 150 秒无结果会以 `ACTION_OUTCOME_UNKNOWN` 结束。视图应处理 `not_ready`、`request_rejected`、`INVALID_INPUT`、`ACTION_OUTCOME_UNKNOWN` 等错误并向用户显示 `message`，不要自行构造登录请求或 Dashboard API 调用。宿主在协议错误、iframe 重载或会话过期后会将卡片转为不可用并显示回退文字。

`ViewResult` 的 `text` 与 `title` 约束同样适用于回调中新建卡片。文档示例里的 action ID 使用插件前缀加点号，必须符合[插件可视化视图](./index.md)中的 `ACTION_ID_RE` 规则。

## 交互数据与回复 {#interaction-contract}

`event.get_ui_interaction()` 返回当前 UI 交互；普通消息事件和便携按钮事件返回 `None`。

| 字段                    | 含义                                         |
| ----------------------- | -------------------------------------------- |
| `action_id`             | 动作名，例如 `view_demo.increment`           |
| `interaction_id`        | 本次操作的标识，同请求重试时保持不变         |
| `data`                  | 用户本次提交的参数，需要插件自行校验         |
| `source`                | 当前为 `view`                                |
| `source_message_id`     | 来源消息 ID；消息尚未落盘时可能为空          |
| `view.id` / `view.name` | 卡片实例 ID 与注册名称                       |
| `view.version`          | 卡片契约版本                                 |
| `view.revision`         | 当前数据的修订号                             |
| `view.data`             | 后端读取的已保存快照，不由本次客户端请求提供 |

操作者、会话和平台仍通过 `AstrMessageEvent` 读取。`view.data` 应视为只读快照，更新通过 `event.view_result(data=...)` 完整替换。状态数据最大 1 MiB，操作参数最大 64 KiB，两者都必须可以 JSON 序列化。

回调还可以 `yield event.plain_result(...)`、`yield event.chain_result(...)`，或显式 `yield event.request_llm(prompt="...")`。提供 `name` 时，回调也可以创建另一张卡片。一个交互处理器链最多更新原卡片一次、请求模型一次。原卡片更新与模型请求先暂存，正常结束后才提交；回调已经发送的消息或外部副作用不会自动回滚。处理阶段预算是 120 秒。

`@filter.ui_action()` 不传动作 ID 时匹配当前插件的所有视图操作，不会接收其他插件或便携按钮事件。插件加载时不会检查 `views[].actions` 是否有对应处理器；缺少处理器时该操作会收到失败回执。便携按钮使用独立的 `@filter.button_action`，详见[交互按钮](../send-message.md#交互按钮)。

回执和公开错误由处理阶段生成，错误信息经过脱敏：

- 处理器抛出 Pydantic `ValidationError` 时为 `INVALID_INPUT`，消息为 `Invalid action input.`。
- 处理器抛出其他异常时为 `ACTION_FAILED`，消息为 `The plugin action failed.`。
- 没有激活的处理器、超时、重复更新或重复请求模型时为 `ACTION_FAILED`，消息为 `The plugin action failed or timed out.`。
- 处理阶段未确认交互时由 pipeline 补发 `ACTION_FAILED`，消息为 `The action was not completed.`；分发失败时为 `The action could not be dispatched.`。

回执形状为 `{view_id, interaction_id, error, snapshot}`，`snapshot` 包含提交后的 `data` 和 `revision`。错误场景不会更新 `data` 或 `revision`。

## 历史、并发与限制 {#persistence-and-boundaries}

- 主聊天、独立聊天和 thread 使用同一个卡片渲染组件。重新打开历史消息读取已保存的卡片快照，不会重新执行命令、工具或回调。
- 卡片状态和操作回执保存在主 SQLite 数据库（`data/astrbot.db`）的 `interactive_views` 和 `interactive_view_actions` 表中，AstrBot 备份会包含它们。
- 卡片实例绑定到第一条保存它的消息；把同一卡片 ID 发到其他会话时显示文字回退。来源消息被删除或改写后，该卡片不再可操作。删除会话或 thread 时会同步清理对应卡片与交互记录。
- `version` 表示数据与动作契约版本，兼容的样式调整不需要递增；升级为不兼容版本后，旧卡片回退为文字，不自动迁移。成功更新数据后 `revision` 自动递增。
- 只有会话所有者可以操作。后端同时检查来源消息、插件是否启用、会话插件配置和动作白名单；插件仍须检查自己的业务权限。
- 同一实例的后端操作串行保留执行权；旧 `revision` 返回 `REVISION_CONFLICT` 并附带当前快照，SDK 会先同步最新快照再报告错误。已完成的相同 `interaction_id` 请求返回已记录的回执；相同 ID 携带不同输入会被拒绝为 `INVALID_INPUT`。新点击应使用新的 `interaction_id`，外部副作用应使用 `interaction_id` 做业务幂等。
- 断线或进程中断后不会自动重跑未知结果的操作。当前不提供后台任务推送、旧前端 bundle 归档、执行中动作的自动恢复；模型生成沿用现有运行管理，不承诺进程重启后自动重新生成。
- 宿主为卡片会话签发作用域受限的 Cookie，路径为对应会话 URL，`HttpOnly` 且 `SameSite=Strict`。会话空闲 2 小时、绝对 12 小时过期，单用户最多 32 个、全局最多 512 个；用户登出会撤销其会话。会话过期后卡片转为不可用并显示回退文字。

## HTTP 接口 {#http-api}

以下接口均要求 `chat` scope，并已登记在 OpenAPI 规范中：

- `GET /api/v1/chat/views/{view_id}`：读取已授权卡片快照并创建宿主会话。返回 `id`、`name`、`title`、`description`、`target`、`data`、`revision`、`text`、`actions`、`plugin` 和 `session` 等字段，同时设置卡片会话 Cookie，响应带 `Cache-Control: no-store`。
- `POST /api/v1/chat/views/{view_id}/actions`：提交 `ViewActionRequest`（`action_id`、`interaction_id`、`expected_revision`、`data`）。`action_id` 必须出现在视图声明的 `actions` 中。重复提交已接受的相同请求会直接返回 JSON 回执；新请求以 SSE 流返回聊天运行结果，流中包含 `ui_action_result` 回执，若回调请求了模型，模型回答会继续在同一流中输出。
- `GET /api/v1/chat/views/{view_id}/actions/{interaction_id}`：读取已接受操作的回执，不重复执行插件代码。

错误响应为 `{code, message}`，`REVISION_CONFLICT` 还会附带当前 `snapshot`。状态码映射：`REVISION_CONFLICT`、`ACTION_IN_PROGRESS`、`ACTION_OUTCOME_UNKNOWN` 为 409；`VIEW_UNAVAILABLE`、`ACTION_NOT_FOUND` 为 404；`INVALID_INPUT` 为 422；其余（如 `FORBIDDEN`、`ACTION_NOT_ALLOWED`、`ACTION_FAILED`）为 403。

宿主还提供 `/api/chat-views/v1/` 下的 SDK、Shell 和 bundle 资源路由供 iframe 使用，它们不进入 OpenAPI，也不是插件可调用的 API。插件前端应通过 SDK 交互，不要自行拼接这些地址或自行构造认证请求。
