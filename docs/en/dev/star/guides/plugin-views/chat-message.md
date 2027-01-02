---
outline: deep
---

# Interactive Message Component

Plugins can create custom cards in the WebChat message stream and render an interface with a
restricted iframe frontend bundled with the plugin. Commands, message event handlers, view action
handlers, and local LLM tools all create or update cards through `event.view_result()`, without
requiring a tool call first.

Only the WebChat platform adapter enables card rendering (`support_ui_interaction=True`) today.
Other platforms receive the `text` fallback, and cards are not persisted.

## Register and Create a Component {#register-and-create}

Directory layout:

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

Declare `views` at the top level of `metadata.yaml`:

```yaml
name: astrbot_plugin_view_demo
display_name: View Demo
author: Xero-Team
version: 1.0.0
desc: Interactive view demo
views:
  - name: counter
    target: chat_message
    title: Counter
    version: 1
    actions:
      - view_demo.increment
    module: views/counter/app.js
    styles:
      - views/counter/style.css
    assets_manifest: views/counter/assets.v1.json
```

`module` is a `.js` or `.mjs` entry, and `styles` is an optional list of `.css` files. Both must
appear in the content-addressed `assets.v1.json`. See [Plugin Views](./index.md) for field
constraints and asset validation rules.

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

`main.py`:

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
        yield event.view_result(
            name="counter",
            data={"count": 0},
            text="The counter was created with a value of 0.",
        )

    @filter.ui_action("view_demo.increment")
    async def increment(self, event: AstrMessageEvent):
        interaction = event.get_ui_interaction()
        if interaction is None:
            return
        payload = IncrementInput.model_validate(interaction.data)
        yield event.view_result(
            data={"count": interaction.view.data["count"] + payload.amount},
        )
```

`event.view_result()` takes keyword-only arguments:

| Argument | Meaning                                                                      |
| -------- | ---------------------------------------------------------------------------- |
| `name`   | Registered view name for creation; omit to update the handler's current card |
| `data`   | Complete replacement JSON display snapshot, up to 1 MiB                      |
| `text`   | Fallback text for a new card and the tool result returned to the model       |
| `title`  | Display title for a new card, up to 200 characters                           |

Providing `name` always creates a new card and requires non-empty `text`. Omitting `name` only
updates the card owned by the current view interaction and must not include `text` or `title`;
ordinary events without a `UIInteraction` cannot omit `name`. Updates replace the previous
`data` as a whole rather than merging fields.

Local LLM tools can return the same result directly:

```python
@filter.llm_tool(name="open_counter")
async def open_counter(self, event: AstrMessageEvent):
    """Open an interactive counter.

    Args:
        event: Incoming message event.
    """
    return event.view_result(
        name="counter",
        data={"count": 0},
        text="The counter was created.",
    )
```

Tools can only create named cards and cannot update an existing view interaction; doing so raises
an error. A tool's `text` enters the model context, while `data` does not by default. Creating a
card from an ordinary command or event does not trigger a model call.

The core converts new cards into outbound `InteractiveView` components and user operations into
inbound `UIInteraction` components; both are exported from `astrbot.api.message_components`.
Import `ViewSpec` and `ViewResult` from `astrbot.api.interactive_ui` when Python code needs the
declaration or result types. A custom platform adapter that renders cards must enable
`support_ui_interaction` in its platform registration
(`register_platform_adapter(..., support_ui_interaction=True)`) and event metadata.

## Display Data and Submit Actions {#frontend}

AstrBot generates a fixed safe Shell for the card, loads the host SDK `window.AstrBotChatView`, the
manifest's `module`, and its `styles`, then places the Shell in an iframe with
`sandbox="allow-scripts"`. The Shell's CSP allows only the content-addressed plugin bundle and the
fixed SDK, and blocks external network access, inline scripts, and subframes. Card frontends
cannot read Dashboard DOM, cookies, localStorage, or credentials. Every script, style, image, font,
and other runtime asset must be listed in `assets.v1.json`.

`views/counter/app.js` (matching the digest above):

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

`views/counter/style.css`:

```css
body {
  padding: 12px;
  background: transparent;
}

button {
  padding: 6px 12px;
}
```

The browser SDK exposes a frozen `window.AstrBotChatView`:

| Method                   | Description                                                                                                        |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------ |
| `ready()`                | Waits for the handshake and first context and resolves with it; rejects on failure or dispose                      |
| `getContext()`           | Returns the current context, or `null` before connecting                                                           |
| `invoke(actionId, data)` | Invokes a declared action and resolves with the receipt after the handler commits                                  |
| `onUpdate(listener)`     | Calls the listener immediately with the current context and subscribes to updates; returns an unsubscribe function |
| `dispose()`              | Releases the port, rejects pending requests, and notifies the host                                                 |

The context always contains these fields:

| Field                                 | Meaning                                                                 |
| ------------------------------------- | ----------------------------------------------------------------------- |
| `protocol_version`                    | Currently `1`                                                           |
| `view_id` / `instance_id`             | Card instance ID and current host connection ID                         |
| `plugin_name` / `plugin_display_name` | Plugin identifier and display name                                      |
| `view_name` / `title`                 | Registered view name and current title                                  |
| `revision` / `data`                   | Current revision and display snapshot                                   |
| `text`                                | Card fallback text                                                      |
| `expires_at`                          | Absolute expiry time of the host session                                |
| `locale`                              | Current Dashboard language                                              |
| `theme`                               | Theme object with exactly `mode`, `is_dark`, `primary`, and `secondary` |
| `actions`                             | Action IDs the view declares and may invoke                             |

The host does not inject `--astrbot-color-*` CSS variables; read colors from `context.theme` and
apply styles yourself. Locale and theme changes resend the context through `onUpdate` without
changing `revision` or triggering chat generation.

`invoke()` resolves with the receipt after the handler finishes and the state commits. When a
receipt includes `snapshot`, the SDK applies the new `data` and `revision` before resolving. On
failure it rejects with an `Error` carrying `code`, `message`, and `retryable`. The SDK keeps at
most 8 pending requests, limits action input JSON to 64 KiB, and ends requests with
`ACTION_OUTCOME_UNKNOWN` after 150 seconds. Common error codes include `not_ready`,
`request_rejected`, `INVALID_INPUT`, `ACTION_FAILED`, and `disposed`. Show `message` to the user
and do not assemble Dashboard API requests or authentication yourself. After a protocol error,
iframe reload, or session expiry, the host marks the card unavailable and shows the fallback text.

Declared action IDs must follow `ACTION_ID_RE` in [Plugin Views](./index.md). The example uses
`view_demo.increment` (dot-separated); colons are not allowed.

## Interaction Contract {#interaction-contract}

`event.get_ui_interaction()` returns the current `UIInteraction`; ordinary message events and
portable button events return `None`.

| Field                   | Meaning                                                                 |
| ----------------------- | ----------------------------------------------------------------------- |
| `action_id`             | Action name, for example `view_demo.increment`                          |
| `interaction_id`        | Stable identifier for this operation across retries of the same request |
| `data`                  | User-supplied arguments; the plugin must validate them                  |
| `source`                | Currently fixed to `view`                                               |
| `source_message_id`     | Source message ID; may be empty before the message is persisted         |
| `view.id` / `view.name` | Card instance ID and registered view name                               |
| `view.version`          | Card contract version                                                   |
| `view.revision`         | Current data revision                                                   |
| `view.data`             | Saved snapshot read by the backend, not supplied by this client request |

Read the operator, session, and platform from `AstrMessageEvent`. Treat `view.data` as a read-only
snapshot and replace it completely through `event.view_result(data=...)`. State data is limited to
1 MiB and action input to 64 KiB, and both must be JSON-serializable.

`@filter.ui_action("action_id")` receives only the owning plugin's view actions; when called
without an action ID it matches all view actions of the plugin and does not receive other plugins'
actions or portable button events. Plugin loading does not check whether each `views[].actions`
entry has a handler; an action without a handler receives a failure receipt. The processing budget
is 120 seconds.

Handlers can `yield event.view_result(data=...)` to update the original card, or
`yield event.plain_result(...)`, `yield event.chain_result(...)`, or explicitly
`yield event.request_llm(prompt="...")` to request one model reply (without a preset
`conversation`). One interaction handler chain may update the original card at most once and
request the model at most once. Card updates and model requests are staged and committed only
after normal completion; messages already sent and external side effects are not rolled back. An
explicit model request continues into the agent stage after a successful commit and streams its
reply into the same chat stream.

The processing stage generates receipts and sanitized public errors:

- A Pydantic `ValidationError` in a handler yields `INVALID_INPUT` with
  `Invalid action input.`.
- Other handler exceptions yield `ACTION_FAILED` with `The plugin action failed.`.
- No activated handler, a processing timeout, a duplicate update, or a duplicate model request
  yields `ACTION_FAILED` with `The plugin action failed or timed out.`.
- If the processing stage does not acknowledge the interaction, the pipeline settles it with
  `ACTION_FAILED` and `The action was not completed.`; a dispatch failure yields
  `The action could not be dispatched.`.

A receipt has the shape `{view_id, interaction_id, error, snapshot}`, where `snapshot` contains the
committed `data` and `revision`. Errors never update `data` or `revision`, and a recorded receipt
can be replayed for duplicate submissions.

## History, Concurrency, and Limits {#persistence-and-boundaries}

- Main chat, standalone chat, and threads use the same card renderer. Reopening history reads the
  saved card snapshot without rerunning the command, tool, or handler that created it.
- Card state and action receipts live in the `interactive_views` and `interactive_view_actions`
  tables of the main SQLite database (`data/astrbot.db`) and are included in AstrBot backups.
- A card instance binds only to the first message that persists it; sending the same card ID to
  another session shows the text fallback. Deleting or rewriting the source message makes the card
  inoperable. Deleting a session or thread also removes its cards and action records.
- `version` represents the data and action contract. Compatible style changes do not need a bump;
  after an incompatible upgrade, old cards fall back to text and are not migrated automatically.
  `revision` increments after successful data updates.
- Only the session owner may operate the card. The backend also checks the source message, plugin
  enablement, session plugin configuration, and action allowlist; plugins must still enforce their
  own business permissions.
- Backend operations for one card instance serialize through a reservation. A stale `revision`
  returns `REVISION_CONFLICT` with the current `snapshot`, which the SDK applies before reporting
  the error. A completed request with the same `interaction_id` returns its recorded receipt; the
  same ID with different input is rejected as `INVALID_INPUT`. Use a new `interaction_id` for each
  new click and use it for business idempotency of external side effects.
- While an action is running, new requests return `ACTION_IN_PROGRESS`; an unfinished record older
  than 180 seconds is reported as `ACTION_OUTCOME_UNKNOWN`. Unknown-outcome operations are not
  rerun automatically after a disconnect or process interruption. This surface does not provide
  background task push, old frontend bundle archives, or automatic recovery of running actions;
  model generation uses the existing run manager and does not promise to regenerate a reply after
  a process restart.
- The host issues a scoped cookie for card sessions with the session URL as its path, `HttpOnly`,
  and `SameSite=Strict`. Sessions expire after 2 hours idle or 12 hours absolute, with at most 32
  per user and 512 globally; logging out revokes the user's sessions. After expiry the card becomes
  unavailable and shows fallback text.

## HTTP API {#http-api}

These routes require the `chat` scope and are registered in the OpenAPI specification:

- `GET /api/v1/chat/views/{view_id}`: reads an authorized card snapshot and creates a host
  session. Returns `id`, `name`, `title`, `description`, `target`, `data`, `revision`, `text`,
  `actions`, `plugin`, and `session`, sets the card session cookie, and responds with
  `Cache-Control: no-store`.
- `POST /api/v1/chat/views/{view_id}/actions`: submits a `ViewActionRequest` (`action_id`,
  `interaction_id`, `expected_revision`, `data`). `action_id` must be listed in the view's declared
  `actions`. Repeating an already accepted identical request returns a JSON receipt directly; a
  new request returns the chat run as an SSE stream containing a `ui_action_result` receipt, and
  any model reply requested by the handler continues in the same stream.
- `GET /api/v1/chat/views/{view_id}/actions/{interaction_id}`: reads the receipt of an accepted
  action without executing plugin code again.

Error responses have the shape `{code, message}`, and `REVISION_CONFLICT` also includes the
current `snapshot`. Status mapping: `REVISION_CONFLICT`, `ACTION_IN_PROGRESS`, and
`ACTION_OUTCOME_UNKNOWN` return 409; `VIEW_UNAVAILABLE` and `ACTION_NOT_FOUND` return 404;
`INVALID_INPUT` returns 422; others such as `FORBIDDEN`, `ACTION_NOT_ALLOWED`, and `ACTION_FAILED`
return 403.

The host also exposes SDK, Shell, and content-addressed bundle resource routes under
`/api/chat-views/v1/` for the iframe. They are not part of OpenAPI and are not a plugin API.
Plugin frontends should interact through the SDK rather than assembling those URLs or constructing
authenticated requests themselves.
