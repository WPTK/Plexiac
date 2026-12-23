"""The public search entry point: exact, then typo-corrected, then near matches, ranked, filtered and located."""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace

import numpy as np

from .. import settings, textnorm
from ..models import Hit, SearchResult
from . import locator
from .engine import Stop, TextIndex, was_interrupted
from .facets import ItemFacets
from .speller import Speller, candidates, did_you_mean
from .sqlite_engine import STOP_CHECK_STEPS
from .store import vocab_generation

K1 = 1.2
log = logging.getLogger(__name__)

CACHE_SIZE = 64
MAX_QUERY_CHARS = 200     # a longer query is cut; the result says so (`truncated`)
MAX_QUERY_WORDS = 32
TITLE_LIST_MAX = 1000     # titles the filter sheet can list; the finder narrows within them


def cap_query(text: str) -> str:
    """The query cut to MAX_QUERY_CHARS at the last whitespace before the limit, so no word is cut in half. A single
    word longer than the limit has no whitespace to cut at and is cut where it is."""
    if len(text) <= MAX_QUERY_CHARS:
        return text
    cut = text[:MAX_QUERY_CHARS]
    if text[MAX_QUERY_CHARS].isspace():
        return cut
    m = re.search(r"\s\S*$", cut)
    return cut[:m.start()] if m else cut


@dataclass(frozen=True)
class _Match:
    """What the engine said about a query: the mode that produced it and the matched items."""
    mode: str                      # exact | corrected | near | none
    words: list[str]               # the words that produced the match (differs from the query when corrected)
    ids: np.ndarray
    values: np.ndarray             # occurrences (exact, corrected) or relevance score (near)
    prefix: bool = False           # the last word was matched as a stem; the locator must find it the same way
    incomplete: bool = False       # the near fallback was stopped early: the ids are some of the matches, not all


_NO_MATCH = _Match("none", [], np.empty(0, np.int64), np.empty(0, np.int32))


class Searcher:
    """Safe to share between threads. With `connections` (returns the calling thread's own read connection) and
    `engine_factory` (builds an engine on a connection), searches run concurrently on per-thread connections; one
    lock guards the shared state (facets, speller, match cache) and is never held while the engine is queried."""

    def __init__(self, con: sqlite3.Connection, engine: TextIndex, *, clock: Callable[[], float] = time.monotonic,
                 connections: Callable[[], sqlite3.Connection] | None = None,
                 engine_factory: Callable[[sqlite3.Connection], TextIndex] | None = None,
                 warm_common: int = 0, warm_quiet_s: float = 5.0):
        self._con, self._engine = con, engine
        self._connections, self._engine_factory = connections, engine_factory
        self._local = threading.local()
        self._lock = threading.RLock()
        self._clock = clock
        self._checked_at = float("-inf")
        self._generation = (-1, -1)          # (item, index) generations the facet table was built for
        self._facets: ItemFacets | None = None
        self._cache: OrderedDict[tuple, _Match] = OrderedDict()
        self._epoch = 0                         # counts the times the cache was dropped (under _lock)
        self._speller: Speller | None = None
        self._speller_generation = -1
        self._speller_swaps = 0                 # counts background replacements of the speller (under _lock)
        self._speller_started = float("-inf")   # clock() when the latest background load was asked for
        self._speller_loading = False           # one is queued or running (under _lock)
        self._speller_idle = threading.Event()
        self._speller_idle.set()
        self._speller_wake = threading.Event()
        self._speller_thread: threading.Thread | None = None
        self._reloading = False                 # a background facet reload is queued or running (under _lock)
        self._reload_idle = threading.Event()
        self._reload_idle.set()
        self._reload_wake = threading.Event()
        self._reload_thread: threading.Thread | None = None
        # Matches of the `warm_common` commonest words, computed in the background after a quiet index change and kept
        # apart from the 64-entry cache so typing cannot push them out. Needs `connections` and `engine_factory`.
        self._warm_common, self._warm_quiet_s = warm_common, warm_quiet_s
        self._pinned: dict[tuple, _Match] = {}
        self._last_search = float("-inf")       # time.monotonic() of the latest search request
        self._closing = threading.Event()
        self._warm_idle = threading.Event()
        self._warm_idle.set()
        self._warm_wake = threading.Event()
        self._warm_thread: threading.Thread | None = None

    @property
    def con(self) -> sqlite3.Connection:
        return self._connections() if self._connections else self._con

    @property
    def engine(self) -> TextIndex:
        if self._connections is None or self._engine_factory is None:
            return self._engine
        engine = getattr(self._local, "engine", None)
        if engine is None:
            engine = self._local.engine = self._engine_factory(self.con)
        return engine

    def warm(self) -> None:
        """Load facets and the speller and touch the index, so the first real search is not the slow one."""
        self._refresh()
        self._get_speller()
        self.engine.match_phrase(["a"], False)

    def _refresh(self) -> ItemFacets:
        """Drop cached matches and bring the facets up to date when sync or indexing changed anything. The generations
        are read at most every `index_refresh_s` seconds. A title indexed or removed from the index only patches the
        columns that changed; everything is loaded again when item metadata or the library selection changed.

        The first load is synchronous. After that a change starts one background reload or patch and the search is answered
        from the table already loaded (an item the old table does not know is dropped from the match). Two cases
        still load on the spot: no connection factory, and an empty table, because answering from it would say
        "nothing found" for the first search after the first sync."""
        self._last_search = time.monotonic()
        with self._lock:
            now = self._clock()
            if self._facets is not None and now - self._checked_at < settings.get(self.con, "index_refresh_s"):
                return self._facets
            self._checked_at = now
            generation = settings.generations(self.con)
            changed = generation != self._generation
            if self._facets is None or (changed and (self._connections is None or len(self._facets) == 0)):
                self._facets = self._current_facets(self.con, generation)
                self._drop_matches()
                self._generation = generation
                self._request_warm()
            elif changed:
                # A match belongs to the index it was read from, not to the facet table: drop it now, not at the swap,
                # or a removed item is still counted. Also while a reload runs, since the index may have moved again.
                self._drop_matches()
                if not self._reloading:
                    self._reloading = True
                    self._reload_idle.clear()
                    if self._reload_thread is None or not self._reload_thread.is_alive():
                        self._reload_thread = threading.Thread(target=self._reload_loop, name="facet-reload",
                                                               daemon=True)
                        self._reload_thread.start()
                    self._reload_wake.set()
            return self._facets

    def _current_facets(self, con: sqlite3.Connection, generation: tuple[int, int]) -> ItemFacets:
        """The facet table for `generation`, built from the one in use when only the index moved. Never changes the
        one in use. Only one caller builds at a time (the reload thread, or `_refresh` under the lock)."""
        old = self._facets
        if old is not None and generation[0] == self._generation[0]:
            patched = old.patched(con)
            if patched is not None:
                return patched
        return ItemFacets.load(con)

    def _reload_loop(self) -> None:
        """One long-lived thread, so its read connection (from `connections`, closed with the others at shutdown)
        is made once. The generation is read before the load, on the same connection: a change during the load
        leaves the stored generation behind and the next check reloads again."""
        while True:
            self._reload_wake.wait()
            self._reload_wake.clear()
            try:
                con = self._connections()  # pyright: ignore[reportOptionalCall] - only run when connections and factory are set
                generation = settings.generations(con)
                facets = self._current_facets(con, generation)
            except Exception:
                log.exception("Reloading the search facets failed; the old table stays in use")
            else:
                with self._lock:
                    self._facets = facets
                    self._drop_matches()
                    self._generation = generation
                    self._request_warm()
            finally:
                with self._lock:
                    self._reloading = False
                    self._reload_idle.set()

    def wait_reload(self, timeout: float) -> bool:
        """Wait until no background reload is queued or running; False on timeout."""
        return self._reload_idle.wait(timeout)

    def _speller_loop(self) -> None:
        """Like `_reload_loop`, for the speller. The vocabulary generation is read before the load, so a refresh
        during the load is picked up by a later search."""
        while True:
            self._speller_wake.wait()
            self._speller_wake.clear()    # before the check, so a wake from close() is never erased
            if self._closing.is_set():
                return
            try:
                con = self._connections()  # pyright: ignore[reportOptionalCall] - only run when connections and factory are set
                generation = vocab_generation(con)
                speller = Speller.load(con)
            except Exception:
                log.exception("Reloading the speller failed; the old one stays in use")
            else:
                with self._lock:
                    self._speller, self._speller_generation = speller, generation
                    # A cached "corrected", "near" or "none" may be the old speller's answer. Pinned matches are
                    # words that were found, which no speller touches.
                    self._speller_swaps += 1
                    self._cache.clear()
            finally:
                with self._lock:
                    self._speller_loading = False
                    self._speller_idle.set()

    def wait_speller(self, timeout: float) -> bool:
        """Wait until no background speller load is queued or running; False on timeout."""
        return self._speller_idle.wait(timeout)

    def _drop_matches(self) -> None:
        """Forget every cached match. Call with `_lock` held."""
        self._cache.clear()
        self._pinned.clear()
        self._epoch += 1

    def _request_warm(self) -> None:
        """Ask for a warm-up pass of the commonest words (call with `_lock` held, after `_drop_matches`)."""
        if not self._warm_common or self._connections is None or self._engine_factory is None \
                or self._closing.is_set():
            return
        self._warm_idle.clear()
        if self._warm_thread is None or not self._warm_thread.is_alive():
            self._warm_thread = threading.Thread(target=self._warm_loop, name="common-warm", daemon=True)
            self._warm_thread.start()
        self._warm_wake.set()

    def wait_warm(self, timeout: float) -> bool:
        """Wait until no warm-up pass is queued or running; False on timeout."""
        return self._warm_idle.wait(timeout)

    def close(self) -> None:
        """Stop the warm-up and speller threads (before the read connections are closed)."""
        self._closing.set()
        self._warm_wake.set()
        self._speller_wake.set()
        for thread in (self._warm_thread, self._speller_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(10)
        self._warm_idle.set()
        self._speller_idle.set()

    def _warm_loop(self) -> None:
        while True:
            self._warm_wake.wait()
            self._warm_wake.clear()    # before the check, so a wake from close() is never erased
            if self._closing.is_set():
                return
            try:
                self._warm_pass()
            except Exception:
                log.exception("Warming the commonest words failed; the first search for each is slower")
            finally:
                if not self._warm_wake.is_set():
                    self._warm_idle.set()

    def _quiet(self) -> bool:
        """Wait until no search arrived for `warm_quiet_s`; False when the searcher is closing."""
        while not self._closing.is_set():
            idle = time.monotonic() - self._last_search
            if idle >= self._warm_quiet_s:
                return True
            self._closing.wait(self._warm_quiet_s - idle)
        return False

    def _warm_pass(self) -> None:
        """Match the commonest words once and pin the answers. Reads only, on a read connection, so it never holds the
        write lock. It starts when the index generation did not move for `warm_quiet_s`, and before each word it
        waits until no search arrived for that long. A word's match is abandoned, by a progress handler on this
        pass's own connection, when a search arrives or the searcher closes, and is retried once it is quiet again,
        so a search never waits for the pass. A pass made stale by an index change stores nothing; the reload that
        follows asks for a new one. A vocabulary refresh alone starts no pass: the commonest words rarely change
        between refreshes, and a pinned match whose key carries an old vocabulary generation is simply never used."""
        con = self._connections()  # pyright: ignore[reportOptionalCall] - only run when connections and factory are set
        engine = self._engine_factory(con)  # pyright: ignore[reportOptionalCall] - only run when connections and factory are set
        while True:
            generation = settings.generations(con)
            if self._closing.wait(self._warm_quiet_s):
                return
            if settings.generations(con) == generation:
                break
        with self._lock:
            if generation != self._generation:
                return
            epoch = self._epoch
        terms = [r[0] for r in con.execute("SELECT term FROM vocab ORDER BY docs DESC LIMIT ?", (self._warm_common,))]
        near_distance = settings.get(con, "near_distance")
        vocab_gen = vocab_generation(con)
        for term in terms:
            while True:
                if not self._quiet():
                    return
                with self._lock:
                    if epoch != self._epoch:
                        return
                started = time.monotonic()
                con.set_progress_handler(lambda since=started: self._closing.is_set() or self._last_search > since,
                                         STOP_CHECK_STEPS)
                try:
                    ids, counts = engine.match_phrase([term], False)
                    break
                except sqlite3.OperationalError as e:
                    if not was_interrupted(e):
                        raise
                finally:
                    con.set_progress_handler(None, 0)
            if not len(ids):
                continue
            match = _Match("exact", [term], ids, counts)
            with self._lock:
                if epoch != self._epoch:
                    return
                for exact in (False, True):         # a found word is answered the same with or without `exact`
                    self._pinned[((term,), (term,), False, near_distance, vocab_gen, exact)] = match

    def _cached(self, key: tuple, compute: Callable[[], _Match]) -> _Match:
        """The cached match for `key`, or a new one. A match is kept only when the cache was not dropped and the
        speller not replaced while it was being computed (one made from the index as it was before a swap must not outlive the swap) and only when
        it is complete (an answer cut short by a time limit belongs to that request, not to the next one)."""
        with self._lock:
            if key in self._pinned:
                return self._pinned[key]
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            epoch, swaps = self._epoch, self._speller_swaps
        match = compute()
        with self._lock:
            if epoch == self._epoch and swaps == self._speller_swaps and not match.incomplete:
                self._cache[key] = match
                if len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
        return match

    def _get_speller(self) -> Speller:
        """The speller to answer with. As with the facets (see `_refresh`), the first one is loaded on the spot and
        a vocabulary refresh after that starts one background load, at most every `index_refresh_s` seconds, while
        the old speller keeps answering. It also loads on the spot with no connection factory, or when the old one is
        empty."""
        with self._lock:
            generation = vocab_generation(self.con)
            stale = generation != self._speller_generation
            if self._speller is None or (stale and (self._connections is None or len(self._speller) == 0)):
                self._speller = Speller.load(self.con)
                self._speller_generation = generation
            elif (stale and not self._speller_loading and not self._closing.is_set()
                  and self._clock() - self._speller_started >= settings.get(self.con, "index_refresh_s")):
                self._speller_started = self._clock()
                self._speller_loading = True
                self._speller_idle.clear()
                if self._speller_thread is None or not self._speller_thread.is_alive():
                    self._speller_thread = threading.Thread(target=self._speller_loop, name="speller-reload",
                                                            daemon=True)
                    self._speller_thread.start()
                self._speller_wake.set()
            return self._speller

    def _resolve(self, words: list[str], units: list[str], prefix: bool, near_distance: int, exact: bool = False,
                 stop: Stop | None = None) -> _Match:
        """Exact, then corrected (unless `exact`), then near. The outcome is cached whole, so a repeat costs no
        engine call."""
        # The vocabulary generation is part of the key: a "no correction found" outcome must not outlive a refresh.
        key = (tuple(words), tuple(units), prefix, near_distance, vocab_generation(self.con), exact)
        return self._cached(key, lambda: self._match(words, units, prefix, near_distance, exact, stop))

    def _match(self, words: list[str], units: list[str], prefix: bool, near_distance: int, exact: bool = False,
               stop: Stop | None = None) -> _Match:
        ids, counts = self.engine.match_phrase(words, prefix)
        if len(ids):
            return _Match("exact", words, ids, counts, prefix)
        # With prefix on, the last word is only a stem, so only the words before it can be corrected.
        fixable = words[:-1] if prefix else words
        for fixed in ([] if exact else candidates(fixable, self.engine, self._get_speller())):
            fixed = fixed + words[len(fixable):]
            ids, counts = self.engine.match_phrase(fixed, prefix)
            if len(ids):
                return _Match("corrected", fixed, ids, counts, prefix)
        # While typing, a misspelled last word matches nothing as a stem, so the submitted search would find what the
        # live one does not. Only when the stem starts no vocabulary word at all is it a typo; then try the whole text
        # as complete words. This runs on the zero-result path only, and asks the vocabulary, not the documents.
        if prefix and not exact and words and not self.engine.has_prefix(words[-1]):
            for fixed in candidates(words, self.engine, self._get_speller()):
                ids, counts = self.engine.match_phrase(fixed, False)
                if len(ids):
                    return _Match("corrected", fixed, ids, counts, False)
        # a Chinese or Japanese word is one character each, so its run stays a phrase: near is between runs and words
        if len(units) >= 2:
            return self._near(units, near_distance, stop)
        return _NO_MATCH

    def _near(self, words: list[str], near_distance: int, stop: Stop | None) -> _Match:
        """The near fallback, under a key of its own: whether the last word is a stem, whether corrections were tried
        and the vocabulary generation never change which items it finds, so a submitted search that the view retries
        with other flags runs it once. Only a complete answer is kept (see `_cached`)."""
        def compute() -> _Match:
            ids, scores, complete = self.engine.match_near(words, near_distance, stop)
            if len(ids):
                return _Match("near", words, ids, scores, incomplete=not complete)
            return _NO_MATCH if complete else replace(_NO_MATCH, incomplete=True)
        return self._cached(("near", tuple(words), near_distance), compute)

    def _match_rows(self, facets: ItemFacets, words: list[str], units: list[str], prefix: bool, exact: bool,
                    stop: Stop | None = None) -> tuple[_Match, np.ndarray, np.ndarray, np.ndarray]:
        """What the words matched, as arrays over the facet rows: (match, matched mask, relevance score for a near
        match, engine phrase count for an exact or corrected one). With no words every row is matched."""
        n = len(facets)
        score = np.zeros(n)
        occurrences = np.zeros(n, np.int64)
        if not words:
            return _NO_MATCH, np.ones(n, bool), score, occurrences
        match = self._resolve(words, units, prefix, settings.get(self.con, "near_distance"), exact, stop)
        rows = facets.rows(match.ids)
        known = rows >= 0
        rows = rows[known]
        matched = np.zeros(n, bool)
        matched[rows] = True
        if match.mode == "near":
            score[rows] = match.values[known]
        elif match.mode != "none":
            occurrences[rows] = match.values[known]
        return match, matched, score, occurrences

    def _words(self, text: str) -> list[str]:
        words = textnorm.words(cap_query(text))
        return words[:MAX_QUERY_WORDS]

    def _units(self, text: str) -> list[str]:
        """The same words as `_words`, as the phrases a near match keeps whole."""
        return textnorm.phrases(cap_query(text), MAX_QUERY_WORDS)

    def title_counts(self, text: str, filters: dict[str, list[str]], *, prefix: bool = False,
                     exact: bool = False, stop: Stop | None = None) -> dict:
        """What the filter sheet lists: every title (a show, or a film with its year) that has a matching line, with
        how many lines match (how many titles when the match is a near one, which has no line count). Other filters
        apply, but the kind and the title filters do not, so the sheet can offer the other choices. Returns
        {"unit": "lines" | "titles", "titles": [{"value", "kind", "lines"}, ...], "totals": {"all", "movie", "episode"},
        "incomplete": the near search was cut short, so titles may be missing}."""
        facets = self._refresh()
        match, matched, _score, occurrences = self._match_rows(facets, self._words(text), self._units(text), prefix,
                                                             exact, stop)
        others = facets.mask({k: v for k, v in filters.items() if k not in ("title", "kind")})
        if others is not None:
            matched = matched & others
        counted = match.mode in ("exact", "corrected")
        rows = facets.title_rows(matched, occurrences if counted else None)
        entries = [{"value": v, "kind": k, "lines": n} for v, k, n in rows]
        chosen = set(filters.get("title") or [])
        chosen_lines = sum(e["lines"] for e in entries if e["value"] in chosen)      # before the list is cut
        totals = {"all": sum(e["lines"] for e in entries)}
        for kind in ("movie", "episode"):
            totals[kind] = sum(e["lines"] for e in entries if e["kind"] == kind)
        return {"unit": "lines" if counted else "titles",
                "titles": entries[:TITLE_LIST_MAX], "totals": totals,
                "cut": len(entries) > TITLE_LIST_MAX, "chosen_lines": chosen_lines, "limit": TITLE_LIST_MAX,
                "incomplete": match.incomplete}

    def lines(self, text: str, item_id: int, *, prefix: bool = False, exact: bool = False, limit: int = 36,
              stop: Stop | None = None) -> dict:
        """Every matching line of one item, the first `limit`: {"mode", "used_text", "total", "lines": [Occurrence],
        "incomplete"}.
        The words are resolved exactly as for a search, so the lines are the ones the title's cell counted."""
        self._refresh()
        words = self._words(text)
        out = {"mode": "none", "used_text": "", "total": 0, "lines": [], "incomplete": False}
        if not words:
            return out
        near_distance = settings.get(self.con, "near_distance")
        match = self._resolve(words, self._units(text), prefix, near_distance, exact, stop)
        if match.mode == "none":
            return {**out, "incomplete": match.incomplete}
        max_span = settings.get(self.con, "max_cue_span")
        if match.mode == "near":
            total, found = locator.locate_near(self.con, item_id, match.words, near_distance, limit=limit)
        else:
            total, found = locator.locate(self.con, item_id, match.words, prefix=match.prefix, max_span=max_span,
                                          limit=limit)
            if not found:
                total, found = locator.locate(self.con, item_id, match.words, prefix=match.prefix, max_span=None,
                                              limit=limit)
        return {"mode": match.mode, "used_text": " ".join(match.words), "total": total, "lines": found,
                "incomplete": match.incomplete}

    def search(self, text: str, filters: dict[str, list[str]], *, prefix: bool = False, page: int = 1,
               page_size: int = 20, more_per_item: int = 10, exact: bool = False,
               stop: Stop | None = None) -> SearchResult:
        t0 = time.perf_counter()
        facets = self._refresh()
        b = settings.get(self.con, "rank_length_normalisation")
        near_distance = settings.get(self.con, "near_distance")
        max_span = settings.get(self.con, "max_cue_span")
        truncated = len(text) > MAX_QUERY_CHARS
        words = textnorm.words(cap_query(text))
        if len(words) > MAX_QUERY_WORDS:
            words, truncated = words[:MAX_QUERY_WORDS], True


        # match
        match, matched, score, occurrences = self._match_rows(facets, words, self._units(text), prefix, exact, stop)
        t_match = time.perf_counter()

        # rank
        mask = facets.mask(filters)
        final = matched if mask is None else matched & mask
        rows = np.nonzero(final)[0]
        if match.mode in ("exact", "corrected"):
            tf = occurrences[rows].astype(np.float64)
            dl = facets.n_tokens[rows].astype(np.float64)
            lengths = facets.n_tokens[facets.n_tokens > 0]      # none yet during the first crawl
            avgdl = max(float(lengths.mean()), 1.0) if lengths.size else 1.0
            score[rows] = tf * (K1 + 1) / (tf + K1 * (1 - b + b * dl / avgdl))
            order = np.lexsort((facets.title_rank[rows], -occurrences[rows], -score[rows]))
        elif match.mode == "near":
            order = np.lexsort((facets.title_rank[rows], -score[rows]))
        else:
            order = np.argsort(facets.title_rank[rows])
        rows = rows[order]
        t_rank = time.perf_counter()

        # facets
        facet_counts = facets.counts(matched, filters)
        t_facets = time.perf_counter()

        # locate, for the requested page only
        page_rows = rows[(page - 1) * page_size: page * page_size]
        counted = match.mode in ("exact", "corrected")
        located = (self._hit(int(facets.ids[r]), match, max_span, near_distance, more_per_item,
                             int(occurrences[r]) if counted else None)
                   for r in page_rows)
        hits = [h for h in located if h is not None]
        suggestion = self._suggest(words, prefix, facets, mask, len(rows)) if words and not exact else None
        t_locate = time.perf_counter()

        total_occurrences = (int(occurrences[rows].sum())
                             if match.mode in ("exact", "corrected") else None)
        ms = 1000.0
        return SearchResult(
            mode=match.mode, used_text=" ".join(match.words), total_items=len(rows),  # pyright: ignore[reportArgumentType] - _Match.mode holds only these words
            total_occurrences=total_occurrences, hits=hits, facets=facet_counts,
            timings_ms={"match": (t_match - t0) * ms, "rank": (t_rank - t_match) * ms,
                        "facets": (t_facets - t_rank) * ms, "locate": (t_locate - t_facets) * ms,
                        "total": (t_locate - t0) * ms}, truncated=truncated,
            suggestion=suggestion, incomplete=match.incomplete,
            corrected=[{"from": a, "to": b} for a, b in zip(words, match.words, strict=False) if a != b]
            if match.mode == "corrected" else [])

    def _suggest(self, words: list[str], prefix: bool, facets: ItemFacets, mask: np.ndarray | None,
                 typed_items: int) -> dict | None:
        """"Did you mean": the typed query with its rare, known words swapped for common neighbours (see
        speller.did_you_mean), offered only when that query finds more items than the typed one. In prefix mode the
        last word is unfinished and is never doubted. The typed query's own results are not touched."""
        doubted = words[:-1] if prefix else words
        found = did_you_mean(doubted, self.engine, self._get_speller())
        if found is None:
            return None
        fixed, changes = found
        fixed = fixed + words[len(doubted):]
        key = ("suggest", tuple(fixed), prefix, vocab_generation(self.con))
        cached = self._cached(key, lambda: _Match("exact", fixed, *self.engine.match_phrase(fixed, prefix), prefix))
        rows = facets.rows(cached.ids)
        rows = rows[rows >= 0]
        n = int(np.count_nonzero(mask[rows])) if mask is not None else len(rows)
        if n <= typed_items:
            return None
        return {"text": " ".join(fixed), "changes": changes, "total_items": n}

    def _hit(self, item_id: int, match: _Match, max_span: int, near_distance: int,
             more_per_item: int, engine_count: int | None = None) -> Hit | None:
        """None when the engine matched the item but its transcript is gone (it vanished since the last refresh).

        One counting rule for the whole result: an occurrence is every match of the phrase the engine counts,
        however many cues it runs across. `total_occurrences` sums those counts and so does `Hit.occurrences`
        (`engine_count`), so "+N more" and the total agree. `best` and `more` are placements within `max_cue_span`
        cues (every placement when none is that narrow), so `more` can be shorter than N."""
        if match.mode == "none":
            return Hit(item_id, 0, None, [])
        if match.mode == "near":
            total, found = locator.locate_near(self.con, item_id, match.words, near_distance, limit=more_per_item + 1)
        else:
            total, found = locator.locate(self.con, item_id, match.words, prefix=match.prefix, max_span=max_span,
                                          limit=more_per_item + 1)
            if not found:   # only wide placements: retry with no span limit so the hit still has a timestamp
                total, found = locator.locate(self.con, item_id, match.words, prefix=match.prefix, max_span=None,
                                              limit=more_per_item + 1)
        if not found:
            return None
        return Hit(item_id, engine_count if engine_count is not None else total, found[0], found[1:])
