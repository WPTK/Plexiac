"""Build the release gate report from machine results.

    python scripts/release_gate.py <commit> [--out RELEASE_GATE.md] [--browser-report DIR] [--gate-metrics FILE]
                                   [--dependency-report FILE] [--image-report FILE] [--scorecard FILE]

One row per gate, each `pass`, `fail` or `NOT RUN`. A gate whose input was not given, or whose file is missing or cannot be read,
is `NOT RUN`; nothing is ever inferred from a missing file. The overall verdict is PASS only when every row passed, FAIL when
any row failed, and PARTIAL when nothing failed but something did not run. The exit code is 0 only for PASS.

Inputs: the check runs of the commit (read through the `gh` command each time, no token is kept), the folder the browser pass
wrote (see `flow_report.py`), the container gate's `gate-metrics.json`, a `pip-audit --format json` report, a Trivy JSON report
and the local real-media scorecard. The report carries counts and pass or fail only: no title, path or library figure."""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PASS, FAIL, NOT_RUN = "pass", "fail", "NOT RUN"
# shortcut: the check-run status words are those the GitHub API returns today; an unknown word counts as not finished.
FINISHED = "completed"
GATE_SCHEMA = 1
# Both engines are required; an engine with no result files is a part that did not run.
ENGINES = ("chromium", "webkit")


def load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None  # noqa: S101 - a file that is in this repository
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def row(gate: str, status: str, detail: str) -> dict[str, str]:
    return {"gate": gate, "status": status, "detail": detail}


def not_run(gate: str, why: str) -> dict[str, str]:
    return row(gate, NOT_RUN, why)


def read_json(path: Path | None) -> tuple[Any, str | None]:
    """The parsed file, or (None, why it is not there). A file that is absent or not JSON is a gate that did not run."""
    if path is None:
        return None, "no file was given"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "the file does not exist"
    except (OSError, ValueError):
        return None, "the file could not be read"


# -- the check runs of one commit ------------------------------------------------------------------------------------------

def required_jobs(ci_yml: str) -> list[str]:
    """The display name of every job in the workflow text (its `name:` line, else its key), so a new job is a new gate."""
    jobs: list[str] = []
    in_jobs = False
    key: str | None = None
    named = False
    for line in ci_yml.splitlines():
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if line and not line.startswith((" ", "#")):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            if key and not named:
                jobs.append(key)
            key, named = m.group(1), False
            continue
        n = re.match(r"^    name:\s*(.+?)\s*$", line)
        if n and key and not named:
            jobs.append(n.group(1).strip("\"'"))
            named = True
    if key and not named:
        jobs.append(key)
    return jobs


def ci_rows(jobs: list[str], runs: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    if runs is None:
        return [not_run(f"CI: {j}", "the check runs could not be read") for j in jobs]
    latest: dict[str, dict[str, Any]] = {}
    for r in runs:
        if r["name"] not in latest or r.get("id", 0) > latest[r["name"]].get("id", 0):
            latest[r["name"]] = r
    out = []
    for j in jobs:
        r = latest.get(j)
        if r is None:
            out.append(not_run(f"CI: {j}", "no check run for this commit (a missing check is never a pass)"))
        elif r.get("status") != FINISHED:
            out.append(not_run(f"CI: {j}", f"the check run is {r.get('status')}"))
        elif r.get("conclusion") == "success":
            out.append(row(f"CI: {j}", PASS, "success"))
        else:
            out.append(row(f"CI: {j}", FAIL, str(r.get("conclusion"))))
    return out


# -- the other inputs ------------------------------------------------------------------------------------------------------

def browser_row(folder: Path | None, flows: tuple, sizes: tuple) -> dict[str, str]:
    gate = "Browser pass"
    if folder is None or not folder.is_dir():
        return not_run(gate, "no report folder was given" if folder is None else "the report folder does not exist")
    results: dict[str, dict[tuple[str, str], str]] = {}
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            results.setdefault(data["engine"], {})[(data["flow"], data["size"])] = data["status"]
        except (OSError, ValueError, KeyError, TypeError):
            return row(gate, FAIL, f"a result file could not be read ({path.name})")
    if not results:
        return not_run(gate, "the folder holds no results")
    total = len(flows) * len(sizes)
    parts, bad = [], False
    absent = [e for e in ENGINES if e not in results]
    for engine, rows in sorted(results.items()):
        passed = sum(1 for f, _ in flows for s in sizes if rows.get((f, s)) == "pass")
        missing = sum(1 for f, _ in flows for s in sizes if (f, s) not in rows)
        parts.append(f"{engine} {passed} of {total}" + (f" ({missing} without a result)" if missing else ""))
        bad |= passed != total
    parts += [f"{e} has no results" for e in absent]
    if bad:
        return row(gate, FAIL, "; ".join(parts))
    return row(gate, NOT_RUN if absent else PASS, "; ".join(parts))


def gate_metrics_row(path: Path | None) -> dict[str, str]:
    gate = "Container gate (2 GB)"
    data, why = read_json(path)
    if data is None:
        return not_run(gate, why or "")
    if not isinstance(data, dict) or data.get("schema") != GATE_SCHEMA:
        return row(gate, FAIL, "the metrics file has a schema this script does not know")
    budgets, checks = data.get("budgets"), data.get("checks")
    if not isinstance(budgets, list) or not isinstance(checks, list) or not budgets:
        return row(gate, FAIL, "the metrics file has no budgets or no checks")
    unmeasured = [b for b in budgets if b.get("value") is None]
    failed = [b for b in budgets if b.get("passed") is not True] + [c for c in checks if c.get("passed") is not True]
    detail = f"{len(budgets) - len(unmeasured)} of {len(budgets)} budgets measured, {len(checks)} checks"
    digest = data.get("image_digest")
    if isinstance(digest, str) and digest:
        detail += f", image {digest.removeprefix('sha256:')[:12]}"
    if unmeasured or failed or data.get("passed") is not True:
        return row(gate, FAIL, detail + f", {len(failed)} not passed")
    return row(gate, PASS, detail)


def dependency_row(path: Path | None) -> dict[str, str]:
    gate = "Dependency audit"
    data, why = read_json(path)
    if data is None:
        return not_run(gate, why or "")
    deps = data.get("dependencies") if isinstance(data, dict) else None
    if not isinstance(deps, list):
        return row(gate, FAIL, "the report is not a pip-audit JSON report")
    vulnerable = [d for d in deps if d.get("vulns")]
    found = sum(len(d["vulns"]) for d in vulnerable)
    skipped = [d for d in deps if d.get("skip_reason")]
    detail = f"{len(deps)} packages, {found} known vulnerabilities"
    if vulnerable:
        return row(gate, FAIL, detail)
    if not deps or skipped:
        # pip-audit lists a package it could not audit with a skip_reason; part of the audit did not run.
        return not_run(gate, detail + (f", {len(skipped)} not audited" if skipped else ", nothing was audited"))
    return row(gate, PASS, detail)


def image_row(path: Path | None) -> dict[str, str]:
    gate = "Image scan"
    data, why = read_json(path)
    if data is None:
        return not_run(gate, why or "")
    results = data.get("Results") if isinstance(data, dict) else None
    if results is None and isinstance(data, dict) and "SchemaVersion" in data and "ArtifactName" in data:
        results = []  # Trivy leaves Results out of a report with nothing to report
    if not isinstance(results, list):
        return row(gate, FAIL, "the report is not a Trivy JSON report")
    vulns = [v for r in results for v in (r.get("Vulnerabilities") or [])]
    blocking = [v for v in vulns if v.get("Severity") in ("HIGH", "CRITICAL") and v.get("FixedVersion")]
    unfixed = [v for v in vulns if v.get("Severity") in ("HIGH", "CRITICAL") and not v.get("FixedVersion")]
    detail = f"{len(blocking)} fixable high or critical, {len(unfixed)} unfixed high or critical (tracked, not blocking)"
    return row(gate, FAIL if blocking else PASS, detail)


def scorecard_row(path: Path | None, sha: str) -> dict[str, str]:
    gate = "Real-media scorecard"
    data, why = read_json(path)
    if data is None:
        return not_run(gate, why or "")
    try:
        app = str(data["instance"].get("app", ""))
        budgets = data["budgets"]
        ok_budgets = sum(1 for b in budgets if b.get("status") == "pass")
        problems = []
        if not data["reachable"]:
            problems.append("the instance did not answer")
        if data["verdict"] != "pass":
            problems.append("the verdict is not pass")
        if data.get("warned"):
            problems.append(f"{len(data['warned'])} checks raised a warning")
        if any(b.get("value") is None and b.get("status") != "na" for b in budgets):
            problems.append("a budget has no measurement")
        if sha[:12] not in app:
            problems.append("the scorecard is from another build")
    except (KeyError, TypeError, AttributeError):
        return row(gate, FAIL, "the file is not a scorecard")
    detail = f"{ok_budgets} of {len(budgets)} budgets within their limit"
    return row(gate, FAIL if problems else PASS, "; ".join([*problems, detail]))


# -- the report ------------------------------------------------------------------------------------------------------------

def verdict(rows: list[dict[str, str]]) -> str:
    if any(r["status"] == FAIL for r in rows):
        return "FAIL"
    if any(r["status"] == NOT_RUN for r in rows):
        return "PARTIAL"
    return "PASS"


def render(sha: str, rows: list[dict[str, str]]) -> str:
    word = verdict(rows)
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (PASS, FAIL, NOT_RUN)}
    lines = [f"# Release gate: {word}", "", f"Commit {sha[:12]}. {counts[PASS]} passed, {counts[FAIL]} failed, "
             f"{counts[NOT_RUN]} not run.", ""]
    if word != "PASS":
        lines += ["Not ready: the verdict is PASS only when every row passed.", ""]
    lines += ["| Gate | Result | Detail |", "| --- | --- | --- |"]
    for r in rows:
        lines.append(f"| {r['gate']} | {r['status']} | {r['detail'].replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def build(sha: str, ci_yml: str, runs: list[dict[str, Any]] | None, flows: tuple, sizes: tuple, *,
          browser_report: Path | None = None, gate_metrics: Path | None = None, dependency_report: Path | None = None,
          image_report: Path | None = None, scorecard: Path | None = None) -> tuple[str, str]:
    jobs = required_jobs(ci_yml)
    # A workflow with no readable jobs gives no CI evidence; it is a part that did not run, never a pass.
    rows = ci_rows(jobs, runs) or [not_run("CI", "the workflow lists no jobs this script can read")]
    rows += [browser_row(browser_report, flows, sizes), gate_metrics_row(gate_metrics), dependency_row(dependency_report),
             image_row(image_report), scorecard_row(scorecard, sha)]
    return render(sha, rows), verdict(rows)


# -- gh --------------------------------------------------------------------------------------------------------------------

def gh_check_runs(sha: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[dict[str, Any]] | None:
    """The check runs of the commit, or None when `gh` cannot say. `gh` finds its own sign-in each call; nothing is stored here."""
    jq = ".check_runs[] | {id, name, status, conclusion}"
    try:
        done = run(["gh", "api", "--paginate", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs", "--jq", jq],
                   capture_output=True, text=True, timeout=120, cwd=ROOT)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        return [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    except ValueError:
        return None


def ci_yml_at(sha: str) -> str:
    """The workflow file as it was at the commit being gated, not as the checkout has it."""
    done = subprocess.run(["git", "show", f"{sha}:.github/workflows/ci.yml"], capture_output=True, text=True,  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                          encoding="utf-8", cwd=ROOT)
    if done.returncode != 0:
        raise SystemExit(f"the commit has no .github/workflows/ci.yml: {sha[:12]}")
    return done.stdout


def commit_time(sha: str) -> int:
    done = subprocess.run(["git", "show", "-s", "--format=%ct", sha], capture_output=True, text=True, cwd=ROOT)  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
    return int(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip().isdigit() else 0


def stale_inputs(files: dict[str, Path | None], since: int) -> list[str]:
    """Names of the given input files last written before the commit was made (they cannot describe it)."""
    out = []
    for name, path in files.items():
        try:
            if path is not None and path.stat().st_mtime < since:
                out.append(name)
        except OSError:
            pass
    return out


def resolve(commit: str) -> str:
    done = subprocess.run(["git", "rev-parse", "--verify", commit + "^{commit}"], capture_output=True, text=True, cwd=ROOT)  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
    if done.returncode != 0:
        raise SystemExit(f"not a commit: {commit}")
    return done.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("commit", help="the commit id (or HEAD) whose check runs are read")
    ap.add_argument("--out", type=Path, default=ROOT / ".local" / "release-gate" / "RELEASE_GATE.md")
    ap.add_argument("--browser-report", type=Path, help="the folder the browser pass wrote")
    ap.add_argument("--gate-metrics", type=Path, help="the container gate's gate-metrics.json")
    ap.add_argument("--dependency-report", type=Path, help="pip-audit --format json output")
    ap.add_argument("--image-report", type=Path, help="Trivy JSON report")
    ap.add_argument("--scorecard", type=Path, help="scorecard.json of the real-media gate")
    args = ap.parse_args(argv)
    sha = resolve(args.commit)
    catalog = load_script("flow_catalog_for_gate", ROOT / "tests" / "browser" / "flow_catalog.py")
    for name in stale_inputs({"browser report": args.browser_report, "gate metrics": args.gate_metrics,
                              "dependency report": args.dependency_report, "image report": args.image_report,
                              "scorecard": args.scorecard}, commit_time(sha)):
        print(f"warning: the {name} is older than the commit, so it may describe another build", file=sys.stderr)
    text, word = build(sha, ci_yml_at(sha), gh_check_runs(sha),
                       catalog.FLOWS, catalog.SIZES, browser_report=args.browser_report, gate_metrics=args.gate_metrics,
                       dependency_report=args.dependency_report, image_report=args.image_report, scorecard=args.scorecard)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"{word}: report written to {args.out}")
    return 0 if word == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
