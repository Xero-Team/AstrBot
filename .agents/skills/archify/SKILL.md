---
name: archify
description: Render validated HTML diagrams of AstrBot architecture, workflows, sequences, data flows, lifecycles, ERDs, trees, classes, timelines, waterfalls, or explainer pages. Use for repository visualization or Mermaid conversion; artifacts stay in the maintainer workspace.
license: Apache-2.0
metadata:
  version: '3.5'
  author: tt-a1i
  based_on: Cocoon-AI/architecture-diagram-generator (MIT, v1.0)
  checkout: Xero-Team/AstrBot
  vendor_commit: 4e9bcf344738873b4ae4601aee8be5a47262ddfa
---

# Archify

Produce a standalone HTML diagram grounded in the requested code or description,
validate it, and return a link with any missing evidence. Read `REFERENCE.md`
before authoring. Follow `AGENTS.md` and use only tools available in the active
client; rendering works from either Codex CLI or OpenCode.

## Locked

- CLI from the AstrBot checkout root:
  `node .agents/skills/archify/bin/archify.mjs`. Packaged assets stay under
  `.agents/skills/archify/`.
- Node 26.x from this checkout. Do not add a skill-local `node_modules` unless
  `doctor` fails without it. Runtime rendering needs no npm install.
  `package-lock.json` exists only for vendor-bump regeneration after dev
  dependencies are installed.
- Write JSON IR and delivered HTML under `.tmp/archify/` (gitignored). Direct
  `draft`/`inspect` output there too; do not create a checkout-level `.archify/`
  tree. Do not commit generated HTML, PNG, SVG, WebM, or share cards.
- Do not run `scripts/check-update.mjs`, download or install Archify updates, or
  follow upstream reinstall prompts. Set `ARCHIFY_UPDATE_CHECK_DISABLED=1` for
  `finalize` and `deliver` so they make no update request and inject no update
  notice. Never replace the vendored tree.
- Diagrams of this repository must match current code. Cite `AGENTS.md` and
  `docs/zh/dev/architecture.md` / `docs/en/dev/architecture.md`. Use
  `Xero-Team/AstrBot` for fork-owned identity. Label `AstrBotDevs/AstrBot` only
  as upstream provenance.
- Python 3.15+, source-build `compose.yml` / `astrbot:local`, in-app docs at
  `/help/`. Do not restore legacy shims, `docs.astrbot.app`, or upstream images.
- Brand capture is HTTPS-only. Private, loopback, credentialed, and non-standard
  public-port targets stay rejected. Never capture unpinned brand marks or
  invent a brand URL. Generated HTML must not fetch Google Fonts; the template
  embeds JetBrains Mono and Excalifont as data-only fonts.
- `--repo-root` is this checkout when evidence-backed nodes must open files
  here.
- Run Code Analysis (`code-analysis`), `start`, preview servers, and `pr attach`
  only when the user asks for that operation. Explainer pages only on explicit
  request; do not offer them unprompted.

## Open

Choose the diagram type and title from the request. Ask only when missing scope
or presentation requirements would materially change the artifact. Use static
delivery unless the user requested motion, views, a share card, or a live preview.

Choose a native type with
`node .agents/skills/archify/bin/archify.mjs guide --draft <type>` and native
JSON with `schemas/<type>.schema.json`, `schemas/common.schema.json`, and one
matching example under `examples/`. New Architecture inputs give every component
integer `row`/`col` and set `layout.mode` to `"grid"`. New Workflow inputs use
`schema_version: 2` with a `lane` and `col` (0–5) per node and omit `layout`.
Mermaid source is read for meaning, then authored fresh as native JSON.

Suggested maps (inspect code; do not copy example facts):

| Type           | Typical scope                                                       |
| -------------- | ------------------------------------------------------------------- |
| `architecture` | Runtime owners, adapters, pipeline, Dashboard, providers            |
| `workflow`     | Pipeline stages in `astrbot/core/pipeline/bootstrap.py`; runbooks   |
| `sequence`     | Adapter → EventBus → scheduler → Process → Respond                  |
| `dataflow`     | Knowledge-base upload, vectors, compensating cleanup                |
| `lifecycle`    | Session, conversation, or agent-run states                          |
| `erd`          | SQLite tables, migrations, and relationships                        |
| `tree`         | Repository and module layout                                        |
| `class`        | Core provider, tool, and pipeline classes and interfaces            |
| `timeline`     | Dated incidents, releases, or changes (do not invent dates)         |
| `waterfall`    | Request, tool, or agent timing spans (label illustrative durations) |
| `explainer`    | Requested single-page explanation only                              |

Group wake is explicit (`llm_access.group`, `llm_access.reply_to_bot`,
continuation). Mentions are message-chain markers, not a wake policy.
Do not draw `platform_settings.group_wake_policy`.

For an explicitly requested explainer, read
`references/explainer-authoring.md` before writing the draft and run its
validate/deliver gates. Do not generate or offer an explainer for small talk,
short answers, ordinary code edits, status updates, raw command output, or when
another tool already produced a page for that reply.

## Do not

- Use this skill for plugin scaffolding or upstream cherry-pick. Those are
  `create-astrbot-plugin` and `sync-upstream`.
- Invent topology, wake policy, provider modules, or Dashboard routes.
- Point cards or labels at `docs.astrbot.app`, `soulter/astrbot`, or claim this
  fork publishes PyPI, GitHub Release, or container artifacts.
- Copy this tree into the Python sdist, wheel, runtime image, or Dashboard/docs
  build. It is a developer tool, not a product feature. Do not duplicate it in
  `.codex/` or `.opencode/`.
- Write disposable state into `data/`, `docs/`, or the Dashboard tree unless
  the user explicitly asked for a documentation figure. User-facing docs still
  need matching `docs/zh/` and `docs/en/` pages.
- Start `preview` or pass `--open` unless the user asked for a live window. Do
  not run `pr attach` or remote preview/publication without explicit
  authorization.
- Capture unpinned brand marks. Omit `brand` unless the node names a real
  product and a built-in or digest-pinned mark exists. Do not fetch `http://`
  brand URLs; for an unknown brand, capture only a user-supplied official HTTPS
  URL and use the returned digest-pinned `brand`.
- Run `scripts/check-update.mjs`, install/update commands, or upstream reinstall
  prompts. Do not run `finalize` or `deliver` without
  `ARCHIFY_UPDATE_CHECK_DISABLED=1`.
- Run upstream `package.json` scripts that need `../scripts/`, `../examples`,
  `test/`, or `node_modules`. Use `check:checkout` /
  `scripts/check-checkout.mjs`. Do not install dependencies into the skill tree
  for ordinary diagrams.
- Run `finalize` expecting a hidden browser, or treat a non-zero exit as success.

## Handoff

- Checkout overlay: `REFERENCE.md`
- Authoring: `references/authoring-contract.md` and
  `references/authoring-defaults.md`
- Repository evidence: `references/repository-authoring.md`; layout repair:
  `references/architecture-layout-repair.md`
- Delivery receipts: `references/delivery-contract.md`
- Viewer features: `references/viewer-runtime.md`
- Brand marks: `references/brand-marks.md`
- Explainer pages (explicit request only): `references/explainer-authoring.md`
- Story and PR review (explicit request only): `references/story-authoring.md`,
  `references/pr-review.md`
- Commit shape: `.agents/shared/conventional-commit/REFERENCE.md`

Read one matching schema in `schemas/` plus `schemas/common.schema.json` and one
matching JSON example in `examples/`. Use the example for field shape, not
facts. Keep the candidate JSON unchanged while validate, deliver, or finalize
runs. For ordinary static delivery, run `validate` then `deliver`; `finalize`
additionally runs a real-browser check and needs Chrome/Chromium. Skip
`finalize` browser stages when no browser is available and say browser evidence
was not collected.

## Verify

```bash
node .agents/skills/archify/bin/archify.mjs doctor
node .agents/skills/archify/scripts/check-checkout.mjs
ARCHIFY_UPDATE_CHECK_DISABLED=1 node .agents/skills/archify/bin/archify.mjs validate <type> .tmp/archify/<name>.json --quality showcase --json
ARCHIFY_UPDATE_CHECK_DISABLED=1 node .agents/skills/archify/bin/archify.mjs deliver <type> .tmp/archify/<name>.json .tmp/archify/<name>.html --quality showcase --json
ARCHIFY_UPDATE_CHECK_DISABLED=1 node .agents/skills/archify/bin/archify.mjs finalize <type> .tmp/archify/<name>.json .tmp/archify/<name>.html --quality showcase --out-dir .tmp/archify/review --json
node .agents/skills/archify/bin/archify.mjs visual-check .tmp/archify/<name>.html --json
```

A showcase pass reports `ok: true` with all 9 artifact checks passing for a
native diagram. Read diagnostics and repair composition problems that affect
meaning. Skip `visual-check` or `finalize` browser stages when Playwright/Chrome
cannot run, and say that browser evidence was not collected. Do not call a
non-zero exit success.
