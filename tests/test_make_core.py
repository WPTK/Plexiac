"""The editor's pure helpers (static/js/make-core.js), run under Node when it is installed."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from plexiac.web import pages_make

NODE_CHECK = r"""
import * as c from "%s";
import assert from "node:assert/strict";
const lines = [
  { seq: 0, start_ms: 1000, end_ms: 3000, text: "a" }, { seq: 1, start_ms: 3200, end_ms: 5000, text: "b" },
  { seq: 2, start_ms: 30000, end_ms: 33000, text: "c" }];
assert.equal(c.formatClock(761000), "12:41");
assert.equal(c.formatClock(3725000), "1:02:05");
assert.equal(c.formatClock(1177813, true), "19:37.8");
assert.equal(c.shiftWords(0), "On time");
assert.equal(c.shiftWords(-500), "0.5 s earlier");
assert.equal(c.shiftWords(250), "0.25 s later");
assert.equal(c.shiftWords(1000), "1 s later");
// one tap is one real frame, on a frame boundary
assert.equal(c.stepFrames(1000, 1, 41.708), Math.round(25 * 41.708));
assert.equal(c.stepFrames(1000, -1, 41.708), Math.round(23 * 41.708));
assert.equal(c.stepFrames(10, -1, 42), 0);
assert.deepEqual(c.holdStep(100, 1), { frames: 1 });
assert.deepEqual(c.holdStep(600, -1), { ms: -1000 });
assert.deepEqual(c.windowAround(12000, 60000), { start: 0, end: 24000 });
assert.deepEqual(c.windowAround(30000, 60000), { start: 18000, end: 42000 });
assert.deepEqual(c.windowAround(59000, 60000), { start: 36000, end: 60000 });
assert.deepEqual(c.windowAround(500, 10000), { start: 0, end: 10000 });
const w = { start: 18000, end: 42000 };
assert.equal(c.slideWindow(w, 30000, 60000), w);
assert.deepEqual(c.slideWindow(w, 42100, 60000), { start: 24100, end: 48100 });
assert.deepEqual(c.slideWindow(w, 17000, 60000), { start: 11000, end: 35000 });
assert.deepEqual(c.slideWindow(w, 59000, 60000), { start: 36000, end: 60000 });
assert.equal(c.percentIn(30000, w), 50);
assert.equal(c.percentIn(0, w), 0);
assert.equal(c.nearestIndex([0, 1000, 2000], 1400), 1);
assert.equal(c.nearestIndex([], 5), -1);
assert.equal(c.lineIndexAt(lines, 4000), 1);
assert.equal(c.lineIndexAt(lines, 5500), 1);
assert.equal(c.lineIndexAt(lines, 20000), -1);
assert.equal(c.captionFromLine("- I support you, Latrice. - How?"), "I support you, Latrice.\nHow?");
assert.equal(c.captionFromLine("- What?\n- Where?"), "What?\nWhere?");
assert.equal(c.captionFromLine("A long - long road"), "A long - long road");
assert.equal(c.captionFromLine(""), "");
const rows = c.scriptRows(lines);
assert.deepEqual(rows.map((r) => r.type), ["line", "line", "gap", "line"]);
assert.deepEqual([rows[2].start_ms, rows[2].end_ms], [5000, 30000]);
assert.deepEqual(c.scriptRows(lines.slice(0, 2)).map((r) => r.type), ["line", "line"]);
assert.deepEqual(c.mergeLines(lines.slice(0, 2), [lines[1], lines[2]]).map((l) => l.seq), [0, 1, 2]);
const body = c.memeBody(4, 1234.6, "hi", "top", "large");
assert.deepEqual(body, { item: 4, t: 1235, boxes: [{ text: "hi", position: "top", size: 1, align: "center" }],
  style: { font: "noto", uppercase: false }, height: 1080 });
assert.deepEqual(c.memeBody(4, 0, "  ", "bottom", "small").boxes, []);
assert.equal(c.memeBody(4, 0, "x", "bottom", "nonsense").height, 720);
assert.equal(c.fileStem("Harbor  Lights", 185000), "Harbor Lights 3m05s");
assert.equal(c.safeFileName("A: b/c", "jpg"), "A b c.jpg");

// GIF: lengths, the ends of a span, the cap
assert.equal(c.lengthWords(1600), "1.6 s");
assert.equal(c.lengthWords(0), "0.0 s");
const rules = { cap: 8000, min: 40, duration: 60000 };
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "start", 500, rules), { start: 500, end: 3000 });
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "start", 5000, rules), { start: 2960, end: 3000 }, "the ends never cross");
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "end", 100, rules), { start: 1000, end: 1040 });
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "end", 20000, rules), { start: 12000, end: 20000 }, "the end pushes the start along");
assert.deepEqual(c.adjustSpan({ start: 10000, end: 12000 }, "start", 1000, rules), { start: 1000, end: 9000 }, "the start pushes the end along");
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "end", 99999, rules), { start: 52000, end: 60000 }, "never past the file");
assert.deepEqual(c.adjustSpan({ start: 1000, end: 3000 }, "start", -50, rules), { start: 0, end: 3000 });
assert.deepEqual(c.capSpan({ start: 1000, end: 20000 }, 8000, 60000), { start: 1000, end: 9000 });
const same = { start: 1000, end: 3000 };
assert.equal(c.capSpan(same, 8000, 60000), same);
const spoken = [
  { seq: 0, start_ms: 1000, end_ms: 2000, text: "- a - b" }, { seq: 1, start_ms: 2000, end_ms: 3000, text: "c" },
  { seq: 2, start_ms: 3000, end_ms: 4000, text: "d" }, { seq: 3, start_ms: 4000, end_ms: 5000, text: "e" }];
assert.deepEqual(c.linesInSpan(spoken, 2000, 3000), [1]);
assert.deepEqual(c.linesInSpan(spoken, 1100, 3900), [0, 1, 2]);
assert.deepEqual(c.linesInSpan(spoken, 1990, 3010), [1], "a line touched by a few ms is not inside");
assert.deepEqual(c.linesInSpan(spoken, 5200, 6000), []);
assert.equal(c.captionFromLines(spoken.slice(0, 2)), "a\nb\nc");
const tap = (span, i) => c.spanAfterTap(spoken, span, spoken[i]);
assert.deepEqual(tap({ start: 2000, end: 3000 }, 2), { start: 2000, end: 4000 }, "the line after stretches the span");
assert.deepEqual(tap({ start: 2000, end: 3000 }, 0), { start: 1000, end: 3000 }, "the line before stretches the span");
assert.deepEqual(tap({ start: 1000, end: 4000 }, 0), { start: 2000, end: 4000 }, "the first line of three or so comes out");
assert.deepEqual(tap({ start: 1000, end: 4000 }, 2), { start: 1000, end: 3000 }, "the last line comes out");
assert.deepEqual(tap({ start: 1000, end: 4000 }, 1), { start: 2000, end: 3000 }, "a line in the middle: the span moves onto it");
assert.deepEqual(tap({ start: 2000, end: 3000 }, 3), { start: 4000, end: 5000 }, "any other line: the span moves");
assert.deepEqual(tap({ start: 2000, end: 3000 }, 1), { start: 2000, end: 3000 }, "the only line inside stays");
// Strip and GIF bodies
const frames = [{ t: 3300.4, caption: "one" }, { t: 5000, caption: "  " }, { t: 7000, caption: "x".repeat(400) }];
const strip = c.stripBody(4, frames, "top", "large");
assert.equal(strip.width, 1080);
assert.deepEqual(strip.panels.map((p) => [p.item, p.t, p.boxes.length]), [[4, 3300, 1], [4, 5000, 0], [4, 7000, 1]]);
assert.equal(strip.panels[0].boxes[0].position, "top");
assert.equal(strip.panels[2].boxes[0].text.length, 300);
assert.deepEqual(strip.style, { font: "noto", uppercase: false });
assert.equal(c.stripBody(4, [1, 2, 3, 4, 5].map((t) => ({ t, caption: "" })), "bottom", "medium").panels.length, 4);
assert.equal(c.stripBody(4, frames, "bottom", "nonsense").width, 720);
assert.deepEqual([c.STRIP_WIDTHS.small, c.STRIP_WIDTHS.medium, c.STRIP_WIDTHS.large], [480, 720, 1080]);
assert.deepEqual(c.fileFormat("gif"), { format: "gif", sound: false });
assert.deepEqual(c.fileFormat("video"), { format: "mp4", sound: true });
assert.deepEqual(c.fileFormat("webp"), { format: "gif", sound: false }, "WebP is not offered");
const clip = c.clipBody(4, 3200.2, 5000, "video", "small", "hi", "top");
assert.deepEqual(clip, { item: 4, start: 3200, end: 5000, format: "mp4", sound: true, preset: "small",
  boxes: [{ text: "hi", position: "top", size: 1, align: "center" }], style: { font: "noto", uppercase: false } });
assert.equal(c.clipBody(4, 0, 1000, "gif", "medium", "", "bottom").preset, "universal");
assert.equal(c.clipBody(4, 0, 1000, "gif", "large", "x", "bottom").preset, "discord");
assert.deepEqual(c.clipBody(4, 0, 1000, "gif", "medium", " ", "bottom").boxes, []);
"""


@pytest.mark.skipif(shutil.which("node") is None and not os.environ.get("CI"),
                    reason="node is not installed (on CI a missing node fails the test instead)")
def test_make_core_under_node(tmp_path: Path):
    core = Path(pages_make.__file__).parent / "static" / "js" / "make-core.js"
    script = tmp_path / "check.mjs"
    script.write_text(NODE_CHECK % core.as_uri(), encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
