# The nightly run: soak and fuzz

Two scripts that run once a night (and by hand). They find what a single test run cannot: a leak that takes twenty
minutes to show, and the odd subtitle file nobody wrote a test for. Neither runs on a pull request.

## Soak: `scripts/soak.py`

```
python scripts/soak.py http://127.0.0.1:7590 CONTAINER OUT_DIR [--minutes 20] [--seed N] [--items 1-12]
```

It boots nothing. Start the image the way the container gate does (2 GB limit, read-only root, non-root, the folder
`scripts/gate` mounted at `/tmp/gate`, a library seeded with `seed_library.py`), then point the script at it. For the
given minutes it sends a seeded random mix: searches (words from the items' own cues, plus junk, one-character and very
long queries), item and cue fetches, stills at random times, memes, strips and short clips in random formats. At most two
requests are in flight; a `429` is waited out for its `Retry-After`.

Every 30 seconds it takes a point: the in-container sampler's newest line (container memory, app memory, FFmpeg) and the
app's open file count (`app_fds` in `scripts/gate/sampler.py`). The first fifth of the run is thrown away as warm-up
(caches filling), then:

| Check | Fails when |
|---|---|
| `samples`, `requests` | fewer than 8 distinct sample times, the sampler giving no new line for two points in a row, or no request sent. A point that repeats the sampler's last line is not a point. A check that could not run is a failure. |
| `sampler_alive` | the in-container sampler process had exited at any point, or a point carries no reading of its state (a check that could not run is a failure) |
| `no_5xx` | any `5xx` answer or dropped connection (a connection-level error from the client: `OSError`, or `http.client.HTTPException` such as a short read; any other exception is a bug in the script and stops the run) |
| `oom_kill` | the kernel killed anything, or the counter could not be read |
| `memory_held` | the most memory the kernel could not drop (`memory.current` less clean file cache and reclaimable slab, followed every 100 ms from the first request on) is over 1.2 GiB, or any point has no reading. Start-up is the container gate's to judge. `memory.peak` is printed beside it and not judged: it counts the file cache of every render written, which grows with the run and is dropped when room is needed. The container gate still checks `memory.peak`. |
| `rss_slope` | app memory grows faster than 24 MiB an hour (least squares over the settled points) |
| `rss_quarters` | the last quarter's mean is over 15% above the second quarter's |
| `fd_growth` | open files at the end exceed the second quarter's maximum plus 5 |
| `healthy_at_end` | `/healthz` does not answer `200` |

The nightly run soaks for 60 minutes. One reading of memory every 30 seconds swings by about 20 MB, so a 20-minute run
cannot tell the 24 MiB/h limit from noise (it failed about one night in seven on noise alone). The slope limit is
provisional (marked `shortcut:` in the script). Run three 60-minute soaks on a Docker host, set it to about twice the
largest slope seen, and from then on only tighten it.

It writes `soak.json`, `soak.md` and `samples.csv` to OUT_DIR and appends the table to the job summary. Exit code 0 means
every check held. The seed is printed; the same seed sends the same requests in the same order per worker.

## Fuzz: `scripts/fuzz_parse.py`

```
python scripts/fuzz_parse.py [--seconds 300] [--seed N] [--max-inputs N] [--timeout 2] [--memory-mib 200] [--out DIR]
```

Mutated copies of small synthetic SRT, WebVTT, ASS, MicroDVD, TTML and bracketed-time (MPL2) files go into `decode` and `parse` with every
format hint. Mutations: bit flips, truncation, repeated blocks, NUL, byte-order-mark and other odd bytes, huge numbers,
two formats spliced together, deeply nested override tags, a megabyte on one line, and pure random bytes.
Nothing comes from a real library.

The contract is the one `parse` documents: it returns cues or raises `ValueError`. Any other exception is a failure, and so
is an input that takes over `--timeout` seconds or one that allocates over `--memory-mib` at its peak.

Every call runs in the reader process the server uses (`plexiac.subtitles.isolated`), not in the script's own process. A reader
that holds the interpreter lock, such as a regular expression that takes minutes, cannot freeze the run: the script stops the
process by its own process id when the time is up, prints `FAIL input N (...): took longer than T s and the reader process was
stopped`, keeps the input, and exits 1. A call that finishes after the limit is a failure too. The input is written to `--out`
(`fail-SEED-N.bin` and `.json`) before each call and removed when the call is fine, so a run that is cancelled or dies in the
middle of a call still leaves the input that was running. Memory is measured inside the reader process with `tracemalloc` on a
second run of any input that took 0.05 s or more (tracing slows a call several times over and would blame slow inputs for being slow).

The script puts the checkout's own `src` first on the path, so it never fuzzes an installed or editable copy of another tree. Before fuzzing, a self-test checks that the reader it imported lives under that `src`. It then replays the inputs that once broke a reader. One of them is random bytes with a TTML hint, which let the XML reader's own error out. If any of them fails again the run stops with exit code 1.

A failing input stays as `fail-SEED-N.bin` with a `.json` beside it (seed, hint, reason). Replay it with
`parse(open(path, "rb").read(), hint)` in a process you can stop. The same `--seed` generates the same inputs. Speed is about 100 inputs a second
on a laptop (each call crosses a pipe and each input is written to disk first), so a 300-second run covers 40,000 or more.

## In the nightly workflow

The workflow runs `soak` and `fuzz` as separate jobs at 06:17 UTC, uploads `soak-out/` and `fuzz-out/` whether or not they
pass, and a failed night opens or updates one issue labelled `nightly`. The API routes themselves are covered by the
route property test in the ordinary test run, not here.
