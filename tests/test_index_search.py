from __future__ import annotations

import pytest

from plexiac import settings
from plexiac.index import store
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say


class CountingEngine:
    """Wraps the real engine and counts the calls that hit the index."""

    def __init__(self, inner: SqliteTextIndex):
        self.inner, self.calls = inner, 0

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name not in ("match_phrase", "match_near", "has_term"):
            return attr

        def counted(*args, **kwargs):
            self.calls += 1
            return attr(*args, **kwargs)
        return counted


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


@pytest.fixture
def lib(con):
    return add_library(con)


def film(con, engine, lib, title, *lines, **fields):
    item_id = add_item(con, lib, title, **fields)
    index(con, engine, item_id, say(*lines))
    return item_id


def ids(result):
    return [h.item_id for h in result.hits]


def test_exact_phrase_found_and_placed(con, engine, lib):
    a = film(con, engine, lib, "A Film", "Hello there.", "General Kenobi!")
    film(con, engine, lib, "B Film", "Nothing to see")
    result = Searcher(con, engine).search("general KENOBI", {})
    assert (result.mode, result.used_text, result.total_items, result.total_occurrences) == ("exact", "general kenobi", 1, 1)
    hit = result.hits[0]
    assert hit.item_id == a and hit.occurrences == 1 and hit.more == []
    assert (hit.best.seq, hit.best.text) == (1, "General Kenobi!")
    assert set(result.timings_ms) == {"match", "rank", "facets", "locate", "total"}


def test_phrase_across_cues_is_found_but_not_across_a_scene_gap_or_four_cues(con, engine, lib):
    spans = film(con, engine, lib, "Span", "I have a", "bad feeling", "about this")
    gap_item = add_item(con, lib, "Gap")
    index(con, engine, gap_item, say("the end of a scene", "a new scene begins", pause_ms={1: 10_000}))
    four = film(con, engine, lib, "Four", "one", "two", "three", "four")
    s = Searcher(con, engine)
    r = s.search("a bad feeling about", {})
    assert ids(r) == [spans] and (r.hits[0].best.seq, r.hits[0].best.seq_end) == (0, 2)
    across = s.search("scene a new", {})                       # the words are close, but not as a phrase
    assert across.mode == "near" and ids(across) == [gap_item]
    r = s.search("one two three four", {})                     # wider than max_cue_span: retried without a limit
    assert ids(r) == [four] and (r.hits[0].best.seq, r.hits[0].best.seq_end) == (0, 3) and r.hits[0].occurrences == 1


def test_item_with_five_occurrences_reports_five_with_best_and_more(con, engine, lib):
    many = film(con, engine, lib, "Many", *["run away now", "calm", "calm"] * 4, "run away now")
    r = Searcher(con, engine).search("run away", {}, more_per_item=3)
    hit = r.hits[0]
    assert hit.item_id == many and hit.occurrences == 5 and r.total_occurrences == 5
    assert hit.best.seq == 0 and [o.seq for o in hit.more] == [3, 6, 9]       # best + `more_per_item` more
    r = Searcher(con, engine).search("run away", {})
    assert len(r.hits[0].more) == 4


def test_long_item_with_more_occurrences_is_not_ranked_below_a_short_one_with_one(con, engine, lib):
    short = film(con, engine, lib, "Short", "run away", "yes")
    filler = [f"filler line number {i} has words" for i in range(60)]
    long = film(con, engine, lib, "Long", "run away", *filler, "run away again")
    s = Searcher(con, engine)
    assert settings.get(con, "rank_length_normalisation") == 0.15
    assert ids(s.search("run away", {})) == [long, short]
    settings.set(con, "rank_length_normalisation", 0.75)      # the engine's own default would penalise the long one
    assert ids(s.search("run away", {})) == [short, long]


def test_ties_go_to_more_occurrences_then_title(con, engine, lib):
    b = film(con, engine, lib, "B Title", "same words")
    a = film(con, engine, lib, "A Title", "same words")
    assert ids(Searcher(con, engine).search("same words", {})) == [a, b]


def test_mistyped_word_is_corrected(con, engine, lib):
    film(con, engine, lib, "One", "I did it because I could")
    two = film(con, engine, lib, "Two", "this is because of you")
    store.refresh_vocab(con, engine)
    r = Searcher(con, engine).search("becuase of", {})
    assert (r.mode, r.used_text) == ("corrected", "because of") and ids(r) == [two]


def test_exact_search_never_corrects(con, engine, lib):
    film(con, engine, lib, "One", "I did it because I could")
    film(con, engine, lib, "Two", "this is because of you")
    store.refresh_vocab(con, engine)
    searcher = Searcher(con, engine)
    assert searcher.search("becuase of", {}).mode == "corrected"
    r = searcher.search("becuase of", {}, exact=True)          # the cached corrected answer must not leak in
    assert r.mode != "corrected" and r.corrected == []
    assert searcher.search("becuase of", {}).mode == "corrected"


def test_a_rare_real_word_is_left_alone(con, engine, lib):
    film(con, engine, lib, "Rare", "kenobi is here")
    film(con, engine, lib, "Common one", "kenobe wars begin")
    film(con, engine, lib, "Common two", "the kenobe wars continue")
    store.refresh_vocab(con, engine)
    r = Searcher(con, engine).search("kenobi wars", {})
    assert (r.mode, r.total_items) == ("none", 0)             # "kenobi" was not rewritten to the common "kenobe"
    assert Searcher(con, engine).search("kenobi", {}).mode == "exact"


def test_near_mode_when_words_are_close_but_not_adjacent(con, engine, lib):
    close = film(con, engine, lib, "Close", "the cat sat on the warm mat")
    film(con, engine, lib, "Far", "cat", *["x"] * 3, *["filler " * 20] * 4, "mat")
    r = Searcher(con, engine).search("mat cat", {})
    assert r.mode == "near" and r.total_occurrences is None and ids(r)[0] == close
    assert r.hits[0].occurrences == 1 and r.hits[0].best.seq == 0
    assert Searcher(con, engine).search("zzzz qqqq", {}).mode == "none"


def test_empty_query_browses_all_items_by_facet_ordered_by_title(con, engine, lib):
    b = film(con, engine, lib, "B Film", "x y", facets={"genre": ["Drama"]})
    a = film(con, engine, lib, "A Film", "x z", facets={"genre": ["Comedy"]})
    s = Searcher(con, engine)
    r = s.search("", {})
    assert (r.mode, r.total_items, r.total_occurrences) == ("none", 2, None) and ids(r) == [a, b]
    assert r.hits[0].best is None
    r = s.search("  ", {"genre": ["Drama"]})
    assert ids(r) == [b] and dict(r.facets["genre"]) == {"Comedy": 1, "Drama": 1}


def test_filters_narrow_hits_and_facets_follow_multi_select_rules(con, engine, lib):
    a = film(con, engine, lib, "A", "hello world", facets={"genre": ["Comedy"]}, year=1994)
    film(con, engine, lib, "B", "hello world", facets={"genre": ["Drama"]}, year=2004)
    film(con, engine, lib, "C", "hello world", facets={"genre": ["Drama", "Comedy"]}, year=1995)
    film(con, engine, lib, "D", "something else", facets={"genre": ["Horror"]})
    r = Searcher(con, engine).search("hello world", {"genre": ["Comedy"], "decade": ["1990s"]})
    assert r.total_items == 2 and a in ids(r)
    assert dict(r.facets["genre"]) == {"Comedy": 2, "Drama": 1}   # own selection does not narrow; the decade does
    assert dict(r.facets["decade"]) == {"1990s": 2}              # the genre filter removes B; D is not a text match
    assert r.total_occurrences == 2


def test_paging_and_locating_only_the_requested_page(con, engine, lib):
    made = [film(con, engine, lib, f"Film {i:02d}", "same line") for i in range(5)]
    s = Searcher(con, engine)
    p1, p2, p3 = (s.search("same line", {}, page=n, page_size=2) for n in (1, 2, 3))
    assert [ids(p) for p in (p1, p2, p3)] == [made[0:2], made[2:4], made[4:]]
    assert p1.total_items == 5
    assert s.search("same line", {}, page=4, page_size=2).hits == []


def test_second_search_with_a_different_filter_does_not_call_the_engine_again(con, engine, lib):
    film(con, engine, lib, "A", "hello world", facets={"genre": ["Comedy"]})
    film(con, engine, lib, "B", "hello world", facets={"genre": ["Drama"]})
    counting = CountingEngine(engine)
    s = Searcher(con, counting)
    assert s.search("hello world", {}).total_items == 2
    first = counting.calls
    assert first > 0
    assert s.search("hello world", {"genre": ["Drama"]}).total_items == 1
    assert s.search("Hello, WORLD!", {}, page=2, page_size=1).total_items == 2
    assert counting.calls == first
    s.search("something new", {})
    assert counting.calls > first


def test_cache_is_dropped_when_the_index_changes(con, engine, lib):
    film(con, engine, lib, "A", "hello world")
    now = [0.0]
    s = Searcher(con, engine, clock=lambda: now[0])
    assert s.search("hello world", {}).total_items == 1
    film(con, engine, lib, "B", "hello world again")
    assert s.search("hello world", {}).total_items == 1     # inside index_refresh_s the old view is kept
    now[0] = 6.0
    assert s.search("hello world", {}).total_items == 2


def test_hit_for_an_item_that_vanished_is_skipped(con, engine, lib):
    a = film(con, engine, lib, "A", "hello world")
    film(con, engine, lib, "B", "hello world")
    s = Searcher(con, engine)
    assert s.search("hello world", {}).total_items == 2
    con.execute("DELETE FROM transcript WHERE item_id = ?", (a,))
    r = s.search("hello world", {})
    assert [h.item_id for h in r.hits] != [] and a not in [h.item_id for h in r.hits]


def test_removed_gone_and_disabled_items_do_not_appear(con, engine, lib):
    keep = film(con, engine, lib, "Keep", "hello world")
    gone = film(con, engine, lib, "Gone", "hello world")
    off_lib = add_library(con, "Off", enabled=0)
    film(con, engine, off_lib, "Hidden", "hello world")
    con.execute("UPDATE item SET gone = 1 WHERE id = ?", (gone,))
    store.remove_item(con, engine, film(con, engine, lib, "Removed", "hello world"))
    assert ids(Searcher(con, engine).search("hello world", {})) == [keep]


def test_prefix_search(con, engine, lib):
    a = film(con, engine, lib, "A", "the quick brown fox")
    r = Searcher(con, engine).search("quick bro", {}, prefix=True)
    assert ids(r) == [a] and r.hits[0].best.seq == 0
    assert Searcher(con, engine).search("quick bro", {}).mode != "exact"


def test_cache_holds_at_most_64_matches(con, engine, lib):
    film(con, engine, lib, "A", "hello world")
    s = Searcher(con, engine)
    for i in range(80):
        s.search(f"word{i}", {})
    assert len(s._cache) == 64


# ---- D1: typing a misspelled last word --------------------------------------------------------------------------

def _typing_library(con, engine, lib):
    film(con, engine, lib, "B Film", "Stop kidding around")       # the speller only offers words found in two items
    a = film(con, engine, lib, "A Film", "Are you kidding me?", "No, I am not kidding.", "Anybody home")
    store.refresh_vocab(con, engine)
    return a


def test_typing_a_misspelled_last_word_is_corrected_like_a_submitted_search(con, engine, lib):
    a = _typing_library(con, engine, lib)
    live = Searcher(con, engine).search("are you kiding", {}, prefix=True)
    sent = Searcher(con, engine).search("are you kiding", {})
    assert (live.mode, live.used_text, ids(live)) == ("corrected", "are you kidding", [a])
    assert live.corrected == [{"from": "kiding", "to": "kidding"}] == sent.corrected
    assert (sent.mode, ids(sent)) == ("corrected", [a])


def test_a_single_misspelled_word_while_typing_is_corrected(con, engine, lib):
    a = _typing_library(con, engine, lib)
    live = Searcher(con, engine).search("kiding", {}, prefix=True)
    assert live.mode == "corrected" and a in ids(live) and len(ids(live)) == 2


def test_a_last_word_that_starts_a_vocabulary_word_is_never_rewritten(con, engine, lib):
    a = _typing_library(con, engine, lib)
    for typed in ("are you kidd", "are you kid", "are you k"):
        live = Searcher(con, engine).search(typed, {}, prefix=True)
        assert (live.mode, ids(live)) == ("exact", [a]), typed
    stays = Searcher(con, engine).search("zebra kidd", {}, prefix=True)
    assert stays.corrected == [] or all(c["from"] != "kidd" for c in stays.corrected)


def test_exact_turns_the_typing_correction_off(con, engine, lib):
    _typing_library(con, engine, lib)
    live = Searcher(con, engine).search("are you kiding", {}, prefix=True, exact=True)
    assert live.mode == "none" and live.hits == []


def test_a_word_in_the_vocabulary_is_not_rewritten_by_the_typing_retry(con, engine, lib):
    _typing_library(con, engine, lib)
    live = Searcher(con, engine).search("anybody kiding", {}, prefix=True)
    assert all(c["from"] != "anybody" for c in live.corrected)


def test_the_typing_correction_places_the_hit_on_the_whole_corrected_word(con, engine, lib):
    film(con, engine, lib, "B Film", "stop kidding around")
    a = film(con, engine, lib, "A Film", "kiddingly said", "are you kidding")
    film(con, engine, lib, "C Film", "kiddingly so")
    store.refresh_vocab(con, engine)
    live = Searcher(con, engine).search("kiding", {}, prefix=True)
    sent = Searcher(con, engine).search("kiding", {})
    assert (live.mode, live.used_text) == ("corrected", "kidding")
    hit = next(h for h in live.hits if h.item_id == a)
    assert (hit.occurrences, hit.best.text, hit.best.marks, hit.more) == (1, "are you kidding", ((8, 15),), [])
    placed = {h.item_id: (h.best.text, h.best.marks, len(h.more)) for h in live.hits}
    assert placed == {h.item_id: (h.best.text, h.best.marks, len(h.more)) for h in sent.hits}


class RecordingEngine:
    """The public TextIndex interface over the real engine, recording every call by name and arguments."""

    def __init__(self, inner: SqliteTextIndex):
        self.inner, self.calls = inner, []

    def _call(self, name, *args):
        self.calls.append((name, *args))
        return getattr(self.inner, name)(*args)

    def replace(self, item_id, text):
        return self._call("replace", item_id, text)

    def delete(self, item_id):
        return self._call("delete", item_id)

    def match_phrase(self, words, prefix=False):
        return self._call("match_phrase", list(words), prefix)

    def match_near(self, words, distance, stop=None):
        return self._call("match_near", list(words), distance, stop)

    def has_term(self, term):
        return self._call("has_term", term)

    def has_prefix(self, stem):
        return self._call("has_prefix", stem)

    def term_docs(self, term):
        return self._call("term_docs", term)

    def terms(self, min_docs=1):
        return self._call("terms", min_docs)

    def doc_count(self):
        return self._call("doc_count")


def test_deciding_whether_the_typed_stem_is_a_typo_runs_no_document_match(con, engine, lib):
    _typing_library(con, engine, lib)
    for typed, stem in (("zzqx a", "a"), ("zzqx kid", "kid"), ("are you kidx", "kidx")):
        recording = RecordingEngine(engine)
        Searcher(con, recording).search(typed, {}, prefix=True)
        phrase_calls = [c[1:] for c in recording.calls if c[0] == "match_phrase"]
        assert ([stem], True) not in phrase_calls, (typed, phrase_calls)
    assert Searcher(con, engine).search("are you kidx", {}, prefix=True).mode == "none"
    assert Searcher(con, engine).search("are you kiding", {}, prefix=True).mode == "corrected"


def test_the_extra_attempt_costs_nothing_when_something_matches(con, engine, lib):
    _typing_library(con, engine, lib)
    counting = CountingEngine(engine)
    Searcher(con, counting).search("are you kidd", {}, prefix=True)
    hit_calls, counting.calls = counting.calls, 0
    Searcher(con, counting).search("are you kidx", {}, prefix=True)
    assert hit_calls == 1                         # one phrase match, no retry
    assert counting.calls > hit_calls             # only the zero-result path pays for the retry


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_matches_with_no_line_lengths_yet_are_scored_without_nan(con, engine, lib):
    """During the first crawl the facet table can hold rows whose line lengths are still 0."""
    a = film(con, engine, lib, "A Film", "run away")
    con.execute("UPDATE item SET n_tokens = 0")
    result = Searcher(con, engine).search("run away", {})
    assert ids(result) == [a]
