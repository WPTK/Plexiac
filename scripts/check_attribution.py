#!/usr/bin/env python3
"""Fail when a commit message, the pull request text or a tracked file carries an AI-authorship credit.

Project policy: credit lines for AI tools are added by the owner at release time, nowhere else.

    python scripts/check_attribution.py [--range BASE..HEAD]

The pull request title and body are read from the PR_TITLE and PR_BODY environment variables when set.
The phrases are assembled from fragments so that this file does not match itself.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

_AI = "Cl" + "aude"
PATTERNS = [
    re.compile(r"co-authored-by:\s*" + _AI, re.I),
    re.compile(r"authored\s+by\s+" + _AI, re.I),
    re.compile(r"generated\s+with\s+\[?" + _AI, re.I),
    re.compile(r"@" + "anthropic" + r"\.com", re.I),
]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def findings(label: str, text: str) -> list[str]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if any(p.search(line) for p in PATTERNS):
            out.append(f"{label}:{n}: {line.strip()[:120]}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--range", help="commit range to check, for example origin/main..HEAD")
    args = ap.parse_args()
    bad: list[str] = []

    for path in git("ls-files", "-z").split("\0"):
        if not path:
            continue
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if b"\0" in raw[:8192]:
            continue  # binary
        bad += findings(path, raw.decode("utf-8", "replace"))

    if args.range:
        for sha in git("rev-list", args.range).split():
            bad += findings(f"commit {sha[:12]}", git("log", "-1", "--format=%an <%ae>%n%cn <%ce>%n%B", sha))

    for var in ("PR_TITLE", "PR_BODY"):
        if os.environ.get(var):
            bad += findings(var, os.environ[var])

    if bad:
        print("AI attribution found. Remove it (project policy, see CONTRIBUTING.md):", file=sys.stderr)
        print("\n".join(bad), file=sys.stderr)
        return 1
    print("attribution check: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
