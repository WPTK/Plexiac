# The container gate

The unit tests run on whatever FFmpeg the test machine has, with short synthetic files. The gate does the opposite: it
boots the image that actually ships (Debian 13, FFmpeg 7.1, non-root, read-only root, 2 GB memory limit), feeds it files
shaped like real ones, and measures what happens. A run takes about three minutes.

## What it proves

- The image starts as shipped (`--memory=2g --memory-swap=2g --read-only --tmpfs /tmp --user 10001:10001 --cap-drop ALL
  --security-opt no-new-privileges`) and becomes healthy through its own health check.
- Memory stays inside budget while real work runs: nothing is killed by the kernel, the container peak stays under
  1.6 GiB, and the FFmpeg processes together stay under 1 GiB (no single one over 640 MiB).
- Speed: first and later thumbnails, accurate stills, clips in all three formats from minute 20 of a long file (and the
  same clip from minute 1, so a pass that reads on past the clip shows up as a ratio), 4K clips, strips.
- Correctness of shape: the right picture comes back (colours identify the scene, so a palette or thumbnail taken from the
  wrong place is caught), a search hit lines up with the picture at that second, and interlaced, non-square-pixel and
  variable-frame-rate sources come back with the right display aspect and frame count.
- Pressure: 6 concurrent 4K GIF renders plus 6 thumbnails answer `200`, or `429` with `Retry-After`; never a 5xx and
  never a dropped connection. The step only counts if the sampler saw at least 2 ffmpeg processes at the same moment
  (memory admission lets two 2160p HDR renders run together and a third wait) and at least one GIF finished. Without that the
  memory figures would describe one render at a time.
- Lifecycle: cancelling a render (closing the connection, as a browser does) leaves no FFmpeg process 2 s later; SIGTERM
  (`docker stop -t 30`) exits with code 0 within 10 s with no FFmpeg left behind. Both only count if an ffmpeg process (not
  ffprobe) of the render was alive in the sample taken just before the cancel or the signal, and, for the cancel, if the app
  had not already answered. Requests in flight at the stop are judged on their own: each must finish (`200`) or be turned
  away with `503` and `Retry-After`. They are not counted in the 5xx budget.
- Containment: the root filesystem is read-only (proved three ways: `HostConfig.ReadonlyRootfs`, the root mount's options and
  a write to `/usr` by uid 0, which succeeds on a normal root and must fail with "Read-only file system"), `docker diff`
  shows nothing outside `/data` and `/tmp` beyond what was already listed when the container had just started (entries the
  daemon makes itself; none on Docker 29 with the containerd snapshotter, which is the only daemon this was observed on),
  and the media files hash the same before and after.
- The measurement itself: the in-container sampler was running when the container was stopped, its newest line is at most
  3 s older than that moment, and no two lines are more than 5 s apart. The OOM figure is the larger of the sampler's
  `memory.events` counter, the last read of `memory.events` before the stop, and `docker inspect` `State.OOMKilled` read after the
  stop. If any of them cannot be read, the budget fails as not run.

A check that cannot run counts as a failure. Nothing is skipped quietly.

## Fixtures

`scripts/build_ci_fixtures.py` builds them inside the pinned base image with `testsrc2` (it burns in its own timestamp
and frame counter; no fonts are installed). The cache key is a hash of the script text plus the FFmpeg version line
(`--key`). `manifest.json` lists each file's facts as read back by ffprobe.

| File | Why it exists |
|---|---|
| `long_letterbox.mkv` | 25 minutes, 256x144 at 5 fps, real black bars, H.264, under 2 MB. A new strong colour every 2 minutes (flat chroma, so the colour alone says which scene a picture came from). Catches work that reads to the end of a long file, slow first thumbnails (bar detection), and a palette or still taken from the wrong place. |
| `uhd_hdr10.mkv` | 3 s of 3840x2160 HEVC Main10 tagged HDR10 (PQ, BT.2020, mastering data). The memory-heavy case: tone mapping on 4K. |
| `uhd_hlg.mkv` | The same in HLG, a different tone-map path. |
| `hd_sdr.mkv` | 3 s of 1920x1080 H.264 8-bit. The small job: twelve of its thumbnails are requested while two 2160p renders run. |
| `interlaced_mpeg2.ts` | 480i MPEG-2 in a transport stream, top field first, field-coded, with motion that combs. Exercises the interlaced seek and deinterlace path. |
| `anamorphic.mkv` | 720x480 with sample aspect 32:27 (display 16:9). Wrong aspect handling shows at once. |
| `vfr.mp4` | Genuinely variable frame rate (irregular gaps between frames). Wrong frame counts show. |
| `subs_ass_srt.mkv` | 12 s, one embedded SRT track and one embedded ASS track, a line per second naming the second, and a different colour each second. Indexed through the app's own embedded-subtitle ingest; a search hit is checked against the picture. |

## The budgets

They live in one table, `BUDGETS`, at the top of `scripts/container_gate.py` (name, limit, unit, what it bounds). Every
budget means "the measured value must be at most the limit".

| Budget | Limit |
|---|---|
| Kernel OOM kills | 0 |
| Container memory peak | 1.6 GiB |
| Sum of FFmpeg RSS at any sample | 1024 MiB |
| Largest single FFmpeg RSS | 640 MiB |
| App RSS at idle | 160 MiB |
| Cold thumbnail p95 / the very first thumbnail, long | 0.5 s / 0.5 s |
| Cold thumbnail p95 / the very first thumbnail, 4K | 0.75 s / 1.6 s |
| Cached thumbnail p95 | 50 ms |
| Median of 12 1080p thumbnails requested while two 2160p HDR GIFs render | 5 s |
| Cold accurate still, long / 4K | 0.5 s / 1.5 s |
| 4 s clip from minute 20: GIF / WebP / MP4 | 0.8 s / 0.5 s / 0.5 s |
| Minute 20 over minute 1 (minute 1 floored at 0.5 s), each format | 1.5x |
| 2 s clip from 4K: GIF / WebP / MP4 | 6 s / 2.2 s / 2.5 s |
| 4-panel strip, long / 4K | 0.7 s / 3.6 s |
| FFmpeg processes 2 s after a cancel | 0 |
| SIGTERM exit time / exit code | 2.3 s / 0 |
| FFmpeg left after SIGTERM | 0 |
| 5xx responses (not counting answers to requests sent at shutdown) | 0 |
| Pressure answers that were not a result or a 429 with `Retry-After` | 0 |
| Paths changed outside `/data` and `/tmp` (after the ones present at start), plus writes to the read-only root | 0 |
| Media files changed | 0 |

Each format's minute-20 and minute-1 clips are preceded by a throwaway render at another time, and minute 1 is measured first, so
start-up cost never lands on the minute-20 time.

The time budgets were calibrated on 2026-12-20 from four runs (two on a 4-core Linux box, two on the CI runner): each
is about twice the slowest value seen, with a floor of 0.5 s (50 ms for the cached figure) for figures too small to
measure steadily. The three memory budgets had less than 2x slack and were left as they were.

The "thumbnails behind two renders" step starts two GIF renders of the HDR fixture, waits until two FFmpeg processes run,
then requests twelve 1080p thumbnails at once. It prints its median and request count to the gate's log
(`gate: thumbnails behind 2 2160p renders: median ... s over 12 requests`) and fails the gate over the budget. It also
fails (check `small_behind_large_ran`) unless all twelve answered while both renders still ran, since a thumbnail answered after
the renders drained waited behind nothing. The limit is provisional: it is the figure the issue asks for, not yet
calibrated on the runner. The memory budgets above are unchanged and apply to this step too: small jobs may use a reserve
above the admission budget, and the FFmpeg RSS sum is where that shows.

p95 is nearest-rank: with 20 samples it is the 19th value, so the single slowest one is not in it. That is why the very
first thumbnail of an item has its own budget.

## Running it

Docker is needed on the machine that runs the gate (not on the one that builds the fixtures, if they differ).

```sh
docker build -t plexiac:gate .
docker run --rm -u 0:0 -v "$PWD/scripts:/s:ro" -v /tmp/fixtures:/out --entrypoint python plexiac:gate /s/build_ci_fixtures.py /out
python3 scripts/container_gate.py plexiac:gate /tmp/fixtures /tmp/gate-out [--calibrate]
```

Fixtures built inside the image use the same FFmpeg as the shipped one. The gate uses a free port (default 7590, change
with `--port`) and a container name (`--name`). Exit code 0 means every budget held and every check passed; exit code 2
means the gate refused to start because a container with that name already exists (it is never touched, so two runs on one
host need different `--name` and `--port` values).

Cleanup: every container the gate creates is started with `--cidfile`, and only those ids are removed (never by name), also
when a step fails or the gate gets SIGTERM or SIGINT (the runner cancelling the job). The data directory holds files owned
by the container's user, so a short container of the same image empties it before the host deletes it.

`--calibrate` still fails on any miss; it also lists each budget with more than 2x slack and the tighter value it suggests
(1.5x the measured figure).

## Reading `gate-metrics.json`

- `passed`: the verdict. `budgets[]`: one row per budget with `value`, `limit`, `unit`, `status` (`pass`, `fail` or
  `not_run`; `not_run` is a failure) and `slack` (limit divided by value, so 2.0 means twice as much room as used; below 1
  is a miss). `checks[]`: the yes/no checks with a short detail.
- `measurements`: every raw figure by budget name. `detail`: per-request timings (`requests[]`), the pressure statuses
  and peak FFmpeg memory, the cold and cached thumbnail series, the container log tail, and any exception that stopped a
  stage (`errors`).
- `image_digest`, `ffmpeg` (the version line) and `fixture_key` say exactly what was measured.
- `calibration` (only with `--calibrate`): budgets with more than 2x slack and a suggested limit.

`memory_peak` is the cgroup's own `memory.peak`, which includes file cache from reading the media; it is reported as the
kernel reports it.

`pids_peak` is the most processes and threads the container held at once (`pids.peak`, or the largest `pids.current`
sample on a kernel older than 6.1). Every FFmpeg start carries its own thread counts, so the figure does not grow with
the host's processor count. The limit is provisional until it has been calibrated on a many-core host.

## Changing a budget

Tighten only: after a calibration run where a budget shows more than 2x slack, move the limit to about 1.5x the measured
value, in a pull request that says so. Never loosen a budget, and never weaken or remove a check, without the owner's say.
A budget that fails is a finding about the product, not about the budget.
