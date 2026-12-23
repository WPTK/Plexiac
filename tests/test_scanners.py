"""The two scanners in CI (dependency audit, image scan) and the lists of what they are told to leave out.
An accepted finding needs a reason and a near last day, and the reason has to stay true."""
from __future__ import annotations

import datetime as dt
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

_spec = importlib.util.spec_from_file_location("dependency_audit", ROOT / "scripts" / "dependency_audit.py")
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)


# ---- dependency audit ------------------------------------------------------------------------------------------------

def test_an_accepted_advisory_is_left_out_until_its_last_day_and_audited_again_after() -> None:
    text = "# a comment\n\nGHSA-aaaa-bbbb-cccc 2027-01-10 Not reachable: the module is never imported by the app.\n"
    assert audit.in_force(text, dt.date(2027, 1, 10)) == ["GHSA-aaaa-bbbb-cccc"]
    assert audit.in_force(text, dt.date(2027, 1, 11)) == []
    assert audit.command(["GHSA-aaaa-bbbb-cccc"])[-2:] == ["--ignore-vuln", "GHSA-aaaa-bbbb-cccc"]
    assert "--ignore-vuln" not in audit.command([])


@pytest.mark.parametrize("line", ["GHSA-aaaa-bbbb-cccc", "GHSA-aaaa-bbbb-cccc soon because", "GHSA-aaaa-bbbb-cccc 2027-01-10"])
def test_a_line_without_an_id_a_day_and_a_reason_is_refused(line: str) -> None:
    with pytest.raises(ValueError, match="line 1"):
        audit.entries(line)


def test_every_accepted_advisory_has_a_real_reason_and_a_near_last_day() -> None:
    today = dt.date.today()
    for ident, until, reason in audit.entries(audit.ACCEPTED.read_text(encoding="utf-8")):
        assert len(reason) >= audit.MIN_REASON, ident
        assert (until - today).days <= audit.MAX_DAYS, f"{ident}: the last day is more than {audit.MAX_DAYS} days ahead"


def test_the_app_never_uses_the_image_arithmetic_module() -> None:
    """The reason written next to the accepted Pillow advisory. If this fails, remove that line from
    scripts/audit_accepted.txt and deal with the advisory."""
    users = [p.name for p in (ROOT / "src").rglob("*.py") if "ImageMath" in p.read_text(encoding="utf-8")]
    assert users == []


def test_the_test_job_runs_the_dependency_audit() -> None:
    job = re.search(r"^  test:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S).group(1)
    assert "python scripts/dependency_audit.py" in job
    assert "continue-on-error" not in job


# ---- image scan ------------------------------------------------------------------------------------------------------

def test_the_shipped_image_carries_no_package_installer() -> None:
    """The first image scan found five serious findings, all in libraries bundled inside pip. The app never installs
    anything at run time, so pip is removed from the shipped stage, and the image job proves it is gone."""
    shipped = (ROOT / "Dockerfile").read_text(encoding="utf-8").rsplit("\nFROM ", 1)[1]
    assert "python -m pip uninstall -y pip" in shipped
    assert shipped.index("pip uninstall") < shipped.index("COPY --from=build")      # the app's own packages come after
    job = re.search(r"^  image:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S).group(1)
    assert re.search(r"if docker run --rm --entrypoint python plexiac:ci -m pip --version; then\n[^\n]*exit 1", job)


def _trivy_entries() -> list[dict[str, str]]:
    """The entries of .trivyignore.yaml, read with a small line reader (no YAML package among the dependencies)."""
    out: list[dict[str, str]] = []
    for raw in (ROOT / ".trivyignore.yaml").read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        m = re.match(r"^\s+(-\s+)?(id|statement|expired_at|purls|paths):\s*(.*)$", line)
        if not m:
            assert not line.strip() or re.match(r"^(vulnerabilities|misconfigurations|secrets|licenses):", line), raw
            continue
        if m.group(1):
            out.append({})
        out[-1][m.group(2)] = m.group(3).strip().strip("'\"")
    return out


def test_every_accepted_image_finding_has_an_id_a_reason_and_a_near_last_day() -> None:
    today = dt.date.today()
    for entry in _trivy_entries():
        assert re.fullmatch(r"[A-Z]+-[\w-]+", entry.get("id", "")), entry
        assert len(entry.get("statement", "")) >= 30, entry
        until = dt.date.fromisoformat(entry["expired_at"])
        assert (until - today).days <= 120, f"{entry['id']}: expired_at is more than 120 days ahead"


def test_the_image_job_scans_the_built_image_and_fails_on_fixable_serious_findings() -> None:
    job = re.search(r"^  image:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S).group(1)
    scans = re.findall(r"aquasecurity/trivy:[^\s]+@sha256:[0-9a-f]{64}", job)
    assert len(scans) == 1, "one scanner image, named once, pinned by digest"
    gate = re.search(r'"\$TRIVY" image [^\n]*--exit-code 1[^\n]*', job)
    assert gate, "no failing scan"
    for flag in ("--severity HIGH,CRITICAL", "--ignore-unfixed", "--ignorefile /w/.trivyignore.yaml", "plexiac:ci"):
        assert flag in gate.group(0), flag
    report = re.search(r'"\$TRIVY" image [^\n]*--format json[^\n]*', job)
    assert report and "--exit-code 0" in report.group(0) and "--ignore-unfixed" not in report.group(0)
    assert "continue-on-error" not in job
    assert re.search(r"upload-artifact@[^\n]+\n\s+if: always\(\)", job), "the full report is kept even when the scan fails"


# ---- the audit's report file, for the release gate ---------------------------------------------------------------------

def test_the_audit_can_write_its_findings_to_a_file_for_the_release_gate(tmp_path: Path) -> None:
    report = tmp_path / "out" / "pip-audit.json"
    cmd = audit.command(["GHSA-aaaa-bbbb-cccc"], report)
    assert cmd[cmd.index("--format") + 1] == "json" and cmd[cmd.index("--output") + 1] == str(report)
    assert cmd[-2:] == ["--ignore-vuln", "GHSA-aaaa-bbbb-cccc"]
    assert "--format" not in audit.command([])                  # without a file the findings are printed as before


def test_the_test_job_keeps_the_audit_report_and_both_browser_jobs_keep_the_browser_pass() -> None:
    job = re.search(r"^  test:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S).group(1)
    assert "python scripts/dependency_audit.py --report audit-out/pip-audit.json" in job
    assert re.search(r"if: always\(\)\n\s+with:\n\s+name: dependency-audit\n\s+path: audit-out/", job)
    for name, engine in (("browser", "chromium"), ("webkit", "webkit")):
        job = re.search(rf"^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, flags=re.M | re.S).group(1)
        assert " --flow-report browser-pass" in job, name
        assert re.search(r"if: always\(\)\n\s+run: python scripts/flow_report.py browser-pass", job), name
        assert re.search(rf"if: always\(\)\n\s+with:\n\s+name: browser-pass-{engine}\n\s+path: browser-pass/", job), name


def test_the_image_ships_one_software_vulkan_driver_and_holds_it_to_two_threads() -> None:
    """The Dolby Vision tone-mapping filter needs a Vulkan device. The image carries the software one only (the hardware
    drivers would add about 70 MB that nothing uses), and the driver would otherwise start a thread for every processor
    the host shows, whatever the container's own limit."""
    shipped = (ROOT / "Dockerfile").read_text(encoding="utf-8").rsplit("\nFROM ", 1)[1]
    assert "mesa-vulkan-drivers" in shipped
    assert "grep -v '^lvp_icd.json$' | xargs -r rm -f" in shipped, "the other drivers' entries are not removed"
    assert "LP_NUM_THREADS=2" in shipped


# ---- what the optional readers need in the image -------------------------------------------------------------------------

def _stages() -> dict[str, str]:
    """The Dockerfile's stages by name; the last one, which ships, is 'final'."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    parts = re.split(r"^FROM \S+(?: AS (\S+))?\n", text, flags=re.M)[1:]
    return {name or "final": body for name, body in zip(parts[0::2], parts[1::2], strict=True)}


def test_the_image_carries_text_recognition_with_english_data_only() -> None:
    shipped = _stages()["final"]
    assert re.search(r"apt-get install -y --no-install-recommends [^\n&]*\btesseract-ocr tesseract-ocr-eng\b", shipped)
    assert "tessdata/osd.traineddata" in shipped, "the page-direction data the reader never uses is not removed"


def test_the_speech_program_is_built_from_pinned_sources_and_sits_where_the_reader_looks() -> None:
    from plexiac.subtitles import speech
    stages = _stages()
    build, shipped = stages["whisper-build"], stages["final"]
    # three downloads (the source and two model files), each checked against a digest written in this file
    assert len(re.findall(r"^ARG \w+_SHA256=[0-9a-f]{64}$", build, flags=re.M)) == 3
    assert build.count("curl -fsSL") == 3 == build.count("sha256sum -c -")
    assert "refs/heads" not in build and "/resolve/main/" not in build, "a download names a branch, not a fixed revision"
    for path in (speech.PROGRAM, speech.MODEL, speech.VAD_MODEL):
        folder, name = path.rsplit("/", 1)
        assert name in build and folder in shipped, path
    assert "ldconfig" in shipped and f"ln -s /usr/local/lib/whisper/whisper-cli {speech.PROGRAM}" in shipped


def test_the_shipped_stage_fetches_nothing_but_its_packages() -> None:
    shipped = _stages()["final"]
    assert not re.search(r"\b(curl|wget|git clone|pip install)\b|https?://(?!127\.0\.0\.1)", shipped)   # its own health check aside
