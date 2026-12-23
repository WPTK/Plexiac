"""The real-media gate, against a scripted fake of the instance and (one test) against the real app on demo data."""
from __future__ import annotations

import contextlib
import io
import json
import socket
import socketserver
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from gate import real_media as rm

TITLES = ["Invented Harbour Nights", "Quiet Ferry Show"]


def make_jpeg(w: int = 320, h: int = 180, flat: bool = False, black: bool = False) -> bytes:
    """A complete JPEG. With Pillow it is a real picture (noise, flat grey, or black); without it, just the markers."""
    image = rm.pillow()
    if image is None:
        return (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
                b"\xff\xc0\x00\x0b\x08" + struct.pack(">HH", h, w) + b"\x01\x11\x00\xff\xd9")
    import random
    im = image.new("RGB", (w, h), (0, 0, 0) if black else (128, 128, 128))
    if not flat and not black:
        rnd = random.Random(3)
        im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(w * h)])
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def gif_bytes() -> bytes:
    return b"GIF89a" + struct.pack("<HH", 64, 36) + b"\x00" * 2000 + b"\x3b"


def webp_bytes() -> bytes:
    body = b"WEBPVP8X" + struct.pack("<I", 10) + b"\x00" * 4 + (63).to_bytes(3, "little") + (35).to_bytes(3, "little") + b"\x00" * 2000
    return b"RIFF" + struct.pack("<I", len(body)) + body


def mp4_bytes() -> bytes:
    return b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 2000


class _Server(ThreadingHTTPServer):
    def server_bind(self) -> None:      # the stock bind looks up the machine's full name, which is slow on some hosts
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class Fake:
    """A scriptable instance on 127.0.0.1. Attributes are the knobs a test turns."""

    def __init__(self) -> None:
        self.paths: list[tuple[str, str]] = []
        self.waiting = 0               # pending jobs the status reports
        self.done_jobs = 8
        self.page_pending = None       # what the search page counts as waiting; None = the same as the status (the app's rule)
        self.drop_after_page = None    # a query page sets `waiting` to this after it was served (a crawl moving on)
        self.crawler_state = "idle"
        self.indexed = 12              # items with their subtitles read
        self.building = False          # nothing indexed yet: no hits, and the plain search page says so
        self.leak = False              # one search hit belongs to the switched-off library
        self.frame_mode = "same"       # same | bytes | etag | slow | miss: what a repeated frame request does wrong
        self.frame_seen: dict[tuple, int] = {}
        self.frame_first: set[int] = set()
        self.frame_status = 200
        self.crop_states: list[str] = []   # what /crop says, call by call for each title; the last one stays
        self.crop_seen: dict[int, int] = {}
        self.crop_size = (1000, 600)
        self.cropped_body = make_jpeg(w=300)        # what "cropped" answers from the second time on
        self.cropped_etag = '"cropped"'
        self.frame_body = make_jpeg()
        self.frame_calls = 0
        self.black_first_n = 0         # the first N spoken lines of every title are black frames
        self.first_request_delay = 0.0   # seconds the first frame request of each title takes
        self.warm_delay = 0.0          # seconds every later frame request of a title takes
        self.slow_items: set[int] = set()   # titles whose first frame request takes 0.3 s more, whatever the others do
        self.fail_first = False        # the first frame request of each title answers 500 (after its delay)
        self.frame_ts: list[int] = []  # the t of every frame request, in order
        self.rate_limit_first = 0      # answer this many frame requests with 429 first
        self.rate_left = 0
        self.libraries_items = 6
        self.coverage_total = 6
        self.clip_body = {"gif": gif_bytes(), "webp": webp_bytes(), "mp4": mp4_bytes()}
        self.items = {i: {"id": i, "kind": "movie" if i % 2 else "episode", "title": TITLES[i % 2], "show_title": TITLES[1] if i % 2 == 0 else None,
                          "library_id": 1 if i % 2 else 2, "resolution": ["SD", "1080p", "4K"][i % 3], "hdr": "HDR" if i % 3 == 2 else "SDR",
                          "sub_source": "sidecar" if i % 4 else "embedded", "sub_state": "indexed", "duration_ms": 600_000}
                      for i in range(1, 13)}
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            wbufsize = 65536     # one write per answer: no Nagle delay on loopback
            def log_message(self, *a: object) -> None:
                pass

            def _send(self, status: int, body: bytes, ctype: str = "application/json", headers: dict | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, obj: object, status: int = 200) -> None:
                self._send(status, json.dumps(obj).encode())

            def do_GET(self) -> None:
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                with fake.lock:
                    fake.paths.append(("GET", u.path))
                fake.get(self, u.path, q)

            def do_POST(self) -> None:
                u = urlsplit(self.path)
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                with fake.lock:
                    fake.paths.append(("POST", u.path))
                fake.post(self, u.path, body)

            do_PUT = do_DELETE = do_PATCH = lambda self: self._send(405, b"{}")

        self.server = _Server(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- routes ----------------------------------------------------------------------------------------------------

    def get(self, h: BaseHTTPRequestHandler, path: str, q: dict) -> None:
        if path == "/healthz":
            return h._json({"status": "ok", "version": "test"})
        if path == "/api/version":
            return h._json({"app": "2026.01.01.abcdef123456", "python": "3.13", "sqlite": "3.45", "ffmpeg": "7.1"})
        if path == "/api/setup":
            return h._json({"step": "done"})
        if path == "/api/status":
            lanes = {"api": {"pending": self.waiting, "running": 0, "done": self.done_jobs, "failed": 1},
                     "embedded": {"pending": 0, "running": 0, "done": 0, "failed": 0}}
            return h._json({"crawler": {"state": self.crawler_state, "lanes": lanes, "items_per_minute": 3.5}, "search_ready": True, "media_ready": True})
        if path == "/api/libraries":
            return h._json({"libraries": [
                {"id": 1, "title": "Films", "kind": "movie", "enabled": True, "items": self.libraries_items, "indexed": 0 if self.building else 6, "path_ok": True},
                {"id": 2, "title": "Shows", "kind": "show", "enabled": True, "items": 6, "indexed": 6, "path_ok": True},
                {"id": 3, "title": "Old", "kind": "show", "enabled": False, "items": 99, "indexed": 0, "path_ok": False}]})
        if path == "/api/coverage":
            return h._json({"libraries": [
                {"library_id": 1, "title": "Films", "enabled": True, "total": self.coverage_total, "states": {}},
                {"library_id": 2, "title": "Shows", "enabled": True, "total": 6, "states": {}},
                {"library_id": 3, "title": "Old", "enabled": False, "total": 5, "states": {}}]})
        if path == "/":
            return h._send(200, self.start_page().encode(), "text/html")
        if path == "/search":
            return h._send(200, b"<h1>Search</h1>", "text/html")
        if path == "/api/search":
            return self.search(h, q)
        if path.startswith("/api/items/") and path.endswith("/crop"):
            i = int(path.split("/")[3])
            with self.lock:
                n = self.crop_seen[i] = self.crop_seen.get(i, 0) + 1
            states = self.crop_states or ["uncropped"]
            state = states[min(n, len(states)) - 1]
            w, ht = self.crop_size if state == "cropped" else (None, None)
            return h._json({"state": state, "width": w, "height": ht})
        if path.startswith("/api/items/"):
            i = int(path.split("/")[3])
            return h._json({**self.items[i], "library_id": 3 if self.leak and i == 4 else self.items[i]["library_id"]}) \
                if i in self.items else h._json({"error": "That title is gone. Search again.", "code": "title_gone"}, 404)
        if path == "/api/frame":
            with self.lock:
                self.frame_calls += 1
                limited = self.rate_left > 0
                self.rate_left -= 1 if limited else 0
            if limited:
                return h._send(429, b'{"error":"busy"}', headers={"Retry-After": "0"})
            if self.frame_status != 200:
                return h._json({"error": "boom"}, self.frame_status)
            return self.frame(h, q)
        h._json({"error": "unknown"}, 404)

    def start_page(self) -> str:
        """Like the app: the Start page says how many titles are read while jobs wait."""
        pending = self.waiting if self.page_pending is None else self.page_pending
        page = "<h1>Plexiac</h1>"
        if pending:
            page += f'<a class="note">Still reading subtitles: {self.indexed:,} of {self.indexed + pending:,} titles</a>'
            if self.drop_after_page is not None:
                self.waiting = self.drop_after_page
        return page

    def frame(self, h: BaseHTTPRequestHandler, q: dict) -> None:
        key = tuple(sorted(q.items()))
        with self.lock:
            n = self.frame_seen[key] = self.frame_seen.get(key, 0) + 1
        repeat = n > 1
        item_id, t = int(q.get("item", 0)), int(q.get("t", 0))
        with self.lock:
            self.frame_ts.append(t)
            first = item_id not in self.frame_first
            self.frame_first.add(item_id)
        if first and (self.first_request_delay or item_id in self.slow_items):
            threading.Event().wait(self.first_request_delay + (0.3 if item_id in self.slow_items else 0))
        if first and self.fail_first:
            return h._json({"error": "boom"}, 500)
        if not first and self.warm_delay:
            threading.Event().wait(self.warm_delay)
        body, headers = self.frame_body, {"ETag": '"abc"'}
        line = (t - (60_000 + item_id * 1000 + 1000)) / 10_000        # which spoken line of the title this moment is
        if self.black_first_n and line < self.black_first_n - 0.5:
            body = make_jpeg(black=True)
        if repeat and self.frame_mode == "cropped":        # from the second time on: the cropped picture
            body, headers = self.cropped_body, {"ETag": self.cropped_etag}
        elif repeat and self.frame_mode == "bytes":
            body = make_jpeg(w=321)
        elif repeat and self.frame_mode == "etag":
            headers = {"ETag": '"changed"'}
        elif repeat and self.frame_mode == "miss":
            headers["X-Plexiac-Cache"] = "miss"
        elif repeat and self.frame_mode == "slow":
            threading.Event().wait(1.15)
        h._send(200, body, "image/jpeg", headers)

    def search(self, h: BaseHTTPRequestHandler, q: dict) -> None:
        text = q.get("q", "")
        known = {"", "the", "you", "what", "know", "going", "right", "okay", "time", "i know", "are you", "thank you"}
        hits = [{"item_id": i, "occurrences": 2, "best": {"start_ms": 60_000 + i * 1000, "end_ms": 62_000 + i * 1000,
                                                          "text": "Remember the kettle yesterday"},
                 "more": [{"start_ms": 70_000 + i * 1000 + 10_000 * k, "end_ms": 72_000 + i * 1000 + 10_000 * k, "text": "Another line"}
                          for k in range(3)], "item": {"kind": it["kind"], "title": it["title"]}} for i, it in self.items.items()]
        body: dict = {"mode": "exact", "used_text": text, "total_items": len(hits), "total_occurrences": 24, "hits": hits,
                      "facets": {"resolution": [["SD", 4], ["1080p", 4], ["4K", 4]], "hdr": [["SDR", 8], ["HDR", 4]]},
                      "timings_ms": {"total": 12.5}, "truncated": False, "corrected": []}
        if self.building or text.startswith("qzx"):
            body.update(mode="none", total_items=0, total_occurrences=0, hits=[])
        elif text.lower() not in known and len(text) < 30 and text.isalpha():
            body.update(mode="corrected", corrected=[{"from": text, "to": "kettle"}])
        h._json(body)

    def post(self, h: BaseHTTPRequestHandler, path: str, body: dict) -> None:
        if path == "/api/clip":
            return h._send(200, self.clip_body[body["format"]], {"gif": "image/gif", "webp": "image/webp", "mp4": "video/mp4"}[body["format"]])
        if path in ("/api/meme", "/api/strip"):
            return h._send(200, self.frame_body, "image/jpeg")
        h._json({"error": "no"}, 404)


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.close()


def run(fake: Fake, tmp_path: Path, *extra: str, runner=None) -> tuple[int, dict]:
    code = rm.main([fake.url, "--out", str(tmp_path), "--sample", "2", "--max-frames", "6", "--max-memes", "1", "--max-strips", "1", *extra], runner=runner, sleep=lambda s: None)
    return code, json.loads((tmp_path / "scorecard.json").read_text(encoding="utf-8"))


def check(card: dict, name: str) -> dict:
    return next(c for c in card["checks"] if c["name"] == name)


# ---- the happy path and the named failures ---------------------------------------------------------------------------

def test_healthy_run_passes(fake, tmp_path, capsys):
    code, card = run(fake, tmp_path)
    assert code == 0, [c for c in card["checks"] if c["status"] == "fail"]
    assert card["verdict"] == "pass"
    assert check(card, "indexing_notice_matches_status")["status"] == "pass"
    assert {c["status"] for c in card["checks"]} <= {"pass", "na", "skip", "warn"}
    assert card["measurements"]["first_picture_max"] is not None
    assert (tmp_path / "scorecard.md").read_text(encoding="utf-8").startswith("# Real-media gate: PASS")
    assert "scorecard:" in capsys.readouterr().out
    assert card["render_caps"]["used"]["frame"] <= 40


def notice(card: dict) -> dict:
    return check(card, "indexing_notice_matches_status")


def test_still_indexing_notice_agrees_with_waiting_jobs(fake, tmp_path):
    fake.waiting = 3                          # 12 searchable, 3 waiting: the page says "12 of 15 titles"
    code, card = run(fake, tmp_path)
    assert code == 0, [c for c in card["checks"] if c["status"] == "fail"]
    assert notice(card)["status"] == "pass" and "3 waiting" in notice(card)["detail"]
    assert ("GET", "/") in fake.paths


def test_jobs_of_a_switched_off_reader_are_not_counted_as_waiting():
    lanes = {"api": {"pending": 1, "running": 1, "done": 5, "failed": 0}, "ocr": {"pending": 7, "running": 0, "done": 0, "failed": 0},
             "speech": {"pending": 2, "running": 0, "done": 0, "failed": 0}}
    status = {"crawler": {"lanes": lanes, "readers": {"ocr": False, "captions": False, "speech": True}}}
    assert rm.Gate._waiting(status) == 4                   # the api lane and the speech lane, whose switch is on
    assert rm.Gate._waiting({"crawler": {"lanes": lanes}}) == 11      # an older server has no `readers`: every lane counts


def test_the_old_fault_is_named(fake, tmp_path):
    """Finished jobs counted as waiting: the page says "4 of 8" long after the crawl ended."""
    fake.waiting, fake.page_pending = 0, 9
    code, card = run(fake, tmp_path)
    assert code == 1 and notice(card)["status"] == "fail" and "no job is pending" in notice(card)["detail"]
    assert "indexing_notice_matches_status" in card["failed"]


def test_missing_notice_is_named(fake, tmp_path):
    fake.waiting, fake.page_pending = 3, 0
    _code, card = run(fake, tmp_path)
    assert notice(card)["status"] == "fail" and "does not say" in notice(card)["detail"]


def test_notice_numbers_must_match_waiting(fake, tmp_path):
    fake.waiting, fake.page_pending = 3, 5        # the page counts 5 waiting, the status 3
    _code, card = run(fake, tmp_path)
    assert notice(card)["status"] == "fail" and "5 waiting" in notice(card)["detail"]


def test_a_running_crawler_may_move_between_the_two_polls(fake, tmp_path):
    fake.crawler_state, fake.waiting, fake.drop_after_page = "running", 4, 2
    fake.page_pending = 3                         # between the 4 before and the 2 after
    _code, card = run(fake, tmp_path)
    assert notice(card)["status"] == "pass", notice(card)
    fake2 = Fake()
    try:
        fake2.crawler_state, fake2.waiting, fake2.drop_after_page, fake2.page_pending = "running", 4, 2, 7
        _code, card = run(fake2, tmp_path / "b")
        assert notice(card)["status"] == "fail"
    finally:
        fake2.close()


def test_nothing_read_yet_and_jobs_waiting_fails_when_the_start_page_lacks_the_note(fake, tmp_path):
    fake.building, fake.indexed, fake.done_jobs, fake.waiting = True, 0, 0, 8
    fake.page_pending = 0                         # the Start page lacks the note while eight jobs wait
    code, card = run(fake, tmp_path)
    assert code == 1 and notice(card)["status"] == "fail" and "does not say" in notice(card)["detail"]


def test_nothing_read_yet_and_jobs_waiting_passes_when_the_note_matches(fake, tmp_path):
    fake.building, fake.indexed, fake.done_jobs, fake.waiting = True, 0, 0, 8
    _code, card = run(fake, tmp_path)             # the note says "0 of 8 titles"
    assert notice(card)["status"] == "pass" and "8 waiting" in notice(card)["detail"], notice(card)


def disabled(card: dict) -> dict:
    return check(card, "disabled_libraries_stay_out")


def test_disabled_library_stays_out(fake, tmp_path):
    _code, card = run(fake, tmp_path)
    assert disabled(card)["status"] == "pass"


def test_item_of_a_disabled_library_in_search_fails(fake, tmp_path):
    fake.leak = True
    code, card = run(fake, tmp_path)
    assert code == 1 and disabled(card)["status"] == "fail" and "disabled library" in disabled(card)["evidence"][0]


def test_lane_counts_are_not_compared_with_item_totals(fake, tmp_path):
    fake.done_jobs = 20        # the old ceiling failed this; /api/status already counts only switched-on libraries
    _code, card = run(fake, tmp_path)
    assert disabled(card)["status"] == "pass" and "lane" not in disabled(card)["detail"]


def _lookup_gate(fake: Fake, n: int) -> rm.Gate:
    """A gate that has seen n result items, none of them looked up yet; the fake holds all n."""
    template = fake.items[1]
    fake.items = {i: {**template, "id": i} for i in range(1, n + 1)}
    gate = rm.Gate(rm.Options(base=fake.url), rm.Client(fake.url, sleep=lambda s: None))
    gate.hit_ids = set(fake.items)
    return gate


def test_result_items_left_unlooked_up_warn_and_show_in_the_verdict(fake, monkeypatch):
    gate = _lookup_gate(fake, 50)
    monkeypatch.setattr(rm, "LOOKUP_BUDGET_S", 0.0)          # the time limit is spent before the first batch
    status, detail, _ = gate._disabled()
    assert status == "warn" and "0 of 50" in detail and "50 left unchecked" in detail
    gate.add("disabled_libraries_stay_out", status, detail)
    card = gate.scorecard(rm.dt.datetime.now(rm.dt.UTC), reachable=True)
    assert card["verdict"] == "pass" and card["warned"] == ["disabled_libraries_stay_out"]
    assert rm.markdown(card).startswith("# Real-media gate: PASS WITH WARNINGS")


def test_every_result_item_is_looked_up_beyond_two_hundred(fake):
    gate = _lookup_gate(fake, 450)
    status, detail, _ = gate._disabled()
    assert status == "pass" and "450 result items" in detail and len(gate.item_library) == 450


def test_totals_disagreement_fails(fake, tmp_path):
    fake.coverage_total = 5
    code, card = run(fake, tmp_path)
    assert code == 1 and check(card, "library_totals_match_coverage")["status"] == "fail"


def test_server_error_on_a_frame_fails(fake, tmp_path):
    fake.frame_status = 500
    code, card = run(fake, tmp_path)
    assert code == 1
    assert check(card, "no_5xx")["status"] == "fail"
    assert any(b["name"] == "http_5xx" and b["status"] == "fail" for b in card["budgets"])


def test_429_with_retry_after_is_retried(fake, tmp_path):
    fake.rate_left = 3
    code, card = run(fake, tmp_path)
    assert code == 0, [c for c in card["checks"] if c["status"] == "fail"]
    assert card["requests"]["waits_429"] == 3


def test_endless_429_gives_up_after_five_waits(fake, tmp_path):
    fake.rate_left = 10_000
    client = rm.Client(fake.url, sleep=lambda s: None)
    r = client.request("GET", "/api/frame", query={"item": 1, "t": 0})
    assert r.status == 429 and r.waits == 5 and client.waits == 5


def test_blank_picture_fails(fake, tmp_path):
    if rm.pillow() is None:
        pytest.skip("Pillow is needed to see a blank picture")
    fake.frame_body = make_jpeg(flat=True)
    code, card = run(fake, tmp_path)
    assert code == 1 and check(card, "frames_are_real_pictures")["status"] == "fail"


needs_pillow = pytest.mark.skipif(rm.pillow() is None, reason="Pillow is needed to see a black picture")


def frames_of(card: dict, kind: str) -> list[dict]:
    return [f for f in card["frames"] if f["kind"] == kind]


@needs_pillow
def test_a_black_first_moment_is_retried_with_the_next_line(fake, tmp_path):
    fake.black_first_n = 1
    code, card = run(fake, tmp_path, "--max-frames", "8")  # a retry leaves a still and a preview, so 6 is too few for both titles
    assert code == 0, [c for c in card["checks"] if c["status"] == "fail"]
    assert check(card, "frames_are_real_pictures")["status"] == "pass"
    thumbs = frames_of(card, "thumb")
    assert thumbs and all(f["moments_tried"] == 2 and len(f["retried_from"]) == 1 for f in thumbs)
    assert all(f["state"] == "ok" for f in thumbs)
    assert {s["t_ms"] for s in card["sample"]} == {70_000 + s["item_id"] * 1000 + 1000 for s in card["sample"]}


@needs_pillow
def test_every_moment_black_still_fails(fake, tmp_path):
    fake.black_first_n = 9
    code, card = run(fake, tmp_path, "--max-frames", "20")
    frames = check(card, "frames_are_real_pictures")
    assert code == 1 and frames["status"] == "fail"
    assert all("every tried moment is black (4 tried)" in e for e in frames["evidence"] if "thumb" in e)
    assert all(f["moments_tried"] == rm.MAX_MOMENTS for f in frames_of(card, "thumb"))


@needs_pillow
def test_an_undecodable_picture_is_not_retried(fake, tmp_path):
    fake.frame_body = make_jpeg()[:-40]
    _code, card = run(fake, tmp_path)
    assert all(f["moments_tried"] == 1 for f in frames_of(card, "thumb"))


@needs_pillow
def test_a_flat_grey_picture_is_not_retried(fake, tmp_path):
    fake.frame_body = make_jpeg(flat=True)
    code, card = run(fake, tmp_path)
    assert code == 1 and all(f["moments_tried"] == 1 for f in frames_of(card, "thumb"))


@needs_pillow
def test_retries_count_against_the_frame_cap(fake, tmp_path):
    fake.black_first_n = 9
    _code, card = run(fake, tmp_path, "--max-frames", "6")
    assert card["render_caps"]["used"]["frame"] == 6 and len(fake.frame_ts) <= 6 + 6      # tries plus their repeats


def test_classify_frame_tells_black_flat_and_undecodable_apart():
    if rm.pillow() is None:
        pytest.skip("Pillow is needed")
    assert rm.classify_frame(make_jpeg(black=True))[0] == "black"
    assert rm.classify_frame(make_jpeg(flat=True))[0] == "flat"
    assert rm.classify_frame(make_jpeg())[0] == "ok"
    assert rm.classify_frame(b"not a picture")[0] == "undecodable"


@needs_pillow
def test_the_first_picture_is_timed_apart(fake, tmp_path, monkeypatch):
    fake.black_first_n = 1
    fake.first_request_delay = 0.4
    monkeypatch.setattr(rm, "BUDGETS", [{**b, "limit": 0.3} if b["name"] == "thumb_p95" else b for b in rm.BUDGETS])
    _code, card = run(fake, tmp_path)
    rows = {b["name"]: b for b in card["budgets"]}
    assert rows["thumb_p95"]["status"] == "pass" and rows["first_picture_max"]["status"] == "pass"
    assert card["measurements"]["first_picture_max"] >= 0.4 and card["measurements"]["thumb_p95"] < 0.3


def test_a_healthy_run_reports_a_thumbnail_p95(fake, tmp_path):
    code, card = run(fake, tmp_path)
    assert code == 0 and isinstance(card["measurements"]["thumb_p95"], float)
    assert all(len(f["warm_s"]) == 1 for f in frames_of(card, "thumb"))


def test_a_slow_warm_thumbnail_fails_the_budget(fake, tmp_path, monkeypatch):
    fake.warm_delay = 0.4
    monkeypatch.setattr(rm, "BUDGETS", [{**b, "limit": 0.2} if b["name"] == "thumb_p95" else b for b in rm.BUDGETS])
    code, card = run(fake, tmp_path)
    assert code == 1 and "budget:thumb_p95" in card["failed"]


def test_warm_thumbnails_stay_inside_the_frame_cap(fake, tmp_path):
    _code, card = run(fake, tmp_path, "--max-frames", "6")
    assert card["render_caps"]["used"]["frame"] == 6
    assert 1 <= sum(len(f["warm_s"]) for f in frames_of(card, "thumb")) <= 2     # the rest is kept for a still and a preview


def test_a_cap_with_no_room_for_a_warm_thumbnail_leaves_thumb_p95_unmeasured_and_says_so(fake, tmp_path):
    _code, card = run(fake, tmp_path, "--max-frames", "3")
    assert card["render_caps"]["used"]["frame"] == 3
    assert sum(len(f["warm_s"]) for f in frames_of(card, "thumb")) == 0
    row = check(card, "warm_thumbnails")
    assert row["status"] == "skip" and "no warm thumbnail could run" in row["detail"]
    budget = next(b for b in card["budgets"] if b["name"] == "thumb_p95")
    assert budget["value"] is None and budget["status"] != "pass"


def test_warm_thumbnails_that_all_fail_fail_the_run_instead_of_reading_na(fake, tmp_path):
    first_seen: set[int] = set()
    orig_get = fake.get

    def get(h, path, q):         # every thumbnail after a title's first one answers 500
        if path == "/api/frame" and q.get("h") == "240":
            item = int(q["item"])
            if item in first_seen:
                return h._json({"error": "boom"}, 500)
            first_seen.add(item)
        return orig_get(h, path, q)
    fake.get = get
    code, card = run(fake, tmp_path, "--max-frames", "10")
    assert code == 1 and check(card, "warm_thumbnails")["status"] == "fail"
    assert next(b for b in card["budgets"] if b["name"] == "thumb_p95")["value"] is None


def _warm_titles(card: dict) -> list[int]:
    return [f["item_id"] for f in frames_of(card, "thumb") if f["warm_s"]]


def test_which_titles_get_a_warm_thumbnail_does_not_depend_on_who_finishes_first(fake, tmp_path):
    for slow in ({1}, {2}):
        fake.slow_items = slow
        fake.frame_seen.clear()
        fake.frame_first.clear()
        _code, card = run(fake, tmp_path, "--sample", "4", "--concurrency", "2", "--max-frames", "8")
        order = [i["item_id"] for i in card["sample"]]
        warm = _warm_titles(card)
        assert len(warm) == 2 and sorted(warm) == sorted(order[:2]), (slow, order, warm)


def test_the_2160p_still_and_a_preview_survive_the_warm_thumbnails(fake, tmp_path):
    _code, card = run(fake, tmp_path, "--sample", "12", "--max-frames", "26")
    sample = card["sample"]
    assert any(i["resolution"] == "4K" for i in sample)
    assert card["measurements"]["still_2160p_max"] is not None
    assert len(frames_of(card, "preview")) >= 1
    assert card["render_caps"]["used"]["frame"] == 26
    assert isinstance(card["measurements"]["thumb_p95"], float)


def test_a_failed_first_request_is_not_a_slow_first_picture(fake, tmp_path):
    fake.first_request_delay = 0.3
    fake.fail_first = True
    _code, card = run(fake, tmp_path)
    assert card["measurements"]["first_picture_max"] is None
    assert all("first_picture_s" not in f for f in frames_of(card, "thumb"))


@needs_pillow
def test_retry_moments_that_clamp_to_the_same_time_are_tried_once(fake, tmp_path):
    for it in fake.items.values():
        it["duration_ms"] = 61_500           # every spoken line lies past the end, so all clamp to 61_499
    fake.black_first_n = 9
    _code, card = run(fake, tmp_path, "--max-frames", "20")
    thumbs = frames_of(card, "thumb")
    assert thumbs and all(f["moments_tried"] == 1 for f in thumbs)
    assert card["render_caps"]["used"]["frame"] == 6          # two titles, one try each, then their stills and previews


@needs_pillow
def test_a_retry_the_cap_blocked_is_not_reported_as_black(fake, tmp_path):
    fake.black_first_n = 9
    _code, card = run(fake, tmp_path, "--max-frames", "2")
    frames = check(card, "frames_are_real_pictures")
    assert frames["status"] == "pass" and "not retried: frame cap" in frames["detail"]
    blank = check(card, "blank_picture_check")
    assert blank["status"] == "warn" and "none is blank" not in blank["detail"]
    assert "2 of 2 first pictures were black" in blank["detail"] and "not checked" in blank["detail"]
    assert all(f["notes"] == ["not retried: frame cap"] and not f["problems"] for f in frames_of(card, "thumb"))


@needs_pillow
def test_retries_leave_the_2160p_still_and_a_preview(fake, tmp_path):
    fake.black_first_n = 9           # every first picture is black, so every title asks for retries
    _code, card = run(fake, tmp_path, "--sample", "12", "--max-frames", "20")
    assert any(i["resolution"] == "4K" for i in card["sample"])
    assert card["measurements"]["still_2160p_max"] is not None      # the 2160p still ran although the retries wanted the frames
    assert len(frames_of(card, "preview")) >= 1
    unretried = [f for f in frames_of(card, "thumb") if f.get("notes") == ["not retried: frame cap"]]
    assert unretried and card["render_caps"]["used"]["frame"] == 20
    assert "not retried: frame cap" in check(card, "frames_are_real_pictures")["detail"]


@needs_pillow
def test_first_picture_over_its_limit_fails(fake, tmp_path, monkeypatch):
    fake.first_request_delay = 0.4
    monkeypatch.setattr(rm, "BUDGETS", [{**b, "limit": 0.2} if b["name"] == "first_picture_max" else b for b in rm.BUDGETS])
    code, card = run(fake, tmp_path)
    assert code == 1 and "budget:first_picture_max" in card["failed"]


def test_truncated_picture_fails(fake, tmp_path):
    fake.frame_body = make_jpeg()[:-40]
    code, card = run(fake, tmp_path)
    assert code == 1 and check(card, "frames_are_real_pictures")["status"] == "fail"


def test_recognised_4xx_is_listed_not_failed(fake, tmp_path):
    fake.frame_status = 404
    fake.frame_body = b""
    original = fake.get

    def get(h, path, q):
        if path == "/api/frame":
            return h._json({"error": "any words", "code": "file_missing"}, 404)
        return original(h, path, q)
    fake.get = get
    _code, card = run(fake, tmp_path)
    assert check(card, "no_unexplained_4xx")["status"] == "pass"
    assert card["legit_4xx"]


def test_recognised_4xx_is_matched_by_code(tmp_path):
    for code in ("file_missing", "no_video", "title_gone"):
        gate = rm.Gate(rm.Options(base="http://x"), rm.Client("http://x"))
        r = rm.Reply(404 if code != "no_video" else 422, {}, json.dumps({"error": "any words", "code": code}).encode(), 0.0)
        gate.judge("frame", r)
        assert r.legit is True, code


def test_a_refusal_with_the_old_sentence_but_no_code_fails():
    gate = rm.Gate(rm.Options(base="http://x"), rm.Client("http://x"))
    r = rm.Reply(404, {}, b'{"error": "The file for this title is missing. Check that it is in its folder."}', 0.0)
    gate.judge("frame", r)
    assert r.legit is False and gate.problems[-1]["legit"] is False


def test_unknown_code_fails():
    gate = rm.Gate(rm.Options(base="http://x"), rm.Client("http://x"))
    r = rm.Reply(404, {}, b'{"error": "The file for this title is missing.", "code": "made_up"}', 0.0)
    gate.judge("frame", r)
    assert r.legit is False


def test_unrecognised_4xx_fails(fake, tmp_path):
    fake.frame_status = 404
    code, card = run(fake, tmp_path)
    assert code == 1 and check(card, "no_unexplained_4xx")["status"] == "fail"


# ---- the repeat rules of a cached frame ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode,words", [("bytes", "different picture"), ("etag", "different picture"),
                                         ("slow", "slower"), ("miss", "not cached")])
def test_each_repeat_rule_has_its_own_red_test(fake, tmp_path, mode, words):
    fake.frame_mode = mode
    code, card = run(fake, tmp_path, "--max-frames", "1")
    row = check(card, "frames_repeat_from_cache")
    assert code == 1 and row["status"] == "fail" and any(words in e for e in row["evidence"]), row


def _reply(wall, body=b"x", etag='"a"'):
    return rm.Reply(200, {"etag": etag}, body, wall)


def test_a_busy_instance_may_answer_a_cached_frame_a_little_slower():
    assert rm.repeat_problems(_reply(0.03), _reply(0.12)) == []       # first request was cached, repeat 4 times slower
    assert rm.repeat_problems(_reply(0.6), _reply(1.15)) == []        # under twice the first (1.2 s)
    assert rm.repeat_problems(_reply(2.0), _reply(3.9)) == []         # under twice the first
    assert rm.repeat_problems(_reply(0.03), _reply(1.01))             # over one second and over twice
    assert rm.repeat_problems(_reply(2.0), _reply(4.1))               # over twice the first
    assert rm.repeat_problems(_reply(0.1), _reply(0.1, body=b"y"))
    assert rm.repeat_problems(_reply(0.1), _reply(0.1, etag='"b"'))


# ---- safety ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/settings"), ("POST", "/api/sync"), ("POST", "/api/crawler/pause"), ("POST", "/api/crawler/resume"),
    ("DELETE", "/api/saved/1"), ("GET", "/api/saved"), ("POST", "/api/saved"), ("GET", "/api/settings"),
    ("PUT", "/api/libraries/1"), ("PUT", "/api/items/1/offset"), ("POST", "/api/cache/clear"), ("POST", "/api/paths/check"),
    ("GET", "/api/plex/connect"), ("GET", "/api/items/1/../settings"), ("GET", "/api/items/x"), ("GET", "//etc/passwd"),
    ("POST", "/api/search"), ("GET", "/api/meme"), ("HEAD", "/healthz"), ("PATCH", "/api/clip")])
def test_request_function_refuses_other_requests(method, path):
    client = rm.Client("http://127.0.0.1:9")      # nothing listens there: a refusal must come before any connection
    with pytest.raises(rm.Refused):
        client.request(method, path)
    assert client.sent == 0


def test_allowed_requests_are_the_listed_ones(fake):
    client = rm.Client(fake.url)
    for path in ("/healthz", "/api/version", "/api/status", "/api/setup", "/api/libraries", "/api/coverage", "/api/search",
                 "/api/items/7", "/api/items/7/cues", "/api/frame", "/api/cache", "/api/media/limits", "/search", "/status"):
        assert rm.allowed("GET", path), path
    for path in ("/api/meme", "/api/strip", "/api/clip"):
        assert rm.allowed("POST", path)
    assert client.base == fake.url


def test_a_whole_run_sends_nothing_outside_the_list(fake, tmp_path):
    run(fake, tmp_path)
    assert fake.paths
    for method, path in fake.paths:
        assert rm.allowed(method, path), (method, path)


def test_bad_addresses_and_concurrency_are_usage_errors(tmp_path):
    assert rm.main(["ftp://127.0.0.1:1", "--out", str(tmp_path)]) == 2
    assert rm.main(["http://u:p@127.0.0.1:1/x", "--out", str(tmp_path)]) == 2
    with pytest.raises(SystemExit) as e:
        rm.main(["http://127.0.0.1:1", "--concurrency", "3"])
    assert e.value.code == 2
    with pytest.raises(ValueError):
        rm.Client("http://127.0.0.1:1", max_inflight=3)


def test_unreachable_instance_exits_2(tmp_path):
    """A listener that hangs up on every connection (a refused connection on this host takes seconds to report)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    stop = threading.Event()

    def hang_up() -> None:
        srv.settimeout(0.05)
        while not stop.is_set():
            with contextlib.suppress(OSError):
                srv.accept()[0].close()
    t = threading.Thread(target=hang_up, daemon=True)
    t.start()
    try:
        code = rm.main([f"http://127.0.0.1:{srv.getsockname()[1]}", "--out", str(tmp_path), "--timeout", "2"])
    finally:
        stop.set()
        t.join()
        srv.close()
    assert code == 2
    assert json.loads((tmp_path / "scorecard.json").read_text(encoding="utf-8"))["reachable"] is False


def test_never_more_than_two_requests_in_flight(fake):
    seen = {"now": 0, "max": 0}
    lock = threading.Lock()
    original = fake.get

    def get(h, path, q):
        with lock:
            seen["now"] += 1
            seen["max"] = max(seen["max"], seen["now"])
        threading.Event().wait(0.05)
        try:
            return original(h, path, q)
        finally:
            with lock:
                seen["now"] -= 1
    fake.get = get
    client = rm.Client(fake.url, max_inflight=2)
    ts = [threading.Thread(target=client.request, args=("GET", "/healthz")) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert seen["max"] == 2


def test_render_caps_hold(fake, tmp_path):
    _code, card = run(fake, tmp_path, "--sample", "12", "--max-frames", "5", "--max-memes", "1", "--max-strips", "1", "--max-clips", "3")
    used = card["render_caps"]["used"]
    assert used["frame"] == 5 and used["meme"] == 1 and used["strip"] == 1 and used["clip"] <= 3
    assert card["render_caps"]["left_out"]["frame"] > 0


def test_default_caps_are_the_agreed_ones():
    o = rm.Options(base="http://127.0.0.1:1")
    assert (o.max_frames, o.max_memes, o.max_strips, o.max_clips, o.clip_ms, o.concurrency) == (40, 6, 4, 6, 2000, 1)


# ---- titles ----------------------------------------------------------------------------------------------------------

def test_titles_stay_out_unless_asked(fake, tmp_path, capsys):
    run(fake, tmp_path / "a")
    out = capsys.readouterr().out
    for f in ("scorecard.json", "scorecard.md"):
        text = (tmp_path / "a" / f).read_text(encoding="utf-8")
        assert not any(t in text for t in TITLES), f
    assert not any(t in out for t in TITLES)
    run(fake, tmp_path / "b", "--with-titles")
    assert any(t in (tmp_path / "b" / "scorecard.json").read_text(encoding="utf-8") for t in TITLES)
    assert not any(t in capsys.readouterr().out for t in TITLES)


def test_scrub_catches_a_title_in_an_error_text():
    assert rm.scrub({"a": ["no file for Invented Harbour Nights"]}, {"Invented Harbour Nights"}) == {"a": ["no file for [title]"]}


# ---- sampler, strata, budgets, files ---------------------------------------------------------------------------------

def _pool():
    return [{"item_id": i, "kind": "movie" if i % 2 else "episode", "resolution": ["SD", "720p", "1080p", "4K"][i % 4],
             "hdr": "HDR" if i % 5 == 0 else "SDR", "library_id": i % 3} for i in range(1, 61)]


def test_sampler_is_deterministic_and_spreads():
    dims = ("kind", "resolution", "hdr", "library_id")
    a = rm.choose_sample(_pool(), 12, 5, dims)
    b = rm.choose_sample(list(reversed(_pool())), 12, 5, dims)
    assert [r["item_id"] for r in a] == [r["item_id"] for r in b]
    assert [r["item_id"] for r in a] != [r["item_id"] for r in rm.choose_sample(_pool(), 12, 6, dims)]
    assert {r["kind"] for r in a} == {"movie", "episode"}
    assert {r["resolution"] for r in a} == {"SD", "720p", "1080p", "4K"}
    assert any(r["hdr"] == "HDR" for r in a) and {r["library_id"] for r in a} == {0, 1, 2}
    assert len({r["item_id"] for r in a}) == 12


def test_strata_report_what_is_missing():
    pool = [r for r in _pool() if r["resolution"] != "4K" and r["hdr"] == "SDR"]
    s = rm.strata_of(rm.choose_sample(pool, 6, 1, ("kind", "resolution", "hdr")), pool, ("kind", "resolution", "hdr"))
    assert s["not_found"]["resolution"] == ["4K"] and s["not_found"]["hdr"] == ["HDR", "Dolby Vision"]
    assert "container" in s["not_exposed"]


def test_budget_evaluation_flags_an_over_budget_p95():
    rows = {r["name"]: r for r in rm.evaluate({"thumb_p95": 5.5, "still_p95": 1.0, "search_p95_ms": 499.0, "http_5xx": 0})}
    assert rows["thumb_p95"]["status"] == "fail"
    assert rows["still_p95"]["status"] == "pass" and rows["search_p95_ms"]["status"] == "pass"
    assert rows["clip_2160p_max"]["status"] == "na"      # nothing of that kind was measured: not a pass
    assert rm.p95([1, 2, 3, 4, 100]) == 100 and rm.p95([float(i) for i in range(1, 101)]) == 95.0
    assert all(b["note"] for b in rm.BUDGETS)


def test_budget_table_has_the_agreed_first_values():
    lim = {b["name"]: b["limit"] for b in rm.BUDGETS}
    assert lim == {"first_picture_max": 20.0, "thumb_p95": 5.0, "still_p95": 8.0, "still_2160p_max": 15.0, "clip_1080p_max": 20.0, "clip_2160p_max": 60.0,
                   "search_p95_ms": 500.0, "http_5xx": 0}


def test_sniff_reads_headers_and_catches_cut_files():
    j = make_jpeg(320, 180)
    assert rm.sniff(j)["fmt"] == "jpeg" and (rm.sniff(j)["w"], rm.sniff(j)["h"]) == (320, 180) and rm.sniff(j)["complete"]
    assert not rm.sniff(j[:-30])["complete"]
    assert (rm.sniff(gif_bytes())["w"], rm.sniff(gif_bytes())["h"]) == (64, 36)
    assert (rm.sniff(webp_bytes())["w"], rm.sniff(webp_bytes())["h"]) == (64, 36) and rm.sniff(webp_bytes())["complete"]
    assert rm.sniff(mp4_bytes())["fmt"] == "mp4" and rm.sniff(b"<html>")["fmt"] is None


def test_a_clip_of_the_wrong_kind_fails(fake, tmp_path):
    fake.clip_body["webp"] = gif_bytes()
    code, card = run(fake, tmp_path)
    assert code == 1 and check(card, "renders_are_real_files")["status"] == "fail"


# ---- docker ----------------------------------------------------------------------------------------------------------

def _runner(calls, restarts=(0, 0), oom=(False, False)):
    n = {"inspect": 0}

    def runner(args):
        calls.append(list(args))
        if args[1] == "inspect":
            i = n["inspect"]
            n["inspect"] += 1
            return json.dumps([{"RestartCount": restarts[i], "State": {"OOMKilled": oom[i], "Health": {"Status": "healthy"}}}])
        return json.dumps({"MemUsage": "100MiB / 2GiB", "CPUPerc": "1%"})
    return runner


def test_container_flag_reads_only_the_two_commands(fake, tmp_path):
    calls: list = []
    code, card = run(fake, tmp_path, "--container", "plexiac-test", runner=_runner(calls))
    assert code == 0 and check(card, "container_stable")["status"] == "pass"
    assert len(calls) == 4
    assert {tuple(c[:2]) for c in calls} == {("docker", "inspect"), ("docker", "stats")}
    assert all(rm.docker_allowed(c, "plexiac-test") for c in calls)


def test_a_restart_or_oom_kill_fails(fake, tmp_path):
    code, card = run(fake, tmp_path / "a", "--container", "c", runner=_runner([], restarts=(0, 1)))
    assert code == 1 and check(card, "container_stable")["status"] == "fail"
    code, card = run(fake, tmp_path / "b", "--container", "c", runner=_runner([], oom=(False, True)))
    assert code == 1 and check(card, "container_stable")["status"] == "fail"


def test_no_docker_without_the_flag(fake, tmp_path):
    def boom(args):
        raise AssertionError("docker must not run")
    code, card = run(fake, tmp_path, runner=boom)
    assert code == 0 and check(card, "container_stable")["status"] == "na"


def test_docker_allow_list():
    assert not rm.docker_allowed(["docker", "rm", "c"], "c")
    assert not rm.docker_allowed(["docker", "inspect", "other"], "c")
    assert not rm.docker_allowed(["docker", "exec", "c", "sh"], "c")


# ---- the real app on demo data ---------------------------------------------------------------------------------------

def _jobs(db: Path, states: list[str]) -> None:
    """One crawl job per item, in the given states, written the way the crawler writes them (see db.py)."""
    import sqlite3
    con = sqlite3.connect(db, timeout=30)
    try:
        ids = [r[0] for r in con.execute("SELECT id FROM item WHERE gone = 0 ORDER BY id")]
        con.execute("DELETE FROM job")
        con.executemany("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'api', ?, 0)",
                        [(i, states[0] if n == 0 else states[1]) for n, i in enumerate(ids)])
        con.commit()
    finally:
        con.close()


# The plan's arithmetic for the demo (no 2160p title, so only a preview is kept back): with a sample of 2 and a cap of N
# frames, 2 first thumbnails, then min(2, N - 2 - 1) warm thumbnails, then stills while used + 1 < N, then the preview.
# N = 6 gives 2 thumbnails, 2 warm, 1 still, 1 preview; N = 4 gave no still, so the test no longer covered one.
FULL_CAPS = ("--sample", "2", "--max-frames", "6", "--max-memes", "1", "--max-strips", "1", "--max-clips", "3")
# The run that only shows the old notice fault needs no render: the smallest caps that still reach the notice check.
NOTICE_ONLY_CAPS = ("--sample", "1", "--max-frames", "1", "--max-memes", "0", "--max-strips", "0", "--max-clips", "0")


def _gate_on(port: int, out: Path, caps: tuple[str, ...] = FULL_CAPS) -> dict:
    code = rm.main([f"http://127.0.0.1:{port}", "--out", str(out), *caps])
    card = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
    card["_code"] = code
    return card


@pytest.mark.ffmpeg
def test_end_to_end_on_demo_data(tmp_path, monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    from plexiac import demo
    from plexiac.web import pages_search

    # What is checked here is the run and its checks; how long a loaded test machine takes is not.
    monkeypatch.setattr(rm, "BUDGETS", [b if b["unit"] == "count" else {**b, "limit": float("inf")} for b in rm.BUDGETS])

    data = tmp_path / "data"
    demo.build(data, episodes=1, limit=2, seconds=6)
    _jobs(data / "plexiac.db", ["pending", "done"])       # one job still waits, the rest are finished
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(demo.demo_app(data), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    import time
    deadline = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the demo server did not start"
        time.sleep(0.05)
    try:
        waiting = _gate_on(port, tmp_path / "out1")
        _jobs(data / "plexiac.db", ["done", "done"])      # the crawl finished
        finished = _gate_on(port, tmp_path / "out2")
        # the old fault: the page counts every job, finished or not, as waiting
        monkeypatch.setattr(pages_search, "waiting_to_read", lambda con: con.execute("SELECT COUNT(*) FROM job").fetchone()[0])
        faulty = _gate_on(port, tmp_path / "out3", NOTICE_ONLY_CAPS)
        monkeypatch.undo()
    finally:
        server.should_exit = True
        thread.join(timeout=30)
    assert (tmp_path / "out1" / "scorecard.md").exists()

    def by(card):
        return {c["name"]: c for c in card["checks"]}
    assert waiting["_code"] == 0, [c for c in waiting["checks"] if c["status"] == "fail"] + [b for b in waiting["budgets"] if b["status"] == "fail"]
    assert by(waiting)["indexing_notice_matches_status"]["status"] == "pass", by(waiting)["indexing_notice_matches_status"]
    assert "1 waiting" in by(waiting)["indexing_notice_matches_status"]["detail"]
    assert finished["_code"] == 0, [c for c in finished["checks"] if c["status"] == "fail"]
    assert by(finished)["indexing_notice_matches_status"]["status"] == "pass", by(finished)["indexing_notice_matches_status"]
    assert "no job is waiting" in by(finished)["indexing_notice_matches_status"]["detail"]
    assert by(faulty)["indexing_notice_matches_status"]["status"] == "fail", by(faulty)["indexing_notice_matches_status"]
    assert faulty["_code"] == 1
    by_ = by(waiting)
    assert by_["library_totals_match_coverage"]["status"] == "pass" and by_["libraries_path_ok"]["status"] == "pass"
    assert by_["search_answers_documented_shape"]["status"] == "pass" and by_["search_nonsense_has_no_hits"]["status"] == "pass"
    assert by_["renders_are_real_files"]["status"] == "pass" and by_["frames_are_real_pictures"]["status"] == "pass"
    assert by_["frames_repeat_from_cache"]["status"] == "pass"
    assert by_["disabled_libraries_stay_out"]["status"] in ("na", "pass")      # the demo has no switched-off library
    assert by_["container_stable"]["status"] == "na"
    assert waiting["sample"] and waiting["strata"]["not_found"]       # a demo library has no 4K and no HDR
    assert waiting["render_caps"]["used"]["frame"] <= 6
    assert [f for f in waiting["frames"] if f["kind"] == "still" and f["status"] == 200]      # a still was taken


def test_resolution_spellings_are_one_class():
    assert {rm.res_class(x) for x in ("4K", "4k", "2160p", "2160", "UHD")} == {"4K"}
    assert {rm.res_class(x) for x in ("1080p", "1080")} == {"1080p"}
    assert {rm.res_class(x) for x in ("720p", "720")} == {"720p"}
    assert {rm.res_class(x) for x in ("SD", "480p", "480")} == {"SD"}
    pool = [{"item_id": 1, "resolution": "2160p"}, {"item_id": 2, "resolution": "1080"}, {"item_id": 3, "resolution": "480p"},
            {"item_id": 4, "resolution": "720p"}]
    s = rm.strata_of(pool, pool, ("resolution",))
    assert "resolution" not in s["not_found"] and rm._is_2160("2160p") and rm._is_2160("4K") and not rm._is_2160("1080p")


def test_legit_4xx_comes_from_the_call_not_from_the_shared_list(fake, tmp_path):
    gate = rm.Gate(rm.Options(base=fake.url), rm.Client(fake.url))
    gate.problems.append({"label": "other thread", "status": 404, "error": "x", "legit": False})
    a = rm.Reply(404, {}, b'{"error": "The file for this title is missing.", "code": "file_missing"}', 0.0)
    gate.judge("one", a)
    gate.problems.append({"label": "another thread", "status": 404, "error": "y", "legit": False})
    assert a.legit is True and gate.problems[-1]["legit"] is False


@pytest.mark.parametrize(("states", "passes"), [
    (["unknown", "cropped"], True),        # black bars found between the two requests
    (["unknown", "uncropped"], False),     # nothing to crop: the picture had no reason to change
    (["unknown"], False),
    (["cropped"], False),                  # known before the first request: the rule is unchanged
    (["uncropped"], False),
])
def test_a_thumbnail_may_change_only_when_its_crop_was_found_meanwhile(fake, tmp_path, states, passes):
    fake.frame_mode, fake.crop_states = "cropped", states
    _code, card = run(fake, tmp_path, "--max-frames", "1")
    row = check(card, "frames_repeat_from_cache")
    assert (row["status"] == "pass") is passes, row


def test_the_scorecard_records_what_the_crawler_was_doing(fake, tmp_path):
    fake.crawler_state = "running"
    _code, card = run(fake, tmp_path, "--max-frames", "1")
    assert card["crawler"]["start"] == card["crawler"]["end"] == {"state": "running", "items_per_minute": 3.5}


@pytest.mark.parametrize(("body", "words"), [
    (b"not a picture" * 200, "not a known picture format"),
    (make_jpeg(w=300)[:-2], "cut short"),
    (make_jpeg(w=800, h=480), "px high"),
    (make_jpeg(w=300, black=True), "blank or undecodable"),
    (make_jpeg(w=240), "does not have the shape of the crop"),
])
def test_the_cropped_replacement_gets_the_same_picture_checks(fake, tmp_path, body, words):
    if "blank" in words and rm.pillow() is None:
        pytest.skip("Pillow is not installed")
    fake.frame_mode, fake.crop_states, fake.cropped_body = "cropped", ["unknown", "cropped"], body
    _code, card = run(fake, tmp_path, "--max-frames", "1")
    row = check(card, "frames_repeat_from_cache")
    assert row["status"] == "fail" and any(words in e for e in row["evidence"]), row


def test_changed_bytes_under_the_same_etag_fail_even_when_the_crop_was_found(fake, tmp_path):
    fake.frame_mode, fake.crop_states, fake.cropped_etag = "cropped", ["unknown", "cropped"], '"abc"'
    _code, card = run(fake, tmp_path, "--max-frames", "1")
    row = check(card, "frames_repeat_from_cache")
    assert row["status"] == "fail" and any("different picture" in e for e in row["evidence"]), row
