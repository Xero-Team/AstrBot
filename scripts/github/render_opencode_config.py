#!/usr/bin/env python3
"""Render the OpenCode configuration with the model and agent prompts."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

MODEL_PLACEHOLDER = "__ASTRBOT_REVIEW_MODEL__"
REVIEWER_PLACEHOLDER = "__ASTRBOT_REVIEWER_SYSTEM__"
UPSTREAM_PLACEHOLDER = "__ASTRBOT_UPSTREAM_SYSTEM__"


def replace_placeholders(node: Any, replacements: dict[str, str]) -> Any:
    """Recursively replace placeholder tokens inside config values."""
    if isinstance(node, str):
        for placeholder, value in replacements.items():
            node = node.replace(placeholder, value)
        return node
    if isinstance(node, list):
        return [replace_placeholders(item, replacements) for item in node]
    if isinstance(node, dict):
        return {
            key: replace_placeholders(value, replacements)
            for key, value in node.items()
        }
    return node


def render_config(
    template_path: Path,
    instructions_dir: Path,
    model: str,
) -> dict[str, Any]:
    """Load the template and fill in the model id and agent prompts."""
    template = json.loads(template_path.read_text(encoding="utf-8"))
    if not isinstance(template, dict):
        raise ValueError(f"{template_path} must contain a JSON object")
    reviewer = instructions_dir / "reviewer-instructions.md"
    upstream = instructions_dir / "upstream-triage-instructions.md"
    replacements = {
        MODEL_PLACEHOLDER: model,
        REVIEWER_PLACEHOLDER: reviewer.read_text(encoding="utf-8").strip(),
        UPSTREAM_PLACEHOLDER: upstream.read_text(encoding="utf-8").strip(),
    }
    rendered = replace_placeholders(template, replacements)
    text = json.dumps(rendered, ensure_ascii=False)
    leftover = [token for token in replacements if token in text]
    if leftover:
        raise ValueError(f"unresolved placeholders in OpenCode config: {leftover}")
    return rendered


def main(argv: list[str] | None = None) -> int:
    """Write the rendered OpenCode config to the requested path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        type=Path,
        default=Path(".github/opencode/review-config.json"),
    )
    parser.add_argument(
        "--instructions-dir",
        type=Path,
        default=Path(".github/opencode"),
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=os.environ.get("ASTRBOT_REVIEW_MODEL", ""))
    args = parser.parse_args(argv)
    model = args.model.strip()
    if not model:
        print(
            "error: ASTRBOT_REVIEW_MODEL is empty; configure the "
            "repository or ai-automation environment variable ASTRBOT_REVIEW_MODEL",
            file=sys.stderr,
        )
        return 2
    try:
        config = render_config(args.template, args.instructions_dir, model)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote OpenCode config to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
