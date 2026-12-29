# CONTRIBUTING

## 中文

### 仓库定位

本仓库是 AstrBot 的现代化 fork。贡献时请遵守以下原则：

- 以当前分支代码事实为准，不为旧 API、旧插件格式、旧知识库布局继续补兼容。
- Python 基线是 `3.15+`。
- 后端开发流程使用 `uv`，Dashboard 前端流程使用 `pnpm`。
- 如果新旧路径并存，优先沿用新路径，不要继续扩展 legacy shim。

### 问题与反馈

本 fork 不运营用户支持队列。开发用 Issue（缺陷、功能、任务模板）跟踪代码工作，不是客服。安全漏洞按 [SECURITY.md](SECURITY.md) 私密报告，不要开公开 Issue。AI 使用与合并门槛见 [AI_POLICY.md](AI_POLICY.md)：智能体可以在 `Xero-Team/AstrBot` 开 Issue/PR（`gh` 必须带 `--repo Xero-Team/AstrBot`），但不得合并、推送 `master`、打 tag 或发布；合入需要人类维护者评审加上另一次 AI 辅助评审。未经明确确认，不要开到上游 `AstrBotDevs/AstrBot`。

开发 Issue 使用标签 `bug`、`enhancement`、`task`。长期跟进可加 `no-stale` 或 `waiting-on-review`，以免被 stale 工作流关闭；stale 工作流只处理带 `bug` 的 Issue，并跳过 `no-stale`、`waiting-on-review`、`task` 与 `maintainer`。

标签定义在 `.github/labels.yml`，由 `.github/workflows/triage.yml` 同步并自动分诊：Issue 会补上 `needs: triage`、`area:*`、`ai-authored`；PR 会维护 `size:*`、`area:*`、类型、`risk:*`、`ai-authored` 与 `needs: tests`，当前 head 没有匹配评审评论时会移除 `ai-reviewed`。维护者（`OWNER` / `MEMBER` / `COLLABORATOR`）创建或打上 `maintainer` 标签的 Issue/PR 不参与自动分诊和 stale 处理。

同仓库 PR 会自动获得 OpenCode AI 辅助评审；外部 fork PR 默认不自动评审，维护者添加 `ai-review` 标签或评论一行 `/ai-review` 才触发。评审结果更新在同一条评论里，`Reviewed head: <sha>` 必须对应当前 head 才算有效；策略检查由 `.github/workflows/pr-policy.yml` 执行。上游同步状态由 `.github/workflows/upstream-watch.yml` 跟踪在固定标题的 `Upstream sync tracking` Issue 中，它只做检测与只读分诊，不会自动 cherry-pick 或推进同步游标。详见 [AI_POLICY.md](AI_POLICY.md)。

### 开发环境

```bash
git clone https://github.com/Xero-Team/AstrBot.git
cd AstrBot
make doctor
make bootstrap
```

`pre-commit` 不在当前 `pyproject.toml` 的 `dev` 依赖组中，因此不要求安装 Git hook。需要 hook 时可以自行安装 `pre-commit` 并运行 `pre-commit install`；也可以不装 hook，直接使用 `make check`。

常用命令：

```bash
uv run main.py
ruff format .
ruff check .
make dev
make build-docs
make check
make quality
cd dashboard && pnpm generate:api
```

`make run` 会把文档打进 WebUI 的 `/help/`。不要把文档链接指向上游 `docs.astrbot.app`。

修改 WebUI 菜单入口、页面结构或界面术语时，在同一个 PR 中更新 `docs/zh` 和 `docs/en` 的相关操作说明。入口改名、移动或合并时，在对应文档中写明「旧入口 → 新入口」，并维护 [WebUI 入口对照](docs/zh/use/webui.md#菜单与旧入口对照)。

如果你修改了后端 OpenAPI、接口路由或响应结构，请同时刷新：

```bash
cd dashboard && pnpm generate:api
uv run python docs/scripts/update_openapi_json.py
```

### 提交代码

- 分支名建议使用 `fix/`、`feat/`、`docs/`、`refactor/` 等前缀。
- Commit 与 PR 标题使用英文 Conventional Commits，格式为 `<type>(<optional scope>): <description>`，例如 `fix: align openapi scope docs with backend`。
- `type` 取自：`feat`、`fix`、`refactor`、`perf`、`style`、`test`、`docs`、`build`、`ops`、`chore`。不要使用 `ci`；持续集成与部署类改动用 `ops`。
- `description` 使用祈使现在时、小写开头、句末不加句号；标题建议不超过约 70 个字符。
- 破坏性变更在 `:` 前加 `!`，并在 footer 写 `BREAKING CHANGE:`。议题编号放在 footer（例如 `Fixes #123`），不要当作 scope。
- AI 辅助生成或定稿的 commit message 必须遵守 [`.agents/shared/conventional-commit/REFERENCE.md`](.agents/shared/conventional-commit/REFERENCE.md)，并在 footer 附加 `AI-Generated: true` 与 UTC `Generated-At:`。人工撰写的提交可以省略这两项 footer。
- 使用 AI 的人类贡献者在 PR 末尾写 `## Human note`（母语、自己的话）。智能体作为作者时写 `## Agent note`，不要伪造 Human note。见 [AI_POLICY.md](AI_POLICY.md)。
- 按 Conventional Commits 类型选用 PR 模板。GitHub 网页用 compare URL 的 `template=<file>`；`gh` 用 `--template`：

  | 类型                            | 模板                                        |
  | ------------------------------- | ------------------------------------------- |
  | `feat`                          | `.github/PULL_REQUEST_TEMPLATE/feat.md`     |
  | `fix`                           | `.github/PULL_REQUEST_TEMPLATE/fix.md`      |
  | `docs`                          | `.github/PULL_REQUEST_TEMPLATE/docs.md`     |
  | `refactor`、`perf`、`style`     | `.github/PULL_REQUEST_TEMPLATE/refactor.md` |
  | `chore`、`build`、`ops`、`test` | `.github/PULL_REQUEST_TEMPLATE/chore.md`    |

  未指定分型模板时，GitHub 会填入 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)。示例：`gh pr create --repo Xero-Team/AstrBot --template .github/PULL_REQUEST_TEMPLATE/fix.md`。`gh` 在 fork 上可能默认指向上游，必须带 `--repo Xero-Team/AstrBot`，并确认创建出的 URL 属于 `github.com/Xero-Team/AstrBot`。未经明确确认，不要把 Issue/PR 开到 `AstrBotDevs/AstrBot`。

- 不要把“兼容旧版本”的文案或代码路径重新带回仓库。
- 不要合并自己的 PR，也不要把提交直接推到 `master`。

提交前至少运行：

```bash
ruff format .
ruff check .
make check
```

如果希望执行一套更接近 CI 的验证：

```bash
make pr-test-full
make pr-test-full-fast
```

Linux contributors should follow [the Linux development guide](docs/zh/dev/linux.md)
for system prerequisites, log locations, and native process management.

## English

### Repository Scope

This repository is a modernized AstrBot fork. Please follow these rules:

- Match the current branch, not upstream historical behavior.
- Do not add or preserve compatibility shims for deprecated APIs, plugin formats, or old knowledge-base layouts.
- The Python baseline is `3.15+`.
- Backend workflows use `uv`; dashboard workflows use `pnpm`.

### Issues and Feedback

This fork does not operate a user-support queue. Development Issues (bug,
feature, and task templates) track code work; they are not a helpdesk.
Security reports go through [SECURITY.md](SECURITY.md); do not file a public
Issue for a vulnerability. AI use and the merge bar are in
[AI_POLICY.md](AI_POLICY.md): agents may open Issues and PRs on
`Xero-Team/AstrBot` (`gh` must pass `--repo Xero-Team/AstrBot`); they must not
merge, push `master`, tag, or release. Do not file against
`AstrBotDevs/AstrBot` without explicit confirmation for that upstream target.
Landing on `master` requires a human maintainer review plus a separate
AI-assisted review.

Development Issues use the `bug`, `enhancement`, and `task` labels. Add
`no-stale` or `waiting-on-review` to keep a long-running Issue open. The stale
workflow only processes `bug` Issues and skips `no-stale`,
`waiting-on-review`, `task`, and `maintainer`; it does not auto-close feature
or task Issues.

Label definitions live in `.github/labels.yml` and are synced by
`.github/workflows/triage.yml`, which also triages automatically: issues gain
`needs: triage`, `area:*`, and `ai-authored`; PRs maintain `size:*` and
`area:*` alongside type, `risk:*`, `ai-authored`, and `needs: tests`, and drop
`ai-reviewed` when the current head has no matching review comment. Items
created by a maintainer (`OWNER` / `MEMBER` / `COLLABORATOR`) or labeled
`maintainer` skip triage and stale automation.

Same-repository PRs receive an automatic OpenCode AI-assisted review. External
fork PRs are gated by default; a maintainer adds the `ai-review` label or
comments `/ai-review` to trigger a run. The review updates one comment, and
`Reviewed head: <sha>` must match the current head to count. Policy checks run
in `.github/workflows/pr-policy.yml`. Upstream sync state is tracked in the
fixed-title `Upstream sync tracking` issue by
`.github/workflows/upstream-watch.yml`, which only detects and posts read-only
triage; it never cherry-picks or advances the sync cursor. See
[AI_POLICY.md](AI_POLICY.md).

### Development Setup

```bash
git clone https://github.com/Xero-Team/AstrBot.git
cd AstrBot
make doctor
make bootstrap
```

`pre-commit` is not in the current `pyproject.toml` `dev` dependency group, so a Git hook is optional. Install `pre-commit` yourself and run `pre-commit install` if you want the hook; otherwise skip it and run `make check`.

Common commands:

```bash
uv run main.py
ruff format .
ruff check .
make dev
make build-docs
make check
make quality
cd dashboard && pnpm generate:api
```

`make run` serves documentation from the WebUI at `/help/`. Do not point documentation links at upstream `docs.astrbot.app`.

When changing WebUI navigation, page structure, or labels, update the affected instructions in `docs/zh` and `docs/en` in the same PR. For renamed, moved, or merged entry points, include an **old entry → new entry** mapping and keep the [WebUI navigation reference](docs/en/use/webui.md#navigation-and-previous-entry-points) current.

If you change backend OpenAPI routes, request schemas, or response schemas, also refresh:

```bash
cd dashboard && pnpm generate:api
uv run python docs/scripts/update_openapi_json.py
```

### Pull Requests

- Prefer branch names such as `fix/...`, `feat/...`, `docs/...`, or `refactor/...`.
- Use English Conventional Commits for commit and PR titles: `<type>(<optional scope>): <description>`, for example `docs: align docker guide with repo compose files`.
- Allowed types: `feat`, `fix`, `refactor`, `perf`, `style`, `test`, `docs`, `build`, `ops`, `chore`. Do not use `ci`; use `ops` for CI/CD and deployment changes.
- Write a lowercase imperative description with no trailing period. Keep the header under about 70 characters.
- Mark breaking changes with `!` before `:` and a `BREAKING CHANGE:` footer. Put issue IDs in footers (`Fixes #123`), never as scopes.
- AI-assisted commit messages must follow [`.agents/shared/conventional-commit/REFERENCE.md`](.agents/shared/conventional-commit/REFERENCE.md) and append `AI-Generated: true` plus a UTC `Generated-At:` footer. Human-written commits may omit those footers.
- Humans who used AI end the PR with `## Human note` in their own words. Agent authors write `## Agent note` and must not fabricate a Human note. See [AI_POLICY.md](AI_POLICY.md).
- Pick the PR template that matches the Conventional Commits type. On GitHub, add `template=<file>` to the compare URL; with `gh`, pass `--template`:

  | Type                            | Template                                    |
  | ------------------------------- | ------------------------------------------- |
  | `feat`                          | `.github/PULL_REQUEST_TEMPLATE/feat.md`     |
  | `fix`                           | `.github/PULL_REQUEST_TEMPLATE/fix.md`      |
  | `docs`                          | `.github/PULL_REQUEST_TEMPLATE/docs.md`     |
  | `refactor`, `perf`, `style`     | `.github/PULL_REQUEST_TEMPLATE/refactor.md` |
  | `chore`, `build`, `ops`, `test` | `.github/PULL_REQUEST_TEMPLATE/chore.md`    |

  GitHub fills in [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) when no typed template is selected. Example: `gh pr create --repo Xero-Team/AstrBot --template .github/PULL_REQUEST_TEMPLATE/fix.md`. On a fork, `gh` may default to upstream; always pass `--repo Xero-Team/AstrBot` and confirm the created URL is under `github.com/Xero-Team/AstrBot`. Do not open an Issue or PR on `AstrBotDevs/AstrBot` without explicit confirmation for that upstream target.

- Do not reintroduce legacy compatibility narratives or old code paths.
- Do not merge your own pull request, and do not push commits to `master`.

Run at least these checks before submitting:

```bash
ruff format .
ruff check .
make check
```

For a CI-like local pass:

```bash
make pr-test-full
make pr-test-full-fast
```

Linux contributors should follow [the Linux development guide](docs/en/dev/linux.md)
for system prerequisites, log locations, and native process management.
