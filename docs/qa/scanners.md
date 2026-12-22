# Scanners in CI

Two checks look for known vulnerabilities on every pull request and on `main`. Both fail the build; neither is
allowed to warn and pass.

## Dependency audit

`python scripts/dependency_audit.py` runs [pip-audit](https://pypi.org/project/pip-audit/) over the Python
packages the project asks for in `pyproject.toml`, resolved the way the image's `pip install` would resolve them.
It runs in the "lint and tests" job, on the same Python as the image.

- It covers: published advisories for the Python packages the app installs, and the packages those pull in.
- It does not cover: the operating system packages in the image (the image scan does), FFmpeg's own code, or a
  fault nobody has published.

When it finds something:

1. If a fixed release exists, raise the lower bound in `pyproject.toml` to that release.
2. If no fixed release exists and the app does not reach the faulty code, add one line to
   `scripts/audit_accepted.txt`: the advisory id, a last day at most 120 days ahead, and why the app is not
   affected. Add a test that keeps the reason true (see `tests/test_scanners.py`). After the last day the advisory
   is audited again and the check fails until somebody looks.
3. If the app is affected and there is no fix, that is a bug to fix in the app or a package to replace. It is not
   accepted.

## Image scan

The "container build" job scans the image it has just built with [Trivy](https://trivy.dev), twice:

- A full list of every finding, as `trivy-report.json` in the job's `image-scan` artifact. It never fails the job.
  This is where findings that have no fix yet are read.
- A failing scan: any finding rated high or critical **that has a fix** fails the job, unless
  `.trivyignore.yaml` accepts it.

- It covers: the Debian packages in the image, including the FFmpeg build and its libraries, and the Python
  packages installed in it.
- It does not cover: findings with no fixed package yet (they are in the full list, not in the failing scan),
  the app's own code, or the configuration of the machine that runs the container.

When the failing scan finds something:

1. A fixed Debian package: rebuild on a newer base image. Change the digest in the `Dockerfile` and the
   `container:` line of the "lint and tests" job together (`tests/test_base_image.py` keeps them equal).
2. A fixed Python package: raise its lower bound in `pyproject.toml`.
3. Only if neither is possible yet: add an entry to `.trivyignore.yaml` with the id, a `statement` that says why,
   and `expired_at` at most 120 days ahead. After that day the entry stops hiding the finding.

The scanner itself is named by digest in `.github/workflows/ci.yml`. To move to a newer release, change the tag
and the digest together.

A new advisory published tomorrow can turn an unrelated pull request red. That is the check working. Deal with the
finding in its own pull request; do not add `continue-on-error`.
