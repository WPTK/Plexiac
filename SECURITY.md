# Security

## Reporting a problem

Please report vulnerabilities privately through
[GitHub security advisories](https://github.com/WPTK/Plexiac/security/advisories/new), not in a public issue.
You should get a reply within a week. There is no bounty.

## What Plexiac is designed for

Plexiac is meant for a home network. Out of the box it has **no login**: anyone who can reach its port can search
your subtitles and make images and clips from your media. Do not expose it to the internet. To use it away from
home, put it behind a VPN or a reverse proxy that handles sign-in.

- Media is mounted read-only. Plexiac never writes to, renames or deletes media files.
- Plexiac talks to your Plex server and, during sign-in, to plex.tv. It makes no other outbound connections and
  sends no telemetry.
- The Plex token is stored in the data directory. Treat that directory, and its backups, as a secret.

## Supported versions

Only the latest release gets fixes.
