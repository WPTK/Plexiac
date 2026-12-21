"""The Worker that serves shared files (deploy/links-worker.js), run under Node with a fake bucket.

The fake bucket holds one object. Its `put` and `list` throw, so any code path that tried to write or to list would
fail loudly. Node is needed; the tests are skipped when it is not installed."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "deploy" / "links-worker.js"
NAME = "emberlagoon7kq2xm4p"
BODY = "GIF89a-0123456789-abcdefghij"            # 28 bytes, ASCII so a range is easy to read

SCRIPT = """
import { pathToFileURL } from "node:url";
const worker = (await import(pathToFileURL(process.argv[2]).href)).default;
const BODY = new TextEncoder().encode(__BODY__);
const calls = [];
const bucket = {
  async head(key) { calls.push("head " + key); return key === "__NAME__.gif" ? { size: BODY.length, httpEtag: '"abc"' } : null; },
  async get(key, opts) {
    calls.push("get " + key);
    if (key !== "__NAME__.gif") return null;
    const part = opts && opts.range ? BODY.slice(opts.range.offset, opts.range.offset + opts.range.length) : BODY;
    return { body: new Blob([part]).stream() };
  },
  async put() { throw new Error("the Worker must never write"); },
  async list() { throw new Error("the Worker must never list"); },
  async delete() { throw new Error("the Worker must never delete"); },
};
const env = { BUCKET: bucket, HOME: "https://project.example/" };
const cases = JSON.parse(process.argv[3]);
const out = {};
for (const c of cases) {
  const response = await worker.fetch(new Request("https://links.example" + c.path, { method: c.method || "GET", headers: c.headers || {} }), env);
  out[c.label] = { status: response.status, body: await response.text(), headers: Object.fromEntries([...response.headers].sort()) };
}
out.__calls = calls;
console.log(JSON.stringify(out));
""".replace("__BODY__", json.dumps(BODY)).replace("__NAME__", NAME)

CASES = [
    {"label": "file", "path": f"/{NAME}.gif"},
    {"label": "capitals", "path": "/EmberLagoon7kq2xm4p.GIF"},
    {"label": "head", "path": f"/{NAME}.gif", "method": "HEAD"},
    {"label": "range_both", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=0-5"}},
    {"label": "range_open", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=20-"}},
    {"label": "range_suffix", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=-5"}},
    {"label": "range_long_end", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=20-9999"}},
    {"label": "range_past_end", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=999-"}},
    {"label": "range_backwards", "path": f"/{NAME}.gif", "headers": {"Range": "bytes=9-2"}},
    {"label": "range_garbage", "path": f"/{NAME}.gif", "headers": {"Range": "lines=1-2"}},
    {"label": "range_head", "path": f"/{NAME}.gif", "method": "HEAD", "headers": {"Range": "bytes=0-5"}},
    {"label": "root", "path": "/"},
    {"label": "root_head", "path": "/", "method": "HEAD"},
    {"label": "robots", "path": "/robots.txt"},
    {"label": "list_query", "path": "/?list-type=2&prefix=a"},     # a listing request is the root with a query: a redirect
]
# every one of these must answer with exactly the same thing: a name that is not there, in all its disguises
MISSING = [
    {"label": "unknown", "path": "/unknownname1234567.gif"},
    {"label": "wrong_extension", "path": f"/{NAME}.mp4"},
    {"label": "no_extension", "path": f"/{NAME}"},
    {"label": "bad_extension", "path": f"/{NAME}.txt"},
    {"label": "dash", "path": "/ember-lagoon7kq2xm4p.gif"},
    {"label": "short", "path": "/short.gif"},
    {"label": "long", "path": "/" + "a" * 65 + ".gif"},
    {"label": "extra_parts", "path": f"/x/{NAME}.gif"},
    {"label": "trailing_slash", "path": f"/{NAME}.gif/"},
    {"label": "encoded_slash", "path": f"/%2e%2e%2f{NAME}.gif"},
    {"label": "list_attempt", "path": "/list"},
    {"label": "empty_name", "path": "/.gif"},
    {"label": "post", "path": f"/{NAME}.gif", "method": "POST"},
    {"label": "put", "path": f"/{NAME}.gif", "method": "PUT"},
    {"label": "delete", "path": f"/{NAME}.gif", "method": "DELETE"},
    {"label": "patch", "path": f"/{NAME}.gif", "method": "PATCH"},
    {"label": "options", "path": f"/{NAME}.gif", "method": "OPTIONS"},
    {"label": "post_root", "path": "/", "method": "POST"},
    {"label": "put_robots", "path": "/robots.txt", "method": "PUT"},
    {"label": "post_unknown", "path": "/unknownname1234567.gif", "method": "POST"},
]


@pytest.fixture(scope="module")
def answers(tmp_path_factory) -> dict:
    if shutil.which("node") is None:
        if os.environ.get("CI"):
            pytest.fail("node is not installed, and CI must run the Worker tests")
        pytest.skip("node is not installed")
    folder = tmp_path_factory.mktemp("worker")
    module = folder / "worker.mjs"                       # a copy with a module extension, whatever Node's default is
    module.write_text(WORKER.read_text(encoding="utf-8"), encoding="utf-8")
    script = folder / "run.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    done = subprocess.run(["node", str(script), str(module), json.dumps(CASES + MISSING)], capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_file_is_served_with_its_type_and_the_safe_headers(answers):
    r = answers["file"]
    assert r["status"] == 200 and r["body"] == BODY
    h = r["headers"]
    assert h["content-type"] == "image/gif" and h["content-length"] == str(len(BODY)) and h["accept-ranges"] == "bytes"
    assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer"
    assert h["x-robots-tag"] == "noindex, nofollow" and "set-cookie" not in h
    assert "default-src 'none'" in h["content-security-policy"] and h["etag"] == '"abc"'


def test_the_address_is_matched_without_regard_to_capitals(answers):
    assert answers["capitals"]["status"] == 200 and answers["capitals"]["body"] == BODY
    assert answers["capitals"]["headers"]["content-type"] == "image/gif"


def test_head_answers_the_headers_and_no_body(answers):
    r = answers["head"]
    assert r["status"] == 200 and r["body"] == "" and r["headers"]["content-length"] == str(len(BODY))


@pytest.mark.parametrize("label, status, text, content_range", [
    ("range_both", 206, BODY[0:6], f"bytes 0-5/{len(BODY)}"),
    ("range_open", 206, BODY[20:], f"bytes 20-27/{len(BODY)}"),
    ("range_suffix", 206, BODY[-5:], f"bytes 23-27/{len(BODY)}"),
    ("range_long_end", 206, BODY[20:], f"bytes 20-27/{len(BODY)}"),
])
def test_a_range_gets_just_those_bytes(answers, label, status, text, content_range):
    r = answers[label]
    assert r["status"] == status and r["body"] == text
    assert r["headers"]["content-range"] == content_range and r["headers"]["content-length"] == str(len(text))


@pytest.mark.parametrize("label", ["range_past_end", "range_backwards", "range_garbage"])
def test_a_range_nothing_can_satisfy_is_416(answers, label):
    r = answers[label]
    assert r["status"] == 416 and r["body"] == "" and r["headers"]["content-range"] == f"bytes */{len(BODY)}"


def test_head_with_a_range_answers_206_and_no_body(answers):
    r = answers["range_head"]
    assert r["status"] == 206 and r["body"] == "" and r["headers"]["content-range"] == f"bytes 0-5/{len(BODY)}"


def test_the_root_redirects_to_the_chosen_page_and_is_never_cached(answers):
    for label in ("root", "root_head"):
        r = answers[label]
        assert r["status"] == 302 and r["headers"]["location"] == "https://project.example/"
        assert r["headers"]["cache-control"] == "no-store" and r["body"] == ""


def test_a_listing_query_on_the_root_is_just_the_redirect(answers):
    assert answers["list_query"]["status"] == 302


def test_robots_asks_every_crawler_to_stay_out(answers):
    r = answers["robots"]
    assert r["status"] == 200 and r["body"] == "User-agent: *\nDisallow: /\n"


def test_every_address_that_is_not_a_file_gets_one_identical_404(answers):
    reference = answers["unknown"]
    assert reference["status"] == 404 and reference["body"] == "Not found\n"
    assert reference["headers"]["cache-control"] == "no-store"
    for case in MISSING:
        r = answers[case["label"]]
        assert r == reference, (case["label"], r)


def test_the_bucket_is_only_ever_read_by_name(answers):
    calls = answers["__calls"]
    assert calls and all(c.startswith(("head ", "get ")) for c in calls)    # put, list and delete would have thrown
    assert {c.split(" ", 1)[1] for c in calls} <= {f"{NAME}.gif", f"{NAME}.mp4", "unknownname1234567.gif"}


WORKER_SHA256 = "cb2bdff997994ab418b42712bf5a39043fb1b16a33a08a591e9d0334d8430d54"


def test_the_worker_is_the_unchanged_copy_of_the_one_in_production_and_has_no_writes_in_it():
    assert hashlib.sha256(WORKER.read_bytes()).hexdigest() == WORKER_SHA256, "deploy/links-worker.js was edited"
    text = WORKER.read_text(encoding="utf-8")
    assert "BUCKET.put" not in text and "BUCKET.list" not in text and "BUCKET.delete" not in text
