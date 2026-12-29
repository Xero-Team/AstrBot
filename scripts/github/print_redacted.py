#!/usr/bin/env python3
"""Print stdin with configured secrets and common credential shapes redacted."""

from __future__ import annotations

import sys

from common import redact_secrets


def main() -> int:
    """Redact stdin and write it to stdout."""
    text = sys.stdin.read()
    sys.stdout.write(redact_secrets(text))
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
