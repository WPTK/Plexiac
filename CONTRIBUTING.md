# Contributing

Thanks for helping. Plexiac is a small project with one maintainer, so the rules are few.

## Before you start

- For anything bigger than a typo, open an issue or a discussion first so we can agree on the shape.
- Never paste a Plex token, server address, file path from your library or anything else private into an issue,
  a pull request, a commit or a screenshot. CI scans for secrets, but it cannot recognise your hostname.

## Branches and pull requests

- `main` is protected. Work on a branch and open a pull request.
- One pull request per coherent piece of work. Link the issues it closes (`Closes #12`).
- CI must be green. Today that is the attribution check, the secret scan and the Actions lockfile check; lint,
  unit tests and a Docker build check join as code lands.
- Anything visible gets a screenshot at desktop and phone width, made with public-domain demo media.

## Commit messages

Conventional Commits, with a sense of humour allowed in the *type* and never in the *summary*:

```
<type>(<scope>): <clear, accurate summary>
```

The summary says exactly what changed, in the imperative, under about 72 characters. The scope is the area:
`search`, `index`, `subtitles`, `ffmpeg`, `editor`, `saved`, `ui`, `plex`, `docker`, `ci`, `docs`.

Standard types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.

House types, for when the standard ones do not tell the truth:

| Type | Use it when | Changelog section |
|---|---|---|
| `heisenbug` | fixing a bug that only showed up when nobody was looking (races, timing, flaky tests) | Fixed |
| `exorcism` | removing something cursed: dead code, a workaround, a dependency | Removed |
| `ritual` | a chore that must be performed and understood by few: lockfiles, pins, regenerated files | Maintenance |
| `hubris` | reverting or shrinking an earlier over-ambitious change | Changed |
| `apology` | fixing a regression the previous release introduced | Fixed |
| `vibes` | visual polish with no behaviour change: spacing, colour, motion | Changed |
| `tribute` | behaviour copied faithfully from prior art, credited in the body | Added |
| `forensics` | logging, diagnostics and tooling added to investigate a problem | Maintenance |

Examples:

```
feat(search): match quotes that run across three subtitle cues
heisenbug(index): stop two workers claiming the same file after a restart
exorcism(ffmpeg): remove the software-scaler fallback nothing reaches any more
vibes(ui): tighten result row spacing on narrow screens
```

A breaking change adds `!` after the scope and a `BREAKING CHANGE:` paragraph in the body.

## Where things live

- Pages: `src/plexiac/web/pages_search.py`, `pages_make.py` (the editor), `pages_saved.py`, `pages_admin.py`
  (Settings, Status, setup) and `pages_network.py` (Settings, Web address). Templates are in `web/templates/`.
- Styles and scripts: `web/static/css/` and `web/static/js/`. There is no build step and no client framework.
  `docs/design/m3-web-ui.md` lists every page, template and script.
- Tests: `tests/test_pages_*.py` and `tests/test_web_*.py` for responses, `tests/browser/` for a real browser (page
  objects in `pages_*.py`), `tests/security/` for the contract the threat model points at.
- Settings live in the app, under Settings. Nothing a person can change is read from the environment, and there is
  no `.env` file. The four install values (two folders, the port, the image tag) are plain lines in `compose.yaml`.

## Checks

Run these before you open a pull request:

```
pip install -e ".[dev,browser]"
ruff check .
pytest                                   # the default run skips browser tests; some tests need Node and FFmpeg
pytest -m browser                        # real-browser tests
python scripts/check_invariants.py       # every threat and invariant points at code and at a test
python scripts/check_copy.py             # the words on screen against docs/design/copy-rules.md
python scripts/check_attribution.py --range main..HEAD
python scripts/dependency_audit.py        # known vulnerabilities in the Python dependencies
```

Browser tests need a browser: `python -m playwright install chromium`, or set `PLEXIAC_BROWSER_CHANNEL=msedge` or
`chrome` to use one that is installed.

Two slower checks run nightly and by hand, never on a pull request (`docs/qa/nightly.md`): `python scripts/fuzz_parse.py
--seconds 60` throws mutated subtitle files at the readers, and `python scripts/soak.py URL CONTAINER OUT --minutes 5` drives
a running container (started like the container gate's) for a while and fails on memory or open-file growth. Their logic is
unit-tested in the ordinary run (`tests/test_fuzz_parse.py`, `tests/test_soak.py`).

`pytest -m browser -n 4 --dist loadfile` runs the files side by side (needs pytest-xdist); a test must not depend on another
file's state.

CI also scans the built image for known vulnerabilities and fails on a high or critical finding that has a fix.
What the two scanners cover, and what to do when one fails: `docs/qa/scanners.md`.

## Review rules

These apply to every review of a change here.

- **Findings.** There is no cap on critical or high findings. A review lists at most five medium and low findings
  together; the rest go in the pull request description as notes.
- **Absence audit first.** Before the review reads any code, check every row of `docs/qa/THREAT_MODEL.md` and
  `docs/qa/INVARIANTS.md` for a pointer to code and a pointer to a test (`python scripts/check_invariants.py` does
  it). A row with a missing pointer is a finding.
- **A failing test before each fix.** Every bug-fix test goes through an existing public entry point and is shown
  failing before the fix, or with the fix reverted. The failing output goes in the pull request.
- **A delta review reads the full files.** A review of the fix for an earlier review reads every file the fix changed
  in full, not only the diff.
- **Fix rounds go on until no blocker is left.** A blocker is a critical or high finding, or a failing required check.
- **A release gate report comes first.** Before anyone is asked to sign off a release, a script writes the gate
  report from the real results (every check run, both browser engines, the accessibility scan, the container gate, the
  dependency scans, the browser pass below). While any part of it is partial or skipped, there is no sign-off.

## Browser pass

The browser pass is eleven user flows, each run at phone and at wide size on the generated demo media: first run,
search and filter, the meme editor, copy and share, the strip editor, the clip editor, Saved, Settings, Status,
keyboard and accessibility, and layout. They live in `tests/browser/test_flows_browser.py`, one test per flow, and the
list is in `tests/browser/flow_catalog.py`.

```
pytest -m browser tests/browser/test_flows_browser.py --flow-report report-folder
python scripts/flow_report.py report-folder        # writes report-folder/report.md; exits 1 on a failure or a missing flow
```

`--flow-report` names the folder for the results and the screenshots; without it they go to a temporary folder. The
folder is not part of the repository. Screenshots show demo media only.

To add a check to a flow, call `flow.check(name, condition, detail)` where the flow reaches that point; a false check
is reported and the flow goes on, so one run shows every failure. To add a flow, add its id and title to
`flow_catalog.py` and write `test_flow_<id with underscores>`; a test in the same file fails if the two lists differ.
Wait on the page (an address, a response, an element), never for a fixed time. When a flow finds a defect that the
other tests missed, add a check for it in the same pull request that fixes it, and name the issue in the check's text.

## Wording

Every string a person sees follows `docs/design/copy-rules.md`: one name for each thing (line, frame, caption, meme,
strip, GIF, Saved, Filter, Options), short sentences, verb-first buttons. `scripts/check_copy.py` checks what a
script can check; the rest needs a reader. A string that must break a rule goes in the script's allowlist with a
reason.

## Demo data and screenshots

```
python scripts/demo_library.py --data-dir demo-data            # invented shows, subtitles and generated video; needs FFmpeg
python scripts/demo_library.py --data-dir demo-data --from-dir my-clips   # your own clips with same-name .srt files (+ optional demo.json)
python scripts/screenshots.py --data-dir demo-data --out shots   # every page, phone and wide, light and dark
```

The demo data needs no Plex server. Browser tests and screenshots start the real app on a free local port with the
setup check forced to "done"; that switch (`plexiac.demo.demo_app`) only works on a folder the demo builder made.
Set `PLEXIAC_SHOTS=folder` to have the browser tests save PNGs. Never commit media; demo titles are invented.

`PLEXIAC_BROWSER_ENGINE` picks the browser engine for `pytest -m browser`: `chromium` (the default) or `webkit`; any other value stops a browser run when the browser launches (an ordinary unit-test run ignores it). `PLEXIAC_BROWSER_CHANNEL` applies to chromium only. A test marked `chromium_only("reason")` is skipped under WebKit and the reason is shown. Install WebKit with `python -m playwright install webkit`.

## Authorship

Commits carry the committer's own name and e-mail and nothing else. Do not add co-author trailers or
"generated with" lines for AI tools to commits, pull requests, code comments or documentation. Credit for tools
is added by the maintainer in the release notes. CI enforces this (`scripts/check_attribution.py`).

## Versions

Plexiac uses [HashVer](https://miniscruff.github.io/hashver/): `YYYY.MM.DD.<12 hex digits of the commit>`, with
the commit date in UTC. The same string is the git tag, the container image tag and the version shown in the
app footer. `scripts/hashver.sh` prints it.

## Releasing

A release is a tag on `main`'s head, published by starting the `release` workflow
(`.github/workflows/release.yml`) by hand from `main`. Pushing the tag starts nothing. The workflow does the rest:
it refuses a tag that is not exactly what `scripts/hashver.sh` prints for that commit, builds the image, runs the same
checks as CI's container job, pushes `ghcr.io/wptk/plexiac:<version>` and `:latest`, and creates the GitHub release.
Nothing is ever tagged by hand-typing a version.

**The changelog convention.** `CHANGELOG.md` keeps unreleased work under `## Unreleased`, grouped as Added, Changed,
Fixed, Removed, Security and Maintenance. A HashVer version is made from the commit's own hash, so a commit cannot
contain its own version. So the tagged commit still says `## Unreleased`, and the release notes are exactly that
section (`scripts/changelog.py notes`). The next commit renames the section to the version and date and opens a new,
empty `## Unreleased` (`scripts/changelog.py cut`). A section with no bullet points refuses to release.

**The gate report.** Before the tag step, write the report for the exact commit. CI keeps the files it reads as
artifacts of that commit's run, so fetch them first (`<run>` is the id of the CI run, from
`gh run list --commit <commit>`):

```
gh run download <run> -n browser-pass-chromium -D browser-pass
gh run download <run> -n browser-pass-webkit -D browser-pass
gh run download <run> -n dependency-audit -D .
gh run download <run> -n image-scan -D .
gh run download <run> -n container-gate -D .
```

Both browser results go into the one folder; the report needs both engines. The scorecard comes from the real-media
run on your own library and is not a CI artifact. Then:

```
python scripts/release_gate.py <commit> --out RELEASE_GATE.md --browser-report browser-pass \
    --gate-metrics gate-metrics.json --dependency-report pip-audit.json --image-report trivy-report.json \
    --scorecard scorecard.json
```

It reads the commit's check runs through `gh`, then each file given, and writes one row per gate: `pass`, `fail` or
`NOT RUN`. A file that is not given or not there is `NOT RUN`, never a pass. The verdict is PASS only when every row
passed (exit code 0); otherwise it is FAIL or PARTIAL and the release is not signed off. The report holds counts and
pass or fail only, so it is safe to attach, but keep it out of git.

**The steps** (a maintainer, on `main`, CI green, notes already merged under `## Unreleased`):

```
git switch main && git pull --ff-only
V=$(sh scripts/hashver.sh)                       # the version of this exact commit, for example 2026.12.20.0123456789ab
git tag "$V" && git push origin "$V"             # the tag alone publishes nothing
gh workflow run release.yml --ref main -f tag="$V"   # start the release from main; wait for it to finish
git switch -c "docs/changelog-$V"                # after the release exists:
python scripts/changelog.py cut CHANGELOG.md "$V" "$(echo "$V" | cut -c1-10 | tr . -)"
git commit -am "docs: record release $V in the changelog" && git push -u origin HEAD   # open a pull request
```

**Only from main.** The release job runs in the repository environment `release`, which accepts only runs started
from `main`. A run started from another branch is refused before its first step, so a commit that is not on `main`
cannot publish by changing the workflow file. The environment and its branch rule are repository settings
(Settings, Environments, `release`, deployment branches: `main` only); if they are ever removed, put them back before
the next release.

If the workflow fails, fix the cause and run it again the same way (or from the Actions page: "Run workflow", branch
`main`, the same tag). A
version that is already in the registry is never built or pushed again, so a second run cannot change an image people
have pinned. Only the latest release moves the `latest` image tag, and only while the tagged commit is still the head
of `main`.

**If the image is not public.** The workflow's last step pulls the image without signing in and fails when that does
not work, because a container package can be private and only the owner can change that, by hand: on GitHub open the
package `plexiac` (the repository's Packages box), then Package settings, Change visibility, Public, and run the
workflow again for the same tag. (The first release of this repository did not need it: the package was created
public. Its very first push was refused once with `denied` while the registry was creating the package, and the
second run went through.)

The changelog commit above merges with an empty `## Unreleased`: CI accepts that only when the section was emptied by
`cut`, with the version heading straight after it.

## Licence

By contributing you agree that your work is released under the MIT licence in `LICENSE`.
