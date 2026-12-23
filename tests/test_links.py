"""Share links: names, the SigV4 signer, upload and delete against a fake bucket, the route, and the delete queue.

The fake bucket checks every request the way a real one does: it recomputes the signature from what it received and
the secret it was given, and compares the body with the payload hash the request claims."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import re
import socket
import sqlite3
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from PIL import Image

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import history, links
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher

KEY_ID = "AKIDEXAMPLE0000000001"
SECRET = "s3cr3t-key-that-must-never-leak-9f2c1d"
BUCKET = "links-bucket"
ENDPOINT = "https://storage.example"
PUBLIC = "https://links.example"


def gif_bytes(color=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 36), color).save(out, "GIF")
    return out.getvalue()


# --- a bucket that checks signatures -------------------------------------------------------------------------------

class FakeBucket:
    """Stands in for the bucket. `handle` answers like S3 does: 200 and 204 on success, 403 on a bad signature."""

    def __init__(self, secret: str = SECRET, key_id: str = KEY_ID, bucket: str = BUCKET) -> None:
        self.secret, self.key_id, self.bucket = secret, key_id, bucket
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.requests: list[httpx.Request] = []
        self.fail_next = 0              # answer 500 to this many requests
        self.down = False               # refuse every connection

    def verify(self, request: httpx.Request, body: bytes) -> str | None:
        """None when the signature is right, otherwise what is wrong."""
        auth = request.headers.get("authorization", "")
        m = re.fullmatch(r"AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/auto/s3/aws4_request, "
                         r"SignedHeaders=([a-z0-9;\-]+), Signature=([0-9a-f]{64})", auth)
        if not m:
            return "no usable Authorization header"
        key_id, day, signed, given = m.groups()
        if key_id != self.key_id:
            return "unknown key"
        stamp = request.headers["x-amz-date"]
        if not stamp.startswith(day):
            return "date mismatch"
        claimed = request.headers["x-amz-content-sha256"]
        if claimed != hashlib.sha256(body).hexdigest():
            return "payload hash does not match the body"
        headers = {name: request.headers[name] for name in signed.split(";")}
        _, expected = links.signature(method=request.method, path=request.url.raw_path.decode().split("?")[0],
                                      query=request.url.query.decode(), headers=headers, payload_hash=claimed,
                                      region="auto", service="s3", secret=self.secret, stamp=stamp)
        return None if expected == given else "signature does not match"

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        self.requests.append(request)
        if self.fail_next:
            self.fail_next -= 1
            return httpx.Response(500)
        body = request.read()
        problem = self.verify(request, body)
        if problem:
            return httpx.Response(403, text=problem)
        prefix = f"/{self.bucket}/"
        path = request.url.path
        if not path.startswith(prefix):
            return httpx.Response(404)
        key = path[len(prefix):]
        if request.method == "PUT":
            self.objects[key] = (body, request.headers.get("content-type", ""))
            return httpx.Response(200)
        if request.method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(405)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def link_config(**over) -> links.LinkConfig:
    values = dict(endpoint=ENDPOINT, bucket=BUCKET, key_id=KEY_ID, public_url=PUBLIC, secret=SECRET)
    values.update(over)
    return links.LinkConfig(**values)


def turn_on(con) -> None:
    for name, value in (("links_endpoint", ENDPOINT), ("links_bucket", BUCKET), ("links_key_id", KEY_ID),
                        ("links_secret", SECRET), ("links_public_url", PUBLIC)):
        settings.set(con, name, value)


# --- the signer ---------------------------------------------------------------------------------------------------

EXAMPLE_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"      # the documented example key of the AWS guide
EMPTY = hashlib.sha256(b"").hexdigest()


def test_the_signer_matches_the_published_aws_get_object_example():
    names, sig = links.signature(
        method="GET", path="/test.txt", query="",
        headers={"Host": "examplebucket.s3.amazonaws.com", "Range": "bytes=0-9", "x-amz-content-sha256": EMPTY,
                 "x-amz-date": "20130524T000000Z"},
        payload_hash=EMPTY, region="us-east-1", service="s3", secret=EXAMPLE_SECRET, stamp="20130524T000000Z")
    assert names == "host;range;x-amz-content-sha256;x-amz-date"
    assert sig == "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"


def test_the_signer_matches_the_published_aws_put_object_example():
    body = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
    names, sig = links.signature(
        method="PUT", path="/test$file.text", query="",
        headers={"Date": "Fri, 24 May 2013 00:00:00 GMT", "Host": "examplebucket.s3.amazonaws.com",
                 "x-amz-date": "20130524T000000Z", "x-amz-storage-class": "REDUCED_REDUNDANCY",
                 "x-amz-content-sha256": body},
        payload_hash=body, region="us-east-1", service="s3", secret=EXAMPLE_SECRET, stamp="20130524T000000Z")
    assert names == "date;host;x-amz-content-sha256;x-amz-date;x-amz-storage-class"
    assert sig == "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"


def test_the_signer_matches_the_published_aws_query_example():
    _, sig = links.signature(
        method="GET", path="/", query="lifecycle",
        headers={"Host": "examplebucket.s3.amazonaws.com", "x-amz-content-sha256": EMPTY,
                 "x-amz-date": "20130524T000000Z"},
        payload_hash=EMPTY, region="us-east-1", service="s3", secret=EXAMPLE_SECRET, stamp="20130524T000000Z")
    assert sig == "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"


# --- names --------------------------------------------------------------------------------------------------------

def test_the_word_list_is_the_eff_large_list_without_dashes():
    assert len(links.WORDS) == 7775                                  # 7,776 in the file; "yo-yo" and "yoyo" meet without the dash
    assert len(set(links.WORDS)) == len(links.WORDS) and list(links.WORDS) == sorted(links.WORDS)
    assert all(re.fullmatch(r"[a-z]{3,9}", w) for w in links.WORDS)
    assert "dropdown" in links.WORDS and "yoyo" in links.WORDS
    assert len(set(links.ALPHABET)) == 32 and links.ALPHABET == "0123456789abcdefghjkmnpqrstvwxyz"


def test_the_vendored_word_file_is_the_one_that_was_checked():
    """The file is pinned, so a changed word cannot slip into names unreviewed. Its words (before the dashes of four
    of them are dropped) are sorted and unique and there are 7,776 of them, one per roll of five dice."""
    raw = links.WORD_FILE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "addd35536511597a02fa0a9ff1e5284677b8883b83e986e43f15a3db996b903e"
    words = [line.split("	")[1] for line in raw.decode("utf-8").splitlines() if line.strip()]
    assert len(words) == 7776 and len(set(words)) == 7776 and words == sorted(words)
    # dropping the dash of "yo-yo" meets the list's own "yoyo"; the loaded list keeps that word once
    assert [w for w, n in Counter(w.replace("-", "") for w in words).items() if n > 1] == ["yoyo"]


def test_a_name_has_the_shape_the_worker_accepts():
    for _ in range(300):
        name = links.new_name()
        key = links.object_key(name, "gif")
        assert re.fullmatch(r"[a-z0-9]{14,64}\.gif", key), key
        assert links.NAME_SHAPE.fullmatch(name.lower())
        assert re.fullmatch(r"(?:[A-Z][a-z]{2,8}){2}[0-9a-hjkmnp-tv-z]{8}", name), name


def test_a_name_is_shown_with_capitals_and_stored_in_lowercase():
    name = links.new_name()
    assert name != name.lower() and name[0].isupper()
    assert links.object_key(name, "mp4") == name.lower() + ".mp4"
    assert links.public_link(link_config(), name, "gif") == f"{PUBLIC}/{name}.gif"


def test_only_the_secrets_module_feeds_a_name():
    source = Path(links.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert "random" not in imported and "time" not in imported and "uuid" not in imported
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "new_name")
    used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert "secrets" in used
    assert not used & {"random", "time", "uuid", "hashlib", "hash", "id", "datetime", "os", "urandom", "getrandbits"}, used
    assert {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
            and n.value.id == "secrets"} == {"choice"}


def test_ten_thousand_names_never_repeat_and_the_tail_uses_the_whole_alphabet():
    names = [links.new_name() for _ in range(10_000)]
    assert len({n.lower() for n in names}) == 10_000
    seen = [set() for _ in range(links.TAIL)]
    for name in names:
        for position, char in enumerate(name[-links.TAIL:]):
            seen[position].add(char)
    for position, chars in enumerate(seen):
        assert chars == set(links.ALPHABET), (position, set(links.ALPHABET) - chars)
    firsts = Counter(n[:3] for n in names)
    assert len(firsts) > 500                         # the first word is spread over the list, not stuck on a few


def test_a_name_with_a_blocked_substring_is_drawn_again(monkeypatch):
    draws = iter(["fuck", "ember", *"0" * 8,                   # blocked
                  "lagoon", "river", *"1" * 8])               # fine
    monkeypatch.setattr(links.secrets, "choice", lambda _seq: next(draws))
    assert links.new_name() == "LagoonRiver11111111"


def test_a_blocked_substring_across_the_word_boundary_is_caught(monkeypatch):
    draws = iter(["shi", "tty", *"2" * 8, "lagoon", "river", *"3" * 8])
    monkeypatch.setattr(links.secrets, "choice", lambda _seq: next(draws))
    assert links.new_name() == "LagoonRiver33333333"


# --- the five settings --------------------------------------------------------------------------------------------

def test_links_are_off_until_all_five_settings_are_set(con):
    assert links.load(con) is None and not links.enabled(con)
    for name in ("links_endpoint", "links_bucket", "links_key_id", "links_secret"):
        settings.set(con, name, {"links_endpoint": ENDPOINT, "links_bucket": BUCKET, "links_key_id": KEY_ID,
                                 "links_secret": SECRET}[name])
        assert not links.enabled(con), name
    settings.set(con, "links_public_url", PUBLIC)
    assert links.enabled(con)


@pytest.mark.parametrize("name, value", [
    ("links_endpoint", "http://storage.example"), ("links_endpoint", "https://storage.example/bucket"),
    ("links_endpoint", "https://user:pw@storage.example"), ("links_endpoint", "ftp://storage.example"),
    ("links_endpoint", "storage.example"), ("links_endpoint", "https://storage.example?x=1"),
    ("links_public_url", "http://links.example"), ("links_public_url", "https://links.example/a"),
    ("links_bucket", "UPPER"), ("links_bucket", "a"), ("links_bucket", "has space"), ("links_bucket", "a/b"),
    ("links_key_id", "has space"), ("links_secret", "has space"), ("links_secret", "x" * 400)])
def test_a_bad_value_is_refused_with_a_sentence_that_does_not_repeat_it(con, name, value):
    with pytest.raises(ValueError) as e:
        settings.set(con, name, value)
    assert value not in str(e.value) or len(value) < 4
    assert len(str(e.value).split()) <= 20


def test_good_values_are_cleaned_and_stored(con):
    settings.set(con, "links_endpoint", " https://Storage.Example:443/ ")
    settings.set(con, "links_public_url", "https://links.example/")
    settings.set(con, "links_endpoint", "https://storage.example:8443")
    assert settings.get(con, "links_public_url") == "https://links.example"
    assert settings.get(con, "links_endpoint") == "https://storage.example:8443"
    settings.set(con, "links_endpoint", "")                 # empty is allowed: it turns the feature off
    assert settings.get(con, "links_endpoint") == ""


def test_the_secret_is_never_in_all_or_in_a_repr(con):
    settings.set(con, "links_secret", SECRET)
    everything = settings.all(con)
    assert "links_secret" not in everything and everything["links_secret_set"] is True
    assert SECRET not in repr(everything)
    turn_on(con)
    assert SECRET not in repr(links.load(con))


# --- upload and delete against a fake bucket ----------------------------------------------------------------------

def test_upload_sends_the_file_its_type_and_nothing_else():
    bucket = FakeBucket()
    data = gif_bytes()
    links.upload(link_config(), "ember.gif", data, "image/gif", transport=bucket.transport())
    assert bucket.objects == {"ember.gif": (data, "image/gif")}
    (request,) = bucket.requests
    assert request.method == "PUT" and request.url.path == f"/{BUCKET}/ember.gif"
    assert request.headers["user-agent"] == links.USER_AGENT
    assert {k.lower() for k in request.headers} == {"host", "content-type", "content-length", "x-amz-content-sha256",
                                                    "x-amz-date", "authorization", "user-agent",
                                                    "accept", "accept-encoding", "connection"}      # the last three: the HTTP client's own
    assert SECRET not in str(request.headers) and SECRET.encode() not in request.content


def test_a_wrong_secret_is_refused_by_the_bucket_with_one_plain_sentence():
    bucket = FakeBucket()
    with pytest.raises(links.LinkFailed) as e:
        links.upload(link_config(secret="a-different-secret"), "x.gif", b"gif", "image/gif", transport=bucket.transport())
    assert str(e.value) == "The bucket refused the key." and bucket.objects == {}


def test_a_failing_bucket_and_an_unreachable_one_both_raise_a_plain_sentence():
    bucket = FakeBucket()
    bucket.fail_next = 2
    with pytest.raises(links.LinkFailed, match="did not take the file"):
        links.upload(link_config(), "x.gif", b"gif", "image/gif", transport=bucket.transport())
    bucket.down = True
    with pytest.raises(links.LinkFailed, match="Could not reach the bucket"):
        links.upload(link_config(), "x.gif", b"gif", "image/gif", transport=bucket.transport())


def test_one_retry_on_a_connection_error_and_no_more():
    bucket = FakeBucket()
    calls = []
    inner = bucket.handle

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("reset")
        return inner(request)
    links.upload(link_config(), "x.gif", b"gif", "image/gif", transport=httpx.MockTransport(flaky))
    assert len(calls) == 2 and "x.gif" in bucket.objects
    calls.clear()

    def dead(request):
        calls.append(1)
        raise httpx.ConnectError("down")
    with pytest.raises(links.LinkFailed):
        links.upload(link_config(), "y.gif", b"gif", "image/gif", transport=httpx.MockTransport(dead))
    assert len(calls) == 2


def test_delete_removes_the_object_and_counts_a_missing_one_as_gone():
    bucket = FakeBucket()
    links.upload(link_config(), "x.gif", b"gif", "image/gif", transport=bucket.transport())
    assert links.delete_object(link_config(), "x.gif", transport=bucket.transport()) is True
    assert bucket.objects == {}
    assert links.delete_object(link_config(), "x.gif", transport=bucket.transport()) is True
    assert links.delete_object(link_config(secret="wrong"), "x.gif", transport=bucket.transport()) is False


def test_the_upload_works_over_a_real_socket_too():
    bucket = FakeBucket()

    class Handler(BaseHTTPRequestHandler):
        def _go(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            request = httpx.Request(self.command, f"http://{self.headers['host']}{self.path}", headers=dict(self.headers.items()),
                                    content=body)
            answer = bucket.handle(request)
            self.send_response(answer.status_code)
            self.send_header("content-length", "0")
            self.end_headers()
        do_PUT = do_DELETE = _go

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        cfg = link_config(endpoint=f"http://127.0.0.1:{server.server_address[1]}")
        links.upload(cfg, "real.gif", b"GIF89a", "image/gif")
        assert bucket.objects["real.gif"][0] == b"GIF89a"
        assert links.delete_object(cfg, "real.gif") is True and bucket.objects == {}
    finally:
        server.shutdown()
        server.server_close()


class MisbehavingBucket:
    """A real socket server that answers badly. `mode` is "endless" (a status line, then body bytes without end) or
    "drip" (the status line one byte at a time, never finished). It gives up after `limit` seconds so a test that does
    not cut it off ends anyway. `close` stops it at the end of a test."""

    def __init__(self, mode: str, limit: float = 60.0) -> None:
        self.mode, self.limit, self.sent = mode, limit, 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self._stop = threading.Event()
        self.endpoint = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self._stop.set()

    def _serve(self) -> None:
        conn, _ = self.sock.accept()
        conn.settimeout(5)
        try:
            seen = b""
            while b"\r\n\r\n" not in seen:
                seen += conn.recv(65536)
            head, _, rest = seen.partition(b"\r\n\r\n")
            m = re.search(rb"content-length: (\d+)", head, re.I)
            want = int(m.group(1)) - len(rest) if m else 0
            while want > 0:
                want -= len(conn.recv(min(want, 65536)))
            end = time.monotonic() + self.limit
            if self.mode == "endless":
                conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 99999999999\r\n\r\n")
                while time.monotonic() < end and not self._stop.is_set():
                    conn.sendall(b"x" * 65536)
                    self.sent += 65536
            else:
                for byte in b"HTTP/1.1 200 OK\r\nx-slow: " + b"y" * 1000:
                    if time.monotonic() >= end or self._stop.is_set():
                        break
                    conn.sendall(bytes([byte]))
                    time.sleep(0.05)
        except OSError:
            pass
        finally:
            conn.close()
            self.sock.close()


@pytest.fixture
def misbehaving():
    """Makes misbehaving buckets and stops every one at the end of the test."""
    made = []

    def make(mode: str) -> MisbehavingBucket:
        made.append(MisbehavingBucket(mode))
        return made[-1]
    yield make
    for server in made:
        server.close()


def test_an_endless_answer_body_is_never_read(misbehaving):
    server = misbehaving("endless")
    started = time.monotonic()
    links.upload(link_config(endpoint=server.endpoint), "a.gif", b"GIF89a", "image/gif", deadline=1.0)
    assert time.monotonic() - started < 5.0                 # the status is enough; the body is dropped unread
    assert server.sent < 8 * 1024 * 1024


def test_an_endless_answer_to_a_delete_returns_too(misbehaving):
    server = misbehaving("endless")
    started = time.monotonic()
    assert links.delete_object(link_config(endpoint=server.endpoint), "a.gif", deadline=1.0) is True
    assert time.monotonic() - started < 5.0 and server.sent < 8 * 1024 * 1024


def test_a_slow_drip_answer_is_cut_off_at_the_deadline(misbehaving):
    server = misbehaving("drip")
    started = time.monotonic()
    with pytest.raises(links.LinkFailed):
        links.upload(link_config(endpoint=server.endpoint), "a.gif", b"GIF89a", "image/gif", deadline=0.5)
    assert time.monotonic() - started < 5.0
    started = time.monotonic()
    server = misbehaving("drip")
    assert links.delete_object(link_config(endpoint=server.endpoint), "a.gif", deadline=0.5) is False
    assert time.monotonic() - started < 5.0


# --- history: the link of a saved piece, and the end of it --------------------------------------------------------

@pytest.fixture
def home(tmp_path, con):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    return con, cfg


def keep_gif(con, cfg, color=(200, 30, 30)) -> int:
    return history.save(con, cfg, kind="clip", title="A gif", item_id=None, params={}, data=gif_bytes(color), mime="image/gif")


def test_the_first_call_uploads_and_stores_the_name_and_the_next_returns_the_same_link(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    first = history.link(con, cfg, saved, transport=bucket.transport())
    assert re.fullmatch(rf"{re.escape(PUBLIC)}/(?:[A-Z][a-z]+){{2}}[0-9a-z]{{8}}\.gif", first), first
    stored = con.execute("SELECT link_name FROM saved WHERE id = ?", (saved,)).fetchone()[0]
    assert first == f"{PUBLIC}/{stored}.gif"
    assert list(bucket.objects) == [stored.lower() + ".gif"]
    again = history.link(con, cfg, saved, transport=bucket.transport())
    assert again == first and len(bucket.requests) == 1               # nothing uploaded the second time


def test_the_object_holds_the_saved_file_and_nothing_about_the_piece(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    con.execute("UPDATE saved SET title = 'Private Title', params = '{\"caption\": \"secret words\"}'")
    history.link(con, cfg, saved, transport=bucket.transport())
    (request,) = bucket.requests
    wire = str(request.headers) + str(request.url)
    name = con.execute("SELECT link_name FROM saved WHERE id = ?", (saved,)).fetchone()[0]
    assert "Private" not in wire and "secret words" not in wire
    assert request.url.path == f"/{BUCKET}/{name.lower()}.gif"        # the path is the random name and nothing else
    body, content_type = next(iter(bucket.objects.values()))
    assert body == (cfg.saved_dir / f"{saved}.gif").read_bytes() and content_type == "image/gif"


def test_a_failed_upload_stores_no_name(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    bucket.down = True
    saved = keep_gif(con, cfg)
    with pytest.raises(links.LinkFailed):
        history.link(con, cfg, saved, transport=bucket.transport())
    assert con.execute("SELECT link_name FROM saved WHERE id = ?", (saved,)).fetchone()[0] is None
    bucket.down = False
    assert history.link(con, cfg, saved, transport=bucket.transport()).startswith(PUBLIC)


def test_off_and_unknown_are_told_apart(home):
    con, cfg = home
    saved = keep_gif(con, cfg)
    with pytest.raises(links.LinksOff):
        history.link(con, cfg, saved)
    turn_on(con)
    with pytest.raises(KeyError):
        history.link(con, cfg, 9999)


def test_removing_the_piece_deletes_the_object(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    keeper, doomed = keep_gif(con, cfg, (1, 2, 3)), keep_gif(con, cfg, (9, 9, 9))
    history.link(con, cfg, keeper, transport=bucket.transport())
    history.link(con, cfg, doomed, transport=bucket.transport())
    assert len(bucket.objects) == 2
    assert history.delete(con, cfg, doomed, transport=bucket.transport(), flush=True) is True
    assert len(bucket.objects) == 1
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0
    assert con.execute("SELECT link_name FROM saved WHERE id = ?", (keeper,)).fetchone()[0].lower() + ".gif" in bucket.objects


def test_a_piece_without_a_link_deletes_with_no_request(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    assert history.delete(con, cfg, saved, transport=bucket.transport(), flush=True) is True and bucket.requests == []


def test_a_failed_object_delete_still_removes_the_row_and_is_retried_at_the_next_delete(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    first, second = keep_gif(con, cfg, (1, 1, 1)), keep_gif(con, cfg, (2, 2, 2))
    history.link(con, cfg, first, transport=bucket.transport())
    history.link(con, cfg, second, transport=bucket.transport())
    bucket.down = True
    assert history.delete(con, cfg, first, transport=bucket.transport(), flush=True) is True
    assert con.execute("SELECT COUNT(*) FROM saved WHERE id = ?", (first,)).fetchone()[0] == 0     # the row is gone
    assert len(bucket.objects) == 2 and con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1
    bucket.down = False
    assert history.delete(con, cfg, second, transport=bucket.transport(), flush=True) is True                    # the next delete
    assert bucket.objects == {} and con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


def test_the_list_is_worked_through_at_start(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    bucket.down = True
    history.delete(con, cfg, saved, transport=bucket.transport(), flush=True)
    assert links.flush_deletes(con, transport=bucket.transport()) == 1        # still down: it stays on the list
    bucket.down = False
    assert links.flush_deletes(con, transport=bucket.transport()) == 0
    assert bucket.objects == {}


def test_a_dead_bucket_costs_one_failed_request_per_pass_not_one_per_waiting_object(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = [keep_gif(con, cfg, (n, n, n)) for n in (1, 2, 3)]
    for s in saved:
        history.link(con, cfg, s, transport=bucket.transport())
    bucket.fail_next = 0
    calls = []
    def refuse(request):
        calls.append(request.method)
        raise httpx.ConnectError("refused")
    dead = httpx.MockTransport(refuse)
    for s in saved:
        history.delete(con, cfg, s, transport=dead, flush=True)
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 3
    assert len(calls) == 3 * 2                    # each delete tried its own object (twice: one retry), nothing more
    assert links.flush_deletes(con, transport=dead) == 3 and len(calls) == 3 * 2 + 2


def test_a_link_is_never_handed_out_under_another_bucket(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    first = history.link(con, cfg, saved, transport=bucket.transport())
    settings.set(con, "links_bucket", "other-bucket")
    other = FakeBucket(bucket="other-bucket")
    second = history.link(con, cfg, saved, transport=other.transport())
    assert second != first and len(other.objects) == 1                          # uploaded again, to where it is served from
    assert history.link(con, cfg, saved, transport=other.transport()) == second and len(other.requests) == 1


def test_an_object_of_another_bucket_stays_on_the_list_and_is_deleted_when_the_settings_match_again(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    settings.set(con, "links_bucket", "other-bucket")
    other = FakeBucket(bucket="other-bucket")
    assert history.delete(con, cfg, saved, transport=other.transport(), flush=True) is True
    assert other.requests == [] and len(bucket.objects) == 1                    # nothing sent to the wrong bucket
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1  # and nothing forgotten
    assert links.flush_deletes(con, transport=other.transport()) == 1 and other.requests == []
    settings.set(con, "links_bucket", BUCKET)                                   # the owner switches back
    assert links.flush_deletes(con, transport=bucket.transport()) == 0
    assert bucket.objects == {}


def test_a_changed_public_address_does_not_stop_the_delete(home):
    """The key belongs to the endpoint and the bucket; the public address is only where the Worker answers."""
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    settings.set(con, "links_public_url", "https://moved.example")
    assert history.delete(con, cfg, saved, transport=bucket.transport(), flush=True) is True
    assert bucket.objects == {} and con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


def test_a_404_on_delete_clears_the_entry_and_another_answer_keeps_it(home):
    con, _ = home
    turn_on(con)
    con.execute("INSERT INTO link_deletes(object_key, target) VALUES ('gone.gif', ?)", (links.target(link_config()),))
    assert links.flush_deletes(con, transport=httpx.MockTransport(lambda r: httpx.Response(404))) == 0
    con.execute("INSERT INTO link_deletes(object_key, target) VALUES ('stuck.gif', ?)", (links.target(link_config()),))
    assert links.flush_deletes(con, transport=httpx.MockTransport(lambda r: httpx.Response(403))) == 1


def test_a_link_replaced_after_the_bucket_changed_queues_the_old_object(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    (old_key,) = bucket.objects
    old_target = links.target(links.load(con))
    settings.set(con, "links_bucket", "other-bucket")
    other = FakeBucket(bucket="other-bucket")
    history.link(con, cfg, saved, transport=other.transport())
    assert [tuple(r) for r in con.execute("SELECT object_key, target FROM link_deletes")] == [(old_key, old_target)]
    settings.set(con, "links_bucket", BUCKET)                                   # the owner switches back
    assert links.flush_deletes(con, transport=bucket.transport()) == 0 and bucket.objects == {}


def test_delete_only_queues_unless_asked_to_flush(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    before = len(bucket.requests)
    assert history.delete(con, cfg, saved, transport=bucket.transport()) is True
    assert len(bucket.requests) == before and len(bucket.objects) == 1          # no network call
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1


def test_a_file_over_the_size_limit_is_not_uploaded(home, monkeypatch):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    monkeypatch.setattr(history, "MAX_SHARE_BYTES", 10)
    with pytest.raises(links.LinkFailed, match="too large"):
        history.link(con, cfg, saved, transport=bucket.transport())
    assert bucket.requests == [] and con.execute("SELECT link_name FROM saved WHERE id = ?", (saved,)).fetchone()[0] is None


async def test_start_up_works_through_the_list_in_the_background(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    bucket = FakeBucket()
    for run in (1, 2):
        app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
        app.state.links_transport = bucket.transport()
        async with app.router.lifespan_context(app):
            if run == 1:
                turn_on(app.state.con)
                saved = keep_gif(app.state.con, cfg)
                history.link(app.state.con, cfg, saved, transport=bucket.transport())
                bucket.down = True
                history.delete(app.state.con, cfg, saved, transport=bucket.transport(), flush=True)
                assert len(bucket.objects) == 1
                bucket.down = False
            else:
                await app.state.media_links_retry
                assert bucket.objects == {} and app.state.con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


def test_the_list_waits_while_links_are_turned_off(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    bucket.down = True
    history.delete(con, cfg, saved, transport=bucket.transport(), flush=True)
    settings.set(con, "links_secret", "")
    bucket.down = False
    before = len(bucket.requests)
    assert links.flush_deletes(con, transport=bucket.transport()) == 1 and len(bucket.requests) == before


def test_a_row_is_removed_in_one_place_only():
    """Pruning (the editor's save-on-make) and delete share one removal function, which queues the object."""
    source = Path(history.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"DELETE FROM saved\b", source)) == 1
    tree = ast.parse(source)
    owner = next(f for f in tree.body if isinstance(f, ast.FunctionDef) and "DELETE FROM saved " in ast.unparse(f))
    assert owner.name == "_remove_row"
    assert "link_deletes" in ast.unparse(owner)


def test_a_link_made_while_the_piece_was_removed_is_not_left_in_the_bucket(home, monkeypatch):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    real_upload = links.upload

    def upload_then_remove(*args, **kw):
        real_upload(*args, **kw)
        con.execute("DELETE FROM saved WHERE id = ?", (saved,))        # the piece goes while the file is on its way
    monkeypatch.setattr(links, "upload", upload_then_remove)
    with pytest.raises(KeyError):
        history.link(con, cfg, saved, transport=bucket.transport())
    assert bucket.objects == {}


def _listed(con) -> list[str]:
    return [r[0] for r in con.execute("SELECT object_key FROM link_deletes")]


def test_a_failed_name_store_leaves_the_object_on_the_list_and_the_next_flush_deletes_it(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    con.execute("CREATE TRIGGER no_name BEFORE UPDATE OF link_name ON saved BEGIN SELECT RAISE(ABORT, 'database is locked'); END")
    with pytest.raises(sqlite3.DatabaseError):
        history.link(con, cfg, saved, transport=bucket.transport())
    (key,) = bucket.objects                                   # the object arrived and is public
    assert _listed(con) == [key]                              # and something tracks it
    con.execute("DROP TRIGGER no_name")
    assert links.flush_deletes(con, transport=bucket.transport()) == 0
    assert bucket.objects == {} and _listed(con) == []


def test_a_normal_link_leaves_nothing_on_the_list_and_the_object_in_place(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    assert _listed(con) == [] and len(bucket.objects) == 1
    assert links.flush_deletes(con, transport=bucket.transport()) == 0 and len(bucket.objects) == 1


def test_an_entry_for_an_object_that_never_arrived_is_cleared_by_the_next_flush(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    bucket.down = True
    saved = keep_gif(con, cfg)
    with pytest.raises(links.LinkFailed):
        history.link(con, cfg, saved, transport=bucket.transport())
    assert len(_listed(con)) == 1
    bucket.down = False
    assert links.flush_deletes(con, transport=bucket.transport()) == 0 and _listed(con) == []


def test_a_flush_during_the_upload_leaves_the_object_alone(home, monkeypatch):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    real_upload = links.upload
    seen = {}

    def upload_with_a_flush(*args, **kw):
        real_upload(*args, **kw)
        seen["left"] = links.flush_deletes(con, transport=bucket.transport())      # a flush while the link is unfinished
        seen["objects"] = len(bucket.objects)
    monkeypatch.setattr(links, "upload", upload_with_a_flush)
    history.link(con, cfg, saved, transport=bucket.transport())
    assert seen == {"left": 1, "objects": 1}
    assert [r.method for r in bucket.requests] == ["PUT"] and len(bucket.objects) == 1 and _listed(con) == []


def test_the_migration_adds_one_nullable_unique_column(con):
    cols = {r["name"]: r for r in con.execute("PRAGMA table_info(saved)")}
    assert cols["link_name"]["notnull"] == 0
    assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'saved_link_name' AND sql LIKE '%UNIQUE%'").fetchone()[0] == 1
    assert db.MIGRATIONS[2] == db.SCHEMA_V3


# --- the route ----------------------------------------------------------------------------------------------------

@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    bucket = FakeBucket()
    app.state.links_transport = bucket.transport()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app, bucket, cfg


def _saved(app, cfg) -> int:
    return keep_gif(app.state.con, cfg)


async def test_off_answers_409_and_sends_nothing(site):
    client, app, bucket, cfg = site
    saved = _saved(app, cfg)
    r = await client.post(f"/api/saved/{saved}/link")
    assert r.status_code == 409 and "error" in r.json() and bucket.requests == []


async def test_unknown_id_is_404(site):
    client, app, bucket, _ = site
    turn_on(app.state.con)
    assert (await client.post("/api/saved/424242/link")).status_code == 404
    assert bucket.requests == []


async def test_the_route_makes_the_link_once(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    first = await client.post(f"/api/saved/{saved}/link")
    assert first.status_code == 200 and first.json()["url"].startswith(PUBLIC + "/") and first.json()["url"].endswith(".gif")
    second = await client.post(f"/api/saved/{saved}/link")
    assert second.json() == first.json() and len(bucket.requests) == 1
    assert SECRET not in first.text


async def test_a_failed_upload_is_502_with_one_sentence_and_nothing_is_stored(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    bucket.down = True
    r = await client.post(f"/api/saved/{saved}/link")
    assert r.status_code == 502 and r.json() == {"error": "Could not reach the bucket.", "code": "bad_gateway"}
    assert app.state.con.execute("SELECT link_name FROM saved WHERE id = ?", (saved,)).fetchone()[0] is None
    assert SECRET not in r.text


async def test_removing_through_the_api_ends_the_link(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    assert len(bucket.objects) == 1
    assert (await client.delete(f"/api/saved/{saved}")).status_code == 204
    await asyncio.gather(*app.state.link_tasks)
    assert bucket.objects == {}


async def test_a_delete_does_not_wait_for_a_bucket_that_does_not_answer(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    await asyncio.gather(*app.state.link_tasks)     # the link's own flush, before the bucket changes
    gate = threading.Event()
    real = bucket.transport()
    def slow(request):
        gate.wait(timeout=20)
        return real.handle_request(request)
    app.state.links_transport = httpx.MockTransport(slow)
    assert (await client.delete(f"/api/saved/{saved}")).status_code == 204     # answered while the bucket is still stuck
    assert len(bucket.objects) == 1 and app.state.con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1
    gate.set()
    await asyncio.gather(*app.state.link_tasks)
    assert bucket.objects == {} and app.state.con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


async def test_the_flush_tasks_are_created_at_start_up_and_forgotten_when_done(site):
    client, app, _, cfg = site
    assert app.state.link_tasks == set()
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    # The link's flush is over, though not yet forgotten, a moment before the post returns or after: a delete in that
    # moment starts a second task. Wait for it, so that the delete's own task is the only one there can be.
    await asyncio.gather(*app.state.link_tasks)
    await client.delete(f"/api/saved/{saved}")
    assert len(app.state.link_tasks) in (0, 1)
    await asyncio.gather(*app.state.link_tasks)
    await asyncio.sleep(0)
    assert app.state.link_tasks == set()


async def test_shutdown_does_not_wait_for_a_flush_the_bucket_never_answers(site):
    from plexiac.web.media_wiring import cancel_media_work
    client, app, _, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    await asyncio.gather(*app.state.link_tasks)     # the link's own flush, before the bucket changes
    gate = threading.Event()
    app.state.links_transport = httpx.MockTransport(lambda request: (gate.wait(timeout=20), httpx.Response(204))[1])
    assert (await client.delete(f"/api/saved/{saved}")).status_code == 204
    running = set(app.state.link_tasks)
    assert len(running) == 1 and not next(iter(running)).done()
    try:
        await asyncio.wait_for(cancel_media_work(app), timeout=5)
    finally:
        gate.set()
    assert all(t.done() for t in running) and app.state.link_tasks == set()


async def _wait_for(event: threading.Event, seconds: float = 30.0) -> None:
    """Wait until a worker thread sets `event`, without blocking the loop."""
    end = time.monotonic() + seconds
    while not event.is_set():
        assert time.monotonic() < end, "the worker never got there"
        await asyncio.sleep(0.005)


async def test_twenty_requests_while_the_bucket_is_stuck_start_one_flush_and_one_more_after_it(site, monkeypatch):
    client, app, _, cfg = site
    turn_on(app.state.con)
    ids = [_saved(app, cfg) for _ in range(20)]
    gate, entered, second, calls = threading.Event(), threading.Event(), threading.Event(), []
    real = links.flush_deletes

    def stuck(*args, **kw):
        calls.append(1)
        (entered if len(calls) == 1 else second).set()
        gate.wait(timeout=20)
        return real(*args, **kw)
    monkeypatch.setattr(links, "flush_deletes", stuck)
    try:
        for saved in ids:
            assert (await client.delete(f"/api/saved/{saved}")).status_code == 204
        await _wait_for(entered)                               # the worker thread is inside `stuck`, however slow the machine
        await asyncio.sleep(0)
        assert len(calls) == 1 and len(app.state.link_tasks) == 1
    finally:
        gate.set()
    await _wait_for(second)                                    # the one more flush has started
    for _ in range(200):
        await asyncio.gather(*app.state.link_tasks)
        await asyncio.sleep(0)
        if not app.state.link_tasks:
            break
    assert len(calls) == 2                                     # the one that ran, and one more for the requests since


async def test_a_failing_flush_is_logged_once_without_the_name_or_the_secret(site, caplog):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    # the link schedules a flush of its own: let it end, or it may start late and fail as well, which logs a second line
    await asyncio.gather(*app.state.link_tasks)
    (key,) = bucket.objects
    # The start-up retry and the flush the link scheduled may not have run yet, or may still be running, when the post
    # returns. A flush reads the transport when it first runs and goes round again for a later delete: with the bucket's
    # it deletes the object (no failure is logged), with the one below it can fail twice. Both have to be over first.
    await app.state.media_links_retry
    await asyncio.gather(*app.state.link_tasks)
    def explode(request):
        raise RuntimeError(f"boom {key} {SECRET}")
    app.state.links_transport = httpx.MockTransport(explode)
    with caplog.at_level("WARNING"):
        await client.delete(f"/api/saved/{saved}")
        await asyncio.gather(*app.state.link_tasks, return_exceptions=True)
        for _ in range(50):                                   # the done callback runs on the next loop turn
            if not app.state.link_tasks:
                break
            await asyncio.sleep(0.01)
    flush_records = [r for r in caplog.records if "link" in r.getMessage()]
    assert len(flush_records) == 1
    assert key not in caplog.text and key.split(".")[0] not in caplog.text and SECRET not in caplog.text


def test_a_piece_removed_while_links_are_off_is_finished_once_they_are_back(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    settings.set(con, "links_secret", "")                                      # "Forget secret"
    before = len(bucket.requests)
    assert history.delete(con, cfg, saved, transport=bucket.transport(), flush=True) is True
    assert len(bucket.requests) == before and len(bucket.objects) == 1         # nothing can be sent without the key
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1
    settings.set(con, "links_secret", SECRET)
    assert links.flush_deletes(con, transport=bucket.transport()) == 0
    assert bucket.objects == {}


async def test_a_client_may_send_back_what_it_read_from_the_settings(site):
    client, _, _, _ = site
    await client.put("/api/settings", json={"links_secret": SECRET})
    got = (await client.get("/api/settings")).json()
    r = await client.put("/api/settings", json=got)
    assert r.status_code == 200 and r.json()["links_secret_set"] is True


async def test_a_cross_site_request_cannot_make_a_link(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    r = await client.post(f"/api/saved/{saved}/link", headers={"Origin": "https://elsewhere.example"})
    assert r.status_code == 403 and bucket.requests == []


async def test_the_secret_is_write_only_through_the_api(site):
    client, _, _, _ = site
    r = await client.put("/api/settings", json={"links_secret": SECRET, "links_bucket": BUCKET})
    assert r.status_code == 200 and SECRET not in r.text and r.json()["links_secret_set"] is True
    assert "links_secret" not in r.json()
    got = await client.get("/api/settings")
    assert SECRET not in got.text and got.json()["links_secret_set"] is True
    bad = await client.put("/api/settings", json={"links_secret": "has a space inside"})
    assert bad.status_code == 422 and "has a space inside" not in bad.text


async def test_the_secret_is_not_logged_by_a_failing_upload(site, caplog):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    bucket.fail_next = 2
    with caplog.at_level("DEBUG"):
        await client.post(f"/api/saved/{saved}/link")
    assert SECRET not in caplog.text and KEY_ID not in caplog.text


async def test_nothing_is_sent_when_links_are_off_even_for_a_delete(site):
    client, app, bucket, cfg = site
    saved = _saved(app, cfg)
    assert (await client.delete(f"/api/saved/{saved}")).status_code == 204
    assert bucket.requests == []


# --- clean-up of old pieces ends their links ---------------------------------------------------------------------

BIG = b"\0" * (20 * 1024 * 1024)


def keep_big(con, cfg) -> int:
    return history.save(con, cfg, kind="clip", title="A clip", item_id=None, params={}, data=BIG, mime="video/mp4")


def test_making_room_queues_the_pruned_pieces_object_in_the_same_transaction(home):
    con, cfg = home
    turn_on(con)
    settings.set(con, "saved_cap_mb", 50)
    bucket = FakeBucket()
    oldest = keep_big(con, cfg)
    history.link(con, cfg, oldest, transport=bucket.transport())
    (key,) = bucket.objects
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0
    newer = keep_big(con, cfg)
    history.link(con, cfg, newer, transport=bucket.transport())
    keep_big(con, cfg)                                              # full: the oldest is pruned to make room
    assert con.execute("SELECT id FROM saved WHERE id = ?", (oldest,)).fetchone() is None
    assert [r["object_key"] for r in con.execute("SELECT object_key FROM link_deletes")] == [key]
    links.flush_deletes(con, transport=bucket.transport())
    assert key not in bucket.objects and len(bucket.objects) == 1
    assert con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


async def test_a_save_that_prunes_a_linked_piece_ends_its_link_in_the_background(site):
    client, app, bucket, _ = site
    turn_on(app.state.con)
    settings.set(app.state.con, "saved_cap_mb", 50)
    first = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("a.mp4", BIG, "video/mp4")})
    second = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("b.mp4", BIG, "video/mp4")})
    assert (await client.post(f"/api/saved/{first.json()['id']}/link")).status_code == 200
    assert (await client.post(f"/api/saved/{second.json()['id']}/link")).status_code == 200
    assert len(bucket.objects) == 2
    third = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("c.mp4", BIG, "video/mp4")})
    assert third.status_code == 201
    await asyncio.gather(*app.state.link_tasks)
    assert len(bucket.objects) == 1
    assert app.state.con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 0


async def test_the_page_form_delete_ends_the_link_and_does_not_wait_for_the_bucket(site):
    client, app, bucket, cfg = site
    turn_on(app.state.con)
    saved = _saved(app, cfg)
    await client.post(f"/api/saved/{saved}/link")
    await asyncio.gather(*app.state.link_tasks)     # the link's own flush, before the bucket changes
    assert len(bucket.objects) == 1
    gate = threading.Event()
    real = bucket.transport()

    def slow(request):
        gate.wait(timeout=20)
        return real.handle_request(request)
    app.state.links_transport = httpx.MockTransport(slow)
    r = await client.post(f"/saved/{saved}/delete", data={"confirm": "yes"})
    assert r.status_code == 303                                         # answered while the bucket is stuck
    assert len(bucket.objects) == 1 and app.state.con.execute("SELECT COUNT(*) FROM link_deletes").fetchone()[0] == 1
    gate.set()
    await asyncio.gather(*app.state.link_tasks)
    assert bucket.objects == {}


def test_a_404_does_not_clear_an_upload_that_may_still_land_until_the_grace_period_is_over(home):
    con, cfg = home
    turn_on(con)
    saved = keep_gif(con, cfg)
    with pytest.raises(links.LinkFailed):                                       # cut off: the object may land later
        history.link(con, cfg, saved, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert len(_queued(con)) == 1
    not_there = httpx.MockTransport(lambda r: httpx.Response(404))
    assert links.flush_deletes(con, transport=not_there) == 1                   # a fresh entry stays for the next flush
    assert len(_queued(con)) == 1
    later = time.time() + links.UPLOAD_GRACE + 1
    assert links.flush_deletes(con, transport=not_there, now=later) == 0        # the same entry, after the grace period
    assert _queued(con) == []


def test_a_removed_piece_is_cleared_by_a_404_at_once(home):
    con, cfg = home
    turn_on(con)
    bucket = FakeBucket()
    saved = keep_gif(con, cfg)
    history.link(con, cfg, saved, transport=bucket.transport())
    history.delete(con, cfg, saved, transport=bucket.transport())
    assert links.flush_deletes(con, transport=httpx.MockTransport(lambda r: httpx.Response(404))) == 0


def _queued(con):
    return [r[0] for r in con.execute("SELECT object_key FROM link_deletes")]
