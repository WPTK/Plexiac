"""Search benchmark: builds an index through the real code and times the real `Searcher.search`.

    PYTHONPATH=src python bench/search_bench.py --synthetic 2000
    PYTHONPATH=src python bench/search_bench.py --corpus corpus.db --data-dir work/bench --json out.json

`--synthetic N` builds a deterministic invented corpus. `--corpus PATH` imports an existing corpus database
(schema below) instead. Either way the index is built with `store.index_item` and `store.refresh_vocab`, then the
queries run in a fresh process, so the first-query time and the peak memory are those of a cold start.

Corpus schema (SQLite, read only):
    items(item_id, lib, kind, title, show, season, episode, year, duration_ms, meta, sub_src, ...)
        kind is 'movie' or 'episode'; meta is JSON with genres, actors, directors, collections (lists), studio,
        resolution, hdr and watched.
    cues(item_id, seq, start_ms, end_ms, text, ...)   display text, one row per cue, in time order

Output: a Markdown table on stdout and, with `--json FILE`, the same numbers as JSON. Times are milliseconds.
Every query runs once, so the numbers include the engine call (a repeat of the same words would hit the cache);
the filtered classes reuse words from the unfiltered ones and therefore show the cached-match case.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np

from plexiac import db, settings, textnorm
from plexiac.index import store
from plexiac.index.engine import Stop
from plexiac.index.search import Searcher
from plexiac.index.speller import Speller, candidates
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import Cue
from plexiac.web.threads import ThreadConnections

STAGES = ("match", "rank", "facets", "locate", "total")
BATCH = 100        # items per transaction while building; the crawler uses one per item (shortcut: faster build)
SEED = 20261219

COMMON_WORDS_TOP = 8
COMMON_PHRASES_TOP = 8


# --------------------------------------------------------------------------------------------------------------
# Build: synthetic corpus
# --------------------------------------------------------------------------------------------------------------

_CONS = "bdfgklmnprstvz"
_VOWS = "aeiou"


def _invent_words(rng: random.Random, n: int) -> list[str]:
    """n distinct pronounceable made-up words; short ones come first so the frequent words are short."""
    words: dict[str, None] = {}
    syllables = 1
    while len(words) < n:
        for _ in range(n):
            w = "".join(rng.choice(_CONS) + rng.choice(_VOWS) + (rng.choice(_CONS) if rng.random() < 0.3 else "")
                        for _ in range(syllables))
            words[w] = None
            if len(words) >= n:
                break
        syllables += 1
    return sorted(words, key=lambda w: (len(w), w))[:n]


def _invent_names(rng: random.Random, n: int) -> list[str]:
    firsts, lasts = _invent_words(rng, 60), _invent_words(rng, 90)
    return [f"{rng.choice(firsts).title()} {rng.choice(lasts).title()}" for _ in range(n)]


def synthetic_items(n: int, seed: int):
    """Yield (item row dict, cues) for n invented items: about 85% episodes of 22 minutes, 15% films of 2 hours."""
    rng = random.Random(seed)
    gen = np.random.default_rng(seed)
    vocab = _invent_words(rng, 24000)
    weights = 1.0 / np.arange(1, len(vocab) + 1) ** 1.05          # Zipf-like
    cdf = np.cumsum(weights / weights.sum())
    catch = [" ".join(rng.choice(vocab[:3000]) for _ in range(rng.randint(3, 5))) for _ in range(24)]
    genres = ["Comedy", "Drama", "Action", "Mystery", "Fantasy", "Science Fiction", "Crime", "Animation",
              "Documentary", "Romance", "Thriller", "Family"]
    people = _invent_names(rng, 400)
    studios = [f"{w.title()} Pictures" for w in _invent_words(rng, 12)]
    n_shows = max(1, n // 40)
    shows = []
    for _ in range(n_shows):
        shows.append({"title": " ".join(w.title() for w in rng.sample(vocab[200:6000], 2)),
                      "genres": rng.sample(genres, rng.randint(1, 2)), "actors": rng.sample(people, 6),
                      "studio": rng.choice(studios), "catch": rng.sample(catch, 2), "year": rng.randint(1970, 2022)})
    films_per_100 = 15
    for i in range(n):
        film = rng.randrange(100) < films_per_100
        n_cues = int(rng.gauss(1400, 250)) if film else int(rng.gauss(340, 70))
        n_cues = max(60, n_cues)
        lengths = np.clip(gen.poisson(6.5, n_cues), 1, 20)
        picks = np.searchsorted(cdf, gen.random(int(lengths.sum())))
        picks = np.minimum(picks, len(vocab) - 1)
        texts, at = [], 0
        for ln in lengths:
            texts.append(" ".join(vocab[j] for j in picks[at:at + ln]))
            at += ln
        if film:
            show, own = None, rng.sample(catch, 1)
            title = " ".join(w.title() for w in rng.sample(vocab[300:9000], rng.randint(1, 3)))
            row = {"kind": "movie", "title": title, "show": None, "season": None, "episode": None,
                   "year": rng.randint(1950, 2024), "duration_ms": 7_200_000, "genres": rng.sample(genres, 2),
                   "studio": rng.choice(studios), "lib": "Example Films"}
        else:
            show = shows[rng.randrange(n_shows)]
            own = show["catch"]
            ep = i
            row = {"kind": "episode", "title": f"Episode {ep % 22 + 1} {vocab[ep % 500].title()}", "show": show["title"],
                   "season": ep // 22 % 9 + 1, "episode": ep % 22 + 1, "year": show["year"] + ep // 200,
                   "duration_ms": 1_320_000, "genres": show["genres"], "studio": show["studio"],
                   "lib": "Example Shows"}
        row["actors"] = (show["actors"] if show else rng.sample(people, 5))
        row["directors"] = [rng.choice(people)]
        row["collections"] = [f"{rng.choice(vocab[500:900]).title()} Collection"] if rng.random() < 0.1 else []
        row["resolution"] = rng.choice(["1080p", "1080p", "720p", "4k", "SD"])
        row["hdr"] = rng.choice(["SDR", "SDR", "SDR", "HDR"])
        row["watched"] = rng.random() < 0.5
        row["sub_source"] = rng.choice(["plex", "sidecar", "embedded"])
        for phrase in own:                                   # a few lines repeat inside an item
            for _ in range(rng.choice([0, 1, 1, 2, 3, 4])):
                texts[rng.randrange(n_cues)] = phrase.capitalize() + "."
        cues, t = [], 0
        for seq, text in enumerate(texts):
            t += int(rng.expovariate(1 / 700)) + (rng.randint(8000, 60000) if rng.random() < 0.04 else 0)
            dur = 900 + 70 * len(text.split())
            cues.append(Cue(seq, t, t + dur, text))
            t += dur
        yield row, cues


# --------------------------------------------------------------------------------------------------------------
# Build: import an existing corpus
# --------------------------------------------------------------------------------------------------------------

def corpus_items(path: Path, limit: int | None, seed: int):
    src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    ids = [r[0] for r in src.execute("SELECT DISTINCT item_id FROM cues ORDER BY 1")]
    if limit and limit < len(ids):
        ids = sorted(random.Random(seed).sample(ids, limit))
    source_name = {"plex-api": "plex", "embedded": "embedded", "sidecar": "sidecar", "plex": "plex"}
    for item_id in ids:
        r = src.execute("SELECT lib, kind, title, show, season, episode, year, duration_ms, meta, sub_src "
                        "FROM items WHERE item_id = ?", (item_id,)).fetchone()
        if r is None:
            continue
        lib, kind, title, show, season, episode, year, duration, meta, sub_src = r
        m = json.loads(meta or "{}")
        row = {"kind": kind, "title": title, "show": show, "season": season, "episode": episode, "year": year,
               "duration_ms": duration or 0, "genres": m.get("genres", []), "actors": m.get("actors", []),
               "directors": m.get("directors", []), "collections": m.get("collections", []),
               "studio": m.get("studio"), "resolution": m.get("resolution"), "hdr": m.get("hdr") or "SDR",
               "watched": bool(m.get("watched")), "sub_source": source_name.get(sub_src), "lib": lib}
        cues = [Cue(seq, a, b, text) for seq, a, b, text in src.execute(
            "SELECT seq, start_ms, end_ms, text FROM cues WHERE item_id = ? ORDER BY seq", (item_id,))]
        yield row, cues
    src.close()


def build(data_dir: Path, items, gap_ms: int) -> dict:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "plexiac.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    con = db.open_database(path)
    engine = SqliteTextIndex(con)
    libraries: dict[str, int] = {}
    t0 = time.perf_counter()
    n = n_cues = 0
    batch = list(itertools.islice(items, BATCH))
    while batch:
        with db.transaction(con):
            for row, cues in batch:
                lib = row["lib"]
                if lib not in libraries:
                    kind = "show" if row["kind"] == "episode" else "movie"
                    libraries[lib] = con.execute("INSERT INTO library(plex_key, title, kind) VALUES (?, ?, ?)",
                                                 (f"lib-{len(libraries)}", lib, kind)).lastrowid
                facets = {"genre": row["genres"], "actor": row["actors"], "director": row["directors"],
                          "collection": row["collections"]}
                if row["studio"]:
                    facets["studio"] = row["studio"]
                n += 1
                item_id = con.execute(
                    "INSERT INTO item(rating_key, library_id, kind, title, show_title, season, episode, year, "
                    "duration_ms, watched, facets, resolution, hdr, sub_state, sub_source) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'indexed', ?)",
                    (f"bench-{n}", libraries[lib], row["kind"], row["title"], row["show"], row["season"],
                     row["episode"], row["year"], row["duration_ms"], int(row["watched"]),
                     json.dumps(facets, sort_keys=True), row["resolution"], row["hdr"], row["sub_source"])).lastrowid
                store.index_item(con, engine, item_id, cues, gap_ms=gap_ms)
                n_cues += len(cues)
        if n % 2000 < BATCH:
            print(f"  built {n} items, {n_cues} cues, {time.perf_counter() - t0:.0f} s", file=sys.stderr, flush=True)
        batch = list(itertools.islice(items, BATCH))
    index_s = time.perf_counter() - t0
    t1 = time.perf_counter()
    terms = store.refresh_vocab(con, engine)
    vocab_s = time.perf_counter() - t1
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    return {"items": n, "cues": n_cues, "index_build_s": round(index_s, 2), "items_per_s": round(n / max(index_s, 1e-9), 1),
            "vocab_refresh_s": round(vocab_s, 2), "vocabulary_terms": terms,
            "db_bytes": os.path.getsize(path), "peak_rss_mb_build": peak_rss_mb()}


def peak_rss_mb() -> float | None:
    """Peak resident memory of this process in MB: psutil's peak_wset on Windows, else the OS high-water mark."""
    try:
        import psutil
        peak = getattr(psutil.Process().memory_info(), "peak_wset", None)
        if peak:
            return round(peak / 1e6, 1)
    except ImportError:
        pass
    try:
        import resource
    except ImportError:
        return None
    scale = 1e6 if sys.platform == "darwin" else 1e3      # ru_maxrss is bytes on macOS, kilobytes on Linux
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)


# --------------------------------------------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------------------------------------------

def _mutate(word: str, rng: random.Random) -> str:
    i = rng.randrange(1, len(word) - 1)
    kind = rng.choice(["swap", "drop", "sub", "add"])
    if kind == "swap":
        return word[:i] + word[i + 1] + word[i] + word[i + 2:]
    if kind == "drop":
        return word[:i] + word[i + 1:]
    if kind == "sub":
        return word[:i] + rng.choice("abcdefghijklmnopqrstuvwxyz") + word[i + 1:]
    return word[:i] + rng.choice("abcdefghijklmnopqrstuvwxyz") + word[i:]


def make_queries(con: sqlite3.Connection, facet_values: dict[str, list[str]], seed: int, gap_ms: int) -> list[dict]:
    """Queries drawn from the built index, so they exist in it. Classes: common word, mid-frequency word, common
    phrase, near_common (commonest words, no phrase hit, so the near fallback), sampled phrase inside one cue, phrase
    across two cues, typo, prefix, and filtered variants."""
    rng = random.Random(seed)
    ids = [r[0] for r in con.execute("SELECT id FROM item WHERE n_cues >= 20")]
    sample = rng.sample(ids, min(300, len(ids)))
    words: Counter[str] = Counter()
    trigrams: Counter[tuple[str, ...]] = Counter()
    cues_by_item: dict[int, list[tuple]] = {}
    for item_id in sample:
        rows = con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? ORDER BY seq",
                           (item_id,)).fetchall()
        cues_by_item[item_id] = [(r[0], r[1], r[2], textnorm.words(r[3])) for r in rows]
        for _, _, _, w in cues_by_item[item_id]:
            words.update(w)
            trigrams.update(zip(w, w[1:], w[2:], strict=False))
    ranked = [w for w, _ in words.most_common()]
    out: list[dict] = []

    def add(cls: str, q: str, prefix: bool = False, filters: dict | None = None) -> None:
        out.append({"cls": cls, "q": q, "prefix": prefix, "filters": filters or {}})

    for w in ranked[:COMMON_WORDS_TOP]:
        add("word_common", w)
    mid = ranked[1500:15000] or ranked[len(ranked) // 4:]
    for w in rng.sample(mid, min(30, len(mid))):
        add("word_mid", w)
    for t, _ in trigrams.most_common(COMMON_PHRASES_TOP):
        add("phrase_common", " ".join(t))

    def pick(min_words: int, run: int):
        for _ in range(10000):
            item_id = rng.choice(sample)
            cues = cues_by_item[item_id]
            i = rng.randrange(0, len(cues) - run)
            if all(len(cues[j][3]) >= min_words for j in range(i, i + run)):
                return item_id, cues, i
        raise RuntimeError("the corpus has too few long cues to sample phrases from")

    for _ in range(40):
        _, cues, i = pick(4, 1)
        w = cues[i][3]
        k = rng.randint(3, min(5, len(w)))
        s = rng.randrange(0, len(w) - k + 1)
        add("phrase_sampled", " ".join(w[s:s + k]))
    n = 0
    while n < 40:
        _, cues, i = pick(3, 2)
        if cues[i + 1][1] - cues[i][2] > gap_ms:
            continue
        a, b = cues[i][3], cues[i + 1][3]
        add("phrase_across_cues", " ".join(a[-rng.randint(2, 3):] + b[:rng.randint(2, 3)]))
        n += 1
    n = 0
    while n < 40:
        _, cues, i = pick(4, 1)
        w = cues[i][3]
        k = rng.randint(3, min(5, len(w)))
        s = rng.randrange(0, len(w) - k + 1)
        w = w[s:s + k]
        cand = [j for j, x in enumerate(w) if len(x) >= 5 and x.isalpha()]
        if not cand:
            continue
        j = rng.choice(cand)
        bad = _mutate(w[j], rng)
        if bad in words or bad == w[j]:
            continue
        w[j] = bad
        add("typo", " ".join(w))
        n += 1
    n = 0
    while n < 30:
        _, cues, i = pick(4, 1)
        w = cues[i][3]
        k = rng.randint(2, min(4, len(w)))
        s = rng.randrange(0, len(w) - k + 1)
        w = w[s:s + k]
        if len(w[-1]) < 4:
            continue
        w[-1] = w[-1][:rng.randint(2, len(w[-1]) - 1)]
        add("prefix", " ".join(w), prefix=True)
        n += 1

    def top(name: str, k: int) -> list[str]:
        return facet_values.get(name, [])[:k]

    filter_sets = [fs for fs in (
        {"show": top("show", 1)},
        {"actor": top("actor", 2), "genre": top("genre", 1)},
        {"library": top("library", 1), "decade": top("decade", 2)},
        {"watched": ["unwatched"], "resolution": top("resolution", 1)}) if all(fs.values())]
    base = ([q for q in out if q["cls"] in ("word_common", "phrase_common")]
            + [q for q in out if q["cls"] == "phrase_sampled"][:8])
    for q in base:
        for fs in filter_sets:
            add("filtered_" + q["cls"], q["q"], filters=fs)
    # Last, so the random draws of every other class are the same as before this class existed.
    # Three of the commonest words in an order the sample never says: no phrase matches, so the search falls to the
    # "words close together" match, the most expensive path (a run of dialogue holds all three, often across a gap).
    top = ranked[:12]
    triples = [t for t in itertools.permutations(top, 3) if t not in trigrams]
    for t in rng.sample(triples, min(4, len(triples))):
        add("near_common", " ".join(t))
    return out


def stats(values: list[float]) -> dict[str, float]:
    a = np.asarray(values)
    return {"p50": float(np.percentile(a, 50)), "p95": float(np.percentile(a, 95)), "max": float(a.max())}


def record(by_class: dict, total: Counter, empty: Counter, cls: str, r) -> None:
    c = by_class.setdefault(cls, {s: [] for s in STAGES})
    for s in STAGES:
        c[s].append(r.timings_ms[s])
    total[cls] += 1
    empty[cls] += r.total_items == 0


def run_queries(data_dir: Path, warm_common: int = 0) -> dict:
    """Runs in a fresh process: the first search here is a cold start (facets and vocabulary not yet loaded).
    With `warm_common` the searcher pins the matches of that many commonest words first, as the app does after a quiet
    index change; `warm_common_s` is how long that took (one background thread)."""
    path = data_dir / "plexiac.db"
    con = db.connect(path)
    gap_ms = settings.get(con, "scene_gap_ms")
    engine = SqliteTextIndex(con)
    warm_s = None
    if warm_common:
        readers = ThreadConnections(lambda: db.connect(path, readonly=True))
        searcher = Searcher(con, engine, connections=readers.get, engine_factory=SqliteTextIndex,
                            warm_common=warm_common, warm_quiet_s=0.0)
        t0 = time.perf_counter()
        searcher.warm()
        searcher.wait_warm(600)
        warm_s = time.perf_counter() - t0
    else:
        searcher = Searcher(con, engine)
    # shortcut: the first query is a fixed word, not drawn from the data; fine for a cold-start number
    t0 = time.perf_counter()
    first = searcher.search("the", {})
    cold_first_ms = (time.perf_counter() - t0) * 1000
    facet_values = {name: [v for v, _ in values] for name, values in first.facets.items()}
    t0 = time.perf_counter()
    speller = Speller.load(con)
    speller_load_ms = (time.perf_counter() - t0) * 1000
    queries = make_queries(con, facet_values, SEED, gap_ms)
    by_class: dict[str, dict[str, list[float]]] = {}
    empty: Counter[str] = Counter()
    total: Counter[str] = Counter()
    worst_suggest_ms = 0.0
    bounded = Searcher(con, engine)
    bounded.warm()
    for q in queries:
        r = searcher.search(q["q"], q["filters"], prefix=q["prefix"])
        record(by_class, total, empty, q["cls"], r)
        if q["cls"] == "typo":
            t0 = time.perf_counter()
            list(candidates(textnorm.words(q["q"]), engine, speller))
            worst_suggest_ms = max(worst_suggest_ms, (time.perf_counter() - t0) * 1000)
        if q["cls"] == "near_common":      # the same question with the submitted budget, on a searcher with no cached match
            record(by_class, total, empty, "near_common_submitted",
                   bounded.search(q["q"], q["filters"], prefix=q["prefix"], stop=Stop.submitted()))
    con.close()
    return {"warm_common_s": warm_s, "cold_first_query_ms": cold_first_ms, "speller_load_ms": speller_load_ms,
            "worst_suggestion_ms": worst_suggest_ms, "peak_rss_mb_search": peak_rss_mb(),
            "classes": {cls: {"n": total[cls], "empty": empty[cls], "stages": {s: stats(v[s]) for s in STAGES}}
                        for cls, v in by_class.items()}}


# --------------------------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------------------------

def markdown(result: dict) -> str:
    b, q = result["build"], result["query"]
    lines = ["| class | n | " + " | ".join(f"{s} p50 / p95 / max" for s in STAGES) + " |",
             "|---|---:|" + "---|" * len(STAGES)]
    for cls, c in q["classes"].items():
        cells = [f"{c['stages'][s]['p50']:.2f} / {c['stages'][s]['p95']:.2f} / {c['stages'][s]['max']:.2f}"
                 for s in STAGES]
        lines.append(f"| {cls} | {c['n']} | " + " | ".join(cells) + " |")
    lines += ["", "| measure | value |", "|---|---|",
              f"| items | {b['items']} |", f"| cues | {b['cues']} |",
              f"| index build | {b['index_build_s']} s ({b['items_per_s']} items/s) |",
              f"| vocabulary refresh | {b['vocab_refresh_s']} s |",
              f"| vocabulary terms | {b['vocabulary_terms']} |",
              f"| database size | {b['db_bytes'] / 1e6:.1f} MB |",
              f"| peak RSS, build | {b['peak_rss_mb_build']} MB |",
              f"| peak RSS, search | {q['peak_rss_mb_search']} MB |",
              f"| cold first query | {q['cold_first_query_ms']:.1f} ms |",
              *([f"| common words warmed in advance | {q['warm_common_s']:.2f} s |"] if q.get("warm_common_s") else []),
              f"| speller load | {q['speller_load_ms']:.1f} ms |",
              f"| worst suggestion | {q['worst_suggestion_ms']:.1f} ms |",
              "| queries with no result | " + ", ".join(f"{k} {c['empty']}/{c['n']}" for k, c in q["classes"].items()) + " |"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    src = p.add_mutually_exclusive_group()
    src.add_argument("--synthetic", type=int, metavar="N", help="build N invented items")
    src.add_argument("--corpus", type=Path, help="import this corpus database (schema in the file header)")
    p.add_argument("--limit", type=int, help="with --corpus: import only this many items (random sample)")
    p.add_argument("--data-dir", type=Path, help="where to build the database (default: a temporary directory)")
    p.add_argument("--json", type=Path, help="also write the result as JSON")
    p.add_argument("--md", type=Path, help="also write the Markdown table to this file")
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument("--warm-common", type=int, default=0, metavar="N",
                   help="pin the matches of the N commonest words before the queries, as the app does (0 = off)")
    p.add_argument("--query-only", action="store_true", help=argparse.SUPPRESS)   # the fresh-process half
    args = p.parse_args(argv)

    if args.query_only:
        print(json.dumps(run_queries(args.data_dir, args.warm_common)))
        return 0
    if args.synthetic is None and args.corpus is None:
        p.error("give --synthetic N or --corpus PATH")
    tmp = None
    data_dir = args.data_dir
    if data_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="plexiac-bench-")
        data_dir = Path(tmp.name)
    items = synthetic_items(args.synthetic, args.seed) if args.synthetic is not None \
        else corpus_items(args.corpus, args.limit, args.seed)
    built = build(data_dir, items, settings.DEFAULTS["scene_gap_ms"])
    done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--query-only", "--data-dir", str(data_dir),
                           "--warm-common", str(args.warm_common)],
                          capture_output=True, text=True, check=False)
    if done.returncode != 0:
        print(done.stderr, file=sys.stderr)
        return done.returncode
    result = {"source": "synthetic" if args.synthetic is not None else "corpus", "seed": args.seed,
              "build": built, "query": json.loads(done.stdout.strip().splitlines()[-1])}
    table = markdown(result)
    print(table)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, indent=2))
    if args.md:
        args.md.parent.mkdir(parents=True, exist_ok=True)
        args.md.write_text(table + "\n")
    if tmp:
        tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
