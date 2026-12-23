"""Turn the results of the browser pass into one Markdown report.

    python scripts/flow_report.py <report folder> [--out report.md]

The folder is the one the browser tests wrote to (`pytest -m browser tests/browser/test_flows_browser.py
--flow-report <folder>`). The report lists every flow at every size with its checks and pictures. It exits 1 if any
flow failed or any flow in the catalogue has no result, so a flow cannot be dropped without the report saying so."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

CATALOG = Path(__file__).resolve().parent.parent / "tests" / "browser" / "flow_catalog.py"


def load_catalog():
    spec = importlib.util.spec_from_file_location("flow_catalog", CATALOG)
    assert spec is not None and spec.loader is not None  # noqa: S101 - a file that is in this repository
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cell(text: str) -> str:
    return str(text).replace("|", chr(92) + "|").replace(chr(10), " ")


def build(folder: Path) -> tuple[str, bool]:
    catalog = load_catalog()
    engines: dict[str, dict[tuple[str, str], dict]] = {}
    for path in sorted(folder.glob("*.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        engines.setdefault(row["engine"], {})[(row["flow"], row["size"])] = row
    if not engines:
        engines["none"] = {}
    total = len(catalog.FLOWS) * len(catalog.SIZES)
    ok_all = True
    lines = ["# Browser pass", ""]
    for engine, rows in sorted(engines.items()):
        passed = sum(1 for r in rows.values() if r["status"] == "pass")
        lines += [f"## {engine}: {passed} of {total} flow runs passed", "",
                  "| Flow | Size | Result | Seconds | Checks |", "| --- | --- | --- | --- | --- |"]
        details: list[str] = []
        for flow, title in catalog.FLOWS:
            for size in catalog.SIZES:
                row = rows.get((flow, size))
                if row is None:
                    ok_all = False
                    lines.append(f"| {flow} | {size} | missing | | no result was written |")
                    continue
                checks = row["checks"]
                good = sum(1 for c in checks if c["ok"])
                ok_all &= row["status"] == "pass"
                lines.append(f"| {flow} | {size} | {row['status']} | {row['seconds']} | {good} of {len(checks)} |")
                details += [f"### {flow}, {size}", "", title, ""]
                if row["error"]:
                    details += [f"Stopped early: `{cell(row['error'])}`", ""]
                for c in checks:
                    note = f" ({cell(c['detail'])})" if c["detail"] and not c["ok"] else ""
                    details.append(f"- {'pass' if c['ok'] else 'FAIL'}: {cell(c['name'])}{note}")
                details += [""] + [f"![{s}]({s})" for s in row["shots"]] + [""]
        lines += ["", *details]
    return "\n".join(lines) + "\n", ok_all


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--out", type=Path, default=None, help="where to write the report (default: report.md in the folder)")
    args = ap.parse_args(argv)
    text, ok = build(args.folder)
    out = args.out or args.folder / "report.md"
    out.write_text(text, encoding="utf-8")
    print(f"{'pass' if ok else 'FAIL'}: report written to {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
