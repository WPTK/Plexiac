"""scripts/check_copy.py: extraction from templates, scripts and page modules, and each rule on samples.

Every rule has a sample that must be flagged and a near miss that must not be. Samples use invented wording.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_copy.py"
spec = importlib.util.spec_from_file_location("check_copy_under_test", SCRIPT)
cc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cc
spec.loader.exec_module(cc)


def rules(kind: str, text: str, file: str = "page.html") -> list[str]:
    return [f.rule for f in cc.check_entries([(file, 1, kind, text)])]


def details(kind: str, text: str, rule: str, file: str = "page.html") -> str:
    return " ".join(f.detail for f in cc.check_entries([(file, 1, kind, text)]) if f.rule == rule)


# --- extraction: templates --------------------------------------------------------------------------------------


def tpl(src: str) -> list[tuple[str, int, str, str]]:
    return [(f, ln, k, t) for f, ln, k, t in cc.extract_template(src, "t.html")]


def test_template_kinds_from_the_element():
    src = (
        "<button>Save</button><a href='/x'>Open page</a><details><summary>More choices</summary></details>"
        "<label>Name</label><legend>Group</legend><h2>Heading</h2><th>Column</th><dt>Term</dt>"
        "<label><span>Inner name</span></label><p>A sentence.</p><li>Item</li><div>Loose</div>"
    )
    got = {t: k for _, _, k, t in tpl(src)}
    assert got["Save"] == "action" and got["Open page"] == "action" and got["More choices"] == "action"
    for text in ("Name", "Group", "Heading", "Column", "Term", "Inner name"):
        assert got[text] == "label", text
    for text in ("A sentence.", "Item", "Loose"):
        assert got[text] == "sentence", text


def test_template_span_outside_a_label_follows_its_parent():
    got = {t: k for _, _, k, t in tpl("<button><span>Go</span></button><div><span>Plain</span></div>")}
    assert got == {"Go": "action", "Plain": "sentence"}


def test_template_link_in_running_text_is_a_sentence():
    got = {t: k for _, _, k, t in tpl("<p>Read the <a href='/h'>help page for details</a> first.</p>")}
    assert got["help page for details"] == "sentence"


def test_template_attributes():
    src = (
        '<button aria-label="Close panel" title="Closes it" value="Go">x</button>'
        '<input placeholder="Search lines" aria-label="Search" value="not read"><img alt="A frame">'
        '<input type="submit" value="Send it">'
    )
    texts = {t for _, _, _, t in tpl(src)}
    assert {"Close panel", "Closes it", "Go", "Search lines", "Search", "A frame", "Send it"} <= texts
    assert "not read" not in texts
    kinds = {t: k for _, _, k, t in tpl(src)}
    assert kinds["Close panel"] == "reader" and kinds["Search lines"] == "label" and kinds["Go"] == "action"


def test_template_ignores_jinja_comments_scripts_and_styles():
    src = (
        "{# a comment with words #}<p>Shown</p><script>var s = 'Hidden words here';</script>"
        "<style>.a:before { content: 'Hidden too'; }</style><svg><title>Drawing name</title></svg>"
        "{% set x = 'Not shown' %}{{ 'Also not shown' }}"
    )
    assert [t for _, _, _, t in tpl(src)] == ["Shown"]


def test_template_expression_becomes_a_placeholder_and_text_splits_at_statements():
    src = "<p>{{ n }} of {{ total }} titles searchable</p><p>{% if a %}First{% else %}Second{% endif %}</p>"
    assert [t for _, _, _, t in tpl(src)] == ["{} of {} titles searchable", "First", "Second"]


def test_template_statement_inside_a_tag_does_not_break_it():
    src = '<button class="btn"{% if busy %} disabled{% endif %} type="submit">Go on</button>'
    assert [(k, t) for _, _, k, t in tpl(src)] == [("action", "Go on")]


def test_template_icon_call_adds_no_words_and_bare_placeholders_are_dropped():
    src = '<button>{{ icon("play") }}Resume</button><h3>{{ lib.title }}</h3>'
    assert [t for _, _, _, t in tpl(src)] == ["Resume"]


def test_template_line_numbers():
    src = "<p>One line</p>\n{# note\nspanning #}\n<p>\n  Later text</p>\n"
    assert [(ln, t) for _, ln, _, t in tpl(src)] == [(1, "One line"), (5, "Later text")]


# --- extraction: scripts ----------------------------------------------------------------------------------------


def js(src: str) -> list[tuple[str, int, str, str]]:
    return cc.extract_js(src, "a.js")


def test_js_announce_and_assignments():
    src = (
        'announce("Saved to the list.");\n'
        "el.textContent = 'Copied';\n"
        "input.placeholder = `Search ${name}`;\n"
        'btn.setAttribute("aria-label", "Close panel");\n'
        "img.alt = 'A frame'; node.title = \"Tip\"; node.ariaLabel = 'Mute'; node.innerText = 'Gone';\n"
    )
    texts = [t for _, _, _, t in js(src)]
    assert texts == ["Saved to the list.", "Copied", "Search {}", "Close panel", "A frame", "Tip", "Mute", "Gone"]
    assert [ln for _, ln, _, _ in js(src)][:3] == [1, 2, 3]


def test_js_ignores_other_strings_comments_and_conditions():
    src = (
        "// announce('In a comment');\n"
        "/* el.textContent = 'In a block'; */\n"
        "const k = 'Plain string';\n"
        "if (a.title == 'Not text') {}\n"
        "label.textContent = open ? 'Hide' : 'Show';\n"
        "label.textContent = status === 'paused' ? 'Resume' : 'Pause';\n"
        "const re = /announce\\('x'\\)/;\n"
    )
    assert [t for _, _, _, t in js(src)] == ["Hide", "Show", "Resume", "Pause"]


def test_js_concatenation_keeps_one_string_with_a_placeholder():
    src = "announce('Made ' + count + ' GIFs');\nel.textContent = a + b;\n"
    assert [t for _, _, _, t in js(src)] == ["Made {} GIFs"]


def test_js_sentence_or_label_for_text_content():
    got = {t: k for _, _, k, t in js("a.textContent = 'Copied'; b.textContent = 'The file is missing.';")}
    assert got == {"Copied": "label", "The file is missing.": "sentence"}


# --- extraction: page modules -----------------------------------------------------------------------------------


def test_python_sentences_only():
    src = '''"""Module docstring that reads like a sentence."""
import logging
log = logging.getLogger("x")

def view(db):
    """Docstring that is a sentence too."""
    # A comment that is a sentence.
    log.warning("Could not read the file.")
    db.execute("SELECT name FROM titles WHERE a = 1.")
    label = "Search"
    path = "/api/some thing."
    flag = f"Found {count} lines."
    return "This title is gone."
'''
    got = cc.extract_python(src, "pages_x.py")
    assert [t for _, _, _, t in got] == ["/api/some thing.", "Found {} lines.", "This title is gone."]
    assert all(k == "sentence" for _, _, k, _ in got)


# --- the rules --------------------------------------------------------------------------------------------------


def test_action_rule():
    assert "action" not in rules("action", "Show more")
    assert "action" not in rules("action", "Make GIF")
    assert "action" not in rules("action", "Save it")
    assert details("action", "Show more results now.", "action") == "4 words, at most 3; full stop"
    assert "action" in rules("action", "Save it.")


def test_action_rule_sentence_case():
    assert "action" in rules("action", "Show More")
    assert "action" not in rules("action", "Share to Plex")
    assert "action" not in rules("action", "Make GIFs")
    assert "action" in rules("action", "Open Things")


def test_show_more_results_now_fails_three_ways():
    found = rules("action", "Show more results now.")
    assert found.count("action") == 1 and "banned-word" in found
    assert "4 words" in details("action", "Show more results now.", "action")
    assert "full stop" in details("action", "Show more results now.", "action")
    assert details("action", "Show more results now.", "banned-word") == "now"


def test_label_rule():
    assert rules("label", "Subtitle language") == []
    assert "label" in rules("label", "The language of the subtitle")
    assert "label" in rules("label", "Language:")
    assert "label" in rules("label", "Language.")
    assert "label" in rules("label", "Subtitle Language")
    assert "label" not in rules("label", "Time 1:30 start")  # a colon inside a time is not a label colon
    assert "label" not in rules("label", "Plex server")


def test_sentence_rule():
    twenty = " ".join(["word"] * 20)
    assert "sentence" not in rules("sentence", twenty + ".")
    assert "sentence" in rules("sentence", twenty + " more.")
    assert "sentence" not in rules("sentence", "8,195 of 35,569 titles searchable")
    assert "sentence" not in rules("sentence", "{} of {} titles searchable")


def test_banned_words_are_whole_words():
    for word in ("now", "just", "we", "our", "your", "please", "simply", "click", "easily"):
        assert "banned-word" in rules("sentence", f"Press the {word} thing."), word
    assert "banned-word" in rules("sentence", "Press it NOW.")
    for near in ("Known issues", "Justice served", "Answer", "Hour", "Yours truly", "Newly added", "Wet", "Know"):
        assert "banned-word" not in rules("sentence", near), near
    assert "banned-word" in rules("sentence", "Do it in order to win.")


def test_banned_shapes():
    for text in ("Saved, keeping the old one.", "It is not just a button.", "This serves as a note.",
                 "It features a slider.", "It offers a choice.", "Wait - then press.", "Wait \u2013 then press.",
                 "Wait\u2014then press."):
        assert "banned-shape" in rules("sentence", text), text
    for near in ("Saved. Kept the old one.", "Pages 1\u20133", "Time 1:30-2:00", "Feature list", "A well-known one",
                 "In the morning, press it.", "Wait, then press.", "Offer ends"):
        assert "banned-shape" not in rules("sentence", near), near


def test_main_path_terms_and_the_closed_section():
    for term in ("WebP", "preset", "bitrate", "codec", "facet", "index", "crawl", "cue", "lane", "cache", "offset"):
        assert "main-path-term" in rules("sentence", f"The {term} is set", "start.html"), term
    assert "main-path-term" in rules("sentence", "Indexing is paused", "start.html")
    assert "main-path-term" not in rules("sentence", "Indexing is paused", "_status_details.html")
    assert "table-never" not in rules("sentence", "Indexing is paused", "_status_details.html")
    assert "main-path-term" not in rules("sentence", "Reading subtitles", "start.html")
    assert "main-path-term" not in rules("sentence", "The reindex was fine", "start.html")
    assert "main-path-term" not in rules("sentence", "A cachet mark", "start.html")


def test_closed_section_is_a_short_list_of_templates():
    assert cc.CLOSED_SECTION[0] == "_status_details.html"
    assert all(name.endswith(".html") for name in cc.CLOSED_SECTION)


def test_never_words_of_the_tables():
    pairs = {
        "Pick a still": "still", "Pick an image": "image", "Download it": "Download",
        "Send it": "Send", "Delete it": "Delete", "Render it": "Render", "Stop it": "Stop",
        "Your history": "history", "The transcript": "transcript", "A comic": "comic",
        "Copy to clipboard": "Copy to clipboard", "Copy image": "Copy image", "Refine results": "Refine",
        "One item": "item", "Scanning titles": "Scanning", "Available titles": "Available",
        "A thumbnail": "thumbnail", "Add an overlay": "overlay", "Keep it": "Keep",
    }
    for text, word in pairs.items():
        assert word.lower() in details("sentence", text, "table-never", "start.html").lower(), text
    assert "table-never" not in rules("action", "Clear", "start.html")
    for near in ("Save", "Remove", "Share", "Clear", "Make GIF", "Cancel", "Frame", "Caption", "Meme", "Searchable",
                 "Reading subtitles", "Show more", "Settings", "Still reading subtitles", "Stops here"):
        assert "table-never" not in rules("action", near, "start.html"), near


def test_reader_words_may_run_to_six_words():
    assert rules("reader", "Start forward 1 frame") == []
    assert rules("reader", "Open page in a new tab") == []
    assert "reader" in rules("reader", "Open the page in a new tab, please")
    assert "6 words" not in details("reader", "One two three four five six", "reader")
    assert "7 words, at most 6" in details("reader", "One two three four five six seven", "reader")
    assert "action" in rules("action", "Start forward 1 frame")            # visible text keeps the limit of 3
    assert "not sentence case" in details("reader", "Back One frame", "reader")
    assert "number-word" in rules("reader", "Back one frame")
    assert "table-never" in rules("reader", "Delete the clip")


def test_template_reader_kinds():
    src = ('<a href="/x" aria-label="Open the page for this title">Go</a><img alt="A frame">'
           '<a href="/y">Open<span class="vh"> (opens in a new tab)</span></a><p><span class="vh">Error: </span>Bad</p>')
    kinds = {t: k for _, _, k, t in tpl(src)}
    assert kinds["Open the page for this title"] == "reader" and kinds["A frame"] == "reader"
    assert kinds["(opens in a new tab)"] == "reader" and kinds["Error:"] == "reader"
    assert kinds["Go"] == "action" and kinds["Open"] == "action" and kinds["Bad"] == "sentence"


def test_js_reader_kinds():
    kinds = {t: k for _, _, k, t in js('btn.setAttribute("aria-label", "Close panel"); img.alt = "A frame"; n.title = "Tip";')}
    assert kinds == {"Close panel": "reader", "A frame": "reader", "Tip": "label"}


def test_clear_is_the_word_for_emptying_a_choice():
    assert rules("action", "Clear") == []
    assert rules("sentence", "Storage cleared.") == []
    assert "Clear" in (ROOT / "docs" / "design" / "copy-rules.md").read_text(encoding="utf-8")


def test_developer_api_messages_are_exact_and_commented():
    assert cc.DEVELOPER_API_MESSAGES and all(r.strip() for r in cc.DEVELOPER_API_MESSAGES.values())
    for text in cc.DEVELOPER_API_MESSAGES:
        assert cc.check_entries([("api.py", 1, "sentence", text)]) == []
    assert cc.check_entries([("api.py", 1, "sentence", "A preset needs a name!")]) != []
    assert cc.check_entries([("api.py", 1, "sentence", "A preset needs a name. Now.")]) != []
    # nothing the interface can show: the plain-word rules hold for the messages it can send
    assert not {"There is no such item.", "The video could not be processed."} & set(cc.DEVELOPER_API_MESSAGES)


def test_the_interface_has_no_findings():
    findings = cc.check_entries(cc.extract_entries([ROOT / p for p in cc.DEFAULT_PATHS]))
    assert not findings, "\n" + "\n".join(f.render() for f in findings)


def test_never_words_skip_names_and_paths():
    assert "table-never" not in rules("sentence", "Use /media/tv for it.", "start.html")
    assert "table-never" not in rules("sentence", "The field 'media' is set.", "start.html")


def test_number_words():
    for text in ("Pick two frames", "Up to twelve lines", "Wait one second", "Takes three minutes"):
        assert "number-word" in rules("sentence", text), text
    for near in ("Pick 2 frames", "Back one at a time", "One or more frames", "Is this one", "This is as it is",
                 "Done in one go", "No one is here", "Ten", "It was one of them"):
        assert "number-word" not in rules("sentence", near), near


def test_sentence_case_keeps_proper_names():
    for text in ("Open Plex", "Open Plexiac", "Make GIF", "Save MP4", "Use HTTPS", "Tailscale", "Season S1 E1",
                 "Plex's list", "Your GIFs"):
        assert "label" not in rules("label", text), text
    assert "label" in rules("label", "Open Shelf")


# --- the allowlist ----------------------------------------------------------------------------------------------


def test_allowlist_starts_with_the_approved_strings():
    assert "Video with sound" in cc.ALLOWLIST
    assert "Press and hold the picture to share or copy it." in cc.ALLOWLIST
    assert all(reason.strip() for reason in cc.ALLOWLIST.values())


def test_allowlist_is_exact_match_only():
    assert rules("label", "Video with sound") == []
    assert rules("sentence", "Press and hold the picture to share or copy it.") == []
    assert "table-never" in rules("label", "Video with sounds")
    assert "table-never" in rules("label", "video with sound")
    assert "table-never" in rules("label", "Video with sound!")
    assert rules("sentence", "Press and hold the picture to share or copy it. Now.") != []
    assert "table-never" in rules("sentence", "Press and hold the picture to share it.")


# --- findings and the command line ------------------------------------------------------------------------------


def test_finding_line_format():
    (f,) = [x for x in cc.check_entries([("a/b.html", 7, "action", "Go now")]) if x.rule == "banned-word"]
    assert f.render() == "a/b.html:7: banned-word: Go now [now]"


def test_command_line_exit_codes(tmp_path):
    good = tmp_path / "good.html"
    good.write_text("<button>Save</button><p>Pick a frame.</p>", encoding="utf-8")
    bad = tmp_path / "bad.html"
    bad.write_text("<button>Show more results now.</button>", encoding="utf-8")
    run = [sys.executable, str(SCRIPT)]
    ok = subprocess.run([*run, str(good)], capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout == ""
    out = subprocess.run([*run, str(bad)], capture_output=True, text=True)
    assert out.returncode == 1
    assert ":1: action: Show more results now. [" in out.stdout
    assert ":1: banned-word: Show more results now. [now]" in out.stdout


def test_extract_entries_reads_a_folder(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "a.html").write_text("<p>Hello there</p>", encoding="utf-8")
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "v.js").write_text("announce('Vendor text here');", encoding="utf-8")
    (tmp_path / "pages_x.py").write_text("x = 'A shown sentence.'\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("x = 'Not a page module.'\n", encoding="utf-8")
    got = cc.extract_entries([tmp_path], root=tmp_path)
    assert sorted((f, t) for f, _, _, t in got) == [("pages_x.py", "A shown sentence."),
                                                    ("templates/a.html", "Hello there")]
