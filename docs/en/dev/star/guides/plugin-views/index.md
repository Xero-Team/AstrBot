---
outline: deep
---

# Plugin Views

A plugin can provide a custom interface inside a chat card through an
interactive message view, and send user operations back to Python through
`@filter.ui_action`. The current Xero-Team fork supports only the
`chat_message` target: views render as cards in the WebChat message stream, and
other platforms receive the fallback text.

| Interface                                          | `target`       | Use cases                            | Entry point                                                             |
| -------------------------------------------------- | -------------- | ------------------------------------ | ----------------------------------------------------------------------- |
| [Interactive message component](./chat-message.md) | `chat_message` | Result lists, pickers, confirmations | A command, message handler, or local tool returns `event.view_result()` |

Standalone plugin pages such as settings panels, management pages, and logs use
[Plugin Dashboard Extension Development Guide](../../plugin-dashboard-extension.md).
This fork does not provide workbenches, resident pages, or a plugin Bridge Web
API.

## Register a View

Declare views under the top-level `views` key of `metadata.yaml`. `name` is
unique within the plugin, and the entry point is an explicitly declared ES
module rather than an `index.html` file. Python only creates cards, handles
actions, and provides display data.

```yaml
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

### Field Constraints

- `name` must match `^[a-z][a-z0-9-]{0,47}$` and be unique within the plugin.
- `target` accepts only `chat_message`, which is also the default.
- `title` is optional and at most 80 characters; `description` is optional and
  at most 500 characters. Both provide default view labels.
- `version` defaults to `1` and must be an integer greater than or equal to `1`.
  It represents the data and action contract version. After an incompatible
  upgrade, old cards fall back to text and are not migrated automatically;
  style-only changes do not need a version bump.
- `actions` lists the actions the view may invoke and defaults to empty. Action
  IDs cannot repeat and must match `^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$`.
  Colons are not allowed; prefix IDs with your plugin name and use dots, for
  example `view_demo.increment`.
- `module` is a `.js` or `.mjs` entry path relative to the plugin root; `styles`
  is an optional list of unique `.css` files. `icon` is optional and is not
  rendered by the current message card.
- `assets_manifest` points to a Protocol v1 asset manifest such as
  `views/counter/assets.v1.json`, with the shape
  `{"version":1,"files":[{"path","sha256","size"}]}`. Both `module` and `styles`
  must appear in the manifest.
- View frontends follow the Protocol v1 asset rules in the
  [Plugin Dashboard Extension Development Guide](../../plugin-dashboard-extension.md):
  paths must be plain relative paths; each file is limited to 16 MiB, each view
  to 32 MiB total and 256 files; allowed suffixes are
  `.js .mjs .css .json .png .jpg .jpeg .gif .webp .ico .woff .woff2 .ttf`; SVG,
  WASM, and source maps are not served; plugin loading and every asset read
  verify `size` and `sha256` and fail closed on any mismatch.
- `views` does not require `requires.dashboard_extension: 1` or `dashboard`.
  If a plugin declares `requires`, it must still declare `dashboard` under the
  Protocol v1 rules. Unknown fields, duplicate names, invalid action IDs, or an
  invalid asset manifest make plugin loading fail.

## Choose an Interaction Model

- **Message cards**: the frontend invokes actions through the host-injected
  `window.AstrBotChatView`, and Python receives them with `@filter.ui_action`
  and replaces the snapshot with `event.view_result(data=...)`. See
  [Interactive message component](./chat-message.md).
- **Portable buttons**: `ActionRow`, `Button`, and `@filter.button_action` form
  an independent message component and callback mechanism that does not pass
  through the view host. See [Interactive Buttons](../send-message.md#interactive-buttons).
- **Dashboard standalone pages**: use
  [Plugin Dashboard Extension](../../plugin-dashboard-extension.md).

::: details Documentation entry changes

| Previous entry                               | Current entry                       |
| -------------------------------------------- | ----------------------------------- |
| ChatUI interactive cards (`chatui-views.md`) | Interactive message component above |

Old links redirect to the new page.
:::
