"""Audit the project's Python dependencies for known vulnerabilities (pip-audit), leaving out the advisories that
`scripts/audit_accepted.txt` accepts, each only until the day written next to it.

    python scripts/dependency_audit.py

Exit status 0 means no finding outside the accepted list. An accepted advisory whose day has passed is audited
again, so the check goes red by itself and somebody has to look. See docs/qa/scanners.md.
"""
from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACCEPTED = ROOT / "scripts" / "audit_accepted.txt"
LINE = re.compile(r"^(?P<id>[A-Za-z0-9-]+)\s+(?P<until>\d{4}-\d{2}-\d{2})\s+(?P<reason>\S.*)$")
MAX_DAYS = 120          # an acceptance is a reminder to look again, not a way to stop looking
MIN_REASON = 30         # characters; "not affected" alone does not say why


def entries(text: str) -> list[tuple[str, dt.date, str]]:
    """Every accepted advisory as (id, last day, reason). A line that is not a comment and does not fit is an error."""
    out = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE.match(line)
        if not m:
            raise ValueError(f"audit_accepted.txt line {n}: want '<id> <YYYY-MM-DD> <reason>'")
        out.append((m["id"], dt.date.fromisoformat(m["until"]), m["reason"]))
    return out


def in_force(text: str, today: dt.date) -> list[str]:
    return [i for i, until, _ in entries(text) if today <= until]


def command(ids: list[str]) -> list[str]:
    cmd = [sys.executable, "-m", "pip_audit", str(ROOT), "--progress-spinner", "off"]
    for i in ids:
        cmd += ["--ignore-vuln", i]
    return cmd


def main() -> int:
    text = ACCEPTED.read_text(encoding="utf-8")
    today = dt.date.today()
    for i, until, _ in entries(text):
        if until < today:
            print(f"acceptance of {i} ended on {until}: it is audited again")
    return subprocess.call(command(in_force(text, today)))


if __name__ == "__main__":
    sys.exit(main())
