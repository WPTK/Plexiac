"""The gate's reader scenarios, fed with fakes: no Docker, no FFmpeg, no Tesseract, no speech program.

Each check must fail on the input that should fail it, and a step that could not run must say so (a check left at None, a
budget left unset), because the gate counts both as a failure.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from test_gate_checks import FakeDocker, FakeSampler, done, smp

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

ENGLISH, OTHER = 1, 2
WORD, DECOY = "keys", "quarry"


def manifest_files(speech=True):
    """The manifest entries the fixture builder writes for the three reader fixtures (only the fields the gate reads)."""
    files = [
        {"name": "reader_pictures.mkv", "tags": ["reader"], "reader": {"lane": "ocr", "word": WORD, "other_word": DECOY},
         "subtitles": [{"index": ENGLISH, "codec": "hdmv_pgs_subtitle", "language": "eng"},
                       {"index": OTHER, "codec": "hdmv_pgs_subtitle", "language": "jpn"}]},
        {"name": "reader_captions.m2v", "tags": ["reader"], "reader": {"lane": "captions", "word": "library"}, "subtitles": []}]
    if speech:
        files.append({"name": "reader_speech.mkv", "tags": ["reader"], "reader": {"lane": "speech", "word": "country"}, "subtitles": []})
    return files


class FakeApp:
    """What the app answers while a reader runs. `item` and `lanes` are what the title and the job counts look like at the end."""

    def __init__(self, item_id, lane, *, item=None, lanes=None, hits=None, cues=("Where did you put the keys",)):
        self.id, self.lane = item_id, lane
        self.item = item or {"id": item_id, "sub_state": "indexed", "sub_source": lane, "n_cues": 3,
                             "sub_detail": {"reason": "", "track": {"index": ENGLISH, "language": "eng"}}}
        self.lanes = lanes or {"pending": 0, "running": 0, "done": 1, "failed": 0}
        self.hits = hits if hits is not None else {WORD: [{"item_id": item_id}], "library": [{"item_id": item_id}],
                                                  "country": [{"item_id": item_id}], DECOY: []}
        self.cues = list(cues)
        self.requests = []
        self.settings = []

    def __call__(self, method, path, body=None, **kw):
        self.requests.append((method, path))
        if method == "PUT" and path == "/api/settings":
            self.settings.append(body)
            return 200, {}, b"{}", 0.0
        if path == "/api/status":
            return 200, {}, json.dumps({"crawler": {"lanes": {self.lane: self.lanes}}}).encode(), 0.0
        if path == f"/api/items/{self.id}":
            return 200, {}, json.dumps(self.item).encode(), 0.0
        if path.startswith(f"/api/items/{self.id}/cues"):
            return 200, {}, json.dumps({"cues": [{"text": t} for t in self.cues]}).encode(), 0.0
        if path.startswith("/api/search?q="):
            return 200, {}, json.dumps({"hits": self.hits.get(path.split("=", 1)[1], [])}).encode(), 0.0
        raise AssertionError(f"the reader step asked for {method} {path}")


def tmp_listing(*listings):
    """`ls -A /tmp` answers, one per call."""
    calls = iter(listings)
    return lambda args: done("\n".join(next(calls)))


@pytest.fixture
def reader_gate(make_gate, gate, monkeypatch):
    """A gate with the three reader titles seeded, a fake app and a fake container. `run(lane, ...)` runs one step."""
    def build(lane="ocr", *, speech=True, app=None, tmp=(("a.jsonl",), ("a.jsonl",)), samples=None, queued=None):
        g = make_gate(manifest_files(speech))
        fixture = gate.READER_BY_LANE[lane].fixture
        g.reader_ids = {f["name"]: 10 + n for n, f in enumerate(manifest_files(speech))}
        g.reader_jobs = {"reader_pictures.mkv": "ocr", "reader_captions.m2v": "captions", "reader_speech.mkv": "speech"}
        if queued:
            g.reader_jobs[fixture] = queued
        g.fake = app or FakeApp(g.reader_ids.get(fixture, 0), lane)
        monkeypatch.setattr(g.http, "call", g.fake)
        monkeypatch.setattr(gate, "docker", FakeDocker({"ls -A /tmp": tmp_listing(*tmp)}))
        monkeypatch.setattr(gate.time, "sleep", lambda s: None)       # a word that is never found is asked for again
        g.sampler = FakeSampler(samples or [smp(ffn=1), smp(ffn=0)])
        return g
    return build


def run(g, lane):
    g.step(f"reader-{lane}", lambda: g.reader_step(lane))


# ---- the pure checks -------------------------------------------------------------------------------------------------------

def test_reader_memory_adds_ffmpeg_the_reader_program_and_the_apps_growth(gate):
    samples = [{"ffmpeg": [100 * 1024], "prog": [50 * 1024, 20 * 1024], "app_kb": 300 * 1024},
               {"ffmpeg": [], "prog": [], "app_kb": 250 * 1024}]
    assert gate.reader_rss_peak(samples, 200 * 1024) == pytest.approx(270.0)       # 100 + (50 + 20) + (300 - 200); the other sample is 50
    assert gate.reader_rss_peak([], 0) is None
    # a sample from before the sampler learned about reader programs has no "prog" key
    assert gate.reader_rss_peak([{"ffmpeg": [2048], "app_kb": 0}], 0) == 2.0


def test_the_apps_size_before_the_step_is_not_the_readers(gate):
    """The app process is large from earlier steps; only its growth during the step counts."""
    assert gate.reader_rss_peak([{"ffmpeg": [], "prog": [], "app_kb": 400 * 1024}], 400 * 1024) == 0.0
    assert gate.reader_rss_peak([{"ffmpeg": [], "prog": [], "app_kb": 300 * 1024}], 400 * 1024) == 0.0


def test_only_new_private_folders_with_the_readers_names_count(gate):
    before = ["gate-samples.jsonl", "ocr-old"]
    after = ["gate-samples.jsonl", "ocr-old", "ocr-9x", "plexiac-cc-1", "other"]
    assert gate.new_tmp_names(before, after, ("ocr-",)) == ["ocr-9x"]
    assert gate.new_tmp_names(before, after, ("plexiac-cc-",)) == ["plexiac-cc-1"]
    assert gate.new_tmp_names(before, before, ("ocr-",)) == []


def test_a_lane_is_finished_only_when_nothing_waits_and_something_ended(gate):
    assert gate.lane_finished({"pending": 0, "running": 0, "done": 1, "failed": 0})
    assert gate.lane_finished({"pending": 0, "running": 0, "done": 0, "failed": 1})
    assert not gate.lane_finished({"pending": 1, "running": 0, "done": 0, "failed": 0})
    assert not gate.lane_finished({"pending": 0, "running": 1, "done": 0, "failed": 0})
    assert not gate.lane_finished({})                         # no job was ever counted: nothing ran


@pytest.mark.parametrize("change,expect", [
    ({}, True), ({"sub_state": "failed"}, False), ({"sub_source": "embedded"}, False), ({"n_cues": 0}, False),
    ({"sub_state": "bitmap", "sub_source": None, "n_cues": 0}, False)])
def test_indexed_needs_the_state_the_source_and_cues(gate, change, expect):
    item = {"sub_state": "indexed", "sub_source": "ocr", "n_cues": 3, "sub_detail": {"reason": "Read the pictures and found no text."}}
    ok, detail = gate.indexed_verdict("ocr", {**item, **change}, ["a cue"])
    assert ok is expect
    if not expect:
        assert "expected indexed from ocr" in detail and "found no text" in detail      # says what was seen


def test_found_needs_this_title_among_the_hits(gate):
    assert gate.found_verdict("keys", 5, [{"item_id": 1}, {"item_id": 5}], [])[0] is True
    ok, detail = gate.found_verdict("keys", 5, [{"item_id": 1}], ["Wehre did yuo"])
    assert ok is False and "Wehre did yuo" in detail          # the cues read are shown, so a misreading is visible


def test_the_other_track_check_needs_one_job_on_the_english_track_and_none_of_its_words(gate):
    item = {"id": 5, "sub_detail": {"track": {"index": ENGLISH, "language": "eng"}}}
    one = {"pending": 0, "running": 0, "done": 1, "failed": 0}
    assert gate.other_track_verdict(item, ENGLISH, one, DECOY, [])[0] is True
    ok, detail = gate.other_track_verdict({**item, "sub_detail": {"track": {"index": OTHER, "language": "jpn"}}}, ENGLISH, one, DECOY, [])
    assert ok is False and "stream 2 (jpn)" in detail
    ok, detail = gate.other_track_verdict(item, ENGLISH, {**one, "done": 2}, DECOY, [])
    assert ok is False and "2 jobs" in detail
    ok, detail = gate.other_track_verdict(item, ENGLISH, one, DECOY, [{"item_id": 5}])
    assert ok is False and DECOY in detail
    assert gate.other_track_verdict(item, ENGLISH, one, DECOY, [{"item_id": 9}])[0] is True      # another title's hit is not this one's


# ---- the budgets and the checks are declared, and nothing else moved ---------------------------------------------------------

def test_each_reader_has_a_stated_limit_inside_the_container(gate):
    rows = {b["name"]: b for b in gate.BUDGETS}
    assert {n: (rows[n]["limit"], rows[n]["unit"]) for n in ("reader_rss_ocr", "reader_rss_captions", "reader_rss_speech")} == {
        "reader_rss_ocr": (150, "MiB"), "reader_rss_captions": (77, "MiB"), "reader_rss_speech": (300, "MiB")}
    assert all(b["limit"] < 2048 for b in rows.values() if b["unit"] == "MiB")             # and so inside the 2 GB
    assert len({b["name"] for b in gate.BUDGETS}) == len(gate.BUDGETS)


def test_every_reader_check_is_declared_once(gate):
    names = [n for n in gate.CHECKS if n.startswith("reader_")]
    assert sorted(names) == sorted({
        "reader_ocr_indexed", "reader_ocr_found", "reader_ocr_other_track_unread", "reader_ocr_tmp_gone",
        "reader_captions_indexed", "reader_captions_found", "reader_captions_tmp_gone",
        "reader_speech_indexed", "reader_speech_found", "reader_speech_tmp_gone"})
    assert len(set(gate.CHECKS)) == len(gate.CHECKS)


def test_the_readers_run_after_the_timing_steps_and_before_the_filesystem_check(make_gate):
    labels = [label for label, _ in make_gate().steps()]
    last_timed = max(labels.index(n) for n in ("pressure", "small-jobs", "cancel"))
    readers = [labels.index(n) for n in ("seed-readers", "reader-ocr", "reader-captions", "reader-speech")]
    assert readers == sorted(readers) and min(readers) > last_timed
    assert max(readers) < labels.index("filesystem") < labels.index("shutdown")
    assert labels.index("search") < min(readers)           # the earlier steps run on the library they always ran on


# ---- one reader step -------------------------------------------------------------------------------------------------------

def test_a_reader_that_does_its_job_passes_every_check_and_is_measured(reader_gate):
    g = reader_gate("ocr", samples=[smp(ffn=1), smp(ffn=0)])
    run(g, "ocr")
    assert {n: c["ok"] for n, c in g.c.items()} == {"reader_ocr_tmp_gone": True, "reader_ocr_indexed": True,
                                                    "reader_ocr_found": True, "reader_ocr_other_track_unread": True}
    assert g.m["reader_rss_ocr"] == pytest.approx(200_000 / 1024)           # one 200,000 KiB ffmpeg in the fake sample
    assert g.detail["errors"] == []


def test_the_step_switches_the_reader_on_through_settings_and_off_again(reader_gate):
    g = reader_gate("captions")
    run(g, "captions")
    assert g.fake.settings == [{"read_captions": True}, {"read_captions": False}]
    assert g.c["reader_captions_indexed"]["ok"] is True


def test_the_reader_is_switched_off_even_when_the_wait_fails(reader_gate, monkeypatch):
    g = reader_gate("speech")
    monkeypatch.setattr(g, "wait_lane_done", lambda lane, t: (_ for _ in ()).throw(RuntimeError("boom")))
    run(g, "speech")
    assert g.fake.settings == [{"read_speech": True}, {"read_speech": False}]
    assert g.detail["errors"] and "boom" in g.detail["errors"][0]
    assert "reader_speech_indexed" not in g.c                 # not run: the gate counts it as a failure


def test_a_refused_switch_stops_the_step_with_the_reason(reader_gate):
    g = reader_gate("ocr")
    real = g.fake

    def refuse(method, path, body=None, **kw):
        if method == "PUT":
            return 422, {}, b'{"error": "This version cannot read titles this way yet."}', 0.0
        return real(method, path, body, **kw)
    g.http.call = refuse
    run(g, "ocr")
    assert "cannot read titles this way" in g.detail["errors"][0] and "422" in g.detail["errors"][0]
    assert "reader_rss_ocr" not in g.m and "reader_ocr_indexed" not in g.c


def test_a_title_that_ends_with_no_text_fails_and_says_why(reader_gate):
    item = {"id": 10, "sub_state": "bitmap", "sub_source": None, "n_cues": 0,
            "sub_detail": {"reason": "Read the pictures and found no text.", "track": {"index": ENGLISH}}}
    app = FakeApp(10, "ocr", item=item, cues=(), hits={})
    g = reader_gate("ocr", app=app)
    run(g, "ocr")
    assert g.c["reader_ocr_indexed"]["ok"] is False and "found no text" in g.c["reader_ocr_indexed"]["detail"]
    assert g.c["reader_ocr_found"]["ok"] is False                 # the word is not found in text that was never made


def test_a_word_that_is_not_found_fails_and_shows_what_was_read(reader_gate):
    app = FakeApp(10, "ocr", cues=("Wehre did yuo put the kyes",))
    app.hits[WORD] = []
    g = reader_gate("ocr", app=app)
    run(g, "ocr")
    assert g.c["reader_ocr_indexed"]["ok"] is True and g.c["reader_ocr_found"]["ok"] is False
    assert "kyes" in g.c["reader_ocr_found"]["detail"]


def test_the_first_search_after_new_titles_may_miss_them_so_the_step_asks_again(reader_gate):
    """The app answers the first search after an index change from the titles it already had, and reloads behind it."""
    app = FakeApp(10, "ocr")
    stale = []

    def first_answer_is_stale(method, path, body=None, **kw):
        if path == f"/api/search?q={WORD}" and not stale:
            stale.append(path)
            return 200, {}, b'{"hits": []}', 0.0
        return app(method, path, body, **kw)
    g = reader_gate("ocr", app=app)
    g.http.call = first_answer_is_stale
    run(g, "ocr")
    assert stale and g.c["reader_ocr_found"]["ok"] is True, g.c["reader_ocr_found"]["detail"]


def test_the_other_track_check_is_not_run_when_the_title_was_never_found(reader_gate):
    """A search that does not find the title at all says nothing about which track was read."""
    app = FakeApp(10, "ocr")
    app.hits[WORD] = []
    g = reader_gate("ocr", app=app)
    run(g, "ocr")
    assert g.c["reader_ocr_other_track_unread"]["ok"] is None
    assert "after 10 searches" in g.c["reader_ocr_found"]["detail"]


def test_a_job_on_the_other_language_track_fails_the_picture_reader(reader_gate):
    app = FakeApp(10, "ocr", lanes={"pending": 0, "running": 0, "done": 2, "failed": 0})
    app.hits[DECOY] = [{"item_id": 10}]
    g = reader_gate("ocr", app=app)
    run(g, "ocr")
    check = g.c["reader_ocr_other_track_unread"]
    assert check["ok"] is False and "2 jobs" in check["detail"] and DECOY in check["detail"]


def test_a_private_folder_left_behind_fails(reader_gate):
    g = reader_gate("ocr", tmp=(("a.jsonl",), ("a.jsonl", "ocr-x7")))
    run(g, "ocr")
    assert g.c["reader_ocr_tmp_gone"]["ok"] is False and "ocr-x7" in g.c["reader_ocr_tmp_gone"]["detail"]
    g = reader_gate("captions", tmp=(("a.jsonl",), ("a.jsonl", "plexiac-cc-q")))
    run(g, "captions")
    assert g.c["reader_captions_tmp_gone"]["ok"] is False


def test_a_job_that_never_finishes_fails_every_check_of_the_step(reader_gate, gate, monkeypatch):
    app = FakeApp(10, "ocr", lanes={"pending": 0, "running": 1, "done": 0, "failed": 0})
    g = reader_gate("ocr", app=app)
    monkeypatch.setattr(gate, "READER_CASES", tuple(c._replace(timeout_s=0.2) for c in gate.READER_CASES))
    monkeypatch.setitem(gate.READER_BY_LANE, "ocr", gate.READER_CASES[0])
    monkeypatch.setattr(time, "sleep", lambda s: None)
    run(g, "ocr")
    for name in ("reader_ocr_indexed", "reader_ocr_found", "reader_ocr_other_track_unread"):
        assert g.c[name]["ok"] is False and "had not finished" in g.c[name]["detail"] and "running" in g.c[name]["detail"]
    assert app.settings[-1] == {"read_pictures": False}


def test_too_much_reader_memory_fails_the_budget(gate, reader_gate):
    big = smp(ffn=0)
    big["prog"] = [700 * 1024]
    g = reader_gate("speech", samples=[big, smp(ffn=0)])
    run(g, "speech")
    assert g.m["reader_rss_speech"] == pytest.approx(700.0)
    rows = {r["name"]: r for r in gate.evaluate(g.m)}
    assert rows["reader_rss_speech"]["status"] == "fail"


def test_without_a_recording_the_speech_step_did_not_run_and_the_gate_fails(reader_gate, gate):
    g = reader_gate("speech", speech=False)
    run(g, "speech")
    assert {g.c[n]["ok"] for n in ("reader_speech_indexed", "reader_speech_found", "reader_speech_tmp_gone")} == {None}
    assert "--speech-sample" in g.c["reader_speech_indexed"]["detail"]
    assert "reader_rss_speech" not in g.m and g.fake.settings == []        # nothing was switched on
    rows = {r["name"]: r for r in gate.evaluate(g.m)}
    assert rows["reader_rss_speech"]["status"] == "not_run"
    checks = {r["name"]: r for r in gate.evaluate_checks(g.c)}
    assert checks["reader_speech_found"]["status"] == "not_run" and checks["reader_speech_found"]["passed"] is False
    # and the verdict over the whole report is a failure even if everything else passed
    everything = {n: {"ok": True} for n in gate.CHECKS if not n.startswith("reader_speech")}
    assert gate.verdict([], gate.evaluate_checks({**everything, **g.c})) is False


def test_a_title_the_sync_queued_on_another_lane_fails_at_once(reader_gate):
    g = reader_gate("captions", queued="embedded")
    run(g, "captions")
    assert g.c["reader_captions_indexed"]["ok"] is False and "'embedded'" in g.c["reader_captions_indexed"]["detail"]
    assert g.fake.settings == []


def test_a_reader_step_touches_only_its_own_title(reader_gate):
    """No reader step asks for a frame or a clip, so none can change what another step measures (the cancel step once found
    its clip already rendered by an earlier step)."""
    for lane in ("ocr", "captions", "speech"):
        g = reader_gate(lane)
        run(g, lane)
        paths = {p.split("?")[0] for _, p in g.fake.requests}
        own = g.reader_ids[{"ocr": "reader_pictures.mkv", "captions": "reader_captions.m2v", "speech": "reader_speech.mkv"}[lane]]
        assert paths <= {"/api/settings", "/api/status", f"/api/items/{own}", f"/api/items/{own}/cues", "/api/search"}


# ---- seeding the titles --------------------------------------------------------------------------------------------------

def test_seeding_keeps_the_titles_and_the_lanes_the_sync_chose(make_gate, gate, monkeypatch):
    g = make_gate()
    out = json.dumps({"items": {"reader_pictures.mkv": 7, "reader_captions.m2v": 8, "reader_speech.mkv": None},
                      "jobs": {"reader_pictures.mkv": "ocr", "reader_captions.m2v": "captions", "reader_speech.mkv": None}})
    monkeypatch.setattr(gate, "docker", FakeDocker({"seed_readers.py": done("warning\n" + out + "\n")}))
    g.seed_readers()
    assert g.reader_ids == {"reader_pictures.mkv": 7, "reader_captions.m2v": 8} and g.reader_jobs["reader_captions.m2v"] == "captions"


def test_a_failed_seed_is_an_error_not_a_pass(make_gate, gate, monkeypatch):
    g = make_gate()
    monkeypatch.setattr(gate, "docker", FakeDocker({"seed_readers.py": done("", 1, "Traceback: no such table")}))
    g.step("seed-readers", g.seed_readers)
    assert "no such table" in g.detail["errors"][0] and g.reader_ids == {}


# ---- the real sync decides the lanes (no Docker; the app's own code on a temporary database) ----------------------------------

@pytest.fixture(scope="module")
def seed_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("seed_readers", SCRIPTS / "gate" / "seed_readers.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["seed_readers"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_app_queues_each_reader_fixture_on_its_own_lane_and_never_the_other_language_track(seed_module, tmp_path):
    import asyncio

    from plexiac import db
    from plexiac.plex.sync import sync_library
    files = [{"name": "reader_pictures.mkv", "tags": ["reader"], "duration": 60.0, "width": 320, "height": 180, "codec": "mpeg2video",
              "bytes": 10, "audio": [], "subtitles": [{"index": 1, "codec": "hdmv_pgs_subtitle", "language": "eng"},
                                                      {"index": 2, "codec": "hdmv_pgs_subtitle", "language": "jpn"}]},
             {"name": "reader_captions.m2v", "tags": ["reader", "closed-captions"], "duration": 60.0, "width": 64, "height": 64,
              "codec": "mpeg2video", "bytes": 10, "audio": [], "subtitles": []},
             {"name": "reader_speech.mkv", "tags": ["reader"], "duration": 11.0, "width": 160, "height": 90, "codec": "h264",
              "bytes": 10, "audio": [{"index": 1, "codec": "aac", "language": "eng"}], "subtitles": []}]
    con = db.open_database(tmp_path / "x.db")
    try:
        lib = con.execute("INSERT INTO library(plex_key, title, kind, enabled, locations, path_ok) VALUES ('k', 'R', 'movie', 1, '[]', 1)").lastrowid
        asyncio.run(sync_library(con, seed_module.StandIn([seed_module.item_from(f, n) for n, f in enumerate(files)]), lib))
        jobs = {r["title"]: r["lane"] for r in con.execute("SELECT i.title, j.lane FROM job j JOIN item i ON i.id = j.item_id")}
        track = json.loads(con.execute("SELECT sub_detail FROM item WHERE title = 'reader pictures'").fetchone()[0])["track"]
        audio = json.loads(con.execute("SELECT media FROM item WHERE title = 'reader speech'").fetchone()[0])["audio_index"]
    finally:
        con.close()
    assert jobs == {"reader pictures": "ocr", "reader captions": "captions", "reader speech": "speech"}
    assert (track["index"], track["language"]) == (1, "eng") and audio == 1


def test_a_recording_with_no_english_audio_is_not_queued_for_speech(seed_module, tmp_path):
    import asyncio

    from plexiac import db
    from plexiac.plex.sync import sync_library
    f = {"name": "reader_speech.mkv", "tags": ["reader"], "duration": 11.0, "width": 160, "height": 90, "codec": "h264", "bytes": 10,
         "audio": [{"index": 1, "codec": "aac", "language": "fra"}], "subtitles": []}
    con = db.open_database(tmp_path / "y.db")
    try:
        lib = con.execute("INSERT INTO library(plex_key, title, kind, enabled, locations, path_ok) VALUES ('k', 'R', 'movie', 1, '[]', 1)").lastrowid
        asyncio.run(sync_library(con, seed_module.StandIn([seed_module.item_from(f, 0)]), lib))
        assert con.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0
    finally:
        con.close()


# ---- the sampler names the readers' programs --------------------------------------------------------------------------------

@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="the sampler reads /proc")
def test_the_sampler_reports_the_reader_programs():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_sampler", SCRIPTS / "gate" / "sampler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.READER_PROGRAMS == ("tesseract", "whisper-cli")
    assert isinstance(mod.sample()["prog"], list)


def test_the_first_seed_leaves_the_reader_fixtures_to_the_readers_seed():
    import importlib.util
    spec = importlib.util.spec_from_file_location("seed_library", SCRIPTS / "gate" / "seed_library.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    manifest = {"files": [{"name": "b.mkv", "tags": ["x"]}, {"name": "reader_pictures.mkv", "tags": ["reader"]},
                          {"name": "a.mkv", "tags": []}]}
    assert [f["name"] for f in mod.first_seed_files(manifest)] == ["a.mkv", "b.mkv"]
