"""One near rule for the engine, the locator and the design doc (FTS5's own NEAR rule): every distinct query word
inside one scene, in a stretch of at most `distance` + 2 tokens. Checked against a brute-force reference on random
small corpora."""
from __future__ import annotations

import random

import pytest

from plexiac import db, textnorm
from plexiac.index import locator, sqlite_engine
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

GAP = textnorm.GAP


def reference(tokens: list[str], words: list[str], distance: int) -> bool:
    """The rule, by brute force: some stretch of one scene, at most `distance` + 2 tokens long, holds every distinct
    word."""
    wanted = set(words)
    width = distance + 2
    for start, token in enumerate(tokens):
        if token not in wanted:
            continue
        seen = set()
        for t in tokens[start:start + width]:
            if t == GAP:
                break
            if t in wanted:
                seen.add(t)
        if seen == wanted:
            return True
    return False


def _corpus(docs: list[list[str]]):
    con = db.connect(":memory:")
    db.migrate(con)
    for i, tokens in enumerate(docs, 1):
        norm = " " + " ".join(tokens) + " "
        con.execute("INSERT INTO doc(rowid, t) VALUES (?, ?)", (i, norm))
        con.execute("INSERT INTO transcript(item_id, norm, starts, seqs) VALUES (?, ?, x'', x'')", (i, norm))
    return con


@pytest.mark.parametrize("read_batch", [0, None], ids=["fts-ladder", "default"])
def test_engine_and_locator_follow_the_rule_on_random_corpora(monkeypatch, read_batch):
    """`read_batch` 0 makes the engine settle everything FTS5 can before reading any transcript; with the default
    these small corpora are decided by reading them."""
    if read_batch is not None:
        monkeypatch.setattr(sqlite_engine, "READ_BATCH", read_batch, raising=False)
    rnd = random.Random(20261220 if read_batch is None else 1220)
    alphabet = list("abcde")
    corpora = 0
    for _ in range(250):                      # 250 queries, each over 10 small corpora of 1 to 8 items
        docs = [[GAP if rnd.random() < 0.15 else rnd.choice(alphabet) for _ in range(rnd.randint(1, 14))]
                for _ in range(sum(rnd.randint(1, 8) for _ in range(10)))]
        corpora += 10
        words = [rnd.choice(alphabet[:4]) for _ in range(rnd.randint(2, 5))]
        distance = rnd.choice([0, 1, 2, 3, 4, 12])
        con = _corpus(docs)
        try:
            expected = {i for i, tokens in enumerate(docs, 1) if reference(tokens, words, distance)}
            got = {int(i) for i in SqliteTextIndex(con).match_near(words, distance)[0]}
            everything = list(range(1, len(docs) + 1))
            located = set(everything) - locator.items_without_near_window(con, everything, words, distance)
        finally:
            con.close()
        if got != expected or located != expected:
            pytest.fail(f"words {words} distance {distance}: engine {sorted(got - expected)} extra, "
                        f"{sorted(expected - got)} missing; locator {sorted(located ^ expected)} differ; "
                        f"docs {[docs[i - 1] for i in sorted((got ^ expected) | (located ^ expected))][:3]}")
    assert corpora >= 2500


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


def test_three_words_with_distance_tokens_between_the_first_and_last_match(con, engine):
    item = add_item(con, add_library(con), "A Film")
    index(con, engine, item, say("alpha one beta gamma"))            # two tokens between alpha and gamma
    assert engine.match_near(["alpha", "beta", "gamma"], 2)[0].tolist() == [item]
    assert locator.locate_near(con, item, ["alpha", "beta", "gamma"], 2)[0] == 1


def test_a_matched_item_shows_and_counts_only_windows_the_engine_would_match(con, engine):
    item = add_item(con, add_library(con), "A Film")
    index(con, engine, item, say("alpha beta gamma", "some filler words in between here", "alpha one two beta gamma"))
    assert engine.match_near(["alpha", "beta", "gamma"], 2)[0].tolist() == [item]
    total, found = locator.locate_near(con, item, ["alpha", "beta", "gamma"], 2)
    assert (total, [o.seq for o in found]) == (1, [0])


def test_three_words_with_more_than_distance_tokens_between_do_not(con, engine):
    """The engine never matched this; the locator used to show it as a window of a matched item."""
    item = add_item(con, add_library(con), "A Film")
    index(con, engine, item, say("alpha one two beta gamma"))        # three tokens between alpha and gamma
    assert engine.match_near(["alpha", "beta", "gamma"], 2)[0].tolist() == []
    assert locator.locate_near(con, item, ["alpha", "beta", "gamma"], 2) == (0, [])
