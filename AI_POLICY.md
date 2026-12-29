# AI 使用政策 / AI Policy

> 本文件为中英双语。中文版在前，英文版在后。两个版本具有同等效力；如有歧义，以中文版为准。
>
> This document is bilingual. The Chinese version comes first. Both versions
> are equally authoritative; if they disagree, the Chinese version prevails.

---

# AI 使用政策（中文）

本 fork 允许并鼓励把 AI（大语言模型、编码助手、仓库内智能体）当作维护工具。贡献者与维护者对合入 `master` 的代码负责，质量标准与来源无关。

一句话：**AI 可以自主推进工作，但合并必须有人审，且须有 AI 辅助评审。**

## 允许与禁止

AI **可以**：

- 阅读仓库、跑检查、写代码、写测试、写文档。
- 在功能分支上 commit、push。
- 开启开发用 Issue 与 Pull Request（目标仓库 `Xero-Team/AstrBot`；`gh` 必须带 `--repo Xero-Team/AstrBot`），在讨论中评论，请求评审。
- 按 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [`.agents/shared/conventional-commit/REFERENCE.md`](.agents/shared/conventional-commit/REFERENCE.md) 生成提交说明。

AI **不可以**：

- 合并 Pull Request，或把提交直接推到 `master`。
- 对受保护分支 force-push。
- 打 tag、创建 GitHub Release、发布 PyPI / 容器镜像 / 其他发行资产。
- 修改分支保护、仓库密钥、组织设置。
- 把安全漏洞写成公开 Issue 或公开 PR 描述。安全报告只走 [SECURITY.md](SECURITY.md)。
- 未经用户明确确认，把 Issue 或 PR 开到上游 `AstrBotDevs/AstrBot`。
- 代维护者在 PR 上点 Approve，或伪造他人的评审。

## 合并门槛

一条 Pull Request 合入 `master` 之前必须同时满足：

1. **人类维护者**完成审查，并明确批准或给出可合入的结论。
2. **同一条 PR 上存在 AI 辅助评审**（组织评审机器人、Copilot、或维护者另行发起的智能体评审）。作者智能体自己的说明不算这条评审。

人类维护者对合并决定负责。缺一不可：没有人审不得合；没有 AI 辅助评审也不得合。作者智能体不得以「CI 已绿」为由自行合并。

## 仓库自动化与 AI 评审

仓库用几条确定性工作流执行本政策。模型只做只读评审与分诊，标签、评论与 Issue 由固定脚本写入；模型运行不持有 GitHub 写权限。

- **AI 评审（`.github/workflows/ai-review.yml`）**：同仓库 PR 打开、更新或重新就绪时自动跑 OpenCode。外部 fork PR 默认不自动跑，维护者加 `ai-review` 标签或评论 `/ai-review` 才触发；草稿 PR 同样需要手动触发。评审结果写入一条原地更新的机器人评论，正文含 `Reviewed head: <sha>`，并只加白名单内的建议标签（`needs: info`、`needs: reproduction`、`needs: tests`、`risk: security`、`risk: breaking`、`waiting-on-author`）与 `ai-reviewed`。head 变化后旧评论不再算数，后续推送会重新评审。评审任务只读，检出 base 提交（不检出、不执行 PR 代码）；`ASTRBOT_REVIEW_API_KEY` 与 `ASTRBOT_REVIEW_TAVILY_API_KEY` 作为 secrets，`ASTRBOT_REVIEW_BASE_URL` 与 `ASTRBOT_REVIEW_MODEL` 作为 variables 或 secrets，建议放入受保护环境 `ai-automation`。
- **PR 策略（`.github/workflows/pr-policy.yml`）**：检查 Conventional Commits 标题、恰好一个非空的 `## Human note` 或 `## Agent note`、`docs/zh` 与 `docs/en` 成对、OpenAPI 规范/生成客户端/公共 JSON 与测试同步、`pyproject.toml` 变更带 `uv.lock`（运行时依赖改动还需 `requirements.txt`），以及当前 head 存在 AI 辅助评审评论。检查全程只读，不写评论；失败只体现为工作流失败。
- **分诊（`.github/workflows/triage.yml`）**：从 `.github/labels.yml` 同步标签定义；Issue 自动加 `needs: triage`、`area:*`、`ai-authored`；PR 自动维护 `size:*` 与 `area:*`，补齐类型、`risk:*`、`ai-authored`、`needs: tests`，并在当前 head 无匹配 AI 评审评论时移除 `ai-reviewed`。维护者（`OWNER` / `MEMBER` / `COLLABORATOR`）与带 `maintainer` 标签的 Issue / PR 完全跳过自动化。
- **上游监测（`.github/workflows/upstream-watch.yml`）**：每天检测上游 `AstrBotDevs/AstrBot` 是否有超出 `upstream-sync.yaml` 游标的提交，维护固定标题的 `Upstream sync tracking` Issue 与 `upstream: pending` 标签；存在未决策提交时让 OpenCode 给出只读分诊评论。它不改 `upstream-sync.yaml` 与 `upstream-decisions.jsonl`，不 cherry-pick，也不开同步 PR；真正的同步仍走 `sync-upstream` 技能与人工评审。

公开仓库上 GitHub 默认阻止 `pull_request_target` 事件，因此需要一条仅作用于 `ai-review.yml` 与 `triage.yml` 的 Actions 事件策略，显式允许 `pull_request_target` 以及这两个文件使用的其他事件（`issue_comment`、`workflow_dispatch`、`issues`、`push`），不要放开给其他工作流。

自动化产生的标签与评论都是建议性的：维护者可以改标签、忽略建议或手动重跑（`AI Review` 支持指定 PR 与 `force`，`Upstream Watch` 支持 `force_analysis`）。

## 理解，而不是照搬

无论代码是否由 AI 生成，提交者必须能说明：这段改动解决什么问题、为什么这样写、边界与取舍是什么。评审时回答不出这些问题，就不应请求合并。

把 AI 当成打字快的协作者，不要把决策外包给它。无法解释的输出：删掉重写，或先读懂再改，不要直接请求合入。

## 提交说明与 PR 正文

提交标题仍用英文 Conventional Commits。AI 定稿的 commit message 必须带 `AI-Generated: true` 与 UTC `Generated-At:`，见 conventional-commit 参考。

PR / Issue 正文末尾必须有一段**意图说明**，且必须由实际作者撰写：

- **人类**使用 AI 辅助时，写 `## Human note`，用母语，用自己的话，说明想做什么、为何这样、验证了什么。不要粘贴 AI 摘要。
- **智能体**作为作者时，写 `## Agent note`，说明目标、触及路径、跑过的检查、剩余风险、以及用了哪些 AI 工具。不要伪造 `## Human note`。

## 与维护者沟通

- 人类贡献者不要用 AI 代写 Issue / PR 里的讨论回复。需要引用模型输出时，放进引用块并标明来源，再附自己的判断。
- 智能体可以评论与请求评审，但必须基于仓库事实与已运行的检查，不得编造「已验证」或「已与维护者确认」。
- 安全敏感改动（Dashboard 认证、Agent 沙箱、MCP/工具、文件令牌、适配器解析、知识库上传、备份导入）必须在 PR 中写明如何验证边界、失败路径与资源上限。

## 敏感区额外核对

AI 生成内容常在这些地方出错，提交前核对：

- 是否复活了废弃 API、旧插件格式、旧知识库布局，或 Python 3.10–3.14 回退。
- 是否绕过证书校验、MCP 私网默认拒绝、DOMPurify、`defusedxml`、配置脱敏。
- 用户可见失败是否仍是泛化错误；日志与 API 是否泄漏密钥、URL、token。
- OpenAPI、生成客户端、`docs/public/openapi.json`、测试是否一起改。
- 中英文文档是否结构对齐。
- 是否把上游 PyPI / 镜像 / `docs.astrbot.app` 写成 fork 产物。

## 归因

在 Human note 或 Agent note 里简短披露 AI 用在了哪里。披露是为了让审查者判断掌握程度，不是把 AI 用法藏起来。

---

# English version

This fork allows and encourages AI (large language models, coding assistants,
and in-repo agents) as a maintenance tool. Contributors and maintainers remain
responsible for anything merged to `master`. The quality bar does not change
with authorship.

One line: **Agents may move work forward on their own; merging requires a
human review plus an AI-assisted review.**

## Allowed and forbidden

An agent **may**:

- Read the repository, run checks, write code, tests, and documentation.
- Commit and push on feature branches.
- Open development issues and pull requests on `Xero-Team/AstrBot` (`gh` must
  pass `--repo Xero-Team/AstrBot`), comment, and request review.
- Generate commit messages per [CONTRIBUTING.md](CONTRIBUTING.md) and
  [`.agents/shared/conventional-commit/REFERENCE.md`](.agents/shared/conventional-commit/REFERENCE.md).

An agent **must not**:

- Merge a pull request, or push commits directly to `master`.
- Force-push a protected branch.
- Create tags, GitHub Releases, or publish PyPI packages, container images,
  or other release assets.
- Change branch protection, repository secrets, or organization settings.
- File a public issue or public PR description for a security vulnerability.
  Use [SECURITY.md](SECURITY.md) only.
- Open an Issue or PR on upstream `AstrBotDevs/AstrBot` unless the user
  explicitly confirms that target.
- Approve a pull request in a maintainer's name, or fabricate another person's
  review.

## Merge bar

A pull request may land on `master` only when both are true:

1. A **human maintainer** has reviewed it and explicitly approved or stated
   that it is ready to merge.
2. The **same pull request has an AI-assisted review** (the org review bot,
   Copilot, or a maintainer-invoked agent review). The authoring agent's own
   write-up does not count as that review.

The human maintainer is accountable for the merge. Neither review is optional.
The authoring agent must not merge because CI is green.

## Repository automation and AI review

Deterministic workflows enforce this policy. Models only produce read-only
review and triage output; labels, comments, and issues are written by fixed
scripts, and model runs hold no GitHub write permission.

- **AI Review (`.github/workflows/ai-review.yml`)**: same-repository pull
  requests run OpenCode automatically when opened, updated, or marked ready for
  review. External fork PRs are gated by default; a maintainer adds the
  `ai-review` label or comments `/ai-review` to trigger a run. Draft PRs also
  need a manual trigger. The result lands in one rolling bot comment containing
  `Reviewed head: <sha>`, and only whitelisted advisory labels (`needs: info`,
  `needs: reproduction`, `needs: tests`, `risk: security`, `risk: breaking`,
  `waiting-on-author`) plus `ai-reviewed` are applied. A new head invalidates
  the old comment and triggers a fresh review. The review job is read-only and
  checks out the base commit (never PR code). `ASTRBOT_REVIEW_API_KEY` and
  `ASTRBOT_REVIEW_TAVILY_API_KEY` come from secrets, while
  `ASTRBOT_REVIEW_BASE_URL` and `ASTRBOT_REVIEW_MODEL` may be variables or
  secrets; prefer storing them in the protected `ai-automation` environment.
- **PR Policy (`.github/workflows/pr-policy.yml`)**: checks the Conventional
  Commits title, exactly one non-empty `## Human note` or `## Agent note`,
  paired `docs/zh` and `docs/en` changes, OpenAPI spec/generated
  client/public JSON/test sync, `pyproject.toml` changes with `uv.lock` (plus
  `requirements.txt` for runtime dependency edits), and an AI-assisted review
  comment for the current head SHA. The check is read-only and never comments;
  failures show up as a workflow failure.
- **Triage (`.github/workflows/triage.yml`)**: syncs label definitions from
  `.github/labels.yml`; adds `needs: triage`, `area:*`, and `ai-authored` to
  issues; maintains `size:*` and `area:*` on PRs, fills in type, `risk:*`,
  `ai-authored`, `needs: tests`, and drops `ai-reviewed` when the current head
  has no matching AI review comment. Maintainer-authored items (`OWNER` /
  `MEMBER` / `COLLABORATOR`) and items labeled `maintainer` skip automation
  entirely.
- **Upstream Watch (`.github/workflows/upstream-watch.yml`)**: detects daily
  whether upstream `AstrBotDevs/AstrBot` has commits beyond the
  `upstream-sync.yaml` cursor, maintains one fixed-title `Upstream sync
tracking` issue with the `upstream: pending` label, and lets OpenCode post a
  read-only triage comment when undecided commits exist. It never edits
  `upstream-sync.yaml` or `upstream-decisions.jsonl`, never cherry-picks, and
  never opens sync PRs; actual syncs still follow the `sync-upstream` skill and
  human review.

Because GitHub blocks `pull_request_target` by default in public repositories,
the repository needs an Actions event policy scoped to `ai-review.yml` and
`triage.yml` only. It must allow `pull_request_target` plus the other events
those two files use (`issue_comment`, `workflow_dispatch`, `issues`, `push`),
and must not cover other workflows.

Labels and comments from automation are advisory: maintainers may override
labels, ignore suggestions, or re-run manually (`AI Review` accepts a PR number
and `force`; `Upstream Watch` accepts `force_analysis`).

## Understand, don't relay

Whether or not AI wrote the diff, the submitter must be able to say what
problem it solves, why it is written this way, and what the edge cases are.
If those questions cannot be answered in review, do not ask to merge.

Treat AI as a fast typist, not as the decision maker. If you cannot explain a
piece of output, delete it or learn it; do not request a merge.

## Commit messages and PR bodies

Commit titles stay English Conventional Commits. AI-finalized messages must
include `AI-Generated: true` and a UTC `Generated-At:` footer.

Every PR or Issue body must end with an intent note written by the actual
author:

- A **human** using AI writes `## Human note` in their mother tongue, in their
  own words: intent, why this approach, what they verified. Do not paste an AI
  summary.
- An **agent** as author writes `## Agent note`: goal, paths touched, checks
  run, residual risk, and which AI tools were used. Do not fabricate a
  `## Human note`.

## Talking to maintainers

- Human contributors must not use AI to write discussion replies on issues or
  PRs. If a model excerpt is needed, quote it, label the source, and add your
  own judgment.
- Agents may comment and request review. They must ground claims in repository
  facts and checks they actually ran. They must not invent "verified" or
  "confirmed with maintainers".
- Changes that touch Dashboard auth, the agent sandbox, MCP/tools, file tokens,
  adapter parsing, knowledge-base uploads, or backup import must state how
  boundaries, failure paths, and resource limits were verified.

## Extra checks in sensitive areas

AI output often fails here. Check before submitting:

- Restoring deprecated APIs, old plugin formats, old knowledge-base layouts, or
  Python 3.10–3.14 fallbacks.
- Weakening certificate verification, the MCP private-network default, DOMPurify,
  `defusedxml`, or config redaction.
- Leaking secrets, URLs, or tokens in user-facing errors, logs, or API responses.
- Changing OpenAPI without the generated client, public JSON, and tests.
- Updating only one of `docs/zh/` and `docs/en/`.
- Presenting upstream PyPI, images, or `docs.astrbot.app` as fork artifacts.

## Attribution

Disclose AI use briefly in the Human note or Agent note. The point is that
reviewers can judge how well the change is understood.

---

This policy was adapted from [zpdf's AI policy](https://github.com/Xero-Team/zpdf/blob/main/AI_POLICY.md),
itself adapted from rust-analyzer and uv, then changed for this fork's
agent-maintenance model: agents may open work, humans merge.
