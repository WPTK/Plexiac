"""Rebuild benchmark: how long one write lasts while the search index is rebuilt, and how long a search waits meanwhile.

    PYTHONPATH=src python bench/rebuild_bench.py --synthetic 2000 --chunks 25,50,100,200,400

Builds an invented index with the search benchmark's generator, then runs `rebuild_index` once per chunk size on a
copy of it. While the rebuild runs, a second connection searches in a loop. Prints, per chunk size:

- longest write: the longest single transaction of the rebuild (a chunk, or the final clean-up), in milliseconds
- worst search: the slowest search that ran during the rebuild, in milliseconds
- total: seconds for the whole rebuild

Reading the numbers: the bench replaces `maintenance.transaction` with a timing wrapper (so it counts writes only
while `rebuild_index` calls that module-level name), and the searches run in a thread of the same process, so they
share one interpreter lock with the rebuild. Worst search therefore includes waiting for that lock, not only for the
database, and does not tell the chunk sizes apart; longest write is the figure that does.

The figures come from the machine and the generated data, so they say how the numbers scale, not what a given
library will see. `maintenance.CHUNK` is the largest of these sizes whose longest write stayed under a second on
the generated data named in its comment."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import search_bench

from plexiac import db, settings
from plexiac.index import maintenance
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex

WORDS = ("the", "night", "door", "morning", "river", "again")


def run_once(path: Path, chunk: int) -> dict:
    con = db.connect(path)
    writes: list[float] = []
    real = maintenance.transaction

    class Timed(real):                               # a transaction that records how long it was open
        def __enter__(self):
            self._t0 = time.perf_counter()
            return super().__enter__()

        def __exit__(self, *exc):
            out = super().__exit__(*exc)
            writes.append((time.perf_counter() - self._t0) * 1000)
            return out

    stop = threading.Event()
    waits: list[float] = []

    def search_loop() -> None:
        scon = db.connect(path)
        searcher = Searcher(scon, SqliteTextIndex(scon))
        n = 0
        while not stop.is_set():
            t0 = time.perf_counter()
            searcher.search(WORDS[n % len(WORDS)], {})
            waits.append((time.perf_counter() - t0) * 1000)
            n += 1
        scon.close()

    thread = threading.Thread(target=search_loop)
    maintenance.transaction = Timed
    t0 = time.perf_counter()
    thread.start()
    try:
        result = maintenance.rebuild_index(con, chunk=chunk)
    finally:
        total = time.perf_counter() - t0
        stop.set()
        thread.join()
        maintenance.transaction = real
        con.close()
    return {"chunk": chunk, "items": result["items"], "writes": len(writes), "longest_write_ms": round(max(writes), 1),
            "searches": len(waits), "worst_search_ms": round(max(waits), 1) if waits else None, "total_s": round(total, 1)}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--synthetic", type=int, default=2000, metavar="N", help="build N invented items")
    p.add_argument("--chunks", default="25,50,100,200,400", help="comma-separated chunk sizes to try")
    p.add_argument("--seed", type=int, default=search_bench.SEED)
    p.add_argument("--json", type=Path, help="also write the result as JSON")
    args = p.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="plexiac-rebuild-bench-") as tmp:
        base = Path(tmp) / "base"
        built = search_bench.build(base, search_bench.synthetic_items(args.synthetic, args.seed),
                                   settings.DEFAULTS["scene_gap_ms"])
        con = db.connect(base / "plexiac.db")
        with db.transaction(con):                   # every title has a recorded track, so each one is queued again
            con.execute("UPDATE item SET sub_detail = '{\"track\": 1}'")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        rows = []
        for chunk in (int(c) for c in args.chunks.split(",")):
            work = Path(tmp) / f"run-{chunk}"
            work.mkdir()
            shutil.copy(base / "plexiac.db", work / "plexiac.db")
            rows.append(run_once(work / "plexiac.db", chunk))
    print(f"generated: {built['items']} items, {built['cues']} cues, {built['db_bytes'] / 1e6:.0f} MB")
    print("| chunk | longest write ms | worst search ms | searches | total s |")
    print("|---:|---:|---:|---:|---:|")
    for r in rows:
        print(f"| {r['chunk']} | {r['longest_write_ms']} | {r['worst_search_ms']} | {r['searches']} | {r['total_s']} |")
    if args.json:
        args.json.write_text(json.dumps({"built": built, "runs": rows}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
