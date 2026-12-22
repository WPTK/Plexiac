"""A release can only be started by hand from main. The rule that enforces it is a repository environment, outside
the workflow file; these tests keep the file's side of it: no tag trigger, the environment on the job, and nothing
from the tagged commit run before that commit is known to be on main."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
CODE = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("#"))


def _steps() -> list[str]:
    return re.split(r"\n      - ", "\n" + CODE.split("    steps:\n", 1)[1])[1:]


def test_release_runs_only_by_hand_and_in_the_release_environment() -> None:
    triggers = re.search(r"^on:\n(.*?)^\S", CODE, flags=re.M | re.S).group(1)
    assert re.findall(r"^  (\w+):", triggers, flags=re.M) == ["workflow_dispatch"]      # a pushed tag starts nothing
    assert re.search(r"inputs:\n\s+tag:\n(\s+.*\n)*?\s+required: true", triggers)
    assert "github.ref_name" not in CODE                                                 # the tag comes from the input only
    job = CODE.split("jobs:\n", 1)[1]
    assert re.search(r"^    environment: release$", job, flags=re.M)
    assert len(re.findall(r"^  \w[\w-]*:$", job, flags=re.M)) == 1, "one job, and it has the environment"


def test_nothing_from_the_tagged_commit_runs_before_it_is_known_to_be_on_main() -> None:
    steps = _steps()
    first = steps[0]
    assert first.startswith("name: The run was started from main")
    assert 'test "$GITHUB_REF" = refs/heads/main' in first and "exit 1" in first
    on_main = next(i for i, s in enumerate(steps) if "git merge-base --is-ancestor HEAD origin/main" in s)
    assert "exit 1" in steps[on_main]
    runs_repo_code = [i for i, s in enumerate(steps) if re.search(r"(sh|python3?) scripts/\w+|docker build|docker run", s)]
    assert runs_repo_code and min(runs_repo_code) > on_main
    checkout = next(i for i, s in enumerate(steps) if "actions/checkout@" in s)
    assert checkout < on_main and "ref: refs/tags/${{ github.event.inputs.tag }}" in steps[checkout]
    shape = next(i for i, s in enumerate(steps) if "grep -Eq" in s and "[0-9a-f]{12}$" in s)
    assert shape < checkout, "the tag is checked for the form of a version before it is used as a ref"


def test_the_releasing_steps_name_the_command_and_the_environment() -> None:
    doc = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    releasing = doc.split("## Releasing", 1)[1].split("\n## ", 1)[0]
    assert 'gh workflow run release.yml --ref main -f tag="$V"' in releasing
    assert "environment `release`" in releasing and "starts nothing" in releasing
