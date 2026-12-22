"""scripts/fuzz_parse.py: the generator, the failure rules and the self-test, against the real parser and a planted fault."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fuzz_parse

pytestmark = pytest.mark.filterwarnings("ignore::pysubs2.warnings.PossibleMissedSubtitleWarning")

PLANT = b"PLANTED-FAULT"


def test_the_seed_reproduces_the_inputs():
    a = [x for _, x in zip(range(300), fuzz_parse.generate(42), strict=False)]
    b = [x for _, x in zip(range(300), fuzz_parse.generate(42), strict=False)]
    c = [x for _, x in zip(range(300), fuzz_parse.generate(43), strict=False)]
    assert a == b != c


def test_a_clean_run_with_a_fixed_seed_exits_zero(tmp_path, capsys):
    code = fuzz_parse.main(["--seed", "5", "--max-inputs", "30", "--seconds", "60", "--out", str(tmp_path)])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0
    assert out["inputs"] == 30 and out["failures"] == 0 and out["seed"] == 5
    assert list(tmp_path.iterdir()) == []


def test_the_fuzzer_finds_a_planted_fault(monkeypatch, tmp_path, capsys):
    real = fuzz_parse.parse

    def parse(data, hint=None, *, strip_sdh=False):
        if len(data) > 5:
            raise RecursionError("planted")
        return real(data, hint, strip_sdh=strip_sdh)

    monkeypatch.setattr(fuzz_parse, "parse", parse)
    code = fuzz_parse.main(["--seed", "5", "--max-inputs", "60", "--seconds", "60", "--out", str(tmp_path), "--skip-self-test"])
    assert code == 1
    saved = sorted(tmp_path.iterdir())
    assert saved and "RecursionError" in capsys.readouterr().out
    assert any(p.suffix == ".json" for p in saved) and any(p.suffix == ".bin" for p in saved)


def test_a_value_error_is_the_documented_answer_and_nothing_else_is():
    def raises(exc):
        def parse(data, hint=None, *, strip_sdh=False):
            raise exc
        return parse
    assert fuzz_parse.check_one(raises(ValueError("unrecognised subtitle format")), b"x", None, False, 2.0) is None
    for exc in (KeyError("end"), RecursionError(), MemoryError()):
        assert type(exc).__name__ in fuzz_parse.check_one(raises(exc), b"x", None, False, 2.0)


def test_a_slow_input_fails_without_signal_alarm():
    def slow(data, hint=None, *, strip_sdh=False):
        time.sleep(1.0)
        return []
    t0 = time.monotonic()
    why = fuzz_parse.check_one(slow, b"x", None, False, 0.05)
    assert "longer than" in why and time.monotonic() - t0 < 0.8


def test_the_self_test_passes_on_the_fixed_parser_and_fails_on_the_old_fault(monkeypatch):
    assert fuzz_parse.self_test() == []
    import xml.etree.ElementTree as ET

    from plexiac.subtitles import parse as mod

    real = mod.parse

    def old(data, hint=None, *, strip_sdh=False):    # the TTML reader's own error reaching the caller, as it once did
        if (hint or "").lower() == "ttml" and data[:1] in (b"\x00", b"<"):
            raise ET.ParseError("unclosed token")
        return real(data, hint, strip_sdh=strip_sdh)

    monkeypatch.setattr(fuzz_parse, "parse", old)
    problems = fuzz_parse.self_test()
    assert problems and all("ParseError" in p for p in problems)


def test_the_self_test_covers_random_bytes_with_a_ttml_hint():
    cases = list(fuzz_parse.regression_inputs())
    assert sum(1 for _, hint in cases if hint == "ttml") >= 100
    assert any(data == b"\x00" for data, _ in cases)


def test_a_call_that_allocates_too_much_fails_and_a_fast_one_is_not_traced():
    def hungry(data, hint=None, *, strip_sdh=False):
        block = bytearray(40 * 2**20)
        time.sleep(0.08)
        return [len(block)]
    assert "allocated" in fuzz_parse.check_one(hungry, b"x", None, False, 2.0, memory_mib=20)
    assert fuzz_parse.check_one(hungry, b"x", None, False, 2.0, memory_mib=200) is None


def test_the_self_test_fails_when_the_reader_is_not_from_this_checkout(monkeypatch, tmp_path):
    assert fuzz_parse.SRC.is_dir() and fuzz_parse.self_test() == []
    monkeypatch.setattr(fuzz_parse, "SRC", tmp_path)          # as if the reader had come from another tree
    problems = fuzz_parse.self_test()
    assert problems and "not the one in this checkout" in problems[0]


def test_the_reader_under_test_lives_under_the_checkout():
    from plexiac.subtitles import parse as mod
    assert fuzz_parse.SRC.resolve() in Path(mod.__file__).resolve().parents
