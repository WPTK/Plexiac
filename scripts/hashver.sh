#!/bin/sh
# Print the HashVer version of the current commit: YYYY.MM.DD.<first 12 hex of the commit hash>, date in UTC.
# https://miniscruff.github.io/hashver/
set -eu
day=$(TZ=UTC0 git log -1 --format=%cd --date=format-local:%Y.%m.%d)
hash=$(git rev-parse --short=12 HEAD)
printf '%s.%s\n' "$day" "$hash"
