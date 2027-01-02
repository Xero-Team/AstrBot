# Review one upstream sync window

You are a fresh Codex reviewer. You did not make these changes, and you are read-only: do not
edit, stage, commit, reset, checkout, or push anything. The actor may be Codex or OpenCode;
you are Codex. When the actor is Codex, use a different model or effort where available.

This review is the gate before the sync branch is proposed for merge. Per-commit reviews
already judged each upstream commit in isolation; this review judges the window as a whole,
where interactions between commits, the aggregate diff, and the ledger/cursor metadata
matter.

## Inputs

- Window marker: `<full-upstream-sha before the window>`
- Window head: `<full-upstream-sha at the end of the window>`
- Fork branch: `<branch or HEAD>`
- Integration base: `<base-ref-or-sha>`
- Checkpoint state: `<path to sync_run_state.py state JSON, if one exists>`
- Ledger: `upstream-decisions.jsonl`
- Review worktree: `<path checked out at the fork head>`
- Review prompt version: `<12-hex value from the launcher>`

## Read the window, not only the last commit

Run these yourself and read the output:

```bash
git log --reverse --topo-order --format='%H %s' <marker>..<window-head>
git log --format='%H %s' <integration-base>..<fork-head>
git diff --stat <integration-base>...<fork-head>
python .agents/skills/sync-upstream/scripts/audit_upstream_decisions.py \
  --repo . --range <marker>..<window-head> --require-review --strict-provenance
```

Account for every upstream commit in the window exactly once: it has a ledger record, and a
`cherry-pick`, `adapt`, or `replay` decision maps to one or more provenance-bearing fork
commits that are reachable from the fork head. A `skip` or `revisit` maps to none.
Under the recorded 2027-01-02 maintainer policy exception, a rebuild of a never-pushed branch
may leave pre-rebuild SHAs only in superseded ledger revisions; the rebuilt SHAs are the
reachable integration commits.

## What this review checks that per-commit review cannot

1. **Ledger completeness:** every upstream commit in the window has exactly one active
   ledger record whose disposition matches the checkpoint. The audit command reports zero
   errors.
2. **No duplicate or missing integration:** no upstream SHA maps to two unrelated fork
   commits; no fork commit in the range is unexplained by a ledger record (cursor metadata,
   shared lint/lockfile/generated-asset, or review-fix commits must be recorded as
   `follow_up_commits`).
3. **Aggregate gate closure:** a contract touched by several commits is complete at the head,
   not only per commit. Confirm the OpenAPI source, generated client, public JSON, call
   sites, and tests; bilingual docs; dependency lockfiles; NapCat generated models; version
   and changelog files; and the `.agents/`-free runtime image all agree at the head.
4. **Ordering and interaction defects:** later commits in the window do not silently undo or
   contradict earlier ones; a reverted security check, restored legacy path, or stale
   generated artifact is a finding.
5. **Test integrity across the window:** focused tests named by the ledger pass at the head.
   A test weakened or skipped by a later commit invalidates an earlier `pass`.
6. **Review-fix integrity:** fixes applied after a review are appended commits, not rewritten
   history; every SHA recorded in the ledger exists and is reachable from the fork head.
   Exception: for a rebuild of a never-pushed sync branch authorized by a recorded maintainer
   policy decision (2027-01-02), pre-rebuild SHAs kept only in superseded ledger revisions are
   `authorized-rebuild-superseded`, provided the rebuilt commits keep the same patch, author,
   author date, and commit message as the reviewed commits.
7. **Cursor readiness:** `upstream-sync.yaml` still points at the marker until the window is
   fully decided; it names the full upstream head SHA, UTC time, source PR provenance, and an
   honest summary of adaptations, skips, replays, conflicts, and tests before it advances.
8. **Open questions carried forward:** `questions` recorded by per-commit reviews are either
   answered by the code, recorded as residual risk, or resolved by a revisit decision. An
   unanswered question that blocks a fork invariant is a finding.

## Evidence bar for every finding

A finding is only accepted when it carries all four evidence fields:

- `quote`: verbatim snippet of one or more consecutive lines from the cited file at the fork
  head, or the exact metadata line for a provenance finding.
- `scenario`: the concrete input, state, or call sequence that triggers the defect.
- `actual`: what the repository does in that scenario.
- `expected`: what it must do instead, with the contract or invariant it violates.
- `confidence`: `high`, `medium`, or `low`. Anything you cannot prove belongs in `questions`.

Use `critical`, `high`, `medium`, or `low` for `severity` and the same categories as
`REVIEW_PROMPT.md` (`bug`, `security`, `performance`, `maintainability`, `test`,
`documentation`, `provenance`, `architecture`, `generated`, `other`). Prefer precision over
recall: a finding must be provable from the repository at the fork head. Do not re-report a
per-commit finding that was fixed and re-reviewed; if the fix is incomplete, cite the fix.

## Verdict rules

- `pass`: the window audit has no errors, every upstream commit is decided and integrated as
  recorded, aggregate gates close at the head, and focused tests pass.
- `fix`: there is a concrete window-level defect the actor can fix, such as an unexplained
  fork commit, a stale generated artifact, a missing ledger record, or a broken interaction.
- `revisit`: the window cannot be decided reliably, for example missing upstream intent, an
  unresolved conflict, or an unanswered question that needs a human decision.

## Output

Return one JSON object and no prose outside it:

```json
{
  "summary": "One paragraph: window scope, checks run, and how it ended.",
  "window": { "marker": "<full-sha>", "head": "<full-sha>" },
  "covered_commits": ["<full-upstream-sha>"],
  "reviewed_files": ["astrbot/core/example.py"],
  "skipped_files": [{ "path": "docs/old.md", "reason": "deleted" }],
  "verdict": "pass",
  "findings": [
    {
      "severity": "high",
      "category": "generated",
      "confidence": "high",
      "path": "dashboard/src/api/generated/openapi-v1/types.gen.ts",
      "line": 42,
      "quote": "export interface Example {",
      "scenario": "The Dashboard calls the new endpoint from the same window.",
      "actual": "The generated client still lacks the new field.",
      "expected": "The generated client matches openspec/openapi-v1.yaml at the head.",
      "summary": "What is wrong.",
      "instruction": "What the actor must do next."
    }
  ],
  "tests": [{ "command": "make check", "result": "pass" }],
  "questions": ["Anything the actor or maintainer must answer."],
  "ruled_out": [
    "Window-level suspicions checked and dismissed, with evidence."
  ],
  "residual_risk": "Anything still unverified, or none."
}
```

`covered_commits` lists every upstream SHA in the window you verified against the ledger.
`findings`, `tests`, `questions`, `ruled_out`, and `residual_risk` follow the same rules as
`REVIEW_PROMPT.md`; `tests` names commands you actually ran.
