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
"""


@pytest.mark.skipif(shutil.which("node") is None and not os.environ.get("CI"),
                    reason="node is not installed (on CI a missing node fails the test instead)")
def test_make_core_under_node(tmp_path: Path):
    core = Path(pages_make.__file__).parent / "static" / "js" / "make-core.js"
    script = tmp_path / "check.mjs"
    script.write_text(NODE_CHECK % core.as_uri(), encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
