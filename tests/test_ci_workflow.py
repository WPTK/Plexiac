"""The CI file and the test dependencies must agree: the browser jobs run several files at a time, and the tools
they need for that are in the extra the jobs install."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def _job(name: str) -> str:
    """The text of one job: from its key to the next key at the same depth."""
    found = re.search(rf"^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S)
    assert found, f"no job called {name}"
    return found.group(1)


def test_both_browser_jobs_run_files_side_by_side_and_keep_each_file_together() -> None:
    for job in ("browser", "webkit"):
        runs = re.findall(r"pytest -m browser[^\n]*", _job(job))
        assert len(runs) == 1, job
        # loadfile keeps one file's tests on one worker: the session fixtures (one server per worker) rely on it
        assert re.search(r" -n \d+ --dist loadfile\b", runs[0]), runs[0]


def test_the_browser_extra_carries_the_tool_that_runs_files_side_by_side() -> None:
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    assert any(dep.startswith("pytest-xdist") for dep in extras["browser"])


def test_the_ffmpeg_install_step_retries_and_has_its_own_time_limit() -> None:
    for job in ("browser", "webkit"):
        step = re.search(r"- name: Install FFmpeg\n(.*?)(?=\n      - )", _job(job), flags=re.S)
        assert step, job
        assert "timeout-minutes:" in step.group(1)
        assert step.group(1).count("Acquire::Retries=3") == 2      # the update and the install


# ---- the nightly workflow ------------------------------------------------------------------------------------------------

NIGHTLY = (ROOT / ".github" / "workflows" / "nightly.yml").read_text(encoding="utf-8")


def test_the_nightly_workflow_runs_daily_and_by_hand_and_can_only_read() -> None:
    assert re.search(r'^  schedule:\n    - cron: "\d+ \d+ \* \* \*"', NIGHTLY, flags=re.M), "no daily schedule"
    assert re.search(r"^  workflow_dispatch:", NIGHTLY, flags=re.M), "it cannot be started by hand"
    assert re.search(r"^permissions:\n  contents: read\n", NIGHTLY, flags=re.M), "the default permission is not read-only"
    writes = re.findall(r"^\s+([\w-]+): write$", NIGHTLY, flags=re.M)
    assert writes == ["issues"], f"only the job that reports a red night may write, and only issues: {writes}"


def test_the_nightly_workflow_never_pastes_an_input_into_a_shell_line() -> None:
    """A value typed into the run form is text from a person: it reaches a script through the environment, and the
    step checks it is a number before using it."""
    lines = [line for line in NIGHTLY.splitlines() if "${{ inputs." in line]
    assert len(lines) == 2, lines
    for line in lines:
        assert re.fullmatch(r"\s+[A-Z_]+: \$\{\{ inputs\.\w+ \|\| '\d+' \}\}", line), line
    assert NIGHTLY.count("must be a whole number") == 2


def test_the_nightly_soak_does_not_start_on_a_container_that_is_not_healthy() -> None:
    boot, soak = NIGHTLY.index("Seed a library and start the image"), NIGHTLY.index("      - name: Soak")
    assert "= healthy\n" in NIGHTLY[boot:soak].split("done\n")[-1], "nothing fails the step when the container never gets healthy"
