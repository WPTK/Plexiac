"""match_phrase reads the hits and the index statistics from one snapshot, and its maths cannot raise."""
from __future__ import annotations

import pytest

from plexiac import db
from plexiac.index.sqlite_engine import SqliteTextIndex, _idf


def test_a_commit_between_the_match_and_the_statistics_does_not_change_the_counts(tmp_path):
    path = tmp_path / "p.db"
    con = db.open_database(path)
    engine = SqliteTextIndex(con)
    for i in range(1, 6):
        engine.replace(i, "alpha beta " * i + "filler " * 20)
    for i in range(6, 11):
        engine.replace(i, "other words only " * 5)
    expected = dict(zip(*(a.tolist() for a in engine.match_phrase(["alpha", "beta"])), strict=True))
    assert expected == {1: 1, 2: 2, 3: 3, 4: 4, 5: 5}

    real = engine._averages
    committed: list[bool] = []

    def averages():
        if not committed:        # the crawler thread commits a pile of long documents right here
            other = db.connect(path)
            with db.transaction(other):
                for i in range(100, 160):
                    other.execute("INSERT INTO doc(rowid, t) VALUES (?, ?)", (i, "long " * 400))
            other.close()
            committed.append(True)
        return real()

    engine._averages = averages
    got = dict(zip(*(a.tolist() for a in engine.match_phrase(["alpha", "beta"])), strict=True))
    assert committed
    assert got == expected
    con.close()


@pytest.mark.parametrize("n_docs, n_hit", [(10, 3), (5, 5), (3, 5), (0, 1), (1, 1)])
def test_idf_is_positive_and_never_raises(n_docs, n_hit):
    assert _idf(n_docs, n_hit) >= 1e-6
