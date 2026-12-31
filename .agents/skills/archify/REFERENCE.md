# Archify on this checkout

Vendored from [tt-a1i/archify](https://github.com/tt-a1i/archify) `archify/`
at the commit in `VENDOR.json` (package version 3.5.0). Archify is licensed
under Apache-2.0 with a historical MIT-licensed portion; keep `LICENSE`,
`LICENSE-MIT`, `NOTICE`, and `THIRD_PARTY_NOTICES.md` beside it. This file is
the Xero-Team/AstrBot overlay. Cite `AGENTS.md` instead of pasting it.

This skill is a **checkout-only maintainer tool**. It must not enter the
Python sdist/wheel, the runtime image, or the Dashboard/docs production
build. Codex CLI and OpenCode discover it at `.agents/skills/archify/SKILL.md`.
Do not duplicate it in gitignored `.codex/` or `.opencode/`.

## Locked

- CLI from the AstrBot checkout root:
  `node .agents/skills/archify/bin/archify.mjs`. Packaged paths such as
  `schemas/`, `examples/`, `references/`, and `bin/` live under
  `.agents/skills/archify/`.
- Node 26.x from this checkout. Do not add a skill-local `node_modules` unless
  `doctor` fails without it. Runtime rendering needs no npm install.
  `package-lock.json` exists only for regenerating brand marks or validators
  after a vendor bump once dev dependencies are installed.
- Write JSON IR and delivered HTML under `.tmp/archify/` (gitignored). Direct
  `draft`/`inspect` output there too; do not create a checkout-level `.archify/`
  tree. Do not commit generated HTML, PNG, SVG, WebM, or share cards.
- Do not run `scripts/check-update.mjs`. Do not download, install, or replace
  Archify updates from this workflow. Set `ARCHIFY_UPDATE_CHECK_DISABLED=1` on
  `finalize` and `deliver` so they make no update request and inject no update
  notice. Upstream reinstall prompts do not apply to this checkout.
- Diagrams of this repository must match current code. Cite `AGENTS.md` and
  `docs/zh/dev/architecture.md` / `docs/en/dev/architecture.md`. Use
  `Xero-Team/AstrBot` for fork-owned identity. Label `AstrBotDevs/AstrBot`
  only as upstream provenance.
- Python 3.15+, source-build `compose.yml` / `astrbot:local`, in-app docs at
  `/help/`. Do not restore legacy shims, `docs.astrbot.app`, or upstream
  images.
- `--repo-root` is this checkout when evidence-backed Architecture nodes
  must open files here.
- Brand capture accepts HTTPS URLs only. Private, loopback, credentialed, and
  non-standard public-port targets stay rejected. URL validation and redirects
  are HTTPS-only, including redirect handling and icon-link scanning. Unknown
  brands require a user-supplied official HTTPS URL and the returned
  digest-pinned `brand` value; do not invent URLs or silently substitute a
  similar mark.
- Generated HTML must not fetch Google Fonts. Upstream 3.5.0 embeds JetBrains
  Mono and Excalifont as `data:` WOFF2 fonts; no remote font request is needed
  and none is permitted.
- Run Code Analysis (`code-analysis`), `start`, preview servers, and `pr attach`
  only on explicit request. Explainer pages only on explicit request; do not
  offer them unprompted.

## Open

Diagram type, scope, title, and whether motion, views, or a share card are
required. Ask only when those choices change the artifact. Use `guide --draft
<type>` and `guide "<scenario>" --json` to choose fields and types. Keep the
native diagram types (`architecture`, `workflow`, `sequence`, `dataflow`,
`lifecycle`, `erd`, `tree`, `class`, `timeline`, `waterfall`) in use; see
`examples/` for current field shapes. Use static delivery unless the user asked
for motion, views, a share card, or a live preview.

## Do not

- Use this skill for plugin scaffolding or upstream cherry-pick. Those are
  `create-astrbot-plugin` and `sync-upstream`.
- Invent topology, wake policy, provider modules, or Dashboard routes.
- Point cards or labels at `docs.astrbot.app`, `soulter/astrbot`, or claim this
  fork publishes PyPI, GitHub Release, or container artifacts.
- Ship this tree in hatch artifacts or `Dockerfile` runtime copies.
- Write disposable state into `data/`, `docs/`, or the Dashboard tree unless
  the user explicitly asked for a documentation figure. User-facing docs
  still need matching `docs/zh/` and `docs/en/` pages.
- Start `preview` or pass `--open` unless the user asked for a live window. Do
  not run `pr attach` or remote preview/publication without explicit
  authorization.
- Capture unpinned brand marks. Omit `brand` unless the node names a real
  product and a built-in or digest-pinned mark exists. Do not fetch `http://`
  brand URLs.
- Run upstream `package.json` scripts that need `../scripts/`, `../examples`,
  `test/`, or `node_modules`. Those paths are excluded from this vendor pin.
  Use `check:checkout` / `scripts/check-checkout.mjs`.
- Call a non-zero exit success. Read the compact receipt and repair evidence
  first; keep frozen candidate inputs unchanged unless authorized to edit a
  separate copy.

## Local patches

Recorded in `VENDOR.json` `local_patches`. Re-apply or re-verify them after a
vendor bump:

- `SKILL.md` is this overlay, not the upstream prompt.
- `REFERENCE.md` is this overlay.
- `agents/openai.yaml` carries Codex UI metadata; upstream does not package it.
- `package.json` scripts are trimmed to files that exist in this tree.
- `brand-marks.mjs` restores full IPv6 hextet expansion and restrictive
  private-range classification (upstream 3.5.0 regressed these cases).
- Brand capture, lookup, redirects, and icon-link scanning are HTTPS-only.
- `bin/open-artifact.mjs` already passes the Windows target through the
  upstream child-only `ARCHIFY_OPEN_TARGET` env var with a constant command;
  the old `ASTRBOT_OPEN_TARGET` rename patch is no longer needed.
- `assets/template.html` already embeds JetBrains Mono and Excalifont as
  `data:` WOFF2 and makes no Google Fonts request; no local template patch is
  needed.
- `scripts/check-checkout.mjs` is AstrBot-authored and validates doctor, all
  native examples, and negative loader diagnostics.
- `LICENSE`, `LICENSE-MIT`, `NOTICE`, and `THIRD_PARTY_NOTICES.md` are retained
  from upstream 3.5.0.

Third-party marks remain subject to `THIRD_PARTY_NOTICES.md`. Do not author a
Vue.js brand node unless that use is independently permitted.

## Handoff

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

## Verify

```bash
node .agents/skills/archify/bin/archify.mjs doctor
node .agents/skills/archify/scripts/check-checkout.mjs
ARCHIFY_UPDATE_CHECK_DISABLED=1 node .agents/skills/archify/bin/archify.mjs validate <type> .tmp/archify/<name>.json --quality showcase --json
ARCHIFY_UPDATE_CHECK_DISABLED=1 node .agents/skills/archify/bin/archify.mjs deliver <type> .tmp/archify/<name>.json .tmp/archify/<name>.html --quality showcase --json
node .agents/skills/archify/bin/archify.mjs visual-check .tmp/archify/<name>.html --json
```

A showcase pass reports `ok: true` with all 9 artifact checks passing for a
native diagram. Read diagnostics and repair composition problems that affect
meaning. Skip `visual-check` when Playwright cannot run, and say that browser
evidence was not collected. Do not call a non-zero exit success.
`make check-archify` runs doctor plus example and negative-case validation; it
is not part of `make check`.
