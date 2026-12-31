---
outline: deep
---

# Project Architecture

This page describes the runtime structure and code boundaries of the current Xero-Team fork. When an upstream tutorial or historical document conflicts with this page, follow the current repository.

## Sources of Truth

No single prose document defines the entire project. Check the relevant source whenever behavior changes:

| Subject                        | Source of truth                                                                                                                            |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Version and Python requirement | `pyproject.toml`, `astrbot/__init__.py`, `.python-version`                                                                                 |
| Python dependencies            | `pyproject.toml`, `requirements.txt`, `uv.lock`                                                                                            |
| Dashboard toolchain            | `dashboard/package.json`, `dashboard/pnpm-lock.yaml`                                                                                       |
| Documentation toolchain        | `docs/package.json`, `docs/pnpm-lock.yaml`                                                                                                 |
| Defaults and WebUI metadata    | `astrbot/core/config/default.py`                                                                                                           |
| HTTP API contract              | `openspec/openapi-v1.yaml`                                                                                                                 |
| Current upstream sync point    | `upstream-sync.yaml`                                                                                                                       |
| Versioned change records       | `changelogs/`; they record absorbed version changes, not proof of fork publication; later commits are not yet in the latest version record |

The reproducible development and CI baseline is currently Python 3.15.3, Node.js 26.15.1, and pnpm 12.31.0. Package metadata supports Python 3.15 and later.

## Startup Flow

The source and CLI entry points have different preparation paths, but both eventually construct `RuntimeServices` explicitly and hand them to `InitialLoader`:

- The root `main.py` calls `runtime_bootstrap.initialize_runtime_bootstrap()` to configure the trusted CA before importing core modules, then applies startup environment options and validates Python and runtime paths. Dashboard resolution first honors an explicit `--webui-dir`, then checks a version-matched source-tree `dashboard/dist`, runtime `data/dist`, and bundled assets. It performs no network access and never serves mismatched or incomplete static files; without a compatible build, only the WebUI is disabled.
- The `astrbot` CLI resolves its CLI runtime root and requires the `.astrbot` marker. Both `astrbot/cli/__main__.py` and `astrbot run` call `runtime_bootstrap.initialize_runtime_bootstrap()` to install the trusted CA. CLI `init` and `run` still do not download or update Dashboard assets, and they do not implement `main.py`'s `--webui-dir`. Changes to startup security, the runtime root, or Dashboard static-asset resolution must still inspect both `main.py` and the CLI.
- `main.py`, `astrbot run`, and the image `CMD` all enter `run_application()`. That runner checks the Python version, then acquires an advisory lock on `data/astrbot.lock`. On POSIX it also `flock`s the `data/` directory itself, so unlinking a held lock file cannot admit a second process. Only after the lock is held does it call `prepare_runtime_environment()` to create data subdirectories, resolve Dashboard assets, and call `create_runtime_services()`. One process may own a given `data/` directory. Failure exits immediately without opening the database or loading adapters. Acquisition failure is distinct from later `Timeout` errors in the held section. The operating system releases the lock when the process exits; a leftover `astrbot.lock` file does not hold the lock. The former CLI-root `<root>/astrbot.lock` is unused. `astrbot init` uses the same lock after the install-directory confirmation. If Compose mounts `./data` into a second full instance, that container is expected to fail startup.
- Both paths then call `create_runtime_services()` for configuration, database, preferences, HTML rendering, file-token, and dependency-installation services. `InitialLoader` initializes `AstrBotCoreLifecycle` and runs the core tasks and FastAPI Dashboard together.
- Failed initialization triggers cleanup. Shutdown must tolerate partial initialization and repeated calls. A Dashboard restart only signals shutdown; `InitialLoader` then runs the same `stop()` stack once, and `ProcessRebooter` replaces the process. Importing `astrbot.core` alone must not construct runtime services or access user data.

## Runtime Ownership

`RuntimeServices` owns capabilities shared by one AstrBot process:

- `AstrBotConfig`
- `RuntimeCatalogs`
- `SQLiteDatabase`
- `SharedPreferences`
- the local Playwright `HtmlRenderer`
- `FileTokenService`
- `PipInstaller`
- `WebChatQueueManager`
- `WebChatRunCoordinator`
- `FollowUpCoordinator`
- `LLMMetadataCatalog`
- `MetricsRuntime`
- `ComputerRuntime`
- `ToolImageCache`
- `TotpRuntimeState`
- demo-mode state
- `AuthorizationService`

`AstrBotCoreLifecycle` builds Provider, Platform, Conversation, Prompt, Memory, Knowledge Base, Cron, Plugin, SubAgent, and Pipeline managers on top of those services in dependency order. Pass shared capabilities through their existing owners; do not restore process-global service singletons.

The main SQLite database uses SQLModel tables as the schema source of truth. Access ports are the domain store protocols; `SQLiteDatabase` is only the composite implementation. Details are in [Main SQLite database](#main-sqlite-database) below. The knowledge-base SQLite file and vector-index store stay separate from the main database.

## Main SQLite database

The main database file is `data/astrbot.db` under the runtime root. SQLModel tables are the only schema source of truth: tables, columns, ordinary unique constraints, and ordinary indexes live on the models. Access ports are the domain store protocols in `astrbot/core/db/protocols.py`. `SQLiteDatabase` composes those protocols with mixins; callers still import that class. This fork does not add Alembic, sqlc, or a main-database `.sql` schema. `initialize()` runs the store's ordered migrations before serving traffic; adding a revision in `astrbot/core/db/migrations/` is the supported way to change an existing store. See [Persistence Upgrade and Migration](./persistence-upgrades).

`create_runtime_services()` constructs `SQLiteDatabase(DB_PATH, LEGACY_DB_PATH)`. If the factory fails after constructing the database and before returning `RuntimeServices`, it `await`s `db.close()` to dispose the async engine, then re-raises the original exception. The lifecycle explicitly calls `db.initialize()`; `get_db()` keeps lazy initialization as a fallback. Explicit initialization, the first `get_db()`, and concurrent initialization share one lock, so schema work runs once. When the new file is empty and the pre-rename `data/data_v4.db` exists, `initialize()` imports its rows once and keeps the legacy file as a backup.

### Layout

```text
astrbot/core/db/
  __init__.py              # SQLite engine helpers
  protocols.py             # Domain store protocols
  schema.py                # registry + migrations + PRAGMA
  sqlite.py                # SQLiteDatabase facade and session lifecycle
  migrations/
    runner.py              # Per-store migration executor and ledger
    main.py                # Main store sequence
    kb.py                  # Knowledge-base metadata sequence
    doc.py                 # Document store sequence
    bootstrap.py           # One-time legacy data_v4.db import
  po/
    __init__.py            # Re-export table=True models
    registry.py            # Explicitly import every table model
    ...                    # Table modules split by domain
  stores/
    mixin.py               # Typed session helper shared by store mixins
    session.py             # Session and transaction-scope helpers
    ...                    # One mixin per domain protocol
```

`po/__init__.py` re-exporting table models is a package entry point. New code may import `from astrbot.core.db.po.memory import MemoryFact`; `from astrbot.core.db.po import MemoryFact` stays valid. Model registration is owned by `po.registry.import_all_models()` and must not rely on a business module happening to import models. `schema.py` must call it before the migration baseline. `tests/unit/db/test_schema.py` compares initialized table names with a source-level `EXPECTED_TABLE_NAMES` constant; a registry omission must fail the test.

`initialize()` performs the following in order:

1. `import_all_models()`
2. `run_migrations(engine, "main", MAIN_MIGRATIONS)` — the baseline step calls `SQLModel.metadata.create_all`, and later revisions bridge old stores forward
3. WAL / `busy_timeout` / `synchronous` / `cache_size` / `temp_store` / `mmap_size` / `optimize`

Startup no longer inspects `PRAGMA table_info` or runs ad-hoc `ALTER TABLE`. `create_all` creates missing tables only; schema changes on an existing store go through a migration revision. The pre-rename `data/data_v4.db` is imported once into `data/astrbot.db` rather than patched in place. See [Persistence Upgrade and Migration](./persistence-upgrades). Tests keep using temporary databases. If a SQLite `WHERE` index is genuinely needed later, declare `Index(..., sqlite_where=...)` on the model so `create_all` builds it on an empty database.

Mixins obtain sessions through the typed `store_session(self)` helper and must not hold the engine or import each other's query helpers. A composite store or application/domain service owns one transaction boundary for cross-domain writes.

### Protocol-to-table map

| Protocol               | Tables                                                                                                                                                                           | Store module                                                    |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| `StatisticsStore`      | `platform_stats`, `provider_stats`                                                                                                                                               | `stores/statistics.py`                                          |
| `MemoryStore`          | fact/profile/episode/scope policy/tuning task/operation log                                                                                                                      | `stores/memory.py`                                              |
| `ConversationStore`    | `conversations`; read-only session projection joins `preferences` and `prompts`                                                                                                  | `stores/conversations.py`                                       |
| `MessageHistoryStore`  | `platform_message_history`                                                                                                                                                       | `stores/message_history.py`                                     |
| `WebChatThreadStore`   | `webchat_threads`                                                                                                                                                                | `stores/webchat.py`                                             |
| `AttachmentStore`      | `attachments`                                                                                                                                                                    | `stores/attachments.py`                                         |
| `ApiKeyStore`          | `api_keys` + derived `auth_capabilities`                                                                                                                                         | `stores/api_keys.py` (one transaction)                          |
| `PromptStore`          | `prompts`, `prompt_folders`                                                                                                                                                      | `stores/prompts.py`                                             |
| `PreferenceStore`      | `preferences`                                                                                                                                                                    | `stores/preferences.py`                                         |
| `CommandStore`         | `command_configs`, `command_conflicts`                                                                                                                                           | `stores/commands.py`                                            |
| `CronStore`            | `cron_jobs`                                                                                                                                                                      | `stores/cron.py`                                                |
| `PlatformSessionStore` | `platform_sessions`                                                                                                                                                              | `stores/sessions.py`                                            |
| `UmoAliasStore`        | `umo_aliases`, `umo_senders`                                                                                                                                                     | `stores/aliases.py`                                             |
| `ChatProjectStore`     | `chatui_projects`, `session_project_relations`                                                                                                                                   | `stores/projects.py`                                            |
| (no SQLite methods)    | `dashboard_accounts`, `auth_role_bindings`, `auth_platform_membership_facts`, `auth_step_up_credentials`, `auth_policy_overrides`, `auth_audit_log`, `dashboard_trusted_devices` | `po/auth.py` tables only; authorization service owns operations |

Callers annotate domain protocols; the Dashboard composition root uses `SQLiteDatabase`. The WebChat adapter injects attachment and history access through `astrbot/core/platform/webchat_storage.py` and does not depend on the concrete database class. `tests/unit/db/test_protocols.py` requires every public coroutine to belong to a domain protocol.

`get_session_conversations()` is owned by `ConversationStore`. It is an explicitly documented cross-domain read exception that joins `Preference`, `ConversationV2`, and `Prompt`; do not add a projection protocol for it.

`platform_message_history.role`, `is_group`, and `ix_platform_message_history_scope_order` exist only on the model; there is no “add the column if missing” path.

### Runtime DTOs

`Conversation` and `PromptSpec` are not tables:

- `Conversation` lives in `astrbot/core/conversation_models.py` as the neutral runtime contract shared by conversation, platform, and agent code.
- `PromptSpec` lives in `astrbot/core/prompt_models.py` as the neutral runtime contract for the prompt entity.

The plugin SDK still exports `PromptSpec` from `astrbot.api.provider`. `astrbot.core.db.po` no longer exports either name and does not provide shims for the old imports.

### Authorization persistence

Role bindings and capabilities are current-state tables: one row per normalized scope, with revoke or expiry followed by a new grant implemented as revive/upsert. Complete change history goes to `AuthAuditLog`.

- Global role bindings use `GLOBAL_SCOPE_ID` (`__global__`). The unique key is `(subject_id, scope_type, scope_id, config_id)` and does not include `role`.
- A capability that applies to every config uses `ANY_CONFIG_SCOPE_ID` (`__any_config__`); config-specific capabilities store a real config id. The unique key is `(subject_id, action, resource_type, resource_id, config_id)`.
- Domain objects may still use `None` for “unspecified”, but persist a non-null scope key. Do not rely on SQLite treating multiple `NULL` values as distinct.
- `ApiKeyStore` is the sole capability writer and transaction owner; `create_api_key()` / `revoke_api_key()` and derived capabilities must complete in one transaction. `AuthorizationService.grant_capability()` delegates to `upsert_capability()` and must not call `session.add(AuthCapability(...))` directly.
- Role bindings, platform facts, step-up records, and audit records continue through `DatabaseSessionStore.get_db()` in the authorization service; they are not domain methods on `SQLiteDatabase`.

### Tests

Tests are split by protocol under `tests/unit/db/`. `test_schema.py` locks only the schema contract: the 35 tables, `platform_message_history` columns and index, authorization unique constraints, WAL/`busy_timeout`, and idempotent initialization. Behavior assertions live in `tests/unit/test_authorization_service.py` and `tests/unit/db/test_api_key_store.py`. `temp_db` in `tests/conftest.py` remains a `SQLiteDatabase`.

## Message Pipeline

Platform adapters normalize inbound messages into `AstrMessageEvent` and enqueue them in a shared queue capped at 1024 items. `EventBus` selects the `PipelineScheduler` for the message's config profile and executes it under a concurrency semaphore.

The order in `astrbot/core/pipeline/bootstrap.py` (`builtin_stage_classes()`) is:

1. `WakingCheckStage`
2. `AdmissionCheckStage`
3. `SessionStatusCheckStage`
4. `TurnCoalesceStage`
5. `RateLimitStage`
6. `ContentSafetyCheckStage`
7. `PreProcessStage`
8. `GroupMessageHistoryStage`
9. `ProcessStage`
10. `ResultDecorateStage`
11. `RespondStage`

`AdmissionCheckStage` admits events from `admission.unlisted_sessions`, `admission.unlisted_senders`, canonical session overlays, and sender overlays on `Subject.im.id`. Sender `blocked` drops the event in every session of this bot instance except `/user unblock` and `/bot status`. WebChat, OneBot `notice` / `request`, and senders with `provider.manage` on the current instance skip this stage. `session_enabled` / `session_blocked` command passthrough stays in `SessionStatusCheckStage`. `GroupMessageHistoryStage` persists inbound group messages other than WebChat before any plugin handles the event, for `GetGroupMessageHistoryTool`. Direct messages and WebChat skip this stage. `ProcessStage` runs plugin handlers and the Agent. `ResultDecorateStage` applies prefixes, segmentation, TTS, local text-to-image rendering, quoting, and related transformations. `RespondStage` uses the platform's unified send API. The scheduler supports both ordinary async stages and async-generator onion middleware; preserve stop-propagation and finalization semantics. `SessionStatusCheckStage` stops events when the session is disabled, except for activated `/bot status` and `/bot enable` so the session can be turned back on from chat. Unwritten `session_enabled` / `llm_enabled` / `tts_enabled` default off for IM groups and DMs, and on for WebChat.

The session bridge is a separate transport plane. `Platform.commit_event()` hands an ingress snapshot to observers registered with `add_envelope_observer` as soon as the event is enqueued, and `AstrBotCoreLifecycle` registers `SessionBridgeManager.observe` before `platform_manager.initialize()`. The observer only skips the Bot's own messages and enqueues per origin; capability checks, per-delivery authorization, `match`/`except`, and delivery all run in the edge worker. Bridge forwarding therefore does not pass through the `builtin_stage_classes()` tuple: `AdmissionCheckStage`, `SessionStatusCheckStage`, `RateLimitStage`, and `ContentSafetyCheckStage` neither gate it nor retract a forward that already happened.

Inbound routing is a single decision in `WakingCheckStage`: command, LLM, passthrough, or drop. It writes `should_run_command`, `should_run_llm`, `route_kind`, and the explicit `wake_reasons` set onto the event. Command matching runs before LLM access; a matched command wins, a bare command group emits help, and an unknown subcommand emits the Orbit diagnostic without falling through to the LLM. LLM access is selected from the event's configuration profile through `llm_access`; `command_prefixes` only frames command headers. The derived `is_wake` attribute is not a pipeline gate.

`TurnCoalesceStage` runs after the admission and session checks. When enabled, it hands eligible private-message LLM fragments to the lifecycle-owned, bounded `TurnWindowManager` without waiting in the pipeline. The manager merges fragments, pauses on NapCat typing notices, discards a buffered turn when a command arrives, and requeues one signed flush event through rate limiting and the remaining stages. Adapter-supplied flush flags are stripped; only manager-created events can carry `route_kind=turn_flush`. Notice and request events remain passthrough events, so ephemeral `input_status` never becomes an LLM message.

Group LLM access is controlled by `llm_access.group` (`open` / `prefix` / `off`), `llm_access.reply_to_bot`, and continuation state. Mentions are message-chain markers, not a wake policy. Built-in command availability is stored per handler in the command database; `disable_builtin_commands` and `group_wake_policy` are not migrated, accepted by Dashboard config writes, or read by the Pipeline. Command configs use a stable `command_id` (`{plugin}:{original path}` with spaces as dots). Sync claims live handlers by `handler_full_name` then `command_id` and preserves unmatched rows; uninstall or failed-plugin cleanup deletes the plugin's rows by module prefix only when configuration deletion is requested. `alter_cmd` is read only under `command_id`; Python method names and historical short-name keys are not migrated. Built-in commands ignore persisted names and aliases unless `resolution_strategy` is `manual_rename`. Unused columns such as `keep_original_alias` are absent from the models; they are not dropped from an old file.

`platform_settings.group_sender_concurrency` is experimental and off by default. When it is on and `unique_session` is off, group LLM locks may split by sender so different members can generate in parallel. A whole turn still sends one-at-a-time per group UMO, and that turn is forced non-streaming. `AssistantHistoryCommitter` merges other senders' complete turns and never resurrects truncated history. Direct messages, WebChat, and cron jobs keep the original UMO lock.

### Command Parsing Subsystem

Command arguments are handled by the Orbit Command Syntax subsystem under `astrbot/core/command/`. `catalog.py` builds an immutable longest-match index for enabled commands, groups, and aliases at every level. `lexer.py` implements a deterministic POSIX word subset without expansions or operators. `schema.py` compiles handler signatures during registration, `binder.py` handles positionals, options, defaults, and conversion, and `engine.py` provides the resolve, lex, and bind flow.

The plugin manager explicitly owns a `CommandCatalogStore` for each Pipeline configuration. Plugin load, unload, reload, enablement changes, and Dashboard command enablement, rename, or alias updates build a new snapshot and atomically replace the reference. The `WakingCheckStage` hot path only reads the snapshot: it removes the configured command prefix, performs longest command-header matching, lexes once after a match, and binds every matching handler independently by `handler_full_name`. A completely unknown root never enters Orbit, so ordinary LLM prompts containing `$`, URLs, or incomplete quotes are not intercepted by command parsing. Enabled command paths, aliases, descendants, and the first token of each non-empty LLM prefix share one scoped namespace; conflicting paths are excluded until Dashboard rename leaves one owner, or the command-update API records a takeover. Dashboard highlights conflicts and exposes rename; takeover is not a Dashboard button. The built-in LLM state group is `/llm` (`status`, `enable`, and `disable`).

Core diagnostics retain only stable error codes, Unicode code-point spans, parameters, and hint codes. The zh-CN/en-US message and source caret are rendered at the presentation boundary. Supported plugin entry points are `astrbot.api.command` and `option`/`GreedyStr` from `astrbot.api.event.filter`; the internal catalog, engine, and handler metadata are not plugin APIs.

## Agents, Tools, and Skills

`/work <task>` deliberately accepts a greedy remainder instead of a verb subcommand: it is an explicit entry into the work loop. It still uses the native command schema, `session.read` authorization, and `builtin_commands:work` identity. The built-in handler reads enablement through the lazy `astrbot.api.btw_work_loop_enabled` helper and continues the same event through `ProcessStage` and `ConversationLoop`.

Empty `/work` and `/work status` query the latest task through `astrbot.api.btw_work_latest_snapshot`, after checking `astrbot.api.btw_enabled` for the event's profile. The Dashboard work-session route applies the same profile gate before reading the registry. `ProcessStage` registers its session manager by configuration ID after initialization and removes only that same registration when closing. Queries are scoped to both the event's profile and UMO; there is no fallback to a different profile or persistence across reloads.

The opt-in BTW package stays out of BTW-disabled startup and Dashboard assembly: importing the built-in command module or the Dashboard API router does not load `astrbot.core.agent.btw*`. Command and route code resolves BTW only after the profile gate allows it, matching the default agent path.

The Agent runtime is under `astrbot/core/agent/`, with main-agent assembly in the `astrbot/core/astr_agent_runtime/main_agent/` package and shared media helpers in `astrbot/core/agent_media.py`. Provider abstractions live in `astrbot/core/provider/`; concrete OpenAI, Anthropic, Gemini, and similar sources live in `provider/sources/` and are lazily registered through `provider_modules.py`. Dify, Coze, DashScope, and DeerFlow are external Agent Runners under `astrbot/core/agent/runners/`, not ordinary model providers.

Tools can come from the core, plugins, or MCP. MCP supports stdio and Streamable HTTP only. Remote HTTP connections reject localhost, private, link-local, and reserved addresses by default; a trusted configuration must explicitly set `allow_private_network` to opt in.

Skills can come from `data/skills`, plugin `skills/` directories, or the current session workspace. Workspace Skills are request-scoped and normally live under `data/workspaces/{normalized_umo}/skills/`. The system prompt lists names and short descriptions; manuals load through `read_skill` (`skill.read`), with paths locked to the request-scoped Skill snapshot. User-facing behavior is in [Skills](/en/use/skills).

The tool catalog is computed once by `assemble_tool_catalog()` in `astrbot/core/tool_catalog.py`. Inputs are the frozen Skill snapshot, Prompt three-state policy, request surface, `computer_use_runtime`, session plugin filter, and the registered-tool table. The output is a tool-name set, then one materialized `ToolSet`. Tools already present on the request are reattached only after the same surface strip. `_apply_local_env_tools()` writes local runtime prompts only. `tool_schema_mode=skills_like` is a two-stage light schema; it does not shrink the catalog.

builtin tools = platform baseline $\cup$ on-demand computer tools

extension tools = session plugin/MCP $\cup$ Skill.tools

catalog = surface-strip(visibility-filter(builtin tools $\cup$ (Prompt whitelist $\cap$ extension tools)))

| Layer                    | Enters the candidate set when                                                  | Depends on Skill `tools:`?                                       |
| ------------------------ | ------------------------------------------------------------------------------ | ---------------------------------------------------------------- |
| Platform baseline        | The matching capability is on                                                  | No                                                               |
| Session plugin / MCP     | The plugin is active and passes the session filter; unowned MCP tools are kept | No. A Skill cannot install MCP or open private-network MCP       |
| Skill declarations       | Enabled Skill frontmatter `tools:`                                             | Yes. Filter existing names only                                  |
| On-demand computer tools | `computer_use_runtime` is `local`, and Prompt plus hard-strip allow them       | May declare, but cannot grant extra privilege. Empty when `none` |

Prompt `tools is None` means “do not shrink these four layers”. It does not mean “drop plugin tools unless a Skill named them”. An empty list removes plugin, MCP, and session tools only; builtin tools remain governed by the platform baseline, config, authorization, and session context. A non-empty list intersects those extension tools and always keeps builtin tools. `read_skill` is builtin and therefore remains available. Assembly uses static visibility only; it does not call full `authorize()`. On-demand computer tools are not part of the platform baseline.

Social surfaces hard-strip tools whose `required_actions` intersect `WEBCHAT_INSTANCE_TOOL_ACTIONS`: `tool.local_exec`, `tool.python_exec`, `tool.file_write`, `tool.browser_control`, `tool.mcp_write`, and `tool.computer_use`. `tool.computer_use` is reserved for third-party computer-use tools and has no built-in producer; keep it in this set. Anonymous WebChat, plugins, agents, and API keys always strip that set. Authenticated WebChat keeps only actions covered by the current step-up set. IM mounts the whole set without Dashboard step-up when the IM subject is `instance_operator` or above on that config; adding an action to the set is the compatibility hook. Do not use the full `HIGH_RISK_ACTIONS` set as a catalog blacklist. `tool.file_read` is not in the strip set; IM must not mount workspace file-read tools merely because a Skill declared them. Global `root`/`operator` bindings do not apply to IM subjects.

`read_skill` uses the snapshot frozen at request creation and must not rescan global Skill directories by name. Host freeze caps are 64 KiB per file and 256 KiB / 32 files per tree. Paths are relative to the Skill directory; `..`, absolute paths, and symlink escapes are rejected. Unix opens with `O_NOFOLLOW`. Frontmatter recognizes only `tools:`; `allowed-tools` is ignored. The field is a filter, not a grant. Do not copy Claude Code pre-approval, Codex `$mention` / `skill://`, or OpenCode's full-pool catalog.

Related symbols: `build_skills_prompt()` (`astrbot/core/skills/_skill_inventory.py`), `parse_skill_frontmatter()` (`_skill_frontmatter.py`), `_skill_snapshot.py`, `assemble_tool_catalog()` (`tool_catalog.py`), and `FunctionToolExecutor._authorize_execution()` (`astrbot/core/astr_agent_runtime/tool_executor.py`).

SubAgents are exposed to the main Agent as `transfer_to_*` handoff tools. Enabling orchestration keeps the main Agent's own tools by default. Only the duplicate-tool option removes tools that overlap with enabled SubAgents.

The Tool Loop emits `agent_stats` after every completed model call, including intermediate model turns before tool execution. WebChat forwards each one as a request-identified protocol event instead of producing only one summary when the entire Agent finishes.

## Plugin Boundaries

Plugins are called Stars. Built-in Stars live in `astrbot/builtin_stars/`; user plugins load from `<runtime-root>/data/plugins/`.

Plugins and built-in Stars should use the SDK under `astrbot.api`, not concrete platform or provider sources. Only registration/discovery owners in shared core, such as `astrbot/core/platform/discovery.py` and the Provider module registry, may intentionally import concrete sources; ordinary shared modules must go through those owners. `tests/unit/test_import_boundaries.py` checks key absolute-import paths, but review is still required for relative imports and ownership:

- `astrbot/api/` cannot depend on Dashboard or concrete sources.
- only registration/discovery owners in shared `astrbot/core/` may directly import concrete platform or provider sources.
- `astrbot/builtin_stars/` cannot directly import concrete sources.

Use the Star KV API for small persistent values. From a `Star` instance, store files in the `data/plugin_data/<plugin>` directory returned by `self.context.storage.data_directory()`, not beside plugin source code.

Plugin Dashboard pages use Extension Protocol v1. Metadata declares both `requires.dashboard_extension: 1` and `dashboard`, `assets.v1.json` fully lists content-addressed static assets, and Python Actions can be registered only during `initialize()` through `astrbot.api.dashboard`. Pages run in a sandboxed iframe with only `allow-scripts`; privileged work must cross host-managed structured Actions. Legacy Page metadata, arbitrary HTTP proxies, and direct access to Dashboard authentication state are not supported. See the [Plugin Dashboard Extension Development Guide](/dev/star/plugin-dashboard-extension) for the complete contract.

### Accepted import cycles

The static import graph, including `TYPE_CHECKING` edges, must stay acyclic. A few runtime cycles remain intentional: each is closed by a function-local import, so it cannot run during module initialization. Keep the comment at the import site when touching one of these paths.

| Modules                                                                                                                                                                     | Lazy import site                                  | Why it is safe                                                                                                   |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `astrbot.core.execution_context` ↔ `astrbot.core.astr_agent_runtime.context`, `astrbot.core.astr_agent_runtime.tool_executor`, `astrbot.core.astr_agent_runtime.main_agent` | `tool_loop_agent` setup in `execution_context.py` | The agent modules import `CoreExecutionContext` at module scope; the runtime loads them only after construction. |
| `astrbot.core.astr_agent_runtime.tool_executor` ↔ `astrbot.core.astr_agent_runtime.main_agent`                                                                              | `FunctionToolExecutor` handoff path               | `main_agent` imports the executor at module scope.                                                               |
| `astrbot.core.execution_context` ↔ `astrbot.core.astr_agent_runtime.tools.computer_tools` (with `fs`, `util`, `message_tools`)                                              | Local runtime setup in `execution_context.py`     | Computer tools import `astr_agent_runtime.context`, which imports the execution context.                         |
| `astrbot.core.command.catalog` ↔ `astrbot.core.command.occupancy`                                                                                                           | `build_command_catalog`                           | Occupancy imports the catalog module at module scope.                                                            |
| `astrbot.core.command.occupancy` ↔ `astrbot.core.pipeline.turn_router`                                                                                                      | Prefix validation                                 | The router imports the command package, which reaches occupancy through the catalog.                             |
| `astrbot.core.star.star_handler` ↔ `astrbot.core.star.filter.command`                                                                                                       | Handler materialization                           | The command filter imports handler metadata at module scope.                                                     |
| `astrbot.core.subagent_orchestrator` ↔ `astrbot.core.astr_agent_runtime.context`                                                                                            | `reload_from_config`                              | Agent context imports the execution context, whose module scope reaches the orchestrator.                        |
| `astrbot.core.platform.contracts.onebot` ↔ `astrbot.core.platform.contracts.telegram`                                                                                       | `get_capability_descriptor`                       | Telegram adapts the historical OneBot contract module.                                                           |
| `astrbot.core.db.migrations.doc` ↔ `astrbot.core.db.vec_db.document_storage`                                                                                                | `_initial_schema`                                 | Document storage imports the migration sequence module.                                                          |
| `astrbot.core.platform.sources.napcat.napcat_platform_adapter` ↔ `...napcat.message_event`                                                                                  | `create_event`                                    | The event module imports the adapter only for typing; the adapter constructs the event on demand.                |
| `astrbot.core.platform.sources.satori.satori_adapter` ↔ `...satori.satori_event`                                                                                            | `send_by_session` / `create_event`                | The event module imports the adapter only for typing; the adapter constructs the event on demand.                |
| `astrbot.core.platform.sources.weixin_oc.weixin_oc_adapter` ↔ `...weixin_oc.weixin_oc_event`                                                                                | `create_event`                                    | The event module imports the adapter only for typing; the adapter constructs the event on demand.                |

## Unified Authorization

Commands, Dashboard, WebChat, API keys, tools, and plugins all enter one runtime gate:

```text
authorize(subject, action, resource, context) -> Decision
```

The implementation lives in `astrbot/core/auth/`. `AuthorizationService` allows by the frozen action registry, relationship bindings, and at most one parent-resource hop. Unknown actions, missing subject/resource/context, policy failures, and a full high-risk audit queue fail closed. `event.role` is not an authorization field, and `event.is_admin()` is always `False`. Runtime code does not read `admins_id`, `tool_permissions`, or `disable_builtin_commands`; Dashboard config writes reject those fields. This fork does not migrate legacy permissions.

Cross-platform IM elevation has no runtime channel.

### Subjects, resources, and context

Subject IDs are namespaced, for example:

```text
im:<platform-instance>:<bot-account-id>:<sender-id>
dashboard-account:<account-id>
dashboard-session:<session-id>
api-key:<key-id>
plugin:<plugin-id>
agent:<agent-id>
system:<component>
guest:<id>
```

`dashboard-account` is the stable control-plane principal; `dashboard-session` only names the current authenticated session. `plugin:*` and `agent:*` are execution components and never inherit the caller's `root`/`operator`. Display names, nicknames, WebChat `username`, and caller-declared IDs are not authorization keys. `username` remains a compatibility field on WebChat/Open API.

Session resources use the versioned canonical string `session:v1:<encoded-config-id>:<encoded-umo>` and do not rewrite UMO routing. Inbound contexts carry an immutable `origin_session_resource_id`. Default `member`, session bindings, platform facts, and session-scoped tool authority apply only to that origin. Another session or a named `data` resource is denied by default.

### Fixed roles and relations

A role names who the subject is; the scope decides where that authority applies. The live relation table interprets `session_owner`/`session_admin` as `owner`/`admin`. `viewer`, `editor`, `executor`, and `caller` remain reserved.

| Role                | Scope                       | Meaning                                                                                                                                                               |
| ------------------- | --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `root`              | global                      | Highest Dashboard identity; account CRUD needs root + step-up                                                                                                         |
| `operator`          | global                      | Global Dashboard operations                                                                                                                                           |
| `instance_operator` | `instance:<config-id>`      | One configuration profile                                                                                                                                             |
| `session_owner`     | `session:<config-id>/<umo>` | Current-session owner: a mapped group owner, or the authenticated IM private-chat peer (runtime fact `private_session`, origin session only, not a Dashboard binding) |
| `session_admin`     | `session:<config-id>/<umo>` | Limited current-session management                                                                                                                                    |
| `member`            | `session:<config-id>/<umo>` | Identified user                                                                                                                                                       |
| `guest`             | session or none             | Unauthenticated or anonymous WebChat                                                                                                                                  |

`root` and `operator` bind only to valid Dashboard accounts and never become IM group authority from a same-named message subject. A current-session owner may grant or revoke `session_admin` or `member` in that session only, and cannot delegate ownership. Platform owner/admin facts have a TTL, degrade after expiry, and never write global or instance bindings.

### Stable actions

Actions use `domain.verb`. Built-in commands declare them with `@filter.permission("session.manage")` and still call `authorize()`. High-risk actions are never inherited silently from a parent action.

| Action                                            | Default roles                                                                                                                       | High risk                          |
| ------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- |
| `session.read`                                    | member+ on the current session                                                                                                      | no                                 |
| `session.manage`                                  | session_admin+                                                                                                                      | no                                 |
| `session.read_target` / `session.manage_target`   | instance_operator+                                                                                                                  | no                                 |
| `session.block`                                   | instance_operator+                                                                                                                  | no                                 |
| `session.assign`                                  | session_owner+                                                                                                                      | yes across sessions                |
| `session.watch`                                   | instance_operator+; both sessions must share a config                                                                               | no                                 |
| `session.send`                                    | instance_operator+; both sessions must share a config                                                                               | no                                 |
| `provider.use` / `provider.read`                  | member+                                                                                                                             | no; credentials are never returned |
| `provider.manage`                                 | instance_operator+                                                                                                                  | no                                 |
| `provider.credentials.write`                      | instance_operator+                                                                                                                  | yes                                |
| `platform.manage`                                 | instance_operator+                                                                                                                  | yes                                |
| `agent.manage`                                    | session_owner+                                                                                                                      | partial                            |
| `extension.read` / `extension.manage`             | member+ / instance_operator+                                                                                                        | partial                            |
| `extension.plugin_install`                        | instance_operator+ with Dashboard step-up                                                                                           | yes                                |
| `data.manage` / `data.export_all`                 | owner / instance_operator+                                                                                                          | full export is high risk           |
| `system.manage`                                   | root; limited read for operator                                                                                                     | no                                 |
| `system.restart` / `system.pip_install`           | root + step-up                                                                                                                      | yes                                |
| `identity.manage`                                 | session_owner+ within scope                                                                                                         | yes                                |
| `identity.operator.write` / `identity.root.write` | root + step-up                                                                                                                      | yes                                |
| `dashboard.account.manage`                        | root + step-up                                                                                                                      | yes                                |
| `filesystem.read` / `filesystem.write`            | operator, root                                                                                                                      | no                                 |
| `filesystem.manage`                               | root + step-up                                                                                                                      | yes                                |
| `tool.file_read` / `tool.mcp_read`                | member+                                                                                                                             | no                                 |
| `skill.read`                                      | member+                                                                                                                             | no                                 |
| instance tools such as `tool.local_exec`          | instance_operator+; WebChat also needs step-up; IM skips step-up when the IM subject is bound as `instance_operator` on that config | yes                                |

Plugin actions must use `plugin:<plugin-id>:<action>` and call `self.context.authz.authorize()` again. Undeclared plugin writes are denied. Tool authority is the intersection of user authorization, Prompt tool policy, and the tool's own policy. Sub-agent handoff cannot escalate the caller.

### Step-up, audit, and API keys

Global high-risk operations accept only a one-time Dashboard password/TOTP step-up bound to the account, Dashboard `sid`, action, resource, and context digest. TTL is at most five minutes, and the token is consumed atomically. Dashboard-driven WebChat uses `/authorization/webchat-step-up` for `WEBCHAT_INSTANCE_TOOL_ACTIONS`. An IM subject bound as `instance_operator` or above on that config uses the same set without step-up. Control-plane actions such as restart and plugin install stay Dashboard-only.

Denials, high-risk allows, step-up, and binding mutations write redacted audit events. A full bounded audit queue fails closed for high-risk allows. Binding mutations and step-up issuance commit in the same business transaction.

API keys use explicit capabilities only. Runtime authorization no longer expands `*` or `NULL` scopes. Historical `NULL` still means the frozen `DEFAULT_API_KEY_SCOPES` set, but high-risk actions always deny API keys. API keys cannot use the `system` scope or the data-file manager; only an explicitly granted read-only `stats` scope may call statistics read endpoints. Capability writes go only through `ApiKeyStore.upsert_capability()`, and scope keys are normalized to non-null sentinels before persistence. `openspec/openapi-v1.yaml` is the complete Dashboard contract; public `docs/public/openapi.json` contains only API-key-facing paths. Current-state tables versus audit history are in [Main SQLite database](#main-sqlite-database).

Platform membership facts come only from inbound payloads: NapCat/aiocqhttp use group `sender.role`; Discord uses `guild.owner_id` and `administrator` already on the message; Telegram resolves group senders with `get_chat_member` behind a bounded 300-second cache; Misskey maps a matching room owner. Lark, DingTalk, Kook, Slack, Mattermost, and Satori stay `member`/`unknown`. QQ Official, WeChat Official Account, WeCom, personal WeChat, Line, and WebChat never elevate from platform facts.

Operator usage is in [Authorization](/en/use/authorization). Plugin filter examples are in [Listen to Message Events](/en/dev/star/guides/listen-message-event#permissions-and-actions).

## Dashboard and HTTP API

The Dashboard backend is a FastAPI application served by Hypercorn. HTTP routes live in `astrbot/dashboard/api/`, domain operations in `astrbot/dashboard/services/`, and request models in `astrbot/dashboard/schemas.py`.

Ordinary JSON APIs use a `status` / `message` / `data` envelope. Common statuses are `ok` and `error`, with `warning` in explicitly supported cases. File downloads, SSE, webhooks, static assets, and other protocol-native responses should use the appropriate FastAPI or Starlette response directly.

`astrbot/dashboard/api/router.py` assembles all `/api/v1` routes. The source specification is `openspec/openapi-v1.yaml`; both the Hey API Dashboard client and `docs/public/openapi.json` are generated from it. Do not hand-edit generated clients.

Unified Chat WebSockets can run multiple requests concurrently on one connection. A unique `message_id` correlates each task, response, and interrupt. Follow-up capture, `run_started`, and per-call `agent_stats` must retain the originating request identity; do not reduce the protocol to a session-wide busy flag and one serialized request.

### Data file manager

Dashboard exposes a native runtime `data/` file manager at `/data`. It is not an iframe IDE and does not provide a terminal, code execution, Git, LSP, or arbitrary host-path access. The implementation lives in:

- `astrbot/dashboard/api/data_files.py`
- `astrbot/dashboard/services/data_file_service.py`
- `dashboard/src/views/DataFilesPage.vue`

Routes use a dedicated `Data Files` OpenAPI tag and are not in `PUBLIC_OPEN_API_TAGS`. Authentication reuses `require_dashboard_session_principal`; API keys always receive 403. Actions are `filesystem.read`, `filesystem.write`, and `filesystem.manage`. The collection resource is `Resource.named("filesystem", "collection")`; a single path uses `object_resource("filesystem", relative_path)`.

`DataFileService` resolves the root from `get_astrbot_data_path()`. User paths must be relative to `data/`: absolute paths, empty segments, `.`/`..`, control characters, and Windows reserved names are rejected. Symlinks are metadata-only and cannot escape the root. Classification is path-prefix-first: `plugins/` is read-only until `filesystem.manage` plus step-up; `plugin_data/` is ordinary data; `dist/`, `site-packages/`, `astrbot.lock`, and live databases plus WAL/SHM are hard read-only. A root Dashboard session may read raw `cmd_config.json` and `config/`; `operator` cannot bypass Config API redaction through file reads. Managed configuration saves must parse, validate, persist through the existing config service, and reload; they cannot write raw bytes.

The page lists directories, reads and writes UTF-8 text, creates/renames/moves/deletes, uploads and downloads, previews binaries, and searches filenames recursively. Limits are 1 MiB for editable text, 200 entries on the first directory page, 32 MiB per uploaded file, and 64 MiB per upload request. Search matches basename and relative path only, returns at most 100 hits, uses a 5,000-inode budget, and times out after 3 seconds. Writes use a SHA-256 etag and same-directory atomic replacement; conflicts return 409. Hidden files are shown. Demo mode is read-only. Audit records store a relative-path summary, never file contents.

Usage is in [WebUI](/en/use/webui#data-files).

## Persistent Consistency

`AstrBotConfig.save_config_async()` deep-copies a stable snapshot before leaving the event loop and commits monotonically increasing revisions. An older write that finishes late cannot replace a newer configuration. Async callers should use this API and preserve its temporary-file, `fsync`, and atomic-replace semantics instead of assembling concurrent saves with `to_thread(save_config)`.

Knowledge-base uploads span media files, document metadata, chunk storage, and backend-specific vectors (FAISS or the NumPy exact backend). Validate vector shape and dimension before local writes. If any step fails before metadata commit, compensating cleanup must remove every already-written store so an API-reported failure never leaves a partially queryable document.

## Runtime Root

The source checkout and runtime root are separate concepts. The runtime root defaults to the current working directory, can be overridden with `ASTRBOT_ROOT`, and uses a dedicated user-directory root in packaged Desktop builds.

Mutable state normally lives under `<runtime-root>/data/`:

- `cmd_config.json` and `config/`
- `astrbot.db` (the pre-rename `data_v4.db` is imported once on first startup and kept as a backup)
- `astrbot.lock` (advisory instance lock; a leftover file does not mean a process still holds it. On POSIX the `data/` directory is also flocked, so deleting this file cannot bypass the singleton)
- `plugins/` and `plugin_data/`
- `skills/` and `workspaces/`
- `knowledge_base/`
- `t2i_templates/`
- `backups/`, `temp/`, and `webchat/`

Runtime-root helpers in `astrbot.core.utils.astrbot_path` currently return strings. Wrap those values in `Path(...)` before new core path arithmetic. Do not apply this rule to CLI helpers or the plugin storage capability's `data_directory()`, which already returns a `Path` object.

## Network and Security Defaults

- WebUI, built-in webhooks, and reverse WebSocket listeners bind to loopback by default. Remote access requires an explicit bind address plus suitable firewall, TLS, or trusted reverse-proxy controls.
- `dashboard.trust_proxy_headers` is off by default. Enable it only when a trusted proxy overwrites client-supplied forwarding headers.
- Downloads must verify TLS; do not add `ssl=False` or `verify=False` fallback paths.
- Parse untrusted XML with `defusedxml`.
- Sanitize dynamic Dashboard HTML with DOMPurify; frontend lint rejects unaudited `v-html` usage.
- Redact sensitive values before exposing Agent exceptions to users or logs.
- Controlled log sinks (console, file, Dashboard queue, and Trace payloads) redact recognized patterns such as secret fields, Bearer tokens, URLs, and absolute paths before they leave the process. loguru `diagnose` and `backtrace` are off, so traces no longer dump local variables. Cookies, private chat content, and custom secrets are not guaranteed to be stripped; review logs before sharing.

## Where to Make Changes

| Change                     | Primary location                                             | Also verify                                                             |
| -------------------------- | ------------------------------------------------------------ | ----------------------------------------------------------------------- |
| Messaging platform         | `astrbot/core/platform/sources/`                             | discovery, config metadata, platform docs, send/cleanup tests           |
| Model provider             | `astrbot/core/provider/sources/`                             | `provider_modules.py`, metadata, provider tests                         |
| Agent Runner               | `astrbot/core/agent/runners/`                                | provider config, runner docs, tools and streaming behavior              |
| Pipeline or wake behavior  | `astrbot/core/pipeline/`                                     | stage order, wake reasons, stop propagation, streaming tests            |
| Command syntax and binding | `astrbot/core/command/`, `astrbot/core/star/filter/`         | lexer/binder properties, catalog lifecycle, native command sync         |
| Dashboard API              | `astrbot/dashboard/api/`, `services/`, `schemas.py`          | OpenAPI, generated client, backend/frontend tests                       |
| Authorization              | `astrbot/core/auth/`                                         | action registry, step-up, platform facts, audit, plugin `context.authz` |
| Data file manager          | `data_files.py`, `data_file_service.py`, `DataFilesPage.vue` | path escape, symlinks, etag, step-up, OpenAPI tag allowlist             |
| Unified Chat protocol      | `webchat_service.py`, `webchat/`                             | request identity, concurrency, interrupts, frontend state tests         |
| Plugin SDK/page protocol   | `astrbot/api/`, `astrbot/core/star/`                         | import boundaries, plugin docs, Vitest, Playwright                      |
| Configuration persistence  | `astrbot/core/config/`                                       | defaults/metadata, revisions, concurrent-save tests                     |
| Main SQLite database       | `astrbot/core/db/`                                           | domain protocols, SQLModel tables, schema init, `tests/unit/db/`        |
| Knowledge-base writes      | `knowledge_base/`, `db/vec_db/`                              | multi-store rollback, failure injection, residual/query checks          |
| NapCat event models        | `scripts/napcat/`                                            | run `make napcat-check`; do not edit generated models                   |
