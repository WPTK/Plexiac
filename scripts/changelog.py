#!/usr/bin/env python3
"""Cut release notes out of CHANGELOG.md and close the "Unreleased" section after a release.

    python scripts/changelog.py notes CHANGELOG.md             # print the body of the "Unreleased" section
    python scripts/changelog.py cut CHANGELOG.md VERSION DATE  # rename "Unreleased" to "VERSION (DATE)", add a new one

The commit that gets tagged keeps its notes under "## Unreleased": a HashVer version is made from the commit's own
hash, so a commit cannot contain its own version number. The release workflow reads "Unreleased" from the tagged
commit; the maintainer then runs `cut` in the next commit, once the version is known.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}\.[0-9a-f]{12}")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
HEADING = re.compile(r"^## (.*)$", re.M)


def unreleased(text: str) -> str:
    """The text under `## Unreleased`, up to the next `## ` heading, without surrounding blank lines."""
    matches = list(HEADING.finditer(text))
    for i, m in enumerate(matches):
        if m.group(1).strip().lower() == "unreleased":
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            return text[m.end():end].strip()
    raise ValueError("CHANGELOG.md has no '## Unreleased' section.")


def notes(text: str) -> str:
    body = unreleased(text)
    if not re.search(r"^\s*[-*] \S", body, re.M):
        raise ValueError("The 'Unreleased' section has no bullet points, so there is nothing to release.")
    return body + "\n"


def cut(text: str, version: str, date: str) -> str:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"'{version}' is not a HashVer version (YYYY.MM.DD.<12 hex digits>).")
    if not DATE_RE.fullmatch(date):
        raise ValueError(f"'{date}' is not a date like 2026-12-20.")
    if re.search(rf"^## {re.escape(version)}\b", text, re.M):
        raise ValueError(f"CHANGELOG.md already has a section for {version}.")
    notes(text)  # refuses an empty section
    match = next(m for m in HEADING.finditer(text) if m.group(1).strip().lower() == "unreleased")
    return text[:match.start()] + f"## Unreleased\n\n## {version} ({date})" + text[match.end():]


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 3 and argv[1] == "notes":
            sys.stdout.write(notes(Path(argv[2]).read_text(encoding="utf-8")))
            return 0
        if len(argv) == 5 and argv[1] == "cut":
            path = Path(argv[2])
            path.write_text(cut(path.read_text(encoding="utf-8"), argv[3], argv[4]), encoding="utf-8", newline="\n")
            return 0
    except ValueError as exc:
        print(f"changelog: {exc}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
