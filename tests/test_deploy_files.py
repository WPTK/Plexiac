"""The files people copy to install Plexiac, and the release tooling: the safe settings must not drift.

PyYAML is not a dependency, so the compose file is read as text with its comments removed.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _compose() -> str:
    lines = [re.sub(r"\s+#.*$", "", ln) for ln in (ROOT / "compose.yaml").read_text(encoding="utf-8").splitlines()]
    return "\n".join(ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))


def test_media_is_mounted_read_only_and_data_is_not() -> None:
    mounts = re.findall(r"^\s+- (\S+:/(?:media|data)(?::ro)?)$", _compose(), flags=re.M)
    media = [m for m in mounts if ":/media" in m]
    data = [m for m in mounts if ":/data" in m]
    assert len(media) == 1 and media[0].endswith(":/media:ro")
    assert len(data) == 1 and data[0].endswith(":/data")


def test_the_container_is_locked_down() -> None:
    text = _compose()
    assert re.search(r"^\s+read_only: true$", text, flags=re.M)
    assert re.search(r"^\s+cap_drop:\n\s+- ALL$", text, flags=re.M)
    assert "no-new-privileges:true" in text
    assert re.search(r"^\s+tmpfs:\n\s+- /tmp$", text, flags=re.M)
    assert re.search(r"^\s+mem_limit: \d+[mg]$", text, flags=re.M)
    assert re.search(r"^\s+pids_limit: \d+$", text, flags=re.M)
    assert re.search(r"^\s+stop_grace_period: \d+s$", text, flags=re.M)


def test_the_default_port_is_bound_to_loopback_only() -> None:
    ports = re.findall(r"^\s+- \"([^\"]*:7539)\"$", _compose(), flags=re.M)
    assert ports and all(p.startswith("127.0.0.1:") for p in ports)


def test_the_image_comes_from_the_project_registry_and_restarts() -> None:
    text = _compose()
    assert "image: ghcr.io/wptk/plexiac:latest" in text
    assert "restart: unless-stopped" in text


def test_compose_has_no_substitution_no_env_file_and_no_plexiac_variable() -> None:
    """Issue 87: the four values Docker needs are plain lines; there is no .env; everything else is set in the app."""
    raw = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "${" not in raw and "$$" not in raw
    text = _compose()
    assert "env_file" not in text and "environment:" not in text
    assert "PLEXIAC_" not in text and not re.search(r"TZ", text)
    assert not (ROOT / ".env.example").exists() and not (ROOT / ".env").exists()


def test_no_tracked_file_mentions_a_dot_env_file() -> None:
    tracked = subprocess.run(["git", "grep", "-n", "-I", "-e", r"\.env", "--", ".", ":!.gitignore", ":!tests"],
                             cwd=ROOT, capture_output=True, text=True)
    allowed = ("docs/PROJECT_STATE.md",)      # history written before the .env file was removed; the owner's file, not edited here
    hits = [ln for ln in tracked.stdout.splitlines() if not ln.startswith(allowed)]
    assert hits == [], hits


def _changelog(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "changelog.py"), *args], capture_output=True, text=True)


SAMPLE = "# Changelog\n\nintro\n\n## Unreleased\n\n### Added\n\n- One thing.\n\n## 2026.01.01.0123456789ab (2026-01-01)\n\n- Old.\n"


def test_notes_are_the_unreleased_section_only(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(SAMPLE, encoding="utf-8")
    done = _changelog("notes", str(path))
    assert done.returncode == 0
    assert done.stdout == "### Added\n\n- One thing.\n"


def test_an_empty_unreleased_section_refuses_to_release(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text("# Changelog\n\n## Unreleased\n\n## 2026.01.01.0123456789ab (2026-01-01)\n\n- Old.\n", encoding="utf-8")
    assert _changelog("notes", str(path)).returncode == 1


def test_cut_names_the_section_and_opens_a_new_one(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(SAMPLE, encoding="utf-8")
    assert _changelog("cut", str(path), "2026.12.20.abcdef012345", "2026-12-20").returncode == 0
    text = path.read_text(encoding="utf-8")
    assert "## Unreleased\n\n## 2026.12.20.abcdef012345 (2026-12-20)\n\n### Added\n\n- One thing." in text
    assert text.count("## Unreleased") == 1
    assert _changelog("notes", str(path)).returncode == 1   # nothing left to release until new work lands


@pytest.mark.parametrize("version", ["v1.0", "2026.12.20", "2026.12.20.ABCDEF012345", "2026.12.20.abc"])
def test_cut_refuses_a_hand_written_version(tmp_path: Path, version: str) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(SAMPLE, encoding="utf-8")
    assert _changelog("cut", str(path), version, "2026-12-20").returncode == 1


JUST_CUT = re.compile(r"^## Unreleased\n\n## \d{4}\.\d{2}\.\d{2}\.[0-9a-f]{12} \(\d{4}-\d{2}-\d{2}\)\n", re.M)


def _ready_or_just_cut(path: Path) -> bool:
    """Either there are notes to release, or the section was emptied by `cut` and a version heading follows it."""
    return _changelog("notes", str(path)).returncode == 0 or bool(JUST_CUT.search(path.read_text(encoding="utf-8")))


def test_the_real_changelog_is_ready_to_release_or_was_just_cut(tmp_path: Path) -> None:
    assert _ready_or_just_cut(ROOT / "CHANGELOG.md")
    # the documented step after a release leaves the file in a state this same check accepts, so that commit can merge
    copy = tmp_path / "CHANGELOG.md"
    copy.write_bytes((ROOT / "CHANGELOG.md").read_bytes())
    if _changelog("notes", str(copy)).returncode == 0:
        assert _changelog("cut", str(copy), "2026.12.20.abcdef012345", "2026-12-20").returncode == 0
        assert _changelog("notes", str(copy)).returncode == 1
    assert _ready_or_just_cut(copy)


def test_an_unreleased_section_emptied_by_hand_is_not_accepted(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text("# Changelog\n\n## Unreleased\n\nNothing yet.\n\n## 2026.01.01.0123456789ab (2026-01-01)\n\n- Old.\n", encoding="utf-8")
    assert not _ready_or_just_cut(path)


def test_release_workflow_never_rebuilds_a_published_version_and_checks_it_is_public() -> None:
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    steps = re.split(r"\n      - name: ", text)
    names = [s.split("\n", 1)[0] for s in steps]
    order = ["Sign in to GitHub's container registry", "A version that is already published is never built again",
             "Build the image", "Fetch the published image instead", "Push the image"]
    assert [n for n in names if n in order] == order
    asked = next(s for s in steps if s.startswith(order[1]))
    assert re.search(r'if answer="\$\(docker manifest inspect "\$IMAGE:\$TAG" 2>&1\)"; then\n.*\n\s+echo "PUBLISHED=true"', asked)
    assert asked.count("PUBLISHED=false") == 1 and "exit 1" in asked           # an unclear answer builds nothing
    fetch = next(s for s in steps if s.startswith(order[3]))
    assert "if: env.PUBLISHED == 'true'" in fetch and 'docker pull "$IMAGE:$TAG"' in fetch
    build = next(s for s in steps if s.startswith("Build the image"))
    assert "if: env.PUBLISHED != 'true'" in build
    assert '$(git rev-parse HEAD)' in build and "github.sha" not in text      # the tagged commit, not the branch run from
    push = next(s for s in steps if s.startswith("Push the image"))
    assert re.search(r'if \[ "\$PUBLISHED" != "true" \]; then\n\s+docker push "\$IMAGE:\$TAG"', push)
    last = steps[-1]
    assert last.startswith("Anyone can pull the image without signing in")
    assert last.index("docker logout ghcr.io") < last.index("docker manifest inspect") and "exit 1" in last


def test_release_workflow_checks_the_tag_and_publishes_with_its_own_token() -> None:
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "scripts/hashver.sh" in text and "scripts/changelog.py notes" in text and "check_attribution.py" in text
    assert re.search(r"permissions:\n\s+contents: write\n\s+packages: write", text)
    assert "github.token" in text and "secrets." not in text
    for label in ("source", "revision", "version", "licenses", "description"):
        assert f"org.opencontainers.image.{label}" in text
    # every third-party action is a version tag (the lockfile pins it); no floating refs
    for ref in re.findall(r"uses: \S+@(\S+)", text):
        assert re.fullmatch(r"v\d+\.\d+\.\d+", ref)
    assert "pull_request_target" not in text


def test_the_graphics_device_is_opt_in_and_only_the_render_node() -> None:
    """Hardware decoding: the lines ship commented out, and uncommenting them passes one render node and its group."""
    text = _compose()
    assert "devices:" not in text and "group_add:" not in text and "/dev/dri" not in text
    raw = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    block = re.search(r"^ *# devices:\n(?: *#   - .*\n)+ *# group_add:\n(?: *#   - .*\n)+", raw, flags=re.M)
    assert block, "the commented lines are gone"
    assert re.findall(r"/dev/\S+", block[0]) == ["/dev/dri/renderD128:/dev/dri/renderD128"]
    assert "privileged" not in raw and "cap_add" not in raw


def test_the_intel_driver_is_installed_only_where_the_package_exists() -> None:
    """intel-media-va-driver is built for x86 only: an arm64 build of the image must not ask for it."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert text.count("echo intel-media-va-driver") == 1 and '"$(dpkg --print-architecture)" = amd64' in text
    assert not re.search(r"apt-get install[^\n]*(?<!echo )intel-media-va-driver", text)


def test_the_software_vulkan_driver_writes_its_shader_cache_outside_the_data_folder() -> None:
    """Left alone it writes under HOME, which is /data: files the cache limit never counts."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^\s+MESA_SHADER_CACHE_DIR=/tmp/\S+", text, flags=re.M)
