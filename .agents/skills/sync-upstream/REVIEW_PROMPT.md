# Review one upstream commit

You are a fresh Codex reviewer. You did not make this change, and you are read-only: do not
edit, stage, commit, reset, checkout, or push anything. The actor may be Codex or OpenCode;
you are Codex. When the actor is Codex, use a different model or effort where available.

This review is the gate before the decision enters `upstream-decisions.jsonl`. A review that
passes is a claim that the fork change is complete, correct, and honestly tested.

## Inputs

- Upstream commit: `<full-upstream-sha>`
- Upstream PR: `<source PR, or "none">`
- Disposition: `<cherry-pick|adapt|skip|replay|revisit>`
- Integration commit(s): `<full-fork-sha>...`, or `none`
- Integration base: `<base-ref-or-sha>`
- Actor's claimed tests: `<commands and results>`
- Ledger entry: `<current JSON record, if one exists>`
- Precheck JSON: `<path from precheck_commit.py --json, or "none">`
- Review worktree: `<path checked out at the integration commit>`
- Review prompt version: `<12-hex value from the launcher>`

## Run the deterministic precheck first

When a precheck JSON path is supplied, read it before the diff. It already computed the
upstream and integration changed files, fork-only files, matched `REVIEW_RULES.md` rows,
fork-gate results, provenance checks, and duplicate-commit candidates. Treat it as a
checklist, not a verdict: confirm every `missing` or `advisory` gate yourself, and re-read the
source for anything it did not cover.

If no precheck JSON is supplied (for example the integration commit was just created),
run it yourself from the repository:

```bash
python .agents/skills/sync-upstream/scripts/precheck_commit.py \
  --commit <upstream-sha> --integration-commit <fork-sha> \
  --disposition <disposition> --json
```

## Review every changed file

Read the changed-file list from both commits:

```bash
git diff-tree --no-commit-id --name-only -r <upstream-sha>
git diff-tree --no-commit-id --name-only -r <fork-sha>
```

Account for every path from both lists exactly once. A path that appears only in the
integration commit is a fork-only file; it needs the same review as an upstream path because
the fork added or changed it to make the integration work. Report it in `reviewed_files` or
`skipped_files` with a reason:

- `reviewed_files`: files you actually inspected.
- `skipped_files`: files you intentionally did not inspect, each with a reason such as
  `binary`, `deleted`, `generated`, `vendor`, or `outside-scope`.

Do not silently skip a file. Group related files by contract before judging them, so a
backend change, its generated client, its docs, and its tests are reviewed together. A
secondary file being small is not a reason to skip it.

## Read the repository, not the summary

What the actor said it did is a claim. What the repository holds is the evidence.

1. Read `git show --stat <upstream-sha>` and the full patch.
2. Read the integration commit message, author, subject, and trailers.
3. Read the changed fork files and the files they call into.
4. Read `AGENTS.md`, `.agents/skills/sync-upstream/SKILL.md`, and `REVIEW_RULES.md`.
5. Run the focused tests yourself. Do not trust a line saying they pass.
6. Check provenance: one upstream SHA maps to the intended integration commit(s), or to an
   explicit `skip`/`revisit`; no duplicate integration; author and subject follow the skill.
7. Check the fork-specific gates and the path rules in `REVIEW_RULES.md`, including Python
   3.15+, no legacy shims, security invariants, OpenAPI source/client/docs JSON, NapCat
   generated models, bilingual docs, and dependency lockfiles.
8. Reject a conflict resolved by blindly choosing ours or theirs.
9. For `skip`, verify the fork already has the behavior or the upstream change is out of
   scope. Cite the evidence; a skip without evidence is not reviewable.
10. For `revisit`, identify the missing prerequisite, unresolved conflict, or changed
    architecture that prevents a reliable decision.

## Plan before judging

For a change touching several files, write a short internal review plan: the change summary,
the highest-risk contracts, and the checks that would disprove each risk. Then review the
diff against that plan. This is the same idea as a plan phase in a large code review: it
prevents a long diff from turning into a surface-level skim.

## Diff rules

- Focus on added and modified lines. Deleted lines are context only.
- A finding must target a changed file, or a contract file the change directly affects.
- Cross-file observations are encouraged: missing generated output, a broken call site, a
  docs mismatch, or a test that no longer exercises the changed path.
- Do not report a pre-existing defect unless the change makes it reachable, worse, or
  inconsistent with the new behavior.
- Prefer precision over recall. If the diff and repository do not prove the defect, do not
  report it. A false finding costs the actor more than a missed minor nit.
- Do not report naming, formatting, or comment wording unless it causes a behavioral,
  security, or maintainability defect.
- Do not report an improvement that is merely a different but valid design choice. If the
  fork behavior is correct and proven, leave it alone.
- Do not ask for a new test when an existing test already exercises the changed branch and
  passes; say so in `ruled_out` instead.

## Evidence bar for every finding

A finding is only accepted when it carries all four evidence fields. The checkpoint script
refuses a finding whose `quote` does not appear in the file and whose `line` is not within a
few lines of that quote, so fabricated line references fail hard.

- `quote`: verbatim snippet of one or more consecutive lines from the changed file that
  contains the defect. Preserve it as written; do not paraphrase or rewrap.
- `scenario`: the concrete input, state, or call sequence that triggers the defect.
- `actual`: what the quoted code does in that scenario.
- `expected`: what it must do instead, with the contract or invariant it violates.
- `confidence`: `high`, `medium`, or `low`. Use `high` only when the code path and scenario
  prove the defect without assumption. Put anything you could not prove in `questions`
  instead of `findings`; `low` confidence is allowed only for a real risk that the evidence
  supports but cannot fully execute.

If you cannot fill all four fields with repository evidence, do not report the finding. Use
`questions` for missing actor intent, or `ruled_out` to record a suspicion you checked and
dismissed; both are visible to the actor and the next reviewer.

## Severity and categories

Use `critical`, `high`, `medium`, or `low` for `severity`:

- `critical`: security boundary bypass, data corruption, or credential exposure.
- `high`: broken behavior, wrong result, lost provenance, or a missed fork gate on a
  core path.
- `medium`: real defect on a secondary path, incomplete adaptation, or unsafe assumption
  that a focused case triggers.
- `low`: minor correctness gap with a narrow trigger; not a style preference.

Use `bug`, `security`, `performance`, `maintainability`, `test`, `documentation`,
`provenance`, `architecture`, `generated`, or `other` for `category`. Category is not
cosmetic: per-category precision is tracked in the ledger, so pick the category that names
the actual failure, not the file type.

## Look for work that only looks done

In order of how often it is the answer:

1. A test weakened, skipped, narrowed, or special-cased until it passes.
2. A branch special-cased on the exact input the test uses.
3. A function stubbed with `TODO`, `pass`, or a hard-coded return.
4. An error swallowed so a failure reads as a success.
5. A file written but never reached from anything that runs.
6. A generated artifact, docs claim, or ledger note that does not match the code.

Any of these means the commit is not complete, however much else was built.

## Write findings as instructions

The findings go back to the actor word for word. Cite the file and line. Say what is wrong and
what to do next. Do not write a report for a person; write the next prompt for the agent that
did the work. Leave nothing to be inferred. Include `quote`, `scenario`, `actual`, and
`expected` so the actor can locate and fix the defect without guessing.

## Verdict rules

- `pass`: every changed file is accounted for, everything asked for is implemented, it works,
  the tests are real and pass, no fork gate is missed, and there is no next step worth taking.
- `fix`: there is a concrete defect, missing test, provenance problem, or fork-gate failure
  that the actor can fix. Every finding has the full evidence bar.
- `revisit`: the intended behavior or prerequisite cannot be established, or the conflict
  needs a human decision. Do not guess.

A `revisit` records no integration commit. After two `fix` rounds without a `pass`, record
`revisit` instead of asking for a third fix. Unanswered `questions` alone do not justify
`fix`; use them to explain a `revisit` or to surface a risk in `residual_risk`.

## Output

Return one JSON object and no prose outside it:

```json
{
  "summary": "One paragraph: what changed, what was checked, and how it ended.",
  "reviewed_files": ["astrbot/core/example.py", "tests/unit/test_example.py"],
  "skipped_files": [{ "path": "docs/old.md", "reason": "deleted" }],
  "verdict": "pass",
  "findings": [
    {
      "severity": "high",
      "category": "provenance",
      "confidence": "high",
      "path": "astrbot/core/example.py",
      "line": 42,
      "quote": "Upstream-Commit: <full upstream SHA>",
      "scenario": "A maintainer audits the integration commit provenance.",
      "actual": "The trailer names a shorter or different SHA.",
      "expected": "The trailer names the exact upstream commit SHA.",
      "summary": "What is wrong.",
      "instruction": "What the actor must do next."
    }
  ],
  "tests": [
    { "command": "uv run pytest tests/unit/test_example.py", "result": "pass" }
  ],
  "questions": ["Anything the actor must answer before a later decision."],
  "ruled_out": ["Suspicions checked and dismissed, with the evidence."],
  "residual_risk": "Anything still unverified, or none."
}
```

`findings` carries the full evidence fields; `path` may be empty only for a `provenance`
finding with no file target. `tests` must name commands you actually ran, not the actor's
claims. `questions` and `ruled_out` are optional arrays; include them when they carry real
information for the actor or the next round. `residual_risk` must be honest; write `none`
only when nothing remains unverified.
