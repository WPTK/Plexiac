"""AST scan for calls that can change the file system. Used by test_contract_files.py.

`scan` returns one entry per call, as a sorted list: (file, enclosing function, kind, the call's own source as
`ast.unparse` writes it). A call that appears twice with the same text appears twice, so callers compare counts, and a
second or changed call inside an already listed function is a new entry. The scan matches call forms by name, so it
sees `os.remove(p)`, `from os import remove`, `import shutil as sh`, `Path.replace(t)`, `os.open` with write flags and
`open(p, mode)` or `x.open(mode)` with a mode it cannot read (treated as a write; a receiver that is a name bound by an
import to a module or class, such as `Image.open(path)`, is not flagged). It does not see a call made through
`getattr`, a stored reference (`f = os.remove; f(p)`), `subprocess` or a library that writes for the caller. It is a
tripwire for a reviewer, not a proof about the target of a call.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

WRITE_ATTRS = {"write_text", "write_bytes", "unlink", "rename", "rmdir", "mkdir", "touch", "symlink_to", "hardlink_to",
               "truncate", "chmod"}
SHUTIL = {"copy", "copy2", "copyfile", "copyfileobj", "copytree", "move", "rmtree"}
OS_CALLS = {"remove", "unlink", "rename", "replace", "rmdir", "removedirs", "makedirs", "mkdir", "truncate", "chmod",
            "symlink", "link", "utime"}
TEMPFILE = {"mkdtemp", "mkstemp", "NamedTemporaryFile", "TemporaryFile", "TemporaryDirectory", "SpooledTemporaryFile"}
MODULES = {"os", "shutil", "tempfile", "io"}
MODE_CHARS = set("rwxabt+")
WRITE_FLAG_BITS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
READ_ONLY_FLAGS = {"O_RDONLY", "O_CLOEXEC", "O_BINARY", "O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK", "O_NOCTTY", "O_NOINHERIT"}


def _mode_of(node: ast.Call, positional: int) -> ast.expr | None:
    for k in node.keywords:
        if k.arg == "mode":
            return k.value
    return node.args[positional] if len(node.args) > positional else None


def _is_write_mode(node: ast.Call) -> bool:
    values = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    values += [k.value.value for k in node.keywords
               if k.arg == "mode" and isinstance(k.value, ast.Constant) and isinstance(k.value.value, str)]
    return any(v and set(v) <= MODE_CHARS and set(v) & set("wax+") for v in values)


def _unreadable_mode(node: ast.Call, positional: int) -> bool:
    """A mode that is not a string literal cannot be reviewed, so it counts as a write."""
    mode = _mode_of(node, positional)
    return mode is not None and not (isinstance(mode, ast.Constant) and isinstance(mode.value, str))


def _open_flags_write(node: ast.Call) -> bool:
    flags = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "flags"), None)
    if flags is None:
        return False
    if isinstance(flags, ast.Constant) and isinstance(flags.value, int):
        return bool(flags.value & WRITE_FLAG_BITS)
    names = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(flags) if isinstance(n, ast.Attribute | ast.Name)}
    names -= {"os"}
    return not names <= READ_ONLY_FLAGS      # any flag that is not plainly read-only, or an expression we cannot read


def _module_kind(module: str, attr: str, node: ast.Call) -> str | None:
    if module == "os":
        if attr in OS_CALLS:
            return f"os.{attr}"
        if attr == "open" and _open_flags_write(node):
            return "os.open"
    elif module == "shutil" and attr in SHUTIL:
        return f"shutil.{attr}"
    elif module == "tempfile" and attr in TEMPFILE:
        return f"tempfile.{attr}"
    elif module == "io" and attr == "open" and (_is_write_mode(node) or _unreadable_mode(node, 1)):
        return "open-write"
    return None


def _path_replace(node: ast.Call) -> bool:
    """`Path.replace(target)` takes one argument; `str.replace(a, b)` takes two."""
    return (len(node.args) == 1 and not node.keywords) or (not node.args and [k.arg for k in node.keywords] == ["target"])


def _import_bound(receiver: ast.expr, bound: set[str]) -> bool:
    """True for a bare name that an import bound to a module or class (`Image.open(path)`), not a path-like value."""
    return isinstance(receiver, ast.Name) and receiver.id in bound


def _bound_names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            out |= {a.asname or a.name for a in n.names}
    return out


def _imports(tree: ast.AST) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    modules: dict[str, str] = {}
    names: dict[str, tuple[str, str]] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name in MODULES:
                    modules[a.asname or a.name] = a.name
        elif isinstance(n, ast.ImportFrom) and n.module in MODULES and not n.level:
            for a in n.names:
                names[a.asname or a.name] = (n.module, a.name)
    return modules, names


def _kind(node: ast.Call, modules: dict[str, str], names: dict[str, tuple[str, str]], bound: set[str]) -> str | None:
    f = node.func
    if isinstance(f, ast.Name):
        if f.id in names:
            return _module_kind(*names[f.id], node)
        if f.id == "open" and (_is_write_mode(node) or _unreadable_mode(node, 1)):
            return "open-write"
        if f.id in TEMPFILE:
            return f"tempfile.{f.id}"
    if isinstance(f, ast.Attribute):
        module = modules.get(f.value.id) if isinstance(f.value, ast.Name) else None
        if module:
            return _module_kind(module, f.attr, node)
        if f.attr == "open" and (_is_write_mode(node) or (not _import_bound(f.value, bound) and _unreadable_mode(node, 0))):
            return "open-write"
        if f.attr == "replace" and _path_replace(node):
            return ".replace"
        if f.attr in WRITE_ATTRS:
            return f".{f.attr}"
    return None


def scan_source(source: str, rel: str = "m.py") -> list[tuple[str, str, str, str]]:
    tree = ast.parse(source)
    modules, names = _imports(tree)
    bound = _bound_names(tree)
    found: list[tuple[str, str, str, str]] = []

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = scope
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                name = child.name if scope == "<module>" else f"{scope}.{child.name}"
            if isinstance(child, ast.Call) and (kind := _kind(child, modules, names, bound)):
                found.append((rel, name, kind, ast.unparse(child)))
            visit(child, name)
    visit(tree, "<module>")
    return sorted(found)


def scan(package: Path) -> list[tuple[str, str, str, str]]:
    """(file relative to the package, enclosing function, kind, call source) for every call that can change the file system,
    sorted, one entry per call (a repeated call is repeated)."""
    found: list[tuple[str, str, str, str]] = []
    for path in sorted(package.rglob("*.py")):
        found += scan_source(path.read_text(encoding="utf-8"), path.relative_to(package).as_posix())
    return sorted(found)
