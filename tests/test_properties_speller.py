"""Property tests for typo correction: a word the index knows is never rewritten, and every suggestion is near."""
from __future__ import annotations

import pytest

pytest.importorskip("hypothesis")
from hypothesis import assume, given
from hypothesis import strategies as st
from rapidfuzz.distance import OSA

from plexiac import db
from plexiac.index import store
from plexiac.index.search import Searcher
from plexiac.index.speller import MIN_WORD_LEN, RARE_DOCS, SHORT_WORD_LEN, Speller, candidates, did_you_mean
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

word = st.text("abcde", min_size=1, max_size=9)
vocab = st.dictionaries(word, st.integers(1, 200), max_size=25)
query = st.lists(word, min_size=1, max_size=4)


class Known:
    """Just enough of a TextIndex for candidates() and did_you_mean(): which words exist and in how many items."""

    def __init__(self, docs: dict[str, int]):
        self.docs = docs

    def has_term(self, term: str) -> bool:
        return self.docs.get(term, 0) > 0

    def term_docs(self, term: str) -> int:
        return self.docs.get(term, 0)


@given(terms=vocab, words=query, known=st.sets(word, max_size=6), cap=st.integers(1, 10))
def test_candidates_keep_known_words(terms, words, known, cap):
    engine = Known({**terms, **dict.fromkeys(known, 1)})
    speller = Speller(terms.items())
    got = list(candidates(words, engine, speller, cap=cap))
    assert len(got) <= cap
    assert len({tuple(c) for c in got}) == len(got)
    for fixed in got:
        assert len(fixed) == len(words)
        for before, after in zip(words, fixed, strict=True):
            if engine.has_term(before):
                assert after == before          # the rule: a word that exists is never rewritten
            else:
                assert after != before and OSA.distance(before, after) <= 2


@given(terms=vocab, picks=st.data())
def test_all_known_words_get_no_candidates(terms, picks):
    assume(terms)
    words = picks.draw(st.lists(st.sampled_from(sorted(terms)), min_size=1, max_size=4))
    assert list(candidates(words, Known(terms), Speller(terms.items()))) == []


@given(terms=vocab, typed=st.data(), limit=st.integers(1, 5), min_docs=st.integers(0, 50))
def test_suggestions_are_near_sorted_and_never_the_word_itself(terms, typed, limit, min_docs):
    """`typed` is often a word of the vocabulary itself, the case where returning the word would be easy to do."""
    typed = typed.draw(st.sampled_from(sorted(terms)) if terms and typed.draw(st.booleans()) else word)
    speller = Speller(terms.items())
    got = speller.suggest(typed, limit, min_docs=min_docs)
    assert len(got) <= limit
    assert len(set(got)) == len(got)
    if len(typed) < MIN_WORD_LEN:
        assert got == []
    reach = 1 if len(typed) < SHORT_WORD_LEN else 2
    keys = []
    for term in got:
        assert term != typed
        assert 0 < OSA.distance(typed, term) <= reach
        assert terms[term] >= min_docs
        keys.append((OSA.distance(typed, term), -terms[term]))
    assert keys == sorted(keys)
    if len(typed) >= MIN_WORD_LEN and len(got) < limit:      # nothing in reach was left out
        near = {t for t, n in terms.items() if 0 < OSA.distance(typed, t) <= reach and n >= min_docs}
        assert set(got) == near


@given(terms=vocab, words=query)
def test_did_you_mean_changes_only_rare_words(terms, words):
    engine = Known(terms)
    out = did_you_mean(words, engine, Speller(terms.items()))
    if out is None:
        return
    fixed, changes = out
    assert len(fixed) == len(words)
    for before, after in zip(words, fixed, strict=True):
        if before != after:
            assert 0 < terms.get(before, 0) <= RARE_DOCS
            assert terms.get(after, 0) > terms[before]
    assert [c["from"] for c in changes] == [w for w, f in zip(words, fixed, strict=True) if w != f]


@given(lines=st.lists(st.lists(word, min_size=1, max_size=6).map(" ".join), min_size=2, max_size=8), picks=st.data(),
       prefix=st.booleans())
def test_search_never_corrects_a_query_made_of_known_words(lines, picks, prefix):
    """Through the public entry point: every word of the query is in the index, so the answer is never a correction,
    whether the words are found together, near each other or not at all."""
    con = db.connect(":memory:")
    db.migrate(con)
    try:
        engine = SqliteTextIndex(con)
        lib = add_library(con)
        for n, half in enumerate((lines[::2], lines[1::2])):
            if half:
                index(con, engine, add_item(con, lib, f"Film {n}"), say(*half))
        store.refresh_vocab(con, engine)
        vocabulary = sorted({w for line in lines for w in line.split()})
        words = picks.draw(st.lists(st.sampled_from(vocabulary), min_size=1, max_size=4))
        result = Searcher(con, engine).search(" ".join(words), {}, prefix=prefix)
        assert result.mode != "corrected"
        assert result.corrected == []
    finally:
        con.close()
