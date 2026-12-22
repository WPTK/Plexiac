from __future__ import annotations

import random

import numpy as np
import pytest

from plexiac.index.sqlite_engine import SqliteTextIndex


def brute_count(tokens: list[str], phrase: list[str], prefix: bool = False) -> int:
    n = len(phrase)
    total = 0
    for i in range(len(tokens) - n + 1):
        window = tokens[i:i + n]
        if window[:-1] == phrase[:-1] and (window[-1].startswith(phrase[-1]) if prefix else window[-1] == phrase[-1]):
            total += 1
    return total


def as_dict(result) -> dict[int, int | float]:
    ids, vals = result
    return dict(zip(ids.tolist(), vals.tolist(), strict=True))


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


def test_phrase_counts_match_brute_force_including_clamped_idf_and_common_words(engine):
    rng = random.Random(7)
    vocab = ["the", "cat", "sat", "on", "mat", "dog", "ran", "far", "away", "_"]
    docs: dict[int, list[str]] = {}
    for item_id in range(1, 41):
        # "the" is in every document (idf clamped); length varies so the length term matters
        tokens = ["the"] + [rng.choice(vocab) for _ in range(rng.choice([5, 30, 200, 800]))]
        docs[item_id] = tokens
        engine.replace(item_id, " " + " ".join(tokens) + " ")
    for phrase in (["the"], ["cat"], ["the", "cat"], ["cat", "sat", "on"], ["far", "away"], ["on", "mat", "dog"]):
        got = as_dict(engine.match_phrase(phrase))
        want = {i: brute_count(t, phrase) for i, t in docs.items() if brute_count(t, phrase)}
        assert got == want, phrase


def test_counts_stay_exact_after_documents_are_replaced_and_removed(engine):
    rng = random.Random(3)
    docs: dict[int, list[str]] = {}
    for _ in range(4):
        for item_id in range(1, 21):
            tokens = [rng.choice(["a", "b", "c"]) for _ in range(rng.choice([4, 40, 120]))]
            docs[item_id] = tokens
            engine.replace(item_id, " " + " ".join(tokens) + " ")
        for item_id in (3, 9):
            engine.delete(item_id)
            docs.pop(item_id, None)
    got = as_dict(engine.match_phrase(["a", "b"]))
    assert got == {i: brute_count(t, ["a", "b"]) for i, t in docs.items() if brute_count(t, ["a", "b"])}


def test_prefix_phrase_counts(engine):
    engine.replace(1, " a cat sat catalogue catalog cats ")
    engine.replace(2, " nothing here ")
    assert as_dict(engine.match_phrase(["cat"], prefix=True)) == {1: 4}
    assert as_dict(engine.match_phrase(["a", "cat"], prefix=True)) == {1: 1}


def test_high_count_word_is_close(engine):
    tokens = ["word"] * 400 + ["other"] * 100
    engine.replace(1, " " + " ".join(tokens) + " ")
    engine.replace(2, " a short one ")
    engine.replace(3, " " + " ".join(["word", "x"] * 20) + " ")
    got = as_dict(engine.match_phrase(["word"]))
    assert abs(got[1] - 400) <= 1  # very large counts are approximate
    assert got[3] == 20


def test_no_match_returns_empty_arrays(engine):
    engine.replace(1, " a b c ")
    ids, counts = engine.match_phrase(["zzz"])
    assert len(ids) == 0 and len(counts) == 0


def test_phrase_does_not_cross_the_gap_token(engine):
    engine.replace(1, " one two _ three four ")
    assert len(engine.match_phrase(["two", "three"])[0]) == 0
    assert as_dict(engine.match_phrase(["three", "four"])) == {1: 1}


def test_replace_and_delete_leave_nothing_behind(engine):
    engine.replace(1, " alpha beta ")
    engine.replace(1, " gamma delta ")
    assert not engine.has_term("alpha")
    assert engine.has_term("gamma")
    assert engine.doc_count() == 1
    engine.delete(1)
    engine.delete(1)  # not an error
    assert not engine.has_term("gamma")
    assert dict(engine.terms()) == {}
    assert engine.doc_count() == 0


def test_terms_exclude_gap_and_filter_by_documents(engine):
    engine.replace(1, " red _ blue ")
    engine.replace(2, " red green ")
    assert dict(engine.terms()) == {"red": 2, "blue": 1, "green": 1}
    assert dict(engine.terms(min_docs=2)) == {"red": 2}
    assert engine.has_term("red") and not engine.has_term("_") and not engine.has_term("re")


def test_near_finds_words_close_together_in_any_order(engine):
    engine.replace(1, " cat sat on the mat ")
    engine.replace(2, " cat " + "x " * 30 + "mat ")
    ids, scores, complete = engine.match_near(["mat", "cat"], 5)
    assert ids.tolist() == [1] and complete
    assert scores.dtype == np.float32 and scores[0] > 0
    assert sorted(engine.match_near(["mat", "cat"], 40)[0].tolist()) == [1, 2]
