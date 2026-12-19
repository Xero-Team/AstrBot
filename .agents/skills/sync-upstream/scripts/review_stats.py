#!/usr/bin/env python3
"""Summarize review-finding outcomes per category and prompt version."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from upstream_decisions import (
    FINDING_CATEGORIES,
    FINDING_OUTCOMES,
    LedgerError,
    latest_by_commit,
    load_events,
)

UNVERSIONED = "unversioned"
CONFIRMED = "fixed"
REJECTED = "disputed"
NIT = "minor"


def parse_finding_entry(entry: Any) -> tuple[str, str] | None:
    category, separator, outcome = str(entry).partition(":")
    if not separator:
        return None
    if category not in FINDING_CATEGORIES or outcome not in FINDING_OUTCOMES:
        return None
    return category, outcome


def summarize(events: list[dict[str, Any]]) -> dict[str, Any]:
    records = [record for record in latest_by_commit(events).values() if record]
    buckets: dict[str, dict[str, Counter[str]]] = defaultdict(
        lambda: defaultdict(Counter)
    )
    totals: Counter[str] = Counter()
    reviewed = 0
    for record in records:
        version = str(record.get("review_prompt_version") or UNVERSIONED)
        entries = record.get("review_findings") or []
        if entries:
            reviewed += 1
        for entry in entries:
            parsed = parse_finding_entry(entry)
            if parsed is None:
                continue
            category, outcome = parsed
            buckets[version][category][outcome] += 1
            totals[outcome] += 1

    def category_rows(counters: dict[str, Counter[str]]) -> dict[str, Any]:
        rows: dict[str, Any] = {}
        for category in sorted(counters):
            counts = counters[category]
            decided = counts[CONFIRMED] + counts[REJECTED]
            rows[category] = {
                CONFIRMED: counts[CONFIRMED],
                REJECTED: counts[REJECTED],
                NIT: counts[NIT],
                "precision": round(counts[CONFIRMED] / decided, 3) if decided else None,
            }
        return rows

    return {
        "records": len(records),
        "records_with_finding_outcomes": reviewed,
        "totals": {
            CONFIRMED: totals[CONFIRMED],
            REJECTED: totals[REJECTED],
            NIT: totals[NIT],
        },
        "prompt_versions": {
            version: category_rows(buckets[version]) for version in sorted(buckets)
        },
    }


def render_text(result: dict[str, Any]) -> str:
    totals = result["totals"]
    decided = totals[CONFIRMED] + totals[REJECTED]
    precision = f"{totals[CONFIRMED] / decided:.3f}" if decided else "-"
    lines = [
        f"records: {result['records']}",
        f"records with finding outcomes: {result['records_with_finding_outcomes']}",
        f"findings: fixed={totals[CONFIRMED]}, disputed={totals[REJECTED]}, "
        f"minor={totals[NIT]}, precision={precision}",
    ]
    for version, rows in result["prompt_versions"].items():
        lines.append("")
        lines.append(f"prompt version {version}:")
        lines.append(
            f"  {'category':16} {'fixed':>6} {'disputed':>9} {'minor':>6} "
            f"{'precision':>10}"
        )
        for category, row in rows.items():
            cell = "-" if row["precision"] is None else f"{row['precision']:.3f}"
            lines.append(
                f"  {category:16} {row[CONFIRMED]:>6} {row[REJECTED]:>9} "
                f"{row[NIT]:>6} {cell:>10}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path("upstream-decisions.jsonl"))
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = summarize(load_events(args.file))
    except (LedgerError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
