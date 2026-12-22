"""scripts/fuzz_parse.py: the generator, the failure rules and the self-test, against the real reader and planted faults.
The reader runs in its own process, so a planted fault is a function in tests/hang_readers.py that the process imports."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fuzz_parse

from plexiac.subtitles.isolated import ParseWorker

pytestmark = pytest.mark.filterwarnings("ignore::pysubs2.warnings.PossibleMissedSubtitleWarning")


@pytest.fixture
def worker_for():
    made: list[ParseWorker] = []

    def build(reader: str, limit_s: float = 2.0) -> ParseWorker:
        w = ParseWorker(reader, limit_s=limit_s)
        made.append(w)
        return w
    yield build
    for w in made:
        w.close()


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
    assert list(tmp_path.iterdir()) == []       # each input was saved before its call and removed after it


def test_the_fuzzer_finds_a_planted_fault(tmp_path, capsys):
    code = fuzz_parse.main(["--seed", "5", "--max-inputs", "60", "--seconds", "60", "--out", str(tmp_path), "--skip-self-test",
                            "--reader", "hang_readers:broken"])
    assert code == 1
    saved = sorted(tmp_path.iterdir())
    assert saved and "KeyError" in capsys.readouterr().out
    assert any(p.suffix == ".json" for p in saved) and any(p.suffix == ".bin" for p in saved)


def test_a_value_error_is_the_documented_answer_and_nothing_else_is(worker_for):
    assert fuzz_parse.check_one(worker_for("hang_readers:not_found"), b"x", None, False, 2.0) is None
    assert "KeyError" in fuzz_parse.check_one(worker_for("hang_readers:broken"), b"x", None, False, 2.0)


def test_a_reader_that_holds_the_interpreter_lock_is_reported_stopped_and_gone(worker_for):
    """Red before the change: the time limit ran in a thread of the same process and could not fire while the lock was held,
    the call was then counted as a pass and run a second time."""
    w = worker_for("hang_readers:spin", limit_s=1.0)
    t0 = time.monotonic()
    why = fuzz_parse.check_one(w, b"x", None, False, 1.0)
    assert why and "longer than 1 s" in why and "stopped" in why
    assert time.monotonic() - t0 < 3.0
    assert not psutil.pid_exists(w.last_pid) or psutil.Process(w.last_pid).status() == psutil.STATUS_ZOMBIE


def test_a_call_that_finishes_over_the_limit_is_a_failure_too():
    class Slow:
        def run(self, data, hint, strip_sdh, **kw):
            time.sleep(0.3)
            return [], None

    why = fuzz_parse.check_one(Slow(), b"x", None, False, 0.1)
    assert why and "over the limit of 0.1 s" in why


def test_a_hang_is_reported_the_input_is_kept_and_the_run_exits_one(tmp_path, capsys):
    t0 = time.monotonic()
    code = fuzz_parse.main(["--seed", "5", "--max-inputs", "50", "--seconds", "60", "--timeout", "1", "--out", str(tmp_path),
                            "--skip-self-test", "--reader", "hang_readers:spin"])
    out = capsys.readouterr().out
    assert code == 1 and "FAIL input 1 " in out and "stopped" in out
    assert time.monotonic() - t0 < 10.0
    saved = {p.suffix: p for p in tmp_path.iterdir()}
    assert set(saved) == {".bin", ".json"}
    assert "stopped" in json.loads(saved[".json"].read_text())["why"]
    assert json.loads(out.strip().splitlines()[-1])["failures"] == 1


def test_the_input_is_on_disk_while_the_call_runs(tmp_path, monkeypatch):
    seen = []
    real = fuzz_parse.check_one

    def spy(worker, data, *a, **kw):
        seen.append(sorted(p.name for p in tmp_path.iterdir()))
        return real(worker, data, *a, **kw)

    monkeypatch.setattr(fuzz_parse, "check_one", spy)
    fuzz_parse.main(["--seed", "5", "--max-inputs", "3", "--seconds", "60", "--out", str(tmp_path), "--skip-self-test"])
    assert seen == [[f"fail-5-{i}.bin", f"fail-5-{i}.json"] for i in (1, 2, 3)]


def test_the_self_test_passes_on_the_real_reader_and_fails_on_a_reader_with_the_old_fault(worker_for):
    assert fuzz_parse.self_test(worker_for("plexiac.subtitles.parse:parse", limit_s=5.0)) == []
    problems = fuzz_parse.self_test(worker_for("hang_readers:broken", limit_s=5.0))
    assert problems and all("KeyError" in p for p in problems)


def test_the_self_test_covers_random_bytes_with_a_ttml_hint():
    cases = list(fuzz_parse.regression_inputs())
    assert sum(1 for _, hint in cases if hint == "ttml") >= 100
    assert any(data == b"\x00" for data, _ in cases)


def test_a_call_that_allocates_too_much_fails_and_a_fast_one_is_not_traced(worker_for):
    w = worker_for("hang_readers:hungry", limit_s=5.0)
    assert "allocated" in fuzz_parse.check_one(w, b"x", None, False, 5.0, memory_mib=20)
    assert fuzz_parse.check_one(w, b"x", None, False, 5.0, memory_mib=200) is None


def test_the_self_test_fails_when_the_reader_is_not_from_this_checkout(monkeypatch, tmp_path, worker_for):
    w = worker_for("plexiac.subtitles.parse:parse", limit_s=5.0)
    assert fuzz_parse.SRC.is_dir() and fuzz_parse.self_test(w) == []
    monkeypatch.setattr(fuzz_parse, "SRC", tmp_path)          # as if the reader had come from another tree
    problems = fuzz_parse.self_test(w)
    assert problems and "not the one in this checkout" in problems[0]


def test_the_reader_under_test_lives_under_the_checkout():
    from plexiac.subtitles import parse as mod
    assert fuzz_parse.SRC.resolve() in Path(mod.__file__).resolve().parents
