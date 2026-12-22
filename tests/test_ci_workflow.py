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
