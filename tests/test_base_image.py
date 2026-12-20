"""The tests run in the base image that ships: the workflow's test container and the Dockerfile name one reference."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_test_container_is_the_dockerfile_base_pinned_by_digest() -> None:
    bases = set(re.findall(r"^FROM (\S+)", (ROOT / "Dockerfile").read_text(encoding="utf-8"), flags=re.M))
    container = re.findall(r"^\s+container: (\S+)", (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"),
                           flags=re.M)
    assert len(bases) == 1 and container == list(bases)
    assert re.search(r"@sha256:[0-9a-f]{64}$", container[0])
