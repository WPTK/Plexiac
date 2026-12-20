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
`search`, `index`, `subtitles`, `ffmpeg`, `meme`, `clip`, `ui`, `plex`, `docker`, `ci`, `docs`.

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

## Demo data, browser tests and screenshots

```
pip install -e ".[dev,browser]"
python -m playwright install chromium            # or set PLEXIAC_BROWSER_CHANNEL=msedge / chrome to use an installed browser
python scripts/demo_library.py --data-dir demo-data            # invented shows, subtitles and generated video; needs FFmpeg
python scripts/demo_library.py --data-dir demo-data --from-dir my-clips   # your own clips with same-name .srt files (+ optional demo.json)
pytest -m browser                                # real-browser tests (the default `pytest` skips them)
python scripts/screenshots.py --data-dir demo-data --out shots   # every page, phone and wide, light and dark
```

The demo data needs no Plex server. Browser tests and screenshots start the real app on a free local port with the
setup check forced to "done"; that switch (`plexiac.demo.demo_app`) only works on a folder the demo builder made.
Set `PLEXIAC_SHOTS=folder` to have the browser tests save PNGs. Never commit media; demo titles are invented.

## Authorship

Commits carry the committer's own name and e-mail and nothing else. Do not add co-author trailers or
"generated with" lines for AI tools to commits, pull requests, code comments or documentation. Credit for tools
is added by the maintainer in the release notes. CI enforces this (`scripts/check_attribution.py`).

## Versions

Plexiac uses [HashVer](https://miniscruff.github.io/hashver/): `YYYY.MM.DD.<12 hex digits of the commit>`, with
the commit date in UTC. The same string is the git tag, the container image tag and the version shown in the
app footer. `scripts/hashver.sh` prints it.

## Licence

By contributing you agree that your work is released under the MIT licence in `LICENSE`.
