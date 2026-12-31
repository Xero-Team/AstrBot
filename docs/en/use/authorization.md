# Authorization

AstrBot splits Dashboard login, IM session management, and high-risk actions. Making a group member an "admin" does not let them sign in to WebUI and does not make them a global operator.

Open **More Features → Authorization** (`/authorization`). The developer model is in [Architecture](/en/dev/architecture#unified-authorization). TOTP and login stay in [WebUI](./webui#two-factor-authentication).

## Three identities

| Identity               | Source                                                                                              | What it can do                                                                           |
| ---------------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| Dashboard account      | Bootstrap `root` on first start (username is usually `astrbot`), plus accounts created on this page | Sign in to WebUI. `root` / `operator` bind only to real Dashboard accounts               |
| IM direct-message peer | Runtime fact `private_session`, not a Dashboard binding                                             | `session_owner` of **that DM only**, so `/conversation reset` works without extra grants |
| `/admin grant`         | A binding on the current session                                                                    | Current-session `session_admin` only. Never a global operator                            |

A username never implies `root`. Control-plane identity comes from the account table and role bindings.

## Fixed roles

| Role                | Scope                     | Typical use                                 |
| ------------------- | ------------------------- | ------------------------------------------- |
| `root`              | Global control plane      | Accounts, restart, pip install              |
| `operator`          | Global control plane      | Config, providers, plugins, data ops        |
| `instance_operator` | One configuration profile | Management actions for that profile         |
| `session_owner`     | Current group or DM       | Session management, in-session model choice |
| `session_admin`     | Current session           | Limited management such as stopping a task  |
| `member`            | Current session           | Ordinary chat                               |
| `guest`             | Unauthenticated           | Anonymous WebChat                           |

A current-session owner may grant or revoke only that session's `session_admin` / `member`. They cannot delegate owner. Platform owner/admin facts have a TTL, decay after expiry, and are never written as global bindings.

## What the page does

Three tabs:

1. **Bindings**: list, grant, and revoke role bindings. Filter by subject, role, and scope.
2. **Accounts**: create, edit, and disable Dashboard accounts.
3. **Audit**: redacted authorization decisions.

Account CRUD, granting `root` / `operator`, and disabling accounts require a current `root` binding plus a one-time password or TOTP step-up. The last `root` cannot be removed.

## Granting access in a group

1. Send `/session info` in the target group and copy the user ID (and group ID if needed).
2. The current session owner runs `/admin grant <user-id>`, or grants `session_admin` on this page.
3. `/admin list` shows bindings visible in this session; `/admin revoke <user-id>` removes one.

All three subcommands need `identity.manage`. See [Built-in commands](./command#session-administrators).

Group `/conversation reset` and similar management commands need `session_admin` or higher. A DM peer is already `session_owner` and does not need a pre-bound `session_admin`.

Profiles can bind separately to platforms, groups, or DMs. Editing `default` may not change the current session. See [Configuration profiles](./config-profiles).

## Cross-session watches and sending

`session.watch` and `session.send` are separate cross-session permissions requiring `instance_operator` or a higher role. Both sessions must belong to the same configuration. A group admin or private-session owner in the source session cannot use that status to watch another session. Existing cross-session restrictions on `session.manage` and `session.assign` remain in effect.

`/session watch` creates an expiring watch from the trusted event identity; command arguments cannot choose an actor. `/session connect` creates an unbounded 1:1 link with the same authorization rules. `/session pair` also requires `session.watch` and writes two directed edges that include the localized source header; `/session unpair` uses the same permission as `disconnect` (`session.read`). Rules persist across restart. On restore, AstrBot rebuilds the subject with `Subject.from_id` and authorizes again; lost permission deletes the edge instead of silently continuing. Authorization is checked again before submission. Stopping a watch, link, or pair, or revoking access, prevents subsequent queued submissions. Forwarded content is visible to everyone in the receiving session. A pair does not forge the source sender's platform identity and does not inject forwards into the target inbound pipeline. Forwarding happens before the event enters the pipeline and is a separate transport plane: `/bot disable`, `/session block`, admission, rate limiting, and content safety do not stop or retract a forward. After a rule exists, `/session filter` can restrict which human messages are forwarded; create commands do not take filter flags. This stage has no Dashboard management surface; see [Built-in commands](./command#cross-session-watches-and-sending).

## Step-up

These actions prompt for the current password or TOTP. The proof is single-use for that operation, never placed in a URL, and never reused:

- Install a plugin
- Write credentials
- Export all conversations
- pip install
- Restart

Conversation export requires the exact `conversation:export` resource and `data.export_all`. A generic `data` API key is denied. Backup downloads use an authenticated blob request and never put a Dashboard JWT in the query string.

High-risk tools in ChatUI (local shell, file write, browser, and similar) use a separate step-up that covers only the current WebChat session. See [WebUI](./webui#high-risk-tools-in-chatui). It does not turn an IM user into a global operator and does not authorize account changes, plugin installs, or restarts.

To use the same instance-tool set on WeChat or another IM, send `/session info` and bind the Subject ID as `instance_operator` on the current config. That path skips step-up, covers only `WEBCHAT_INSTANCE_TOOL_ACTIONS`, and does not inherit Dashboard `root`/`operator`. `/admin grant` still only creates current-session `session_admin`.

Reading a Skill manual uses the low-risk `skill.read` action. Current-session members and above may call `read_skill`. It does not grant shell, Python, or file-write permission.

## Common misconfigurations

1. After `/admin grant`, expecting the peer to log into WebUI or use the local shell.
2. Treating Dashboard `operator` as a group-admin switch.
3. Granting in group A and expecting the same binding in group B or another profile.
4. Treating anonymous WebChat or an API key as Dashboard `root`.
5. Binding `instance_operator` with a UID instead of the Subject ID from `/session info`.

## Per-sender permission rules

The top-level `permission_rules` key narrows capabilities and quotas per sender. Rules are only a policy input to `authorize()` and never grant authority beyond the roles a subject already holds. There is no Dashboard editor yet; edit the profile JSON directly. Each turn snapshots its resolved rule so an in-flight turn cannot drift after a concurrent configuration change.

The first enabled rule whose match condition selects the actor wins:

- `<group_id>/<sender_id>`: that sender in that group
- `p_<sender_id>`: that sender in any session
- `g_<group_id>`: everyone in that group
- `role:<member role>`: by trusted platform membership fact (`member` / `admin` / `owner`)
- `*`: everyone

Rules may declare `tools_allow` / `tools_deny`, `mcp_allow` / `mcp_deny`, `rate_limit` (`window` seconds and `count` requests; multiple windows all apply), `rate_limit_reply`, `cron_max_tasks`, and `cron_min_interval_hours`. Deny always beats allow. Denied tools are removed from the model-visible tool set while call-time `authorize()` stays the enforcement boundary. `inherits` copies unset fields from the named rule (bounded at 16 levels with cycle detection); match conditions and `enabled` are never inherited. Structurally invalid configuration (not a list, an over-limit rule list, or a non-object rule entry) is logged and fails closed by denying tools and MCP servers instead of silently dropping the restriction, and rule and window counts are bounded.

Rate limits share one `<platform_id>:<sender_id>` account across sessions, use sliding windows persisted in the SQLite `permission_usage` table so restarts keep the quota, do not count refused requests, notify at most once per refusal period, and skip synthetic events such as scheduled tasks and background wake-ups. When a matched limit cannot be checked because the runtime database or counter is unavailable, the request is refused instead of bypassing the limit. With `cron_max_tasks` / `cron_min_interval_hours` unset, ordinary members keep at most one scheduled task running at least 6 hours apart, while `admin` / `owner` are unlimited by default. Scheduled task runs carry the creating group's `group_id`, so `g_` and `<group>/<sender>` rules still match during the run.

```json
{
  "permission_rules": [
    {
      "id": "quiet-group",
      "match": ["g_123456"],
      "tools_deny": ["shell", "python", "browser*"],
      "rate_limit": [{ "window": 60, "count": 5 }]
    },
    {
      "id": "limited-member",
      "match": ["role:member"],
      "cron_max_tasks": 2,
      "cron_min_interval_hours": 12
    }
  ]
}
```
