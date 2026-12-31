# AGENTS.md

Shared repository instructions for Codex CLI and OpenCode.

## Working in this checkout

- Inspect the working tree and relevant code before editing. Preserve unrelated
  changes and use the smallest change that completes the user's request.
- Carry implementation requests through the relevant checks. For a review,
  diagnosis, or plan, return the requested evidence or artifact; enter
  implementation when the user has authorized it in this conversation.
- Resolve code facts locally. Ask only for missing decisions that materially
  change scope, behavior, or acceptance; state reasonable assumptions and
  continue independent work. Do not repeat questions already answered.
- Give concise progress updates during sustained work. Finish with the result,
  changed paths, checks actually run, and any remaining blocker. Match the
  user's language unless the requested artifact has a language requirement.
- Use the tools exposed by the active client. Do not assume a particular
  shell, question widget, browser, MCP server, or subagent tool exists. Use
  equivalent available tools without changing repository policy or claiming
  an unavailable check passed.
- Load task-specific instructions from `.agents/skills/`; see its
  [catalog](.agents/skills/README.md). Codex uses `$skill-name` mentions;
  OpenCode can load the same skill by name through its skill tool. Keep shared
  instructions in `SKILL.md` and Codex UI metadata in `agents/openai.yaml`.
  Maintain one shared skill tree; `.codex/` and `.opencode/` remain local.

## Project philosophy

This repository is a **modernized fork of AstrBot**. Keep it lean and
forward-looking instead of extending compatibility indefinitely.

- Do not add or preserve shims for legacy APIs, plugin formats, configuration
  shapes, or knowledge-base layouts. When touching an old/new split, build on
  the current path and remove the old one.
- Target Python 3.15+ only. Do not restore Python 3.10-3.14 fallbacks.
- Prefer the smallest current design that solves the actual problem. A change
  that only works by resurrecting a deprecated path is the wrong design.
- This fork does not publish a PyPI package. It may publish an optional GHCR
  nightly (`ghcr.io/xero-team/astrbot:nightly`) from `master`. Never present
  upstream artifacts as fork artifacts.
- `compose.yml`, `compose-with-napcat.yml`, and `compose-with-searxng.yml`
  intentionally build this checkout with `build:` and tag it `astrbot:local`.
  Preserve that source-build contract; do not replace it with an upstream
  prebuilt image or with the fork nightly. Sidecar images such as
  `mlikiowa/napcat-docker` and `searxng/searxng` stay pulled, not built.
  Documentation is served from the Dashboard at `/help/`; do not restore a
  separate docs container or `docs.astrbot.app` links.
- Agents may maintain this repository. They may commit, push feature branches,
  open development Issues, and open Pull Requests. They must not merge, push
  `master`, force-push protected branches, tag, or publish releases. A human
  maintainer does those actions; do not treat a verbal exception as
  authorization. A PR lands only after a human maintainer review **and** a
  separate AI-assisted review. Follow [AI_POLICY.md](AI_POLICY.md) and
  `.agents/shared/ai-contribution/REFERENCE.md`.
- Open Issues and Pull Requests against `Xero-Team/AstrBot` only. Do not open
  them on upstream `AstrBotDevs/AstrBot`. `gh` may default to the `upstream`
  remote; pass `--repo Xero-Team/AstrBot` (or set `GH_REPO=Xero-Team/AstrBot`)
  and confirm the created URL is under `github.com/Xero-Team/AstrBot` before
  treating the action as done. Opening an Issue or PR on upstream requires
  explicit user confirmation for that target.

## Toolchain and setup

The reproducible development/CI baseline is:

| Tool                | Baseline and source of truth                                                 |
| ------------------- | ---------------------------------------------------------------------------- |
| Python              | 3.15.3 in `.python-version`, CI, and `Dockerfile`; project floor is `>=3.15` |
| Node.js             | 26.15.1 in `.nvmrc`, CI, and `Dockerfile`                                    |
| root npm            | 12.2.3 in the root `package.json` `packageManager` field                     |
| Dashboard/docs pnpm | 12.31.0 in their `package.json` `packageManager` fields                      |
| Python manager      | `uv` (required, currently not patch-pinned)                                  |

Use the globally installed `npm` and `pnpm` commands. Workflows may instead use a
commit-pinned package-manager setup action and invoke its installed binary
directly. A toolchain upgrade must update every matching declaration,
workflow, image build, and lockfile in the same change. CI installs
`shellcheck` from the distro plus pinned `shfmt`/`hadolint` downloads
(`shfmt` 3.15.0, `hadolint` 2.18.0), while the image pins its own
`SHFMT_VERSION` 3.15.0 / `HADOLINT_VERSION` 2.18.0. Those two native-tool pins
are independent by design; check both when either is upgraded and do not
describe them as already aligned.

Start a fresh checkout with:

```bash
make doctor
make bootstrap
```

`make doctor` is strict. It checks Python 3.15.x, `uv`, Node 26.x, and
pnpm 12.31.x; on POSIX it also requires `shellcheck`, `shfmt`, and `hadolint`.
Docker is optional. Windows additionally needs GNU Make and PowerShell 7, while
`check-ps` needs PSScriptAnalyzer; `doctor` does not currently validate those
three items. `make bootstrap` installs the locked Python development
environment, root Node formatting tools, and Dashboard dependencies. It does
not install docs dependencies.

For the integrated development servers:

```bash
make dev       # backend on 127.0.0.1:6185, Vite dev server on port 3000
make status
make stop
make perf      # Linux-only: attach a sampler to the running backend
```

Windows uses `scripts/make_dev.ps1`; POSIX uses `scripts/make_dev.sh`. PID files
live in `.make/`, with backend logs in `backend_run*.log` and Dashboard logs in
`frontend_run*.log`. `make dev` starts source-mode servers without a production
Dashboard or documentation build. `make perf` is a Linux-only sidecar: it
attaches to the already-running backend (`MODE=cpu|idle|mem`, default 30s) and
writes under `.tmp/perf/`; it does not start or wrap `make dev` / `make run`.
`DURATION=0` starts a background cpu/idle sampler until `make stop-perf` /
`make stop`; `MODE=mem` stays in the foreground and is stopped from another
shell. `RATE` is samples/sec for cpu/idle (`DURATION=0` defaults to 10 with
`--nonblocking`; otherwise py-spy samples at 100). `MODE=mem` needs
`uv sync --group perf --locked` once; that group is not part of bootstrap.
`make run` syncs the locked runtime environment, builds the Dashboard and
documentation, copies `dashboard/dist` (including `help/`) into `data/dist`,
then starts both servers; it does not build a Python wheel or sdist.
`make build-docs` builds the Dashboard first and then the docs, so it is not a
docs-only target. `make docs` starts a standalone VitePress preview with base
`/`. The Vite command uses `--host`, so treat port 3000 as a development-only
surface rather than a production endpoint.
`make pr-test-full` runs `scripts/pr_test_env.sh` (POSIX) or
`scripts/pr_test_env.ps1` (Windows) for a CI-shaped local pass;
`make pr-test-full-fast` skips the environment sync and Dashboard build but
still runs lint, the full pytest suite with coverage, and the startup smoke
test. `make worktree-add <branch> [base]` and `make worktree-rm <branch>` manage
sibling worktrees under `WORKTREE_DIR` (default `../astrbot_worktree`);
`worktree-add` branches from the current `HEAD` unless a base is supplied.

For focused work, use the component directly:

```bash
uv sync --group dev --locked
uv run main.py

cd dashboard
pnpm install --frozen-lockfile
  pnpm dev
  pnpm build
  pnpm test
  pnpm i18n:check
  cd ..

cd docs
pnpm install --frozen-lockfile
pnpm run docs:dev
pnpm run docs:build
cd ..
```

On first backend startup the default Dashboard username is `astrbot`; a random
password is printed only to an attached operator terminal, and set
`ASTRBOT_DASHBOARD_INITIAL_PASSWORD` to supply one instead. Runtime state lives
under `data/`.

### Dependency and lockfile matrix

Keep each dependency surface with its actual installer:

| Surface                 | Manifests / policy                                        | Authoritative install input                          |
| ----------------------- | --------------------------------------------------------- | ---------------------------------------------------- |
| Python runtime/dev      | `pyproject.toml`, `requirements.txt`                      | `uv.lock`; use `uv sync --locked`                    |
| Python optional perf    | `pyproject.toml` `perf` group; Linux `memray` only        | `uv.lock`; `uv sync --group perf --locked`           |
| root repository tooling | `package.json`                                            | `package-lock.json`; use `npm ci`                    |
| Dashboard               | `dashboard/package.json`, `dashboard/pnpm-workspace.yaml` | `dashboard/pnpm-lock.yaml`; use frozen pnpm installs |
| docs                    | `docs/package.json`, `docs/pnpm-workspace.yaml`           | `docs/pnpm-lock.yaml`; use frozen pnpm installs      |

Runtime Python dependency changes must update `pyproject.toml`,
`requirements.txt`, and `uv.lock`: local/quality jobs consume the uv lock, while
the Docker and smoke-test paths still install `requirements.txt`. The optional
`perf` group is not a runtime dependency; do not add it to `requirements.txt`.
Do not reintroduce a root `pnpm-lock.yaml`; root tooling uses `package-lock.json`.

## Tests, checks, and formatting

```bash
uv run pytest
uv run pytest tests/unit
uv run pytest tests/unit/test_event_bus.py
uv run pytest tests/unit/test_event_bus.py::TestEventBusDispatch::test_dispatch_processes_event
uv run pytest --test-profile blocking
make test-blocking
```

Python function coverage for the `astrbot` package is gated at 99% via
`scripts/check_function_coverage.py` in the coverage CI job. Typing-only
`@overload` signatures and stub bodies are excluded from that denominator.
`pyproject.toml` `fail_under = 65` is the legacy low-water line for that job;
99% function coverage is the enforced Python gate.
Dashboard Vitest gates `src/**/*.ts` in `dashboard/vitest.config.ts` at 95%
functions, 93% lines, and 92% statements. The exclusion list in
`dashboard/vitest.config.ts` is an intentional policy decision, not an
accidental waiver: generated OpenAPI, declarations, `main.ts`, all
`src/views/**`, `src/router/index.ts`, `src/plugins/**`, the eight listed chat
composables (`useMessages.ts`, `messagesTypes.ts`, `messageContent.ts`,
`messageRecordMutations.ts`, `messageHistory.ts`, `chatRequestFlags.ts`,
`chatStreamReader.ts`, `useProviderSources.ts`), and the Monaco/Shiki loaders
are intentionally ungated because they are page/wiring/loader surfaces covered
by smoke, build, and manual checks instead of line thresholds. Changing that
list requires updating this policy paragraph and the comment beside the
exclusion list. Vue SFC smoke tests stay under `dashboard/tests/` but are not
in that denominator because v8 counts template closures.

Tests use `pytest-asyncio` in `strict` mode; mark async tests explicitly.
`testpaths` covers `tests/` and `docs/tests/`. `tests/conftest.py` sets test-mode
environment flags and classifies tests into the `all` and `blocking`
`--test-profile` tiers; `tests/integration/` and `tests/e2e/` are auto-marked
`integration`, while `tests/unit/`, `tests/agent/`, and `docs/tests/` are
auto-marked `unit`. The `blocking` profile excludes `slow`, `integration`, and
`live`. `platform` and `provider` are domain tags and do not remove tests from
the blocking gate. Put a regression test next to the nearest existing coverage
(`tests/unit/`, `tests/agent/`, or a specialist directory).
Dashboard Vitest files live under `dashboard/tests/` as `*.vitest.ts`; `pnpm
test` also runs node test scripts and a collection check, and `pnpm test:smoke`
aliases the full Dashboard test run.
Browser-level Dashboard tests live under `dashboard/tests/e2e/` and use
`dashboard/playwright.config.ts`; the plugin UI suite starts its isolated
backend through `tests/e2e/plugin_ui_test_server.py`. Install the required
Playwright browsers before running `pnpm test:e2e` from `dashboard/`. CI runs
the Chromium project; Firefox and WebKit stay in `playwright.config.ts` and
run on workflow_dispatch.

The repository gates are deliberately separate:

```bash
make check                 # host-platform format/lint/build gate
make check-all-platforms   # add PowerShell validation on POSIX
make test                  # full pytest suite
make test-blocking         # pytest --test-profile blocking
make quality               # focused pyright/security/audit/complexity/semgrep/vulture gates
make quality-report        # broader report; not currently a required CI gate
```

`make check` is not a complete CI-equivalent umbrella:

- On Windows it checks Python, Dashboard, data, Markdown, TOML, YAML, PowerShell,
  and GitHub Actions workflows.
- On POSIX it checks Python, Dashboard, data, Markdown, TOML, YAML, shell, the
  Dockerfile, and GitHub Actions workflows. The Dashboard surface covers eslint,
  knip, jscpd duplication, Vitest smoke tests, i18n, and a production build.
- On POSIX, `make check-all-platforms` adds `check-ps`. On Windows,
  `make check` already includes `check-ps`, so the target repeats that check and
  still does not emulate the POSIX shell/Docker surfaces. CI runs those
  surfaces, tests, quality, docs, and security jobs separately.

`make check` does not invoke writing formatters, but it is not filesystem
read-only: the Dashboard build writes `dashboard/dist/` and `data/dist/` and may
regenerate the tracked MDI subset assets. `make quality-report` is not a
required CI gate at present, but its commands still propagate non-zero exit
codes.
`quality-web-audit` runs Dashboard `pnpm audit --audit-level=low` with
`--ignore-registry-errors`, so a registry timeout does not fail `make quality`.
`quality-pyright` uses `pyrightconfig.quality.json`; `quality-report-pyright`
runs the full checkout configuration. `C90` is selected in the project Ruff
configuration with `max-complexity = 30`, so `check-py-lint` and
`quality-complexity` enforce the same threshold. `quality-radon-cc`,
`quality-radon-mi`, `quality-report-ruff`, and `quality-report-dup` are advisory
reports: radon has no failing threshold here, and the remaining Ruff
`SIM`/`TRY`/`B`/`PERF` backlogs are counted instead of gated. Selected
low-backlog rules from those families are promoted individually in
`pyproject.toml`; do not select entire families because `TRY003` and `B008`
retain large intentional backlogs. `quality-bandit` scans `astrbot` and `scripts`
at medium severity and above, while `quality-report-bandit` includes low-severity
findings as advisory data.

`check-py-dup` runs root `jscpd` (installed by `make bootstrap` from root
`package.json`) against `.jscpd.json` to enforce the Python exact-clone budget
and reject empty scans. Dashboard `check-web-dup` uses `dashboard/.jscpd.json`
with the same budget and `failOnEmpty` contract. Advisory similarity reports are
`make quality-report-dup` for Python and `make check-web-dup-report` for the
Dashboard.

`quality-semgrep` runs the repository rule pack that also belongs to the
`semgrep-project-review` skill, `quality-vulture` runs the dead-code scan, and
`check-workflow` runs `actionlint` plus `zizmor` over `.github/workflows/`. Those
CLIs come from `uvx` at pinned versions and are never added to `pyproject.toml`,
`uv.lock`, or the runtime image. Interface parameters that must keep their name
for a protocol or external contract carry an inline `# noqa: V107` at the
declaration.
`.github/zizmor.yml` holds the only allowed ignores, each with the repository
policy that justifies it; fix workflow findings instead of extending that list
without a recorded reason.

The native POSIX linters (`shellcheck`, `shfmt`, and `hadolint`) are required,
not optional. PowerShell checks require PowerShell 7 and PSScriptAnalyzer.

`make format` writes across all supported file types and normalizes line
endings. Targets such as `format-py`, `format-web`, and `format-md` are scoped
only by file type, not by the files changed for the current task. In a dirty
worktree, run Ruff or Prettier directly on the intended paths when unrelated
same-type edits must be preserved. Ruff uses line length 88, target `py315`,
and mccabe complexity 30. Pre-commit runs Ruff and `pyupgrade --py315-plus`.

## Architecture

AstrBot normalizes messages from IM platforms, sends them through an ordered
pipeline, invokes Stars and/or an agent, then responds through the originating
adapter.

### Startup and ownership

- `main.py` imports root-level `runtime_bootstrap` and calls
  `initialize_runtime_bootstrap()` before importing AstrBot core modules. That
  call installs the certifi-backed verified SSL context from
  `astrbot/utils/http_ssl_common.py` and patches aiohttp's verified context.
  Keep imports above that call minimal.
- `astrbot/application.py` is the single process startup path for `main.py` and
  the `astrbot` console entry point. Both callers apply startup-only environment
  flags before core imports, then hand off to `run_application()`, which takes
  the cross-process `astrbot/runtime_instance_lock.py` lock on the data
  directory, calls `prepare_runtime_environment()`, resolves Dashboard assets
  through one `resolve_dashboard_assets()` helper, installs log routing, calls
  `create_runtime_services()`, and then starts `InitialLoader`. The CLI
  (`astrbot/cli/__main__.py`, `astrbot run`) still requires the `.astrbot`
  marker and `main.py` alone accepts `--webui-dir`; do not give the CLI a second
  Dashboard asset path. When changing startup behavior, change the shared
  runner and test both entry points.
- Dashboard assets resolve in this order: explicit `--webui-dir`,
  `dashboard/dist`, `data/dist`, then the bundled `astrbot/dashboard/dist`, with
  version-compatibility checks. `scripts/sync_dashboard_dist.py` embeds
  `docs/.vitepress/dist` as `help/` and copies the result to `data/dist`.
- `create_runtime_services()` builds the runtime-owned `RuntimeServices`:
  configuration, `RuntimeCatalogs`, SQLite database, preferences, Playwright
  renderer, file-token service, pip installer, authorization service, WebChat
  queue manager and run coordinator, follow-up coordinator, LLM metadata
  catalog, metrics runtime, computer runtime, tool image cache, TOTP runtime
  state, and demo mode.
- Importing `astrbot.core` or `astrbot.core.runtime_services` must stay inert:
  no user-data access, directory creation, logger configuration, scheduler
  startup, or service construction at import time. Construction belongs in the
  explicit factory after bootstrap; `tests/unit/test_core_import_smoke.py`
  protects this boundary.
- `InitialLoader` runs `AstrBotCoreLifecycle` and `AstrBotDashboard`.
  `AstrBotCoreLifecycle` owns manager initialization, the bounded event queue,
  pipeline schedulers, plugins, cron, memory runtime, knowledge bases,
  sub-agents, background tasks, and LIFO shutdown order. It publishes the
  aggregate `CoreRuntime` that `AstrBotDashboard` receives.
- In this fork, exercise the console entry point from the source checkout with
  `uv run astrbot ...`; installing the PyPI package named `astrbot` installs the
  upstream distribution.

### Message flow

1. Adapters under `astrbot/core/platform/sources/` normalize inbound traffic to
   `AstrMessageEvent` and enqueue it through `Platform.commit_event()`, which
   drops with a warning when the bounded queue is full.
2. `EventBus` chooses the `PipelineScheduler` for the event's config id and
   dispatches it under bounded concurrency (`max_concurrency=128`, queue
   `maxsize=1024`) while retaining strong task references.
3. `astrbot/core/pipeline/bootstrap.py` defines the fixed sequence from
   `WakingCheck` through `AdmissionCheck`, `SessionStatusCheck`,
   `TurnCoalesce`, `RateLimit`, `ContentSafetyCheck`, `PreProcess`,
   `GroupMessageHistory`, `Process`, `ResultDecorate`, and finally `Respond`.

The scheduler supports async stages and async-generator onion middleware.
Preserve stage ordering, stop-propagation, and cancellation semantics. The
former `pipeline/stage_order.py` and `pipeline/whitelist_check/` are gone; turn
routing lives in `pipeline/turn_router.py` (`route_turn`) and coalescing in
`pipeline/turn_window.py` (`TurnWindowManager`). Detached work replays through
`ResultDecorateStage` with the same ordering.

Group wake behavior is explicit. `llm_access.group`, `llm_access.reply_to_bot`,
and continuation state control group LLM admission. Mentions are message-chain
markers, not a wake policy. `WakingCheckStage` records the selected
`wake_reasons` on the event. Do not restore `platform_settings.group_wake_policy`
or implicit mention/reply wakeups. Built-in command availability is stored
per handler in the command database; the removed `disable_builtin_commands`
field is not migrated or read by runtime code and must not become a pipeline
switch again. Command identity is `command_id`
(`{plugin}:{original path with dots}`). Do not restore handler-name or fossil
short-name lookup for `alter_cmd` or `command_configs`. Built-in names and
aliases stay as declared unless the row has `resolution_strategy=manual_rename`.
Command config sync preserves unmatched rows; uninstall or failed-plugin cleanup
deletes a plugin's rows by module prefix only when configuration deletion is
requested. Startup does not patch leftover
columns onto an existing main database. The pre-rename `data/data_v4.db` is
imported once into `data/astrbot.db`, and later schema changes are forward
migration revisions recorded in the `_schema_migrations` ledger
(`astrbot/core/db/migrations/`); never edit an applied step, because its
checksum fails startup.

### Agents, providers, and runners

- `astrbot/core/agent/` contains the shared local LLM agent runtime. The tool
  loop is `runners/tool_loop_agent_runner.py`; `conversation_loop.py` only
  handles opt-in BTW conversation admission, and `tool_executor.py` declares the
  abstract executor protocol implemented by
  `astrbot/core/astr_agent_runtime/tool_executor.py`. Context management
  (`context/`), MCP (`mcp_client.py`), and handoffs (`handoff.py`) live here as
  well.
- `astrbot/core/astr_agent_runtime/` owns the built-in agent: `context.py`
  (`AstrAgentContext`), `hooks.py`, `main_agent/` (assembly, with prompts in
  `astrbot/core/astr_main_agent_resources.py`), `runner.py`, `tool_executor.py`,
  `computer/` (booters, `process_sandbox/`, olayer) and `tools/` (built-in
  tools, `registry.py`). Shared media and quoted-message helpers live in
  `astrbot/core/agent_media.py`. `astrbot/core/tools/` keeps the non-agent tool
  helpers (`function_tool_manager.py`, `skill_tools.py`, `coding_tools.py`,
  `work_tools.py`, the web-search router).
- `astrbot/core/agent/btw/` is a second, opt-in agent runtime for `/work`:
  classifier routing, `work_loop.py`, coding agents/runners, and work sessions.
  It is reachable through the `astrbot.api` BTW helpers and must stay out of
  default-path module imports.
- `astrbot/core/subagent_orchestrator.py` owns configured sub-agents and
  registers handoff tools only.
- `astrbot/core/execution_context.py` (`CoreExecutionContext`) replaced the
  removed `astrbot/core/star/context.py`, and `astrbot/core/tool_catalog.py`
  assembles the per-surface tool catalog from built-in, MCP, and skill tools.
- Provider primitives cover chat completion, classifier, STT, TTS, embeddings,
  and rerank. Concrete types self-declare through `@register_provider_adapter`
  descriptors and register through the static type-to-module map in
  `astrbot/core/provider/provider_modules.py`; `ProviderManager` imports the
  selected module lazily, and catalogs are runtime-owned rather than global.
  Add new built-in provider modules to that map instead of importing every
  source eagerly.
- Dify, Coze, DashScope applications, and DeerFlow are **third-party Agent
  runners** under `astrbot/core/agent/runners/`, not chat-provider source
  implementations. Keep their lifecycle and response mapping in the runner
  path even when their configuration records are provider-like.
- The tool-loop runner emits an `agent_stats` event after every completed model
  call, including intermediate calls before tools. WebChat consumes those
  events as request-scoped protocol messages; other platforms drop them while
  observability still counts the call. Preserve their ordering and do not
  collapse them back into a final-only summary.

### Stars and supporting subsystems

- The plugin system is under `astrbot/core/star/`; built-in Stars live in
  `astrbot/builtin_stars/`, and user Stars load from `data/plugins/`.
  Plugin-facing code imports the supported SDK from `astrbot.api`.
  `PluginManager` is a composition root over the catalog, runtime loader,
  lifecycle, extension coordinator, and package installer; the pre-split
  `star_manager` monolith and `star/star_tools.py` are gone.
- Dashboard Extension Protocol v1 is owned by
  `astrbot/core/star/dashboard_extension.py` and exposed to plugins only through
  `astrbot.api.dashboard`, with a sibling `dashboard:` metadata section.
  Extensions declare `requires.dashboard_extension: 1`, content-addressed
  `assets.v1.json` manifests, and structured Actions registered during
  plugin `initialize()`. Keep the sandboxed iframe
  (`sandbox="allow-scripts"`) and host-managed Action boundary; do not add
  arbitrary Dashboard HTTP proxies, legacy page metadata, or direct access to
  Dashboard authentication state.
- Long-lived resources must be owned by the lifecycle that creates them and
  have explicit termination. Re-raise `asyncio.CancelledError` when broad
  exception handling is unavoidable; the documented exception is awaiting a
  just-cancelled child during shutdown.
- Other major subsystems are `pipeline/`, `platform/` (adapters plus the
  `session_bridge*` transport), `provider/`, `config/`, `message/`,
  `knowledge_base/`, `conversation_mgr.py`, `memory/`, `cron/`, `skills/`,
  `astr_agent_runtime/computer/` (with `process_sandbox/` for
  bubblewrap/Seatbelt/seccomp/Windows AppContainer plus `fs_policy.py`,
  `network.py`, and an in-process egress `proxy.py`), `tools/`,
  `webchat/` (request-scoped chat runs), `observability/` (metrics and trace
  runtime), `auth/` (unified `AuthorizationService` for admission and
  preflight), `command/` (command binder and engine, exported through
  `astrbot.api.command`), `db/`, `backup/`, and `astrbot/utils/`.

### Dashboard protocol

- FastAPI routes live in `astrbot/dashboard/api/`, are assembled under
  `/api/v1` by `api/router.py`, and delegate domain work to
  `astrbot/dashboard/services/`. Shared request models belong in
  `astrbot/dashboard/schemas.py`.
- Ordinary JSON endpoints use the structured `status` / `message` / `data`
  envelope from `astrbot/dashboard/responses.py`, whose helpers are `ok()` and
  `error()`. `"status": "warning"` is protocol-legal and is currently emitted
  inline only by the plugin route (`api/plugins.py`); add a helper instead of
  hand-rolling the envelope elsewhere. Do not wrap protocol responses that must
  remain raw: file/export downloads, SSE streams, WebSockets, third-party
  webhook callbacks, and static/public responses.
- The contract source is `openspec/openapi-v1.yaml`, enforced for HTTP paths by
  `tests/unit/test_openapi_contract.py`. Runtime routes, the source spec,
  generated clients/docs, frontend call sites, and backend/frontend tests must
  change together. The unified-chat WebSocket payload is not described in the
  spec, so keep `astrbot/core/webchat/` and its Dashboard consumers in sync
  manually and test them.
- Unified Chat WebSockets multiplex concurrent chat runs by unique `message_id`
  on `/api/v1/unified-chat/ws`; a duplicate active `message_id` is rejected.
  Request tasks, interrupts, follow-up capture, `run_started`, and streamed
  `agent_stats` metadata are request-scoped. Do not reintroduce a session-wide
  busy flag or emit a response without the originating request identity.

### Persistent state consistency

- `AstrBotConfig.save_config_async()` snapshots the configuration before
  leaving the event loop and uses monotonically increasing revisions so a late
  older write cannot replace a newer committed snapshot. Preserve atomic
  temporary-file replacement and use this API for async save paths instead of
  ad-hoc `to_thread(save_config)` calls.
- Knowledge-base uploads span parsed media, metadata storage, document storage,
  and vector stores. Validate vector shape in `astrbot/core/db/vec_db/`
  (`faiss.py`, `exact.py`) before local writes and keep compensating cleanup
  (`kb_helper.py`) for every store when an upload fails before metadata commit.
  A partial document must never remain queryable after a reported upload
  failure.
- Configuration documents carry a monotonic `schema_revision`
  (`astrbot/core/config/migrations/`, currently 16). A configuration-shape change
  adds a forward migration step; never edit an applied step, and never accept a
  document whose revision is newer than the build. Unlike the SQLite ledger,
  config migrations are keyed only by revision integer, so immutability is a
  convention rather than a load-time checksum. Revision 6 removed the flat
  sandbox `allow_network` key in favour of nested per-role policies, revision 7
  dropped the removed QQ Official `use_markdown` platform option, revision 8
  drops the removed UI-only platform `logo_token` field, and revision 9 drops
  the removed local agent-runner compression `max_turns`, `trim_turns`, and
  `overflow_strategy` options, revision 10 drops the removed Gemini 2.x
  `gm_thinking_config.budget` field from saved provider entries while keeping
  `gm_thinking_config.level`, revision 11 sanitizes `dashboard.max_content_length_mb`,
  revision 12 materializes `enable_prompt_cache_key`, revision 13 materializes
  the tool-history compression defaults, revision 14 materializes the nightly
  idle-compaction defaults, revision 15 materializes the deferred tool-search
  defaults, and revision 16 adds an empty `permission_rules` list.
- Message traces persist to `data/logs/traces.db` behind the nested `trace.*`
  config keys (`trace.db_path`, `trace.db_max_mb` 80, `trace.retention_days` 7)
  and feed the Dashboard trace explorer plus the log-broker diagnostics export.
  Storage cleanup (`astrbot/core/utils/storage_cleaner.py`) covers logs, cache,
  and traces, and must know every new log/trace store that can grow unbounded.
  A changed `trace.db_path` needs a restart before cleanup will touch it.

## Security invariants

Treat these as design constraints, not optional hardening:

- Dashboard binding defaults to `127.0.0.1`. Binding to `0.0.0.0` or another
  non-loopback address must be an explicit deployment choice with firewall,
  authentication, and preferably TLS/reverse-proxy protection.
- `dashboard.trust_proxy_headers` defaults to false. Enable it only behind a
  trusted proxy that overwrites forwarding headers; never trust spoofable
  client headers on a directly exposed server.
- Dashboard authentication rate limiting is enabled by default and its
  per-client registry is bounded. Do not bypass the login/TOTP checks or
  reintroduce attacker-controlled, unbounded limiter state.
- Authorization runs through the single fail-closed `authorize()` path in
  `astrbot/core/auth/service.py`: an unknown action, missing context, or
  evaluation error denies instead of allowing. Do not reintroduce
  `event.is_admin()`/`admins_id` checks or a second, weaker decision path.
- Download/update HTTP clients must verify certificates and hostnames. Do not
  restore `CERT_NONE`, `ssl=False`, `verify=False`, or an automatic insecure TLS
  retry after certificate failure.
- Remote MCP URLs reject localhost/private/link-local/reserved targets by
  default and HTTP clients do not follow redirects. Private-network access is
  allowed only through the explicit per-server `allow_private_network` opt-in;
  preserve DNS/IP validation and redirect blocking.
- Build outbound HTTP through the named `OutboundRequestPolicy` values in
  `astrbot/core/utils/outbound_http.py` (`MCP_REMOTE`, `JSON_FETCH`,
  `PLUGIN_REGISTRY`, and domain-specific builders). They own scheme, host, port,
  redirect, response-size, and DNS re-validation limits; do not hand-roll
  aiohttp/httpx clients for new download, update, or plugin paths.
- Restricted Local computer file access goes through
  `astrbot/core/astr_agent_runtime/computer/local_file_security.py` and
  `local_file_security_windows.py`. A dedicated Windows CI job hard-gates
  `tests/unit/test_local_file_security.py`; do not weaken the shared helper to
  make a platform-specific test pass.
- Sanitize all untrusted rendered HTML with DOMPurify before `v-html`. Do not
  weaken the existing README, changelog, code-rendering, or config-hint
  sanitization paths to fix display issues.
- Parse untrusted XML with `defusedxml` (as the Satori adapter does), not the
  standard library parser without equivalent protections.
- User-facing agent failures remain generic. Redact provider errors, URLs,
  credentials, tokens, and sensitive configuration before logs or API/message
  responses; use `safe_error` / `redact_sensitive_text` and preserve config API
  redaction/restoration behavior.

## Generated artifacts and documentation

### OpenAPI

When changing Dashboard routes, schemas, or `openspec/openapi-v1.yaml`, run:

```bash
cd dashboard
pnpm generate:api
cd ..
node node_modules/prettier/bin/prettier.cjs --write --ignore-path .gitignore "dashboard/src/api/generated/openapi-v1/**/*.ts"
uv run python docs/scripts/update_openapi_json.py
node node_modules/prettier/bin/prettier.cjs --write docs/public/openapi.json
```

Commit the generated Hey API client under
`dashboard/src/api/generated/openapi-v1/` and the filtered public document at
`docs/public/openapi.json`. The repository-wide `.prettierignore` excludes
generated client code, so the explicit `--ignore-path .gitignore` is required
to reproduce its checked-in formatting. These formatting commands are
mechanical; do not hand-edit either generated output.

### Documentation

User/developer documentation is bilingual. A behavior, command, navigation, or
configuration change normally requires matching updates under `docs/zh/` and
`docs/en/`, plus `docs/.vitepress/config.mjs` when navigation changes. Keep the
two languages structurally aligned, but write natural translations rather than
copying stale text. For renamed, moved, or merged WebUI entry points, include
an old-to-new mapping in the relevant docs (see `docs/zh/use/webui.md` and
`docs/en/use/webui.md`).

Validate documentation with:

```bash
cd docs
pnpm install --frozen-lockfile
pnpm run docs:build
cd ..
make check-md
```

`make check-md` enumerates tracked Markdown with `git ls-files` through
`scripts/run_tracked_node_tool.py`, which skips paths that no longer exist on
disk. Run Prettier and markdownlint explicitly on new untracked pages before
they are added to the index.

The production Dashboard serves the VitePress build at `/help/`
(`astrbot/dashboard/docs_href.py`). `docs:dev` serves at `/` and passes
`--host`; a plain `docs:build` already defaults to the `/help/` base. `make run`
and `make build-docs` copy `docs/.vitepress/dist` into `dashboard/dist/help` and
then `data/dist` through `scripts/sync_dashboard_dist.py`, while the runtime
image copies it into `astrbot/dashboard/dist/help` and `dashboard/dist/help`.
`make build-docs` first builds the Dashboard, so it is not docs-only. Do not
commit that generated tree, and do not create ad-hoc summary/report Markdown
files. Do not point Dashboard, API errors, changelogs, plugin READMEs, or
config hints at `docs.astrbot.app`. Do not restore `Dockerfile.docs` or a
separate docs Compose service.

### NapCat generated models

`astrbot/core/platform/sources/napcat/generated/ob11_events.py` is generated
from NapCat's OneBot v11 TypeScript definitions at the revision pinned in
`scripts/napcat/napcat-revision.txt`. Never edit it by hand. The generator
checks that revision out under `.tmp/NapCatQQ`, so refresh it intentionally when
consuming a new NapCat revision, then run:

```bash
make napcat-check
```

The generator Ruff-formats the checked-in model itself; `make napcat-check`
then regenerates from the pinned schema, runs the focused NapCat
adapter/codegen tests, and fails on a dirty generated file.
`linux-development.yml` runs it on every push and pull request. Intermediate
schema files under `.tmp/napcat-schema` are not committed; review and commit the
generated Python diff with its runtime/test changes.

## Conventions

- **KISS / first principles:** do not add abstractions, dependencies, switches,
  or compatibility layers without a current need.
- **Inline first:** extract a helper when identical logic repeats at least three
  times or a continuous function would otherwise grow past roughly 50 lines.
  Do not fragment linear code into tiny wrappers.
- **Exception hygiene:** broad `except Exception` handlers are limited to
  boundaries that must not propagate a failure: message entry, plugin
  execution, Dashboard/HTTP routes, adapter polling, and best-effort cleanup.
  Each such handler either logs at `debug` with `exc_info=True` (or `warning`
  when the failure should surface), narrows the caught type to the expected
  failure class, or carries a justification comment at the site;
  `contextlib.suppress(...)` with a comment counts. Non-boundary code lets
  failures propagate, and `asyncio.CancelledError` is never absorbed except
  when awaiting a just-cancelled child during shutdown or consuming a detached
  future. Ruff S110 stays enabled; S112 stays explicitly ignored.
- **Cross-platform:** consider Windows, macOS, Linux, Arm64, and x86 where the
  touched behavior applies, while retaining the Python 3.15+ baseline.
- **Paths:** use `pathlib.Path`. Runtime path helpers in
  `astrbot.core.utils.astrbot_path` return strings, so wrap them with `Path(...)`
  for path operations. Never hardcode runtime data/temp roots.
- **Runtime roots:** source checkout and runtime root differ. `ASTRBOT_ROOT` can
  relocate mutable state; most state belongs under `<root>/data/`. Tests must
  use temporary roots, never a developer's real `data/`.
- **Import boundaries:** `astrbot/api/` must not import Dashboard or concrete
  provider/platform sources, `astrbot/core/` must not import `astrbot.api`, and
  the agent runtime must not import `astrbot.core.provider`. Shared core modules
  and built-in Stars must not depend on concrete sources except in the
  registration/discovery owners. `tests/unit/test_import_boundaries.py` guards
  these paths and also pins both entry points to the shared application runner;
  still review relative imports and ownership explicitly.
- **Docstrings:** use Google style (`Args:`, `Returns:`, `Raises:`). Write new
  comments in English; match surrounding Chinese only where consistency is
  materially clearer.
- **Version sync:** keep `[project].version` in `pyproject.toml` and
  `astrbot.__version__` synchronized. `astrbot/core/config/default.py` derives
  `VERSION`; do not hardcode it.
- **Fork URLs:** use `Xero-Team/AstrBot` for fork-owned repository metadata,
  clone/edit/source links, releases, and deployment claims. `AstrBotDevs`,
  `soulter`, and other upstream links are allowed only when deliberately citing
  provenance, the upstream sync source, or a service the fork still consumes;
  label that relationship instead of implying fork ownership.
- **Skills:** load from `.agents/skills/`. Policy vs facts stay split
  (`SKILL.md` vs `REFERENCE.md` / shared files). Catalog:
  `.agents/skills/README.md`. Cite those files; do not paste them.
  `archify` is a checkout-only maintainer renderer; hatch sdist excludes
  `/.agents`, and the runtime image must not copy it. Verify the two
  vendored/overlaid skills with `make check-archify` and
  `make check-dashboard-ui` after editing them; neither target is part of
  `make check`.
- **Commits/PRs:** follow
  `.agents/shared/conventional-commit/REFERENCE.md` when generating,
  reviewing, or classifying commit messages. Use English Conventional
  Commits: `<type>(<optional scope>): <description>`. Allowed types are
  `feat`, `fix`, `refactor`, `perf`, `style`, `test`, `docs`, `build`,
  `ops`, and `chore`. Write a lowercase imperative description without a
  trailing period; keep the header under about 70 characters. Mark
  breaking changes with `!` before `:` and a `BREAKING CHANGE:` footer.
  Put issue IDs in footers (`Fixes #123`), never as scopes. When an
  agent generates or finalizes the message, run
  `date -u '+%Y-%m-%dT%H:%M:%SZ'` and append `AI-Generated: true` plus
  `Generated-At: <result>` as footers. Agents may commit, push a feature
  branch, and open a PR as maintenance. They must not merge, push `master`,
  or tag. Open fork Issues/PRs with `--repo Xero-Team/AstrBot`. Do not file
  against `AstrBotDevs/AstrBot` without explicit user confirmation for that
  upstream target. Agent-authored PRs end with `## Agent note`. Human-authored PRs
  end with `## Human note`. Use the typed file under
  `.github/PULL_REQUEST_TEMPLATE/` that matches the Conventional Commit
  type (`feat.md`, `fix.md`, `docs.md`; group `perf`/`style` with
  `refactor.md`; group `build`/`ops`/`test` with `chore.md`). Preserve
  upstream subjects verbatim on cherry-pick/adapt; see the sync-upstream
  skill.

## Upstream synchronization

The default upstream integration method is **cherry-pick**, not merge. Ensure
the remote is correct, fetch it, and enumerate commits oldest-first from the
full marker in `upstream-sync.yaml`:

```bash
# Run add when the remote is absent, or set-url when it already exists.
git remote add upstream https://github.com/AstrBotDevs/AstrBot.git
git remote set-url upstream https://github.com/AstrBotDevs/AstrBot.git
git fetch --prune --tags upstream
git log --reverse --topo-order --format="%H %s" <last_synced_sha>..upstream/master
```

Review and cherry-pick the displayed commits in order. A merge is reserved for
an explicitly justified bulk sync where per-commit cherry-picks are
impractical. Resolve conflicts in favor of this fork's no-legacy, Python
3.15-only policy, current dependency/toolchain choices, composition-based UI,
and fork documentation/deployment model.

Apply mode records an independent Codex review for every commit, including
`skip` and `revisit`, before the decision enters the ledger. The actor may be
Codex or OpenCode; the reviewer is a fresh Codex session. See
`.agents/skills/sync-upstream/SKILL.md`.

You may skip an upstream version-bump commit, but after absorbing that release
you must still update `pyproject.toml`, `astrbot/__init__.py`, and the matching
`changelogs/vX.Y.Z.md`. Keep only entries for changes actually absorbed and
record fork-specific deviations.

Update `upstream-sync.yaml` in the same change set with the upstream repo and
branch, the full last-processed upstream object name, UTC timestamp, method,
`source_pr` provenance, and an honest note about included/skipped commits and
conflicts. `FETCH_HEAD`, abbreviated hashes, and git notes are not shared sync
state. Use `git rev-parse upstream/master` when recording the fetched upstream
head. The append-only decision ledger lives at `upstream-decisions.jsonl` in the
repository root; never rewrite or delete recorded entries.

## GitHub automation

Repository governance automation lives in `.github/workflows/` and
`scripts/github/` with `.github/labels.yml`, `.github/label-rules.yml`, and
`.github/opencode/` as configuration:

- `triage.yml` syncs label definitions and applies deterministic labels via
  `scripts/github/triage_apply.py`. Maintainer-authored items and items labeled
  `maintainer` skip triage.
- `ai-review.yml` gates AI review in `scripts/github/prepare_ai_review.py`,
  collects bounded untrusted PR context in `collect_pr_context.py`, runs
  OpenCode with `--yolo`, validates the JSONL result in
  `parse_opencode_result.py`, and publishes one rolling bot comment bound to
  `Reviewed head: <sha>` plus whitelisted advisory labels in
  `publish_pr_review.py`. Model jobs are read-only; PR head code is never
  checked out or executed. `ASTRBOT_REVIEW_API_KEY` and
  `ASTRBOT_REVIEW_TAVILY_API_KEY` come from secrets;
  `ASTRBOT_REVIEW_BASE_URL` and `ASTRBOT_REVIEW_MODEL` may be variables or
  secrets, with the protected `ai-automation` environment preferred.
- `pr-policy.yml` runs `scripts/github/check_pr_policy.py` for title, author
  note, bilingual docs, OpenAPI, dependency, and current-head AI review checks.
  It never comments.
- `upstream-watch.yml` classifies pending upstream commits through
  `scripts/github/upstream_status.py` using the sync-upstream inspection
  script, optionally lets OpenCode triage undecided commits in the
  `ai-automation` environment, and updates the single `Upstream sync tracking`
  issue and rolling triage comment in `publish_upstream_issue.py`. It never
  edits `upstream-sync.yaml` or `upstream-decisions.jsonl`, cherry-picks, or
  opens sync PRs.

Keep workflow actions pinned to full commit SHAs, keep model API keys in secrets
(preferably in the protected `ai-automation` environment), and update
`tests/unit/test_github_automation.py` when changing rules, gating, publishing,
or upstream classification. Because GitHub blocks `pull_request_target` by
default in public repositories, the repository needs an Actions event policy
scoped to `ai-review.yml` and `triage.yml` only, allowing `pull_request_target`
plus every other event those files use (`issue_comment`, `workflow_dispatch`,
`issues`, `push`). Agent prompts live in `.github/opencode/` and are rendered
into the OpenCode config at runtime.

## Releases

Release preparation is a source-management workflow, not proof that versioned
assets will be published. The nightly workflow may push `runtime` images for
linux/amd64 to GHCR. Its image tags are `nightly`, `nightly-<date>`, and
`sha-<sha7>` (`<date>` is UTC `YYYYMMDD`). The matching GitHub prerelease is
tagged separately with `release_tag`: `nightly-<date>` for a scheduled run and
`nightly-manual-<sha7>` for a manual dispatch. It does not publish PyPI packages
or a versioned release image channel. The documentation workflow only builds and
uploads a CI artifact.

`scripts/prepare_release.py` uses the newest reachable tag that looks like a
version as its changelog lower bound; non-version tags such as `nightly-*` are
ignored. This fork currently has no established local/origin tag baseline.
After fetching and fast-forwarding the selected base, always re-check the exact
reachable baseline before a release:

```bash
git fetch --prune --tags <remote>
git describe --tags --abbrev=0 master
git merge-base --is-ancestor <reviewed-baseline-tag> master
```

If `git describe` fails, returns an upstream/unreviewed tag, or the ancestry
check fails, stop and have the maintainer establish a reviewed fork baseline
and release policy. The mere existence of local or remote tags is insufficient.
Running the script without a reachable reviewed tag drafts a changelog from
**all reachable history**, which is not a safe release range.

Once a valid baseline exists, start from a clean `master` and use a placeholder,
not an old example version:

```bash
uv run python scripts/prepare_release.py <next-version>
# optional: --generate-api-client --dashboard-build --commit --push
```

Pass the version without the leading `v`.

The script checks out and fast-forwards the base branch, fetches tags from the
selected `--remote`, creates `release/<version>`, bumps both version files, writes
`changelogs/v<version>.md`, and runs Ruff unless `--skip-checks` is supplied.
`--base-branch` defaults to `master`, `--remote` defaults to `origin`, and
`--push` requires `--commit`. It does not replace the appropriate `make check`,
`make test`, `make quality`, Dashboard, or docs validation for the release's
actual changes.
`--generate-api-client` assumes Dashboard dependencies are already installed
and regenerates only the Dashboard client; an OpenAPI change still requires the
public docs JSON command documented above.

The generated changelog is only a draft of raw commit subjects. Before the PR:

- group and rewrite entries into user-meaningful changes;
- remove merge/sync/internal noise and anything not shipped by the fork;
- include absorbed upstream work and security fixes accurately, noting
  fork-specific deviations;
- add compare/release links only when both referenced fork tags really exist.

After review, open the release branch PR to `master`. A post-merge tag does not
publish fork-owned PyPI, GitHub Release, or container artifacts; create a separate,
explicitly authorized publication workflow only when the fork establishes those
release targets and credentials. The GHCR nightly workflow is that optional
container path; it is not a versioned release channel.
