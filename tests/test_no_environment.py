"""Issue 87: no setting comes from the environment. Everything a person can change is in the app (Settings)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
# What the image fixes for itself and what tests and the dev server need. Nothing a person sets by hand.
ALLOWED = {"PLEXIAC_DATA_DIR", "PLEXIAC_MEDIA_ROOT", "PLEXIAC_HOST", "PLEXIAC_PORT", "PLEXIAC_VERSION"}
READERS = {"environ", "getenv", "getenvb", "environb"}


def _scopes(tree: ast.AST):
    yield tree
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node


def _reads(path: Path) -> list[tuple[int, str]]:
    """(line, text) for every read of the environment, with the upper-case names found in the same function."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    readers = set(READERS) | {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "os"
                              for a in n.names if a.name in READERS}
    for scope in _scopes(tree):
        if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            nodes = list(ast.walk(scope))
        else:           # a module or a class body: its own statements, not the functions and classes inside
            nodes = [n for s in scope.body
                     if not isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) for n in ast.walk(s)]
        uses = [n for n in nodes if (isinstance(n, ast.Attribute) and n.attr in READERS)
                or (isinstance(n, ast.Name) and n.id in readers)]
        if not uses:
            continue
        names = {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                 and re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", n.value)}
        found.append((uses[0].lineno, ",".join(sorted(names)) or "(a name that is not written out)"))
    return found


def test_the_app_reads_only_the_environment_names_the_image_and_the_tests_need() -> None:
    bad: list[str] = []
    seen: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        for line, names in _reads(path):
            for name in names.split(","):
                seen.add(name)
                if name not in ALLOWED:
                    bad.append(f"{path.relative_to(SRC)}:{line}: {name}")
    assert bad == [], bad
    assert seen, "the scan found no environment read at all, so it is not looking"


def test_no_removed_variable_is_named_anywhere_in_the_app() -> None:
    text = "\n".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py")) \
        + "\n".join(p.read_text(encoding="utf-8") for p in (SRC / "plexiac" / "web").rglob("*.html"))
    for name in sorted(set(re.findall(r"PLEXIAC_[A-Z_]+", text)) - ALLOWED):
        raise AssertionError(f"{name} is mentioned in src/")


def test_the_scan_catches_a_new_read(tmp_path: Path) -> None:
    sneaky = tmp_path / "x.py"
    sneaky.write_text('import os\n\ndef f():\n    return os.environ.get("PLEXIAC_SECRET")\n', encoding="utf-8")
    assert _reads(sneaky) == [(4, "PLEXIAC_SECRET")]
    quiet = tmp_path / "y.py"
    quiet.write_text('def f():\n    return 1\n', encoding="utf-8")
    assert _reads(quiet) == []


def test_the_scan_catches_a_class_attribute_and_an_aliased_import(tmp_path: Path) -> None:
    held = tmp_path / "a.py"
    held.write_text("import os\n\nclass C:\n    X = os.environ.get('PLEXIAC_FOO')\n", encoding="utf-8")
    assert _reads(held) == [(4, "PLEXIAC_FOO")]
    aliased = tmp_path / "b.py"
    aliased.write_text("from os import environ as e\n\ndef f():\n    return e.get('PLEXIAC_BAR')\n", encoding="utf-8")
    assert any("PLEXIAC_BAR" in names for _, names in _reads(aliased))
