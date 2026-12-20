from __future__ import annotations

import pytest

from plexiac.index import store
from plexiac.index.speller import Speller, candidates
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say


class KnownWords:
    """Just enough of a TextIndex for candidates()."""

    def __init__(self, *known: str):
        self.known = set(known)

    def has_term(self, term: str) -> bool:
        return term in self.known


VOCAB = [("because", 50), ("beacon", 5), ("bacon", 9), ("breakfast", 30), ("brekfast", 2), ("the", 900),
         ("them", 80), ("they", 70), ("kenobi", 4)]


def test_suggest_orders_by_distance_then_by_how_common():
    s = Speller(VOCAB)
    assert s.suggest("beacn") == ["beacon"]             # "bacon" is two edits away
    assert s.suggest("brekfasts") == ["brekfast", "breakfast"]   # one edit beats two, then item count
    # equal distance: the term found in more items comes first
    assert s.suggest("thex") == ["the", "them", "they"]


def test_longer_words_allow_two_edits_and_short_ones_one():
    s = Speller(VOCAB)
    assert s.suggest("breekfats") == ["breakfast", "brekfast"]    # 9 letters, two edits
    assert s.suggest("becuase") == ["because"]           # 7 letters, one edit (transposition)
    assert s.suggest("bexxuse") == []                    # 7 letters, two edits: too far


def test_transposition_costs_one_edit():
    assert Speller(VOCAB).suggest("teh") == ["the"]


def test_the_word_itself_and_very_short_words_are_not_suggested():
    s = Speller([("cat", 5), ("cut", 4), ("cart", 9)])
    assert s.suggest("cat") == ["cart", "cut"]
    assert s.suggest("ct") == []


def test_limit():
    assert len(Speller(VOCAB).suggest("thex", limit=2)) == 2


def test_load_reads_the_vocab_table_with_min_docs(con):
    con.executemany("INSERT INTO vocab(term, docs) VALUES (?, ?)", [("common", 3), ("typo", 1)])
    assert len(Speller.load(con)) == 1
    assert len(Speller.load(con, min_docs=1)) == 2
    assert Speller.load(con).suggest("commen") == ["common"]


def test_a_typo_in_one_subtitle_file_is_never_offered(con):
    lib = add_library(con)
    engine = SqliteTextIndex(con)
    a, b, c = (add_item(con, lib, t) for t in "abc")
    index(con, engine, a, say("the breakfast table"))
    index(con, engine, b, say("the breakfast club"))
    index(con, engine, c, say("the brekfast mistake"))
    store.refresh_vocab(con, engine)
    assert Speller.load(con).suggest("brekfats") == ["breakfast"]
    assert "brekfast" not in Speller.load(con).suggest("brekfas")


def test_candidates_never_touch_a_word_the_index_knows():
    speller = Speller(VOCAB)
    engine = KnownWords("the", "kenobi", "beacn")        # "beacn" is a real (rare) word here
    assert list(candidates(["the", "kenobi"], engine, speller)) == []
    assert list(candidates(["beacn"], engine, speller)) == []


def test_candidates_correct_unknown_words_best_first_up_to_the_cap():
    speller = Speller(VOCAB)
    engine = KnownWords("the", "kenobi")
    got = list(candidates(["the", "kenobi", "becuase"], engine, speller))
    assert got[0] == ["the", "kenobi", "because"]
    both = list(candidates(["thx", "becuase"], KnownWords(), speller))
    assert both[0] == ["the", "because"] and len(set(map(tuple, both))) == len(both)
    assert len(list(candidates(["thex", "bacn"], KnownWords(), speller, cap=2))) == 2


def test_no_candidates_when_an_unknown_word_has_no_suggestion():
    assert list(candidates(["zzzzzz", "the"], KnownWords("the"), Speller(VOCAB))) == []


@pytest.mark.parametrize("words", [[], ["the"]])
def test_nothing_to_correct(words):
    assert list(candidates(words, KnownWords("the"), Speller(VOCAB))) == []
