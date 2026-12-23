#!/usr/bin/env python3
"""Check the interface text against the copy rules in docs/design/copy-rules.md.

    python scripts/check_copy.py [PATH ...]

Reads the text a person sees and prints one line per finding as `file:line: rule: the text` (a bracketed detail may
follow). Exits 1 when there is any finding. With no PATH it reads the interface folders of this repository: the
Jinja templates, the scripts in static/js (not vendor/) and the page and API modules under src/plexiac/web.

A PATH is a file or a folder; the kind is read from the suffix (.html, .js, .py).

Two functions are meant for import (the tests use them):

    extract_entries(paths, root) -> list of (file, line, kind, text)
    check_entries(entries)       -> list of Finding

`kind` is "action" (a button or link), "label" (a label, heading or attribute name), "sentence", or "reader"
(words only a screen reader gets: aria-label, alt text, visually hidden text).
Standard library only. No network.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
WEB = Path("src/plexiac/web")
DEFAULT_PATHS = (WEB / "templates", WEB / "static" / "js", WEB)

# Templates of the closed Status section. Rule 9 terms are allowed in these, and only these.
CLOSED_SECTION = ("_status_details.html",)

# Exact strings approved although a rule would flag them. Exact match only, after whitespace is collapsed.
ALLOWLIST: dict[str, str] = {
    "Video with sound": 'the file choice in Options; "video" is the plain word for that file type',
    "Press and hold the picture to share or copy it.": "approved wording for the plain-address case",
    "Cache cleared.": 'the answer to "Clear cache" in the closed Details section of Status, which has a Cache row',
}

# Messages of the JSON API that only a hand-written API call can reach: the interface sends none of these requests
# (no upload, no presets, no saved-file lookups by hand, no paging of the coverage report) or never sends these
# values. They keep their meaning for developers, so they are matched exactly and the plain-word rules do not
# apply. A message the interface can show does not belong here: reword it instead.
DEVELOPER_API_MESSAGES: dict[str, str] = {
    "limit must be between 1 and 1000 and offset 0 or more.": "paging of the coverage report; no screen pages it",
    "A preset needs a name.": "the presets routes have no screen",
    "query must be text and filters an object.": "the presets routes have no screen",
    "A preset with that name already exists.": "the presets routes have no screen",
    "There is no such preset.": "the presets routes have no screen",
    "The uploaded picture is too large to process.": "multipart upload; the interface sends JSON only",
    "The uploaded file is not a readable image.": "multipart upload; the interface sends JSON only",
    "The value for 'kind' is not valid: use meme, strip or clip.": "multipart upload; the interface sends JSON only",
    "The value for 'from' is not valid: use meme, strip or clip.": "the interface always sends a valid value",
    "Send multipart form data or JSON.": "a wrong content type; the interface sends JSON",
}

# Words only a screen reader gets may run to this many words; a visible button or link is held to 3.
READER_MAX_WORDS = 6
HIDDEN_CLASSES = frozenset({"vh", "sr-only", "visually-hidden"})

# Words that keep their capitals inside a label or an action. A plural "s" is accepted ("GIFs").
PROPER = frozenset(
    ["Plexiac", "Plex", "GIF", "MP4", "Saved", "Settings", "Status", "Options", "Filter", "Random", "Meme", "Strip", "Share", "Copy", "Save", "Edit", "Remove", "Clear", "Tailscale", "HTTPS", "FFmpeg", "Gentle", "Normal", "Fast"]
)

# Rule 7. Whole words, any case.
BANNED_WORDS = (
    "please", "simply", "just", "easily", "quickly", "now", "successfully", "oops", "sorry", "invalid",
    "we", "our", "your", "click", "utilise", "etc",
)
BANNED_PHRASES = ("in order to",)

# Rule 8. Shapes a regular expression can find honestly.
ING_OK = frozenset(
    ["during", "evening", "morning", "nothing", "something", "anything", "everything", "string", "thing", "spring", "ceiling", "building", "meeting", "listing", "setting", "heading", "warning"]
)
SHAPES = (
    ("not just", re.compile(r"\bnot just\b", re.I)),
    ("serves as", re.compile(r"\bserves as\b", re.I)),
    ("features", re.compile(r"\bfeatures\b", re.I)),
    ("offers", re.compile(r"\boffers\b", re.I)),
    ("dash used as a pause", re.compile(r"\s[-–—]\s|—")),
)
ING_CLAUSE = re.compile(r",\s+([a-z]{3,}ing)\b")

# Rule 9. Main-path terms (stems, so "indexing" counts as "index"); allowed only in CLOSED_SECTION files.
MAIN_PATH = (
    ("WebP", r"webp"), ("preset", r"presets?"), ("bitrate", r"bitrates?"), ("codec", r"codecs?"),
    ("facet", r"facets?"), ("index", r"index(?:es|ed|ing|er)?"), ("crawl", r"crawl(?:s|ed|ing|er)?"),
    ("cue", r"cues?"), ("lane", r"lanes?"), ("cache", r"cach(?:e|es|ed|ing)"), ("offset", r"offsets?"),
)
MAIN_PATH_RE = [(name, re.compile(rf"\b{pat}\b", re.I)) for name, pat in MAIN_PATH]

# Rule 10. The "never" column of the two tables. "subtitle(s)" is left out because "reading subtitles" is the
# approved name, "library" because Plex libraries are a real thing in Settings, "more" and "settings" because
# "Show more" and the Settings page are approved.
NEVER_WORDS = {
    "cue": "line", "quote": "line", "dialogue": "line or script",
    "still": "frame or meme", "image": "frame or meme", "shot": "frame", "picture": "frame or meme",
    "thumbnail": "frame",
    "text": "caption", "overlay": "caption",
    "comic": "strip", "panel": "strip", "sequence": "strip",
    "clip": "GIF", "video": "GIF or title", "animation": "GIF",
    "transcript": "script",
    "history": "Saved", "gallery": "Saved", "kept": "Saved",
    "facet": "Filter", "refine": "Filter", "narrow": "Filter",
    "advanced": "Options", "preset": "Options",
    "item": "title", "media": "title",
    "indexing": "reading subtitles", "crawling": "reading subtitles", "scanning": "reading subtitles",
    "processing": "reading subtitles",
    "indexed": "searchable", "ready": "searchable", "available": "searchable",
    "download": "Save", "export": "Save or Make GIF", "keep": "Save",
    "send": "Share", "post": "Share",
    "delete": "Remove", "discard": "Remove",
    "render": "Make GIF", "generate": "Make GIF", "create": "Make GIF",
    "stop": "Cancel", "abort": "Cancel",
}
# Verbs of the action table match as written or in the past ("Deleted"); the other words also match as a plural.
NEVER_VERBS = frozenset(["download", "export", "keep", "send", "post", "delete", "discard", "render", "generate", "create", "stop", "abort"])
NEVER_RE = re.compile(
    r"\b(" + "|".join(sorted((w for w in NEVER_WORDS if w not in NEVER_VERBS), key=len, reverse=True))
    + r")(?:s|es)?\b|\b(" + "|".join(sorted(NEVER_VERBS, key=len, reverse=True)) + r")(?:d|ed)?\b", re.I)
NEVER_PHRASES = (("Copy image", re.compile(r"\bcopy image\b", re.I)),
                 ("Copy to clipboard", re.compile(r"\bcopy to clipboard\b", re.I)))
STILL_ADVERB = re.compile(r"\bstill\s+(?:\w+ing|is|are|be|being|was)\b", re.I)

# Number words one to twelve where a numeral belongs.
NUMBER_WORDS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"]
NUMBER_PLURAL = re.compile(rf"\b({'|'.join(NUMBER_WORDS[1:])})\s+([a-z]+s)\b", re.I)
NUMBER_ONE = re.compile(
    r"\bone\s+(frame|line|caption|meme|strip|gif|script|title|result|second|minute|hour|day|file|scene)\b", re.I)
NOT_NOUNS = frozenset(["is", "as", "has", "was", "this", "its", "does", "less", "plus", "across", "always", "us", "thus", "yes"])
FIXED_PHRASES = (
    "one at a time", "one by one", "one or more", "no one", "at least one", "one more", "one of",
    "two at a time", "all in one",
)

ACTION_TAGS = frozenset({"button", "summary", "a"})
LABEL_TAGS = frozenset({"label", "legend", "h1", "h2", "h3", "h4", "h5", "h6", "th", "dt"})
RUNNING_TAGS = frozenset({"p", "li", "dd", "figcaption", "td"})
LINK_RUNNING = frozenset({"p", "dd", "td", "figcaption"})  # a link here is part of a sentence
INLINE_TAGS = frozenset({"span", "strong", "em", "b", "i", "small", "code", "kbd", "abbr", "mark", "sup", "sub",
                         "time", "u"})
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
                       "track", "wbr"})
SKIP_TAGS = frozenset({"script", "style", "svg"})
TEXT_ATTRS = ("aria-label", "placeholder", "title", "alt")
READER_ATTRS = frozenset({"aria-label", "alt"})

PLACE = "{}"
SENT = "\x1f"
ICON_CALL = re.compile(r"\{\{-?\s*icon\(")
JINJA = re.compile(r"\{#.*?#\}|\{\{.*?\}\}|\{%.*?%\}", re.S)

Entry = tuple[str, int, str, str]


class Finding(NamedTuple):
    file: str
    line: int
    rule: str
    text: str
    detail: str = ""

    def render(self) -> str:
        tail = f" [{self.detail}]" if self.detail else ""
        return f"{self.file}:{self.line}: {self.rule}: {self.text}{tail}"


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace(SENT, " ")).strip()


# --- extraction: templates -------------------------------------------------------------------------------------


def blank_jinja(src: str) -> str:
    """Replace Jinja: an expression becomes a placeholder, a comment or statement a separator. Newlines survive.

    Inside a tag a separator is a space (so `<button{% if x %} disabled{% endif %}>` still parses); in text it is
    a break, so text on either side of `{% if %}` stays two nodes.
    """
    out: list[str] = []
    i, n = 0, len(src)
    in_tag, quote = False, ""
    while i < n:
        m = JINJA.match(src, i)
        if m:
            tok = m.group(0)
            # an icon call draws no words; an expression is a placeholder; a statement or comment is a break
            rep = "" if ICON_CALL.match(tok) else PLACE if tok.startswith("{{") else " " if in_tag else SENT
            out.append(rep + "\n" * tok.count("\n"))
            i = m.end()
            continue
        c = src[i]
        if not in_tag:
            if src.startswith("<!--", i):
                j = src.find("-->", i)
                j = n if j < 0 else j + 3
                out.append(src[i:j])
                i = j
                continue
            if c == "<" and i + 1 < n and (src[i + 1].isalpha() or src[i + 1] == "/"):
                in_tag, quote = True, ""
        elif quote:
            if c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == ">":
            in_tag = False
        out.append(c)
        i += 1
    return "".join(out)


def kind_for(stack: list[str]) -> str:
    """The kind of text sitting in the innermost element of `stack`."""
    for d in range(len(stack) - 1, -1, -1):
        tag = stack[d]
        if tag == "span" and d > 0 and stack[d - 1] == "label":
            return "label"
        if tag in INLINE_TAGS:
            continue
        if tag == "a":
            parent = next((t for t in reversed(stack[:d]) if t not in INLINE_TAGS), "")
            return "sentence" if parent in LINK_RUNNING else "action"
        if tag in ACTION_TAGS:
            return "action"
        if tag in LABEL_TAGS:
            return "label"
        return "sentence"
    return "sentence"


class _Template(HTMLParser):
    def __init__(self, file: str) -> None:
        super().__init__(convert_charrefs=True)
        self.file = file
        self.stack: list[str] = []
        self.hidden: list[bool] = []  # parallel to stack: the element is visually hidden
        self.entries: list[Entry] = []

    def _skipping(self) -> bool:
        return any(t in SKIP_TAGS for t in self.stack)

    def _attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skipping() and tag not in SKIP_TAGS:
            return
        d = {k: v for k, v in attrs if v is not None}
        names: list[str] = list(TEXT_ATTRS)
        if tag == "button" or (tag == "input" and d.get("type") in ("submit", "button", "reset")):
            names.append("value")
        kind = "action" if tag in ACTION_TAGS else "label"
        for name in names:
            if name in d:
                text = clean(d[name])
                if re.search(r"[A-Za-z]", text.replace(PLACE, "")):
                    # aria-label and alt are read by a screen reader only
                    self.entries.append((self.file, self.getpos()[0], "reader" if name in READER_ATTRS else kind, text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attrs(tag, attrs)
        if tag not in VOID_TAGS:
            self.stack.append(tag)
            self.hidden.append(bool(HIDDEN_CLASSES & set((dict(attrs).get("class") or "").split())))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attrs(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.stack:
            while True:
                self.hidden.pop()
                if self.stack.pop() == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._skipping():
            return
        line = self.getpos()[0]
        kind = "reader" if any(self.hidden) else kind_for(self.stack)
        for part in data.split(SENT):
            lead = len(part) - len(part.lstrip())
            text = clean(part)
            if re.search(r"[A-Za-z]", text.replace(PLACE, "")):
                self.entries.append((self.file, line + part[:lead].count("\n"), kind, text))
            line += part.count("\n")


def extract_template(src: str, file: str) -> list[Entry]:
    parser = _Template(file)
    parser.feed(blank_jinja(src))
    parser.close()
    return parser.entries


# --- extraction: scripts ---------------------------------------------------------------------------------------


def _unescape(raw: str) -> str:
    raw = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), raw)
    raw = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), raw)
    return re.sub(r"\\(.)", lambda m: " " if m.group(1) in "nt" else m.group(1), raw, flags=re.S)


REGEX_PREV = set("(=:,[!&|?{};")


def strip_js_comments(src: str) -> str:
    """Blank `//` and `/* */` comments, keeping newlines, strings and regular-expression literals intact."""
    out: list[str] = []
    i, n = 0, len(src)
    last = ""  # last significant character
    while i < n:
        c = src[i]
        if c in "'\"`":
            j = _skip_string(src, i)
            out.append(src[i:j])
            i, last = j, c
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        elif c == "/" and (last == "" or last in REGEX_PREV):
            j, in_class = i + 1, False
            while j < n and src[j] != "\n":
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                elif src[j] == "/" and not in_class:
                    break
                j += 1
            out.append(src[i:j + 1])
            i, last = j + 1, "/"
        else:
            out.append(c)
            if not c.isspace():
                last = c
            i += 1
    return "".join(out)


def _skip_string(src: str, i: int) -> int:
    q, j, n = src[i], i + 1, len(src)
    while j < n:
        c = src[j]
        if c == "\\":
            j += 2
        elif c == q:
            return j + 1
        elif q == "`" and src.startswith("${", j):
            j = _skip_braces(src, j + 1)
        elif c == "\n" and q != "`":
            return j
        else:
            j += 1
    return n


def _skip_braces(src: str, i: int) -> int:
    """`src[i]` is "{"; return the index after its match."""
    depth, n = 0, len(src)
    while i < n:
        c = src[i]
        if c in "'\"`":
            i = _skip_string(src, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _read_string(src: str, i: int) -> tuple[str, int]:
    q, j, n = src[i], i + 1, len(src)
    buf: list[str] = []
    while j < n:
        c = src[j]
        if c == "\\" and j + 1 < n:
            buf.append(src[j:j + 2])
            j += 2
        elif c == q:
            j += 1
            break
        elif q == "`" and src.startswith("${", j):
            buf.append(PLACE)
            j = _skip_braces(src, j + 1)
        elif c == "\n" and q != "`":
            break
        else:
            buf.append(c)
            j += 1
    return _unescape("".join(buf)), j


def read_expression(src: str, i: int) -> list[tuple[int, str]]:
    """The display strings of the expression starting at `i`, as (offset, text).

    Pieces joined by `+` become one string with a placeholder where code sits. A ternary or `||` gives one string
    per branch; a condition (the part before `?`, or a comparison) is dropped.
    """
    n = len(src)
    segs: list[tuple[list[tuple[str, str, int]], str]] = []
    cur: list[tuple[str, str, int]] = []
    run = ""
    depth = 0
    pos = i

    def flush_run() -> None:
        nonlocal run
        if run.strip():
            cur.append(("code", run.strip(), pos))
        run = ""

    def cut(sep: str) -> None:
        nonlocal cur
        flush_run()
        segs.append((cur, sep))
        cur = []

    while pos < n:
        c = src[pos]
        if c in "'\"`":
            flush_run()
            val, end = _read_string(src, pos)
            cur.append(("lit", val, pos))
            pos = end
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == ";" or (c == "," and depth == 0):
            break
        elif c == "," :
            cut(",")
            pos += 1
            continue
        elif c == "\n" and depth == 0:
            before = (("".join(p[1] for p in cur) + run).rstrip()[-1:])
            after = src[pos:].lstrip()[:1]
            if before not in ("?", ":", "+", "=", "(", "|", "&", ",") and after not in ("?", ":", "+", "|", "&"):
                break
        if c == "?" and src.startswith("?.", pos):
            run += "?."
            pos += 2
            continue
        if c == "?" or c == ":" or src.startswith(("||", "&&", "??"), pos):
            sep = "?" if c == "?" and not src.startswith("??", pos) else ":" if c == ":" else "|"
            width = 2 if c not in "?:" or src.startswith("??", pos) else 1
            cut(sep)
            pos += width
            continue
        if c == "+":
            flush_run()
            pos += 1
            continue
        run += c
        pos += 1
    cut("")

    found: list[tuple[int, str]] = []
    for pieces, sep in segs:
        if sep == "?" or not any(p[0] == "lit" for p in pieces):
            continue
        codes = [p[1] for p in pieces if p[0] == "code"]
        if any(("==" in c or "!=" in c or re.fullmatch(r"[<>]=?", c)) for c in codes):
            continue
        if any(re.search(r"[\w$\]]\($", c) for c in codes):
            continue
        text, prev = "", ""
        for kind, val, _ in pieces:
            if kind == "code":
                if prev != "code":
                    text += PLACE
            else:
                text += val
            prev = kind
        first = next(p[2] for p in pieces if p[0] == "lit")
        found.append((first, text))
    return found


JS_ASSIGN = re.compile(r"\.(textContent|innerText|placeholder|ariaLabel|title|alt)\s*=(?!=)\s*")
JS_SETATTR = re.compile(r"""setAttribute\(\s*["'](aria-label|placeholder|title|alt)["']\s*,\s*""")
JS_ANNOUNCE = re.compile(r"\bannounce\(\s*")


def extract_js(src: str, file: str) -> list[Entry]:
    code = strip_js_comments(src)
    entries: list[Entry] = []

    def add(match: re.Match[str], kind_of) -> None:
        for off, text in read_expression(code, match.end()):
            text = clean(text)
            if re.search(r"[A-Za-z]", text.replace(PLACE, "")):
                entries.append((file, code.count("\n", 0, off) + 1, kind_of(text), text))

    def text_kind(text: str) -> str:
        short = len(text.split()) <= 4 and not text.endswith((".", "?", "!"))
        return "label" if short else "sentence"

    for m in JS_ANNOUNCE.finditer(code):
        add(m, lambda t: "sentence")
    for m in JS_SETATTR.finditer(code):
        attr_kind = "reader" if m.group(1) in READER_ATTRS else "label"
        add(m, lambda t, k=attr_kind: k)
    for m in JS_ASSIGN.finditer(code):
        name = m.group(1)
        kind = "reader" if name in ("ariaLabel", "alt") else "label"
        add(m, text_kind if name in ("textContent", "innerText") else (lambda t, k=kind: k))
    entries.sort(key=lambda e: e[1])
    return entries


# --- extraction: page and API modules --------------------------------------------------------------------------

LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})
SQL_CALLS = frozenset({"execute", "executemany", "executescript", "fetchone", "fetchall", "compile"})
SQL_START = re.compile(r"\s*(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|PRAGMA)\b")
SKIP_KEYWORDS = frozenset({"description", "summary", "regex", "pattern"})


def _is_log_call(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Attribute):
        base = f.value
        name = base.id if isinstance(base, ast.Name) else (base.attr if isinstance(base, ast.Attribute) else "")
        if f.attr in LOG_METHODS and re.search(r"log|warnings", name, re.I):
            return True
        return f.attr in SQL_CALLS
    return isinstance(f, ast.Name) and f.id in ("print",)


def extract_python(src: str, file: str) -> list[Entry]:
    tree = ast.parse(src)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if isinstance(node, ast.Call):
            if _is_log_call(node):
                for part in [*node.args, *[k.value for k in node.keywords]]:
                    skip.update(id(x) for x in ast.walk(part))
            for k in node.keywords:
                if k.arg in SKIP_KEYWORDS:
                    skip.update(id(x) for x in ast.walk(k.value))
        if isinstance(node, ast.JoinedStr):
            for v in node.values:
                if isinstance(v, ast.Constant):
                    skip.add(id(v))
    entries: list[Entry] = []
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        text = ""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(str(v.value) if isinstance(v, ast.Constant) else PLACE for v in node.values)
        else:
            continue
        text = clean(re.sub(r"\{[^{}]*\}", PLACE, text))
        if " " in text and text.endswith((".", "?", "!")) and not SQL_START.match(text):
            entries.append((file, node.lineno, "sentence", text))
    entries.sort(key=lambda e: e[1])
    return entries


# --- the checks ------------------------------------------------------------------------------------------------


def word_list(text: str) -> list[str]:
    return [t for t in text.split() if re.search(r"\w|\{\}", t)]


def case_problems(text: str) -> list[str]:
    bad = []
    for tok in text.split()[1:]:
        core = tok.strip(".,;:!?()[]\"'“”‘’…")
        if not core or not core[0].isupper() or PLACE in core or any(ch.isdigit() for ch in core):
            continue
        base = re.sub(r"['’]s$", "", core)
        if base in PROPER or (base.endswith("s") and base[:-1] in PROPER):
            continue
        bad.append(core)
    return bad


def _banned_words(text: str) -> list[str]:
    hits = [w for w in BANNED_WORDS if re.search(rf"\b{w}\b", text, re.I)]
    hits += [p for p in BANNED_PHRASES if re.search(rf"\b{p}\b", text, re.I)]
    return hits


def _banned_shapes(text: str) -> list[str]:
    hits = [name for name, rx in SHAPES if rx.search(text)]
    if any(m.group(1) not in ING_OK for m in ING_CLAUSE.finditer(text)):
        hits.append("trailing -ing clause")
    return hits


def _number_words(text: str) -> list[str]:
    for phrase in FIXED_PHRASES:
        text = re.sub(rf"\b{phrase}\b", " ", text, flags=re.I)
    hits = [m.group(1).lower() for m in NUMBER_PLURAL.finditer(text) if m.group(2).lower() not in NOT_NOUNS]
    hits += [m.group(0).split()[0].lower() for m in NUMBER_ONE.finditer(text)]
    return hits


def scrub(text: str) -> str:
    """Drop what is not interface wording: quoted names, `code`, and tokens that are paths or addresses."""
    text = re.sub(r"'[\w.-]+'|\"[\w.-]+\"|`[^`]*`", " ", text)
    return " ".join(t for t in text.split() if "/" not in t and "=" not in t)


def check_text(file: str, line: int, kind: str, text: str) -> list[Finding]:
    text = clean(text)
    if text in ALLOWLIST or text in DEVELOPER_API_MESSAGES:
        return []
    shown = text
    found: list[Finding] = []

    def add(rule: str, detail: str = "") -> None:
        found.append(Finding(file, line, rule, shown, detail))

    n = len(word_list(text))
    if kind == "action":
        why = []
        if n > 3:
            why.append(f"{n} words, at most 3")
        if case_problems(text):
            why.append("not sentence case: " + ", ".join(case_problems(text)))
        if text.endswith("."):
            why.append("full stop")
        if why:
            add("action", "; ".join(why))
    elif kind == "reader":
        why = []
        if n > READER_MAX_WORDS:
            why.append(f"{n} words, at most {READER_MAX_WORDS}")
        if case_problems(text):
            why.append("not sentence case: " + ", ".join(case_problems(text)))
        if text.endswith("."):
            why.append("full stop")
        if why:
            add("reader", "; ".join(why))
    elif kind == "label":
        why = []
        if n > 4:
            why.append(f"{n} words, at most 4")
        if case_problems(text):
            why.append("not sentence case: " + ", ".join(case_problems(text)))
        if re.search(r":(\s|$)", text):
            why.append("colon")
        if text.endswith("."):
            why.append("full stop")
        if why:
            add("label", "; ".join(why))
    elif n > 20:
        add("sentence", f"{n} words, at most 20")

    text = scrub(text)  # the word rules skip quoted names, paths and addresses
    hits = _banned_words(text)
    if hits:
        add("banned-word", ", ".join(hits))
    hits = _banned_shapes(text)
    if hits:
        add("banned-shape", ", ".join(hits))

    closed = Path(file).name in CLOSED_SECTION
    main_path, covered = [], []
    for name, rx in MAIN_PATH_RE:
        for m in rx.finditer(text):
            main_path.append(name)
            covered.append(m.group(0).lower())
    if main_path and not closed:
        add("main-path-term", ", ".join(dict.fromkeys(main_path)))

    never = []
    probe = STILL_ADVERB.sub(" ", text)
    for m in NEVER_RE.finditer(probe):
        word = m.group(0).lower()
        if any(word.startswith(c) or c.startswith(word) for c in covered):
            continue  # already a rule 9 term: flagged there, or allowed in the closed section
        key = (m.group(1) or m.group(2)).lower()
        never.append(f"{m.group(0)} (use {NEVER_WORDS[key]})")
    for name, rx in NEVER_PHRASES:
        if rx.search(text):
            never.append(f"{name} (use Copy)")
    if never:
        add("table-never", "; ".join(never))

    hits = _number_words(text)
    if hits:
        add("number-word", ", ".join(hits))
    return found


def check_entries(entries: list[Entry]) -> list[Finding]:
    """Every finding for `entries`, a list of (file, line, kind, text), in input order."""
    found: list[Finding] = []
    for file, line, kind, text in entries:
        found.extend(check_text(file, line, kind, text))
    return found


# --- files and the command line --------------------------------------------------------------------------------


def _wanted(path: Path) -> bool:
    if "vendor" in path.parts:
        return False
    if path.suffix in (".html", ".js"):
        return True
    return path.suffix == ".py" and (path.name.startswith("pages_") or path.name.startswith("api"))


def collect_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files.extend(sorted(f for f in p.rglob("*") if f.is_file() and _wanted(f)))
        elif p.is_file():
            files.append(p)
    return list(dict.fromkeys(files))


def extract_entries(paths: list[Path], root: Path = ROOT) -> list[Entry]:
    entries: list[Entry] = []
    for f in collect_files(paths):
        try:
            name = f.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            name = f.as_posix()
        src = f.read_text(encoding="utf-8")
        if f.suffix == ".html":
            entries.extend(extract_template(src, name))
        elif f.suffix == ".js":
            entries.extend(extract_js(src, name))
        elif f.suffix == ".py":
            entries.extend(extract_python(src, name))
    return entries


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("paths", nargs="*", type=Path, help="files or folders; default: the interface folders")
    args = ap.parse_args(argv)
    paths = args.paths or [ROOT / p for p in DEFAULT_PATHS]
    findings = check_entries(extract_entries(paths))
    for f in findings:
        print(f.render())
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
