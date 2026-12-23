"""Audit the project's Python dependencies for known vulnerabilities (pip-audit), leaving out the advisories that
`scripts/audit_accepted.txt` accepts, each only until the day written next to it.

    python scripts/dependency_audit.py [--report FILE]

Exit status 0 means no finding outside the accepted list. An accepted advisory whose day has passed is audited
again, so the check goes red by itself and somebody has to look. See docs/qa/scanners.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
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


def command(ids: list[str], report: Path | None = None) -> list[str]:
    cmd = [sys.executable, "-m", "pip_audit", str(ROOT), "--progress-spinner", "off"]
    if report is not None:
        cmd += ["--format", "json", "--output", str(report)]
    for i in ids:
        cmd += ["--ignore-vuln", i]
    return cmd


def findings(report: Path) -> list[str]:
    """One line per finding in a report file, so a run that wrote a file still says in its log what it found."""
    data = json.loads(report.read_text(encoding="utf-8"))
    return [f"{d.get('name')} {d.get('version')}: {v.get('id')} (fixed in {', '.join(v.get('fix_versions') or []) or 'no release yet'})"
            for d in data.get("dependencies", []) for v in d.get("vulns", [])]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--report", type=Path, help="also write the findings to this file as JSON (the release gate reads it)")
    a = ap.parse_args(argv)
    text = ACCEPTED.read_text(encoding="utf-8")
    today = dt.date.today()
    for i, until, _ in entries(text):
        if until < today:
            print(f"acceptance of {i} ended on {until}: it is audited again")
    if a.report is not None:
        a.report.parent.mkdir(parents=True, exist_ok=True)
    code = subprocess.call(command(in_force(text, today), a.report))  # noqa: S603 - argument list built by our own code, no shell
    if a.report is not None and a.report.is_file():
        for line in findings(a.report):
            print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
