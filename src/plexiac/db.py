"""The single SQLite database: app state and the search index together, so they change in one transaction."""
from __future__ import annotations

import sqlite3
from pathlib import Path

MIN_SQLITE = (3, 43, 0)  # contentless-delete FTS5 tables

SCHEMA_V1 = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;

CREATE TABLE library(
    id INTEGER PRIMARY KEY,
    plex_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('movie', 'show')),
    enabled INTEGER NOT NULL DEFAULT 1,
    locations TEXT NOT NULL DEFAULT '[]',     -- JSON list of folder paths as Plex reports them
    path_ok INTEGER,                          -- NULL = not checked, 1 = a sample file was readable, 0 = not
    synced_at INTEGER
);

CREATE TABLE item(
    id INTEGER PRIMARY KEY,                   -- also the rowid of this item's search document
    rating_key TEXT NOT NULL UNIQUE,
    library_id INTEGER NOT NULL REFERENCES library(id),
    kind TEXT NOT NULL CHECK (kind IN ('movie', 'episode')),
    title TEXT NOT NULL,
    show_title TEXT,
    season INTEGER,
    episode INTEGER,
    year INTEGER,
    air_date TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER,
    plex_updated_at INTEGER,
    last_viewed_at INTEGER,
    watched INTEGER NOT NULL DEFAULT 0,
    facets TEXT NOT NULL DEFAULT '{}',        -- JSON: genre, actor, director, collection (lists), studio (string)
    resolution TEXT,
    hdr TEXT NOT NULL DEFAULT 'SDR',          -- SDR | HDR | Dolby Vision
    media TEXT NOT NULL DEFAULT '{}',         -- JSON: chosen file and its video and subtitle stream facts
    sub_state TEXT NOT NULL DEFAULT 'pending'
        CHECK (sub_state IN ('pending', 'indexed', 'none', 'bitmap', 'captions', 'foreign', 'failed')),
    sub_source TEXT CHECK (sub_source IN ('sidecar', 'plex', 'embedded')),
    sub_detail TEXT,                          -- JSON: the chosen track and why, or the failure reason
    sub_fingerprint TEXT,                     -- changes when the file or the chosen track changes
    sub_offset_ms INTEGER NOT NULL DEFAULT 0, -- user timing nudge
    n_cues INTEGER NOT NULL DEFAULT 0,
    n_tokens INTEGER NOT NULL DEFAULT 0,
    indexed_at INTEGER,
    gone INTEGER NOT NULL DEFAULT 0           -- no longer in Plex; removed from search, row kept until purge
);
CREATE INDEX item_library ON item(library_id);
CREATE INDEX item_sub_state ON item(sub_state);

CREATE TABLE cue(
    item_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (item_id, seq)
) WITHOUT ROWID;

-- What the cue locator reads: the item's whole normalised transcript and where each cue starts in it.
CREATE TABLE transcript(
    item_id INTEGER PRIMARY KEY,
    norm TEXT NOT NULL,                       -- ' word word _ word ... ' (leading and trailing space, GAP tokens)
    starts BLOB NOT NULL,                     -- int32 array: character offset of each cue's first word in norm
    seqs BLOB NOT NULL                        -- int32 array: cue seq for each entry of starts
);

-- One search document per item. rowid = item.id. Contentless: the text lives in transcript.norm.
CREATE VIRTUAL TABLE doc USING fts5(
    t, content='', contentless_delete=1, tokenize="ascii tokenchars '_'", prefix='2 3'
);

-- Vocabulary snapshot for typo correction, refreshed after indexing.
CREATE TABLE vocab(term TEXT PRIMARY KEY, docs INTEGER NOT NULL) WITHOUT ROWID;

CREATE TABLE job(
    item_id INTEGER PRIMARY KEY,
    lane TEXT NOT NULL CHECK (lane IN ('api', 'embedded')),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'done', 'failed')),
    priority INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at INTEGER NOT NULL
);
CREATE INDEX job_pick ON job(state, lane, priority DESC);

CREATE TABLE preset(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    query TEXT NOT NULL DEFAULT '',
    filters TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
"""

SCHEMA_V2 = """
-- What ffprobe and crop detection found for an item's chosen file. Refreshed when the file changes.
CREATE TABLE probe(
    item_id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL,                -- file path, size and modification time when probed
    facts TEXT NOT NULL,                      -- JSON, see media/probe.py MediaFacts
    crop TEXT,                                -- "w:h:x:y" when black bars were found, else NULL
    probed_at INTEGER NOT NULL
);

-- Bounded disk cache of frames and renders. Files live under <data>/cache/.
CREATE TABLE cache_entry(
    key TEXT PRIMARY KEY,                     -- sha256 of everything that determines the bytes
    path TEXT NOT NULL,                       -- relative to the cache directory
    kind TEXT NOT NULL,                       -- still | preview | strip | clip | meme
    bytes INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    last_used INTEGER NOT NULL
);
CREATE INDEX cache_lru ON cache_entry(last_used);

-- Things the user chose to keep. Files live under <data>/saved/; the oldest entries are removed to make room when the gallery passes its cap.
CREATE TABLE saved(
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('meme', 'strip', 'clip')),
    item_id INTEGER,
    title TEXT NOT NULL,
    params TEXT NOT NULL,                     -- JSON: enough to rebuild or re-edit
    path TEXT NOT NULL,                       -- relative to the saved directory
    thumb_path TEXT,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
"""

SCHEMA_V3 = """
-- A share link: the random name of the object uploaded for a saved piece (shown with capitals, matched without).
-- Added by the optional links feature; NULL until someone asks for a link.
ALTER TABLE saved ADD COLUMN link_name TEXT;
-- Where that object went (bucket address, bucket name and public address), so a link made for one bucket is never
-- handed out under another.
ALTER TABLE saved ADD COLUMN link_target TEXT;
CREATE UNIQUE INDEX saved_link_name ON saved(lower(link_name)) WHERE link_name IS NOT NULL;

-- Objects in the bucket whose piece is gone, or whose link was replaced, and whose delete has not succeeded yet.
-- Retried at start and at the next delete. An entry leaves only after a successful delete or a 404. It is kept while
-- links are off and while the settings name another endpoint or bucket; it is tried again once they match the
-- target (endpoint and bucket; the public address does not matter) again.
CREATE TABLE link_deletes(
    object_key TEXT PRIMARY KEY,              -- lowercase "<name>.<ext>"
    target TEXT NOT NULL,
    -- Set (seconds since 1970) only for an object queued before its upload, which may land after the upload was cut
    -- off. A 404 clears such an entry only once it is older than the grace period; NULL means the object is known
    -- to exist, or its piece was removed, and a 404 clears it at once.
    queued_at REAL
);
"""

SCHEMA_V4 = """
-- Three more ways to get a title's text (picture subtitles, closed captions, speech): the source of an item's text and
-- the lane of a job each gain three names. SQLite cannot change a CHECK, so the two tables are made again and their rows
-- copied with the same ids (the search document of an item has the item's id as its rowid, so ids must not change).
-- Nothing refers to either table by a foreign key.
DROP INDEX item_library;
DROP INDEX item_sub_state;
ALTER TABLE item RENAME TO item_v3;
CREATE TABLE item(
    id INTEGER PRIMARY KEY,                   -- also the rowid of this item's search document
    rating_key TEXT NOT NULL UNIQUE,
    library_id INTEGER NOT NULL REFERENCES library(id),
    kind TEXT NOT NULL CHECK (kind IN ('movie', 'episode')),
    title TEXT NOT NULL,
    show_title TEXT,
    season INTEGER,
    episode INTEGER,
    year INTEGER,
    air_date TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER,
    plex_updated_at INTEGER,
    last_viewed_at INTEGER,
    watched INTEGER NOT NULL DEFAULT 0,
    facets TEXT NOT NULL DEFAULT '{}',        -- JSON: genre, actor, director, collection (lists), studio (string)
    resolution TEXT,
    hdr TEXT NOT NULL DEFAULT 'SDR',          -- SDR | HDR | Dolby Vision
    media TEXT NOT NULL DEFAULT '{}',         -- JSON: chosen file and its video and subtitle stream facts
    sub_state TEXT NOT NULL DEFAULT 'pending'
        CHECK (sub_state IN ('pending', 'indexed', 'none', 'bitmap', 'captions', 'foreign', 'failed')),
    sub_source TEXT CHECK (sub_source IN ('sidecar', 'plex', 'embedded', 'ocr', 'captions', 'speech')),
    sub_detail TEXT,                          -- JSON: the chosen track and why, or the failure reason
    sub_fingerprint TEXT,                     -- changes when the file or the chosen track changes
    sub_offset_ms INTEGER NOT NULL DEFAULT 0, -- user timing nudge
    n_cues INTEGER NOT NULL DEFAULT 0,
    n_tokens INTEGER NOT NULL DEFAULT 0,
    indexed_at INTEGER,
    gone INTEGER NOT NULL DEFAULT 0           -- no longer in Plex; removed from search, row kept until purge
);
INSERT INTO item(id, rating_key, library_id, kind, title, show_title, season, episode, year, air_date, duration_ms,
                 added_at, plex_updated_at, last_viewed_at, watched, facets, resolution, hdr, media, sub_state,
                 sub_source, sub_detail, sub_fingerprint, sub_offset_ms, n_cues, n_tokens, indexed_at, gone)
    SELECT id, rating_key, library_id, kind, title, show_title, season, episode, year, air_date, duration_ms,
           added_at, plex_updated_at, last_viewed_at, watched, facets, resolution, hdr, media, sub_state,
           sub_source, sub_detail, sub_fingerprint, sub_offset_ms, n_cues, n_tokens, indexed_at, gone
    FROM item_v3;
DROP TABLE item_v3;
CREATE INDEX item_library ON item(library_id);
CREATE INDEX item_sub_state ON item(sub_state);

DROP INDEX job_pick;
ALTER TABLE job RENAME TO job_v3;
CREATE TABLE job(
    item_id INTEGER PRIMARY KEY,
    lane TEXT NOT NULL CHECK (lane IN ('api', 'embedded', 'ocr', 'captions', 'speech')),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'done', 'failed')),
    priority INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at INTEGER NOT NULL
);
INSERT INTO job(item_id, lane, state, priority, attempts, last_error, updated_at)
    SELECT item_id, lane, state, priority, attempts, last_error, updated_at FROM job_v3;
DROP TABLE job_v3;
CREATE INDEX job_pick ON job(state, lane, priority DESC);
"""

SCHEMA_V5 = """
-- The size of a saved piece's thumbnail, counted toward the saved limit with the piece. 0 for a piece saved before
-- thumbnails were counted: the limit keeps what it kept, and nothing is removed because of the upgrade.
ALTER TABLE saved ADD COLUMN thumb_bytes INTEGER NOT NULL DEFAULT 0;
"""

MIGRATIONS: list[str] = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5]

# Every table belongs to exactly one class (tests/test_index_rebuild.py checks that against the live schema, so a
# migration that adds a table must add it here).
#   OWNER_TABLES: what the person made or chose, or what Plex said. A rebuild never writes these. `item` is mixed: its
#     owner columns are everything except the index columns below.
#   INDEX_TABLES: derived from the subtitles and rebuilt by reading them again (`job` is the reading queue).
# item's index columns, the only ones a rebuild writes: n_cues, n_tokens, indexed_at, and sub_state/sub_detail/
# sub_fingerprint of an item whose text has to be read again.
OWNER_TABLES = ("meta", "library", "item", "preset", "probe", "cache_entry", "saved", "link_deletes")
INDEX_TABLES = ("cue", "transcript", "doc", "vocab", "job")


class UnsupportedSqlite(RuntimeError):
    pass


def self_test() -> None:
    """Fail early, with a clear message, when the SQLite this Python was built with cannot run the index."""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        need = ".".join(map(str, MIN_SQLITE))
        raise UnsupportedSqlite(f"SQLite {sqlite3.sqlite_version} is too old; Plexiac needs {need} or newer.")
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x, content='', contentless_delete=1)")
    except sqlite3.OperationalError as e:
        raise UnsupportedSqlite(f"This SQLite build has no usable FTS5: {e}") from e
    finally:
        con.close()


def connect(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection with the project's pragmas. Autocommit mode: use `with transaction(con):` to group writes."""
    if readonly:
        con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, isolation_level=None, check_same_thread=False)
    else:
        con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=10000",
                   "cache_size=-65536", "mmap_size=4294967296", "temp_store=MEMORY"):
        con.execute("PRAGMA " + pragma)
    return con


class transaction:
    """`with transaction(con):` commits on success and rolls back on any exception."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def __enter__(self) -> sqlite3.Connection:
        self.con.execute("BEGIN IMMEDIATE")
        return self.con

    def __exit__(self, exc_type, exc, tb) -> None:
        # SQLite ends the transaction itself on some errors (a full disk, an I/O error): a ROLLBACK then raises "no
        # transaction is active" and hides the real error. Only a transaction still open is rolled back.
        if exc_type is None:
            try:
                self.con.execute("COMMIT")
                return
            except sqlite3.Error:
                if self.con.in_transaction:
                    self.con.execute("ROLLBACK")
                raise
        if self.con.in_transaction:
            self.con.execute("ROLLBACK")


class NewerSchema(RuntimeError):
    """The database was written by a newer Plexiac than this one; this version must not touch it."""


def _newer(version: int) -> str | None:
    if version <= len(MIGRATIONS):
        return None
    return (f"This data folder was last used by a newer version of Plexiac (its database is version {version}; this "
            f"version understands up to {len(MIGRATIONS)}). Start the newer version again, or restore the backup you "
            "took before the update.")


def schema_problem(path: Path | str) -> str | None:
    """One sentence when the database file at `path` comes from a newer version. None when there is no file yet, or
    when it cannot be read as a database (opening it then reports that in its own way)."""
    if not Path(path).is_file():
        return None
    con = sqlite3.connect(path)
    try:
        return _newer(con.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.DatabaseError:
        return None
    finally:
        con.close()


def _statements(script: str):
    """The statements of a schema script, one at a time (so they can run inside a transaction we hold)."""
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""


def migrate(con: sqlite3.Connection) -> int:
    """Bring the database to the latest schema. Returns the schema version.

    The version is read again once the write lock is held, so two processes starting together on an old database
    take turns: the second finds the first one's work done and changes nothing. All missing steps run in that one
    transaction, so a failure or a crash leaves the old version."""
    if con.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS):
        return len(MIGRATIONS)      # nothing to do: do not take the write lock on every start
    con.execute("BEGIN IMMEDIATE")
    try:
        current = con.execute("PRAGMA user_version").fetchone()[0]
        newer = _newer(current)
        if newer:
            raise NewerSchema(newer)
        for n in range(current, len(MIGRATIONS)):
            for statement in _statements(MIGRATIONS[n]):
                con.execute(statement)
            con.execute(f"PRAGMA user_version={n + 1}")
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    return len(MIGRATIONS)


def open_database(path: Path | str) -> sqlite3.Connection:
    self_test()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = connect(path)
    migrate(con)
    return con
