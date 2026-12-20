# Vendored scripts

| File | Version | Source | sha256 |
|---|---|---|---|
| `htmx.min.js` | 2.0.8 | https://cdn.jsdelivr.net/npm/htmx.org@2.0.8/dist/htmx.min.js | `22283ef68cb7545914f0a88a1bdedc7256a703d1d580c1d255217d0a50d31313` |

Licence: Zero-Clause BSD, see `LICENSE-htmx.txt`.

To update, download the new pinned build once, replace the file, update this table and run the test suite. The page
never loads anything from a CDN at run time; the base template also tells htmx not to inject inline styles and not to
evaluate strings, so the Content-Security-Policy can stay strict.
