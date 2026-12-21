"""Share links: one saved file, uploaded to the owner's bucket under a random name, served from there.

The app only ever makes outgoing requests. It uploads a file the owner chose to share (PutObject), deletes it when the
piece is removed (DeleteObject), and builds the address `<public address>/<Name>.<ext>`. Nothing from the internet
reaches the app: the public address is served by a separate Worker (deploy/links-worker.js) that can read the bucket.

Off unless all five settings are filled in. When off, nothing here makes a request.

The signer is AWS Signature Version 4 written with the standard library, so there is no new dependency. A request
carries the file bytes and their content type and nothing else: no title, caption, id or other metadata, and a
neutral user agent. The secret is never logged, never put in a message and never in a repr.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from plexiac import settings
from plexiac.media import linknet

log = logging.getLogger("plexiac.links")

REGION = "auto"
SERVICE = "s3"
USER_AGENT = "s3-client"
ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"        # 32 characters, no i, l, o or u
TAIL = 8
WORD_FILE = Path(__file__).parent / "data" / "eff_large_wordlist.txt"
# A finished name that contains any of these is drawn again. Short on purpose: the tail is eight characters of a
# 32-character alphabet, so only a few strings can form by chance; the words come from a list EFF already screened.
BLOCKLIST = ("fuck", "shit", "cunt", "nigg", "fag", "rape", "cock", "dick", "slut", "whore", "twat", "piss", "tit",
             "nazi", "kike", "spic", "coon", "paki", "porn", "sex")
NAME_SHAPE = re.compile(r"^[a-z0-9]{14,64}$")        # what the Worker accepts before the extension
TIMEOUT = httpx.Timeout(10.0, read=30.0, write=60.0)
UPLOAD_DEADLINE = 120.0         # seconds for one upload, the largest allowed file included
DELETE_DEADLINE = 30.0
UPLOAD_GRACE = 600.0           # seconds a cut-off upload may still land; a 404 clears its deletion entry only after this
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class LinksOff(Exception):
    """Share links are not set up: one of the five settings is empty."""


class LinkFailed(Exception):
    """The bucket did not take the request. The message is one plain sentence and never holds a secret."""


@dataclass(frozen=True)
class LinkConfig:
    endpoint: str
    bucket: str
    key_id: str
    public_url: str
    secret: str = field(repr=False)


# --- the five settings ------------------------------------------------------------------------------------------

def _address(value: str, what: str) -> str:
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError(f"Enter {what} as a web address.") from None
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"Enter {what} starting with https://.")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError(f"Enter {what} with no path, user name or query.")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"https://{host}" + (f":{port}" if port not in (None, 443) else "")


def check_setting(name: str, value: str) -> str:
    """The value to store for one of the five settings, or ValueError with a plain sentence (never the value)."""
    value = value.strip()
    if len(value) > 300:
        raise ValueError("This is too long.")
    if name == "links_endpoint":
        return _address(value, "the bucket address")
    if name == "links_public_url":
        return _address(value, "the public address")
    if name == "links_bucket":
        if value and not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]", value):
            raise ValueError("A bucket name has 3 to 63 lowercase letters, digits, dots or dashes.")
        return value
    if value and not re.fullmatch(r"[\x21-\x7e]{1,256}", value):
        raise ValueError("This has a space or a character that is not allowed.")
    return value


def load(con) -> LinkConfig | None:
    """The settings as one object, or None when any of the five is empty."""
    values = {name: settings.get(con, name) for name in settings.LINK_KEYS}
    if not all(values.values()):
        return None
    return LinkConfig(values["links_endpoint"], values["links_bucket"], values["links_key_id"],
                      values["links_public_url"], values["links_secret"])


def target(cfg: LinkConfig) -> str:
    """Where a file uploaded under this configuration lives: stored with the name, compared before a link is reused."""
    return f"{cfg.endpoint}|{cfg.bucket}|{cfg.public_url}"


def same_store(stored: str, cfg: LinkConfig) -> bool:
    """True when a stored target names the bucket these settings reach. The key and secret belong to the endpoint and
    the bucket, so only those two are compared; the public address plays no part in deleting an object."""
    return stored.split("|", 2)[:2] == [cfg.endpoint, cfg.bucket]


def enabled(con) -> bool:
    return load(con) is not None


# --- names ------------------------------------------------------------------------------------------------------

def _load_words() -> tuple[str, ...]:
    words = set()
    for line in WORD_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            words.add(line.split("\t")[1].strip().lower().replace("-", ""))   # four words have a dash; a name has none
    return tuple(sorted(words))     # a set: "yo-yo" and "yoyo" are one word once the dash is gone (7,775 words)


WORDS = _load_words()


def new_name() -> str:
    """A link name as it is shown: two capitalised words and eight characters, like `EmberLagoon7kq2xm4p`.
    Stored and uploaded in lowercase. Every pick is made by the secrets module; nothing else feeds it."""
    while True:
        name = (secrets.choice(WORDS).capitalize() + secrets.choice(WORDS).capitalize()
                + "".join(secrets.choice(ALPHABET) for _ in range(TAIL)))
        if not any(bad in name.lower() for bad in BLOCKLIST):
            return name


def object_key(name: str, ext: str) -> str:
    return f"{name.lower()}.{ext}"


def public_link(cfg: LinkConfig, name: str, ext: str) -> str:
    return f"{cfg.public_url}/{name}.{ext}"


# --- AWS Signature Version 4 ------------------------------------------------------------------------------------

def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def _canonical_query(query: str) -> str:
    pairs = sorted((quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{k}={v}" for k, v in pairs)


def signature(*, method: str, path: str, query: str, headers: dict[str, str], payload_hash: str, region: str,
              service: str, secret: str, stamp: str) -> tuple[str, str]:
    """(signed header names, hex signature) for one request. `headers` holds exactly the headers to sign, `stamp` is
    the request time as 20130524T000000Z. S3 style: the path is encoded once and not normalised."""
    names = sorted(h.lower() for h in headers)
    lowered = {h.lower(): " ".join(v.split()) for h, v in headers.items()}
    canonical = "\n".join([method, quote(path, safe="/-_.~"), _canonical_query(query),
                           "".join(f"{n}:{lowered[n]}\n" for n in names), ";".join(names), payload_hash])
    day = stamp[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret).encode("utf-8"), day), region), service), "aws4_request")
    return ";".join(names), hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def _signed_headers(cfg: LinkConfig, method: str, key: str, payload_hash: str, content_type: str | None,
                    now: datetime | None = None) -> dict[str, str]:
    """The headers for one request to `<endpoint>/<bucket>/<key>`, Authorization included."""
    parts = urlsplit(cfg.endpoint)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    headers = {"host": parts.netloc, "x-amz-content-sha256": payload_hash, "x-amz-date": stamp}
    if content_type:
        headers["content-type"] = content_type
    path = f"/{cfg.bucket}/{key}"
    names, sig = signature(method=method, path=path, query="", headers=headers, payload_hash=payload_hash,
                           region=REGION, service=SERVICE, secret=cfg.secret, stamp=stamp)
    scope = f"{stamp[:8]}/{REGION}/{SERVICE}/aws4_request"
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={cfg.key_id}/{scope}, SignedHeaders={names}, Signature={sig}"
    headers["user-agent"] = USER_AGENT
    return headers


# --- upload and delete ------------------------------------------------------------------------------------------

def _send(cfg: LinkConfig, method: str, key: str, body: bytes, content_type: str | None,
          transport: httpx.BaseTransport | None, deadline: float) -> int:
    """One signed request; one retry when the connection fails. Returns the status code and nothing else: the answer
    is streamed, only its status line and headers are read, and the body is dropped unread. The whole call, retry
    included, ends within `deadline` seconds even when the other side keeps sending. Never raises anything that holds
    a header."""
    url = f"{cfg.endpoint}/{cfg.bucket}/{quote(key, safe='-_.~')}"
    payload_hash = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
    last = ""
    limit = linknet.Deadline(deadline)
    for _attempt in range(2):
        headers = _signed_headers(cfg, method, key, payload_hash, content_type)
        headers.pop("host")                                             # the client sets it from the address
        try:
            with httpx.Client(timeout=TIMEOUT, transport=transport or linknet.DeadlineTransport(limit), follow_redirects=False,
                              trust_env=False) as client,                     client.stream(method, url, content=body if body else None, headers=headers) as response:
                return response.status_code
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError) as e:
            last = type(e).__name__
        except httpx.HTTPError as e:                                    # a timeout while sending is not retried
            last = type(e).__name__
            break
        if limit.passed():
            break
    log.warning("links request failed: %s", last)
    raise LinkFailed("Could not reach the bucket.")


def upload(cfg: LinkConfig, key: str, data: bytes, content_type: str, *, transport: httpx.BaseTransport | None = None,
           deadline: float = UPLOAD_DEADLINE) -> None:
    """PutObject. Raises LinkFailed with one plain sentence when the bucket does not answer 2xx in time."""
    status = _send(cfg, "PUT", key, data, content_type, transport, deadline)
    if status // 100 != 2:
        log.warning("links upload answered %s", status)
        if status in (401, 403):
            raise LinkFailed("The bucket refused the key.")
        if status == 404:
            raise LinkFailed("The bucket was not found.")
        raise LinkFailed("The bucket did not take the file.")


def _delete_status(cfg: LinkConfig, key: str, transport: httpx.BaseTransport | None, deadline: float) -> str | None:
    """"deleted" (2xx), "missing" (404) or None (any other answer, or none)."""
    try:
        status = _send(cfg, "DELETE", key, b"", None, transport, deadline)
    except LinkFailed:
        return None
    if status // 100 == 2:
        return "deleted"
    if status == 404:
        return "missing"
    log.warning("links delete answered %s", status)
    return None


def delete_object(cfg: LinkConfig, key: str, *, transport: httpx.BaseTransport | None = None,
                  deadline: float = DELETE_DEADLINE) -> bool:
    """DeleteObject. True when the object is gone (an object that was already gone counts); False otherwise."""
    return _delete_status(cfg, key, transport, deadline) is not None


_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


@contextmanager
def in_flight(key: str):
    """Mark an object as being uploaded right now. A flush leaves such a key alone: its entry on the deletion list
    belongs to a link that is still being made. Held in memory on purpose; see `history.link`."""
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.add(key)
    try:
        yield
    finally:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT.discard(key)


def _in_flight(key: str) -> bool:
    with _IN_FLIGHT_LOCK:
        return key in _IN_FLIGHT


def flush_deletes(con, *, first: str | None = None, transport: httpx.BaseTransport | None = None,
                  now: float | None = None) -> int:
    """Try the objects waiting to be deleted, `first` before the rest. Returns how many remain. An entry leaves the
    list only after the bucket deleted the object or answered that it is not there (404). The first failure ends the
    pass, so a bucket that does not answer costs one failed request and not one per waiting object. With links turned
    off the list is kept: it cannot be emptied without the key. An entry for another endpoint or bucket than the
    settings name is kept as well: the object is still public, and it is tried again whenever the settings match it
    (the owner may switch back). A 404 does not clear an entry queued before an upload that failed until `UPLOAD_GRACE`
    seconds have passed since it was queued: the object may still land. `now` is the clock, for tests."""
    clock = datetime.now(UTC).timestamp() if now is None else now
    rows = [(r[0], r[1]) for r in con.execute("SELECT object_key, target FROM link_deletes ORDER BY object_key")]
    cfg = load(con) if rows else None
    if cfg is None:
        return len(rows)
    keys = [key for key, where in rows if same_store(where, cfg)]
    left = len(rows)
    if first in keys:
        keys.remove(first)
        keys.insert(0, first)
    for key in keys:
        # In-flight first, then the entry: a link clears the entry before it leaves flight, so a key that is not in
        # flight and still listed belongs to a link that did not finish, and its object is not in use.
        if _in_flight(key):
            continue
        if con.execute("SELECT 1 FROM link_deletes WHERE object_key = ?", (key,)).fetchone() is None:
            left -= 1                                                   # a link stored it since the list was read
            continue
        outcome = _delete_status(cfg, key, transport, DELETE_DEADLINE)
        if outcome is None:
            break
        if outcome == "missing":
            queued = con.execute("SELECT queued_at FROM link_deletes WHERE object_key = ?", (key,)).fetchone()[0]
            # shortcut: wall clock, so a clock set back keeps the entry that much longer (nothing is lost, the
            # object is only deleted later); treat a negative age as expired if that is ever seen.
            if queued is not None and clock - queued < UPLOAD_GRACE:
                continue                                                # may still land: the next flush tries again
        con.execute("DELETE FROM link_deletes WHERE object_key = ?", (key,))
        left -= 1
    return left
