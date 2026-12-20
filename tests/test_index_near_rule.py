"""One near rule for the engine, the locator and the design doc: every distinct query word inside one scene, with at
most `distance` other tokens among them. Checked against a brute-force reference on random small corpora."""
from __future__ import annotations

import random

import pytest

from plexiac import db, textnorm
from plexiac.index import locator, sqlite_engine
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

GAP = textnorm.GAP


def reference(tokens: list[str], words: list[str], distance: int) -> bool:
    """The rule, by brute force: some stretch of one scene holds every distinct word and at most `distance` other
    tokens, so it is at most (distinct words + distance) tokens long."""
    wanted = set(words)
    width = len(wanted) + distance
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


def test_three_words_with_distance_other_tokens_among_them_match(con, engine):
    item = add_item(con, add_library(con), "A Film")
    index(con, engine, item, say("alpha one beta gamma"))            # one other token among three words
    assert engine.match_near(["alpha", "beta", "gamma"], 1)[0].tolist() == [item]
    assert locator.locate_near(con, item, ["alpha", "beta", "gamma"], 1)[0] == 1


def test_three_words_with_more_than_distance_other_tokens_do_not(con, engine):
    item = add_item(con, add_library(con), "A Film")
    index(con, engine, item, say("alpha one two beta gamma"))        # two other tokens, distance 1
    assert engine.match_near(["alpha", "beta", "gamma"], 1)[0].tolist() == []
    assert locator.locate_near(con, item, ["alpha", "beta", "gamma"], 1) == (0, [])
