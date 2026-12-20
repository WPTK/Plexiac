# Working on Plexiac

Rules for anyone, human or tool, changing this repository.

## What it is

A self-hosted web app that searches the subtitles of a Plex library and turns scenes into captioned stills,
multi-panel strips and short clips. One container, LAN-first, no cloud services. Current state and decisions:
`docs/PROJECT_STATE.md`. Architecture decisions: the ADR discussions on GitHub.

## Hard rules

1. **No AI attribution.** No co-author trailers, no "generated with" or "authored by" lines for AI tools, no
   vendor e-mail addresses, in commits, pull requests, comments, docstrings, manifests or docs. Commit with the
   local git identity as it is. `scripts/check_attribution.py` runs in CI and fails the build on a match.
2. **No private details in anything public.** No hostnames, IP or tailnet addresses, usernames, filesystem
   paths from a real machine, account counts or real library and title names, in code, docs, issues,
   discussions, pull requests or screenshots. Screenshots use public-domain demo media. Private notes live in
   `.local/`, which is ignored.
3. **Media is read-only.** Nothing in the app may open a media file for writing, and the compose file mounts
   media with `:ro`.
4. **No direct reads of Plex's database file.** Use the Plex HTTP API.
5. **No telemetry and no third-party services** beyond the user's own Plex server and plex.tv sign-in.
6. **Secrets stay out of git.** `.env`, tokens and anything under the data directory are ignored; keep it so.

## Conventions

- Commit messages: Conventional Commits with the house types in `CONTRIBUTING.md`. The summary is always literal.
- Versions: HashVer, `YYYY.MM.DD.<12 hex>`, from `scripts/hashver.sh`. Never hand-write a version.
- One pull request per milestone-sized piece of work, linked to its issues, green CI before merge.
- Measure before claiming: search timings, FFmpeg timings and screenshots go in the pull request.
