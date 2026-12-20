"""scripts/check_invariants.py: every kind of failure on small files, and the real documents pass."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_invariants.py"
spec = importlib.util.spec_from_file_location("check_invariants_under_test", SCRIPT)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

HEADER = "| ID | Statement | Enforced by | Proved by | Notes |\n|---|---|---|---|---|\n"
GOOD_T = "| T1 | s | `src/a.py::thing` | `tests/test_a.py::test_thing` | |\n"
GOOD_I = "| I1 | s | `src/a.py::Thing`<br>`conf.yaml::limit` | `tests/test_a.py::test_thing`<br>`tests/test_a.py::test_async` | |\n"


def make_repo(root: Path, threat: str = GOOD_T, invariants: str = GOOD_I) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "docs" / "qa").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.py").write_text("LIMIT = 1\n\ndef thing():\n    pass\n\nclass Thing:\n    pass\n", encoding="utf-8")
    (root / "conf.yaml").write_text("limit: 5\n", encoding="utf-8")
    (root / "tests" / "test_a.py").write_text("def test_thing():\n    pass\n\nasync def test_async():\n    pass\n"
                                              "\ndef test_missing_values_are_refused():\n    pass\n", encoding="utf-8")
    (root / "docs" / "qa" / "THREAT_MODEL.md").write_text("Intro.\n\n" + HEADER + threat, encoding="utf-8")
    (root / "docs" / "qa" / "INVARIANTS.md").write_text("Intro.\n\n" + HEADER + invariants, encoding="utf-8")
    return root


def run(root: Path, capsys) -> tuple[int, list[str]]:
    code = checker.main(["--root", str(root)])
    return code, capsys.readouterr().out.splitlines()


def test_a_good_pair_of_documents_passes_with_a_one_line_count(tmp_path, capsys) -> None:
    code, lines = run(make_repo(tmp_path), capsys)
    assert code == 0 and len(lines) == 1 and "2 rows" in lines[0]


@pytest.mark.parametrize(("row", "expected"), [
    ("| T1 | s | | `tests/test_a.py::test_thing` | |", "T1: Enforced by is empty"),
    ("| T1 | s | `src/a.py::thing` | | |", "T1: Proved by is empty"),
    ("| T1 | s | `src/a.py::thing` | MISSING | |", "T1: Proved by is MISSING"),
    ("| T1 | s | `src/a.py::thing` | `MISSING` | |", "T1: Proved by is MISSING"),
    ("| T1 | s | MISSING | `tests/test_a.py::test_thing` | |", "T1: Enforced by is MISSING"),
    ("| T1 | s | `src/nope.py::thing` | `tests/test_a.py::test_thing` | |", "T1: src/nope.py does not exist"),
    ("| T1 | s | `src/a.py::gone` | `tests/test_a.py::test_thing` | |", "T1: src/a.py::gone does not exist"),
    ("| T1 | s | `src/a.py::thing` | `tests/test_nope.py::test_thing` | |", "T1: tests/test_nope.py does not exist"),
    ("| T1 | s | `src/a.py::thing` | `tests/test_a.py::test_gone` | |", "T1: tests/test_a.py::test_gone does not exist"),
    ("| T1 | s | `src/a.py::thing` | `tests/test_a.py` | |", "T1: tests/test_a.py is not of the form"),
    ("| T1 | s | `src/a.py::thing` | `src/a.py::thing` | |", "T1: src/a.py::thing is not of the form"),
    ("| T1 | s | `../outside.py` | `tests/test_a.py::test_thing` | |", "T1: ../outside.py is outside the repository"),
    ("| T1 | s | `src/a.py::thing`<br>`src/a.py::gone` | `tests/test_a.py::test_thing` | |", "T1: src/a.py::gone does not exist"),
    ("| T1 | s | `src/a.py::thing` | `tests/test_a.py::test_thing` |", "row 1 has 4 columns"),
])
def test_each_kind_of_failure_is_one_named_line_and_exit_one(tmp_path, capsys, row, expected) -> None:
    code, lines = run(make_repo(tmp_path, threat=row + "\n"), capsys)
    assert code == 1
    assert any(expected in line for line in lines), lines
    assert all(line.startswith(("T1", "docs/qa", "row")) or "problem" in line for line in lines), lines


def test_a_test_name_that_contains_the_word_missing_is_not_a_missing_test(tmp_path, capsys) -> None:
    row = "| T1 | s | `src/a.py::thing` | `tests/test_a.py::test_missing_values_are_refused` | |\n"
    assert run(make_repo(tmp_path, threat=row), capsys)[0] == 0


GOOD_I_ONLY_TESTS = GOOD_I.replace("`src/a.py::Thing`<br>`conf.yaml::limit`", "`tests/test_a.py::test_thing`")


def _row(code: str) -> str:
    return f"| T1 | s | {code} | `tests/test_a.py::test_thing` | |\n"


def test_symbols_are_found_as_definitions_or_quoted_literals(tmp_path, capsys) -> None:
    make_repo(tmp_path, threat=_row('`src/a.py::LIMIT`<br>`src/a.py::Thing`<br>`conf.yaml::limit`<br>`plain.txt::"507"`'))
    (tmp_path / "plain.txt").write_text("a literal 507 here\n", encoding="utf-8")
    assert run(tmp_path, capsys)[0] == 0


def test_a_name_that_appears_only_in_a_comment_or_a_call_is_not_a_definition(tmp_path, capsys) -> None:
    make_repo(tmp_path, threat=_row("`src/a.py::gone`<br>`src/a.py::called`<br>`conf.yaml::note`"))
    (tmp_path / "src" / "a.py").write_text("# def gone(): removed\n# gone = 1\ndef thing():\n    called()\n", encoding="utf-8")
    (tmp_path / "conf.yaml").write_text("# note: this key is gone\nother: 1\n", encoding="utf-8")
    code, lines = run(tmp_path, capsys)
    assert code == 1
    assert sum(line.startswith("T1") and "no definition of" in line for line in lines) == 3, lines


@pytest.mark.parametrize("source", [
    "def thing():\n    call(\n        saved_dir=cfg,\n    )\n",
    'def thing():\n    """Notes.\n\n    saved_dir: the folder\n    saved_dir = 1\n    """\n',
    "def thing():\n    return {\n        'saved_dir': 1,\n        saved_dir: 2,\n    }\n",
], ids=["keyword-argument", "docstring-line", "dict-key"])
def test_a_python_line_that_only_looks_like_a_definition_is_not_one(tmp_path, capsys, source) -> None:
    make_repo(tmp_path, threat=_row("`src/a.py::saved_dir`"))
    (tmp_path / "src" / "a.py").write_text(source, encoding="utf-8")
    code, lines = run(tmp_path, capsys)
    assert code == 1 and any("no definition of `saved_dir`" in line for line in lines), lines


def test_python_definitions_are_found_at_any_depth_and_in_tuple_targets(tmp_path, capsys) -> None:
    make_repo(tmp_path, threat=_row("`src/a.py::inner`<br>`src/a.py::first`<br>`src/a.py::second`<br>`src/a.py::field`"
                                    "<br>`src/a.py::local`"))
    (tmp_path / "src" / "a.py").write_text(
        "def outer():\n    def inner():\n        pass\n    local: int = 1\n\n"
        "first, (second, *_rest) = 1, (2, 3)\n\nclass K:\n    field: int\n\nclass Thing:\n    pass\n\n"
        "def thing():\n    pass\n", encoding="utf-8")
    assert run(tmp_path, capsys)[0] == 0


def test_an_unquoted_literal_is_not_a_definition(tmp_path, capsys) -> None:
    make_repo(tmp_path, threat=_row("`plain.txt::507`"))
    (tmp_path / "plain.txt").write_text("a literal 507 here\n", encoding="utf-8")
    code, lines = run(tmp_path, capsys)
    assert code == 1 and any("no definition of `507`" in line for line in lines)


def test_a_quoted_literal_passes_on_a_code_line_and_fails_on_a_comment_line(tmp_path, capsys) -> None:
    make_repo(tmp_path, threat=_row('`src/a.py::"/healthz"`'), invariants=GOOD_I_ONLY_TESTS)
    (tmp_path / "src" / "a.py").write_text('@router.get("/healthz")\ndef thing():\n    pass\n', encoding="utf-8")
    assert run(tmp_path, capsys)[0] == 0
    (tmp_path / "src" / "a.py").write_text('# the route is /healthz\n  // /healthz\n<!-- /healthz -->\ndef thing():\n    pass\n',
                                           encoding="utf-8")
    code, lines = run(tmp_path, capsys)
    assert code == 1 and any("T1: src/a.py::\"/healthz\" does not exist" in line for line in lines), lines


def test_ids_must_be_unique_and_in_order(tmp_path, capsys) -> None:
    ok = "`src/a.py::thing` | `tests/test_a.py::test_thing` | |"
    rows = f"| T1 | s | {ok}\n| T1 | s | {ok}\n| T4 | s | {ok}\n"
    code, lines = run(make_repo(tmp_path, threat=rows), capsys)
    assert code == 1
    assert "T1: duplicate ID" in lines
    assert any(line.startswith("T1: expected ID T2") for line in lines)
    assert any(line.startswith("T4: expected ID T3") for line in lines)


def test_a_document_prefix_is_enforced(tmp_path, capsys) -> None:
    code, lines = run(make_repo(tmp_path, invariants=GOOD_I.replace("| I1 |", "| T1 |")), capsys)
    assert code == 1 and any("T1: expected ID I1" in line for line in lines)


def test_a_missing_document_and_a_missing_table_are_reported(tmp_path, capsys) -> None:
    root = make_repo(tmp_path)
    (root / "docs" / "qa" / "INVARIANTS.md").unlink()
    (root / "docs" / "qa" / "THREAT_MODEL.md").write_text("no table here\n", encoding="utf-8")
    code, lines = run(root, capsys)
    assert code == 1
    assert "docs/qa/INVARIANTS.md does not exist" in lines
    assert any(line.startswith("docs/qa/THREAT_MODEL.md: no table with the columns") for line in lines)


def test_an_empty_table_fails(tmp_path, capsys) -> None:
    code, lines = run(make_repo(tmp_path, threat=""), capsys)
    assert code == 1 and any("the table has no rows" in line for line in lines)


def test_the_script_runs_as_a_program_and_sets_the_exit_code(tmp_path) -> None:
    make_repo(tmp_path, threat="| T1 | s | `src/a.py::gone` | `tests/test_a.py::test_thing` | |\n")
    bad = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path)], capture_output=True, text=True)
    assert bad.returncode == 1 and "T1: src/a.py::gone does not exist" in bad.stdout
    good = subprocess.run([sys.executable, str(SCRIPT), "--root", str(ROOT)], capture_output=True, text=True)
    assert good.returncode == 0, good.stdout
    assert good.stdout.startswith("ok: ")


def test_the_real_documents_pass_and_no_row_is_missing_a_pointer(capsys) -> None:
    code, lines = run(ROOT, capsys)
    assert code == 0, lines
    for relative, _prefix in checker.DOCUMENTS:
        rows, _ = checker.read_table((ROOT / relative).read_text(encoding="utf-8"))
        assert rows and len(rows) >= 15, relative
        for row in rows:
            assert checker.pointers(row[2]) and checker.pointers(row[3]), row[0]
