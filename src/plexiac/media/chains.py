"""Pure functions that build FFmpeg arguments: same inputs, same list. Nothing here runs a process."""
from __future__ import annotations

from dataclasses import dataclass

from plexiac.models import MediaFacts

RUN_IN_MS = 10_000                       # decoder run-in for hybrid seeks
SEEK_LEAD_MS = 1000                      # a transport stream is sought this far before the keyframe it needs
HYBRID_CODECS = frozenset({"mpeg2video", "vc1"})
TONEMAPPED = frozenset({"HDR10", "HLG", "DV-HDR10", "DV-HLG"})
CURVES = frozenset({"hable", "mobius", "reinhard"})
# Decoded on the graphics device when there is one. FFmpeg decodes these itself when the chip refuses them; its AV1 VA-API
# decoder does not and fails instead (seen on a chip without AV1 decoding), so AV1 stays on the processor.
HW_CODECS = frozenset({"h264", "hevc", "vp9"})

DEINTERLACE = "bwdif=mode=send_frame:parity=auto:deint=interlaced"
PLACEBO = ("libplacebo=tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:color_trc=bt709:"
           "format=yuv420p")
# The libplacebo filter refuses a software Vulkan device when it makes its own; FFmpeg's own device creation
# allows it, so the command creates the device and hands it to the filter. Global options, written before the input.
VULKAN_DEVICE = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]


def uses_placebo(f: MediaFacts, *, dv5_placebo: bool, no_tonemap: bool = False) -> bool:
    """True when the libplacebo filter is in the chain. The one place that decides it."""
    return f.hdr == "DV5" and dv5_placebo and not no_tonemap


def device_args(f: MediaFacts, *, dv5_placebo: bool, no_tonemap: bool = False) -> list[str]:
    """The Vulkan device options when the chain needs them, else nothing (the command is then unchanged)."""
    return list(VULKAN_DEVICE) if uses_placebo(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap) else []


def hw_applies(f: MediaFacts) -> bool:
    """True when the graphics device may decode `f`. MPEG-2 and VC-1 are quick on the processor, interlaced pictures
    keep the deinterlacer's usual input, and Dolby Vision profile 5 needs the decoder's extra colour data."""
    return f.codec in HW_CODECS and not f.interlaced and f.hdr != "DV5"


def hw_input_args(f: MediaFacts, device: str | None) -> list[str]:
    """VA-API decoding options of the media input, else nothing. Frames come back to system memory, so the filters are
    the same with and without it."""
    if not device or not hw_applies(f):
        return []
    return ["-hwaccel", "vaapi", "-hwaccel_device", device]


def _seconds(ms: int) -> str:
    return f"{ms / 1000:.3f}"


def indexless(f: MediaFacts) -> bool:
    """True for a transport stream: it has no seek index. A seek before the input lands somewhere near the time, so it
    can pass the keyframe the picture needs (at the end of the file there is then no picture at all), and FFmpeg's clock
    after it is not reliable: an output-side `-ss` then drops the wrong amount."""
    return "mpegts" in f.container.split(",")


@dataclass(frozen=True)
class TsSeek:
    """What `probe.keyframe_before` found about one moment of a transport stream."""
    keyframe_s: float | None = None     # decode from this timestamp; None reads from the start of the file
    jumps: bool = False                 # the timestamps do not run on: seek as for any other file, without them


def needs_run_in(f: MediaFacts) -> bool:
    """Interlaced, MPEG-2 and VC-1 pictures need the decoder to have run for a while before they are clean."""
    return f.interlaced or f.codec in HYBRID_CODECS


def keyframes_back(f: MediaFacts) -> int:
    """How many keyframes before the moment a transport stream is decoded from. An H.264 packet flagged as a keyframe
    can be a recovery point of an intra-refresh stream, clean only after a whole period, so decoding starts at the one
    before. HEVC flags only clean entry points, and the run-in of `needs_run_in` covers the rest."""
    return 2 if f.codec == "h264" and not needs_run_in(f) else 1


def on_file_clock(f: MediaFacts, seek: TsSeek | None) -> bool:
    """True when the moment is found by its timestamp: `-copyts`, then a trim in the filters."""
    return indexless(f) and not (seek is not None and seek.jumps)


def input_seek_ms(f: MediaFacts, t_ms: int, keyframe_s: float | None) -> int:
    """Where the seek before the input of a transport stream aims, counted from the start of the file: a little before
    the keyframe to decode from, because the seek can land just after its aim, and ten seconds before the moment where
    the pictures need a run-in. 0 reads from the start."""
    if keyframe_s is None:
        return 0
    at = round((keyframe_s - f.origin_s) * 1000) - SEEK_LEAD_MS
    if needs_run_in(f):
        at = min(at, t_ms - RUN_IN_MS)
    return max(0, at)


def picture_time(f: MediaFacts, t_ms: int, seek: TsSeek | None = None) -> str | None:
    """The timestamp, on the file's own clock, of the picture at `t_ms`; None when the seek alone finds it. Filters
    trim to this time (`-copyts` keeps the clock), see `seek_args`."""
    if not on_file_clock(f, seek):
        return None
    return f"{f.origin_s + max(0, t_ms) / 1000:.6f}"


def trim_to(start_at: str) -> list[str]:
    """Drop what comes before `start_at` and count from there."""
    return [f"trim=start={start_at}", f"setpts=PTS-{start_at}/TB"]


def seek_args(f: MediaFacts, t_ms: int, *, accurate: bool = True,
              seek: TsSeek | None = None) -> tuple[list[str], list[str]]:
    """Arguments to place before `-i` and after it. The one place that decides how a file is sought.

    An exact request of a transport stream aims before the keyframe of `seek` (`probe.keyframe_before`; none reads from
    the start), keeps the file's clock with `-copyts`, and the filters drop what comes before the moment
    (`picture_time`). Interlaced, MPEG-2 and VC-1 sources of other containers, and a transport stream whose clock
    jumps, get a ten-second decoder run-in. Scrub previews (`accurate=False`) take the nearest keyframe instead; where
    that gives a transport stream no picture, the caller asks again with `accurate=True` (frames.py).
    """
    t_ms = max(0, t_ms)
    if not accurate:
        return ["-noaccurate_seek", "-ss", _seconds(t_ms)], []
    if on_file_clock(f, seek):
        at = input_seek_ms(f, t_ms, seek.keyframe_s if seek else None)
        return [*(["-ss", _seconds(at)] if at else []), "-copyts"], []
    if indexless(f) or needs_run_in(f):
        return ["-ss", _seconds(max(0, t_ms - RUN_IN_MS))], ["-ss", _seconds(min(t_ms, RUN_IN_MS))]
    return ["-ss", _seconds(t_ms)], []


def render_modes(hdr: str, placebo: bool) -> list[str]:
    """The attempts for one render, in order. A Dolby Vision profile 5 file may fail the Vulkan path; the plain
    tone-map chain is not tried for it, because profile 5 signals no transfer and zscale then fails after a full
    decode ("no path between colorspaces") every time. The last resort is no tone mapping at all.
    Anything else gets one plain attempt."""
    if hdr != "DV5":
        return ["plain"]
    return [*(["placebo"] if placebo else []), "none"]


def video_filters(f: MediaFacts, *, height: int | None, crop: str | None, tonemap: str = "hable",
                  dv5_placebo: bool = False, no_tonemap: bool = False, start_at: str | None = None) -> str:
    """The `-vf` string: deinterlace, the trim of a transport stream (`start_at`, see `picture_time`), crop, square pixels, scale down, tone map, yuv420p."""
    if tonemap not in CURVES:
        raise ValueError(f"unknown tone map curve: {tonemap}")
    parts: list[str] = []
    if f.interlaced:
        parts.append(DEINTERLACE)
    if start_at is not None:
        parts += trim_to(start_at)      # before the scaling and tone mapping, which the dropped frames do not need
    current_height = f.height
    if crop:
        parts.append(f"crop={crop}")
        current_height = int(crop.split(":")[1])
    if abs(f.sar - 1.0) > 1e-3:
        parts.append(f"scale=trunc(iw*{f.sar:.6g}/2)*2:ih,setsar=1")
    if height is not None and height < current_height:
        parts.append(f"scale=-2:{height}")
    if no_tonemap:
        pass
    elif uses_placebo(f, dv5_placebo=dv5_placebo):
        parts.append(PLACEBO)
    elif f.hdr == "DV5" or f.hdr in TONEMAPPED:
        parts.append(f"zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap={tonemap}:desat=0,"
                     "zscale=t=bt709:m=bt709:r=tv")
    parts.append("format=yuv420p")
    return ",".join(parts)


def input_threads(n: int) -> list[str]:
    """The decoder thread count of the next `-i`. Order of one input's options, for every builder:
    [seek options] -threads N [Vulkan device options when the libplacebo filter is used: `device_args`]
    [hardware-decoding options: `hw_input_args`] [the guard's whitelist pair] -i file."""
    return ["-threads", str(n)]


def output_threads(n: int, *, encoder: int | None = None) -> list[str]:
    """Encoder and filter thread counts of one output, written just before its name: one number per process, so a
    render uses the same few threads on a small machine and a large one. `encoder` overrides the encoder's count."""
    return ["-threads", str(encoder or n), "-filter_threads", str(n), "-filter_complex_threads", str(n)]


def still_cmd(f: MediaFacts, t_ms: int, out: str, *, height: int | None, crop: str | None, accurate: bool = True,
              tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
              no_tonemap: bool = False, seek: TsSeek | None = None, hw: str | None = None) -> list[str]:
    """Arguments for one JPEG frame. The media path appears only after `-i`."""
    before, after = seek_args(f, t_ms, accurate=accurate, seek=seek)
    vf = video_filters(f, height=height, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                       no_tonemap=no_tonemap, start_at=picture_time(f, t_ms, seek) if accurate else None)
    return [*before, *input_threads(threads), *device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap),
            *hw_input_args(f, hw), "-i", f.path, *after,
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", vf + ",scale=out_range=pc",      # JPEG is full range; newer encoders refuse limited range
            "-fps_mode", "passthrough",             # else a keyframe seek makes FFmpeg pad the timeline with copies
            "-frames:v", "1", "-q:v", "3", "-update", "1", *output_threads(threads), "-y", out]
