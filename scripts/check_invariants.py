#!/usr/bin/env python3
"""Fail when a row of the security contract has no code pointer or no test pointer, or when a pointer is stale.

    python scripts/check_invariants.py [--root DIR]

Reads docs/qa/THREAT_MODEL.md (IDs T1, T2, ...) and docs/qa/INVARIANTS.md (IDs I1, I2, ...). Each file holds one
Markdown table with the columns `ID | Statement | Enforced by | Proved by | Notes`.

  Enforced by   `path`, `path::name` or `path::"text"`, several separated by <br>. The file must exist.
                `path::name` means a definition: in a .py file (read with `ast`) a def or class at any depth or a name
                bound by an assignment or annotation; in other files a YAML key `name:` or an assignment line.
                A word that only appears in a comment or a string does not count.
                `path::"text"` is a literal: the text must appear on a line that is not a comment line (a line that
                starts with `#`, `//`, `/*`, `*`, `<!--` or `{#`).
  Proved by     `tests/file.py::test_name`, several separated by <br>. The file must exist and define the test.
                `MISSING` is a failure: a row without a test is a gap, not a pass.

One line per problem, then exit 1. With no problem it prints one line with the counts and exits 0.
Standard library only.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

DOCUMENTS = (("docs/qa/THREAT_MODEL.md", "T"), ("docs/qa/INVARIANTS.md", "I"))
COLUMNS = ["ID", "Statement", "Enforced by", "Proved by", "Notes"]
SPAN = re.compile(r"`([^`]+)`")


def split_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def read_table(text: str) -> tuple[list[list[str]] | None, str]:
    """The data rows of the first table whose header is COLUMNS, or (None, reason)."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith("|") and split_row(line) == COLUMNS:
            rows = []
            for row in lines[i + 2:]:
                if not row.lstrip().startswith("|"):
                    break
                rows.append(split_row(row))
            return rows, ""
    return None, "no table with the columns " + " | ".join(COLUMNS)


def pointers(cell: str) -> list[str]:
    return [m.strip() for part in re.split(r"<br\s*/?>", cell) for m in SPAN.findall(part)]


def is_missing(cell: str) -> bool:
    """True when the cell says MISSING as a word. Test names that merely contain the word do not count."""
    without_pointers = re.sub(r"`[^`]*::[^`]*`", "", cell)
    return re.search(r"(?<![A-Za-z_])MISSING(?![A-Za-z_])", without_pointers) is not None


COMMENT_PREFIXES = ("#", "//", "/*", "*", "<!--", "{#")


def _bound_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        return [n for t in target.elts for n in _bound_names(t)]
    if isinstance(target, ast.Starred):
        return _bound_names(target.value)
    return []


def _python_defines(text: str, symbol: str) -> bool | None:
    """True or False from the syntax tree, or None when the file does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name == symbol:
                return True
        elif isinstance(node, ast.Assign):
            if any(symbol in _bound_names(t) for t in node.targets):
                return True
        elif isinstance(node, ast.AnnAssign) and symbol in _bound_names(node.target):
            return True
    return False


def defines(text: str, symbol: str, path: str = "") -> bool:
    """True when `symbol` is defined in `text`. For a .py file that is read from the syntax tree: a def or class at any
    depth, or a name bound by an assignment or annotation (tuple targets too); a keyword argument, a docstring line or a
    dict key does not count. Other files (and a .py file that does not parse) use line patterns: a def, a class, an
    assignment or annotation at any indent, or a YAML key. A word in a comment, a string or a call does not count."""
    if path.endswith(".py") and (found := _python_defines(text, symbol)) is not None:
        return found
    name = re.escape(symbol)
    patterns = (rf"^\s*(?:async\s+)?def {name}\b", rf"^\s*class {name}\b", rf"^\s*(?:\w+\s*,\s*)*{name}\s*(?:,\s*\w+\s*)*(?::[^=]*)?=(?!=)",
                rf"^\s*{name}\s*:(?!:)")
    return any(re.search(p, text, re.M) for p in patterns)


def has_literal(text: str, literal: str) -> bool:
    """True when `literal` appears on a line that is not a comment line."""
    return any(literal in line and not line.lstrip().startswith(COMMENT_PREFIXES) for line in text.splitlines())


def is_literal(symbol: str) -> bool:
    return len(symbol) >= 3 and symbol.startswith('"') and symbol.endswith('"')


def _file(root: Path, path: str) -> tuple[Path | None, str | None]:
    target = (root / path).resolve()
    if not target.is_relative_to(root.resolve()):
        return None, f"{path} is outside the repository"
    if not target.is_file():
        return None, f"{path} does not exist"
    return target, None


def check_code(root: Path, pointer: str) -> str | None:
    path, _, symbol = pointer.partition("::")
    target, problem = _file(root, path)
    if target is None:
        return problem
    if not symbol:
        return None
    text = target.read_text(encoding="utf-8", errors="replace")
    if is_literal(symbol):
        if not has_literal(text, symbol[1:-1]):
            return f"{pointer} does not exist (no line of {path} that is not a comment contains {symbol})"
    elif not defines(text, symbol, path):
        return f"{pointer} does not exist (no definition of `{symbol}` in {path})"
    return None


def check_test(root: Path, pointer: str) -> str | None:
    path, sep, name = pointer.partition("::")
    if not sep or not name or not path.startswith("tests/"):
        return f"{pointer} is not of the form tests/file.py::test_name"
    target, problem = _file(root, path)
    if target is None:
        return problem
    text = target.read_text(encoding="utf-8", errors="replace")
    if not re.search(rf"^\s*(async\s+)?def {re.escape(name)}\s*\(", text, re.M):
        return f"{pointer} does not exist (no test `{name}` in {path})"
    return None


def check_document(root: Path, relative: str, prefix: str) -> tuple[list[str], int]:
    problems: list[str] = []
    path = root / relative
    if not path.is_file():
        return [f"{relative} does not exist"], 0
    rows, reason = read_table(path.read_text(encoding="utf-8"))
    if rows is None:
        return [f"{relative}: {reason}"], 0
    if not rows:
        problems.append(f"{relative}: the table has no rows")
    seen: set[str] = set()
    for number, row in enumerate(rows, start=1):
        if len(row) != len(COLUMNS):
            problems.append(f"{relative}: row {number} has {len(row)} columns, expected {len(COLUMNS)}")
            continue
        rid, _, enforced, proved, _ = row
        label = rid or f"row {number}"
        if rid in seen:
            problems.append(f"{label}: duplicate ID")
        seen.add(rid)
        if rid != f"{prefix}{number}":
            problems.append(f"{label}: expected ID {prefix}{number} here (IDs run {prefix}1, {prefix}2, ... in order)")
        code, tests = pointers(enforced), pointers(proved)
        for column, cell, found in (("Enforced by", enforced, code), ("Proved by", proved, tests)):
            if is_missing(cell):
                problems.append(f"{label}: {column} is MISSING")
            elif not found:
                problems.append(f"{label}: {column} is empty")
        code = [c for c in code if c != "MISSING"]
        tests = [t for t in tests if t != "MISSING"]
        for pointer in code:
            if (message := check_code(root, pointer)):
                problems.append(f"{label}: {message}")
        for pointer in tests:
            if (message := check_test(root, pointer)):
                problems.append(f"{label}: {message}")
    return problems, len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the security contract tables against the code and the tests.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="repository root")
    root = Path(parser.parse_args(argv).root)
    problems: list[str] = []
    total = 0
    for relative, prefix in DOCUMENTS:
        found, count = check_document(root, relative, prefix)
        problems += found
        total += count
    for line in problems:
        print(line)
    if problems:
        print(f"{len(problems)} problem(s) in {total} row(s)")
        return 1
    print(f"ok: {total} rows in {len(DOCUMENTS)} documents, every pointer resolves")
    return 0


if __name__ == "__main__":
    sys.exit(main())
