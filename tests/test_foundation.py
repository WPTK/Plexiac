from __future__ import annotations

from plexiac import db, textnorm


def test_norm_text_folds_case_accents_quotes_and_apostrophes():
    assert textnorm.norm_text("Don’t  PANIC — it’s café time!") == "dont panic its cafe time"
    assert textnorm.norm_text("♪ ♪") == ""
    assert textnorm.words("  Hello, World ") == ["hello", "world"]


def test_gap_token_cannot_come_from_dialogue():
    assert textnorm.GAP not in textnorm.norm_text("snake_case _ and __dunder__")


def test_display_text_keeps_punctuation_but_tidies_space():
    assert textnorm.display_text("“Oh,\n  really?”") == '"Oh, really?"'


def test_schema_migrates_once_and_has_the_search_table(con):
    assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert db.migrate(con) == len(db.MIGRATIONS)  # second run is a no-op
    con.execute("INSERT INTO doc(rowid, t) VALUES (1, 'i dont know _ what are you doing')")
    assert [r[0] for r in con.execute("SELECT rowid FROM doc WHERE doc MATCH '\"dont know\"'")] == [1]
    # a phrase cannot run across the gap token
    assert con.execute("SELECT count(*) FROM doc WHERE doc MATCH '\"know what\"'").fetchone()[0] == 0
    con.execute("DELETE FROM doc WHERE rowid = 1")
    assert con.execute("SELECT count(*) FROM doc WHERE doc MATCH 'know'").fetchone()[0] == 0


def test_transaction_rolls_back_on_error(con):
    try:
        with db.transaction(con):
            con.execute("INSERT INTO meta VALUES ('k', 'v')")
            raise ValueError
    except ValueError:
        pass
    assert con.execute("SELECT count(*) FROM meta").fetchone()[0] == 0


def test_settings_defaults_overrides_and_generation(con):
    from plexiac import settings

    assert settings.get(con, "scene_gap_ms") == 6000
    settings.set(con, "scene_gap_ms", 8000)
    assert settings.get(con, "scene_gap_ms") == 8000 and settings.all(con)["scene_gap_ms"] == 8000
    for bad in (lambda: settings.set(con, "nope", 1), lambda: settings.set(con, "quiet_hours", "x")):
        try:
            bad()
            raise AssertionError("expected an error")
        except (KeyError, TypeError):
            pass
    assert settings.generation(con) == 0
    settings.bump_generation(con)
    settings.bump_generation(con)
    assert settings.generation(con) == 2


def test_media_tables_exist(con):
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"probe", "cache_entry", "saved"} <= names
