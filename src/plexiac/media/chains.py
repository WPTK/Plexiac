"""Pure functions that build FFmpeg arguments: same inputs, same list. Nothing here runs a process."""
from __future__ import annotations

from plexiac.models import MediaFacts

RUN_IN_MS = 10_000                       # decoder run-in for hybrid seeks
HYBRID_CODECS = frozenset({"mpeg2video", "vc1"})
TONEMAPPED = frozenset({"HDR10", "HLG", "DV-HDR10", "DV-HLG"})
CURVES = frozenset({"hable", "mobius", "reinhard"})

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


def _seconds(ms: int) -> str:
    return f"{ms / 1000:.3f}"


def indexless(f: MediaFacts) -> bool:
    """True for a transport stream: it has no seek index, so a seek before the input that aims at the end of the file
    can land after the last keyframe, where the decoder makes no picture and FFmpeg still exits 0."""
    return "mpegts" in f.container.split(",")


def seek_args(f: MediaFacts, t_ms: int, *, accurate: bool = True, from_start: bool = False) -> tuple[list[str], list[str]]:
    """Arguments to place before `-i` and after it. The one place that decides whether a seek before the input
    can be trusted for this file.

    Exact requests of transport streams, interlaced, MPEG-2 and VC-1 sources get a ten-second decoder run-in: the seek
    before the input aims ten seconds early and the rest is decoded and dropped after it, so a transport stream's seek
    never aims at its tail or lands past the keyframe before `t_ms`. Scrub previews (`accurate=False`) take the nearest
    keyframe instead; where that gives a transport stream no picture, the caller asks again with `accurate=True`
    (frames.py).
    `from_start` reads from the start of the file and drops everything before `t_ms`: slow, and the same for every
    container; it answers a request whose seek found no keyframe.
    """
    t_ms = max(0, t_ms)
    if from_start:
        return [], ["-ss", _seconds(t_ms)]
    # shortcut: a transport stream whose keyframes are further apart than RUN_IN_MS can still land past the last one.
    # A still then repeats the request with from_start (frames.py); a clip does not and is empty or fails. Upgrade: the last keyframe time
    # from the probe, when a clip is asked for in the tail of such a file.
    if not accurate:
        return ["-noaccurate_seek", "-ss", _seconds(t_ms)], []
    if indexless(f) or f.interlaced or f.codec in HYBRID_CODECS:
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
                  dv5_placebo: bool = False, no_tonemap: bool = False) -> str:
    """The `-vf` string: deinterlace, crop, square pixels, scale down, tone map, yuv420p."""
    if tonemap not in CURVES:
        raise ValueError(f"unknown tone map curve: {tonemap}")
    parts: list[str] = []
    if f.interlaced:
        parts.append(DEINTERLACE)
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
    [seek options] -threads N [Vulkan device options when the libplacebo filter is used: `device_args`, then any future
    hardware-decoding options] [the guard's whitelist pair] -i file."""
    return ["-threads", str(n)]


def output_threads(n: int) -> list[str]:
    """Encoder and filter thread counts of one output, written just before its name: one number per process, so a
    render uses the same few threads on a small machine and a large one."""
    return ["-threads", str(n), "-filter_threads", str(n), "-filter_complex_threads", str(n)]


def still_cmd(f: MediaFacts, t_ms: int, out: str, *, height: int | None, crop: str | None, accurate: bool = True,
              tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
              no_tonemap: bool = False, from_start: bool = False) -> list[str]:
    """Arguments for one JPEG frame. The media path appears only after `-i`."""
    before, after = seek_args(f, t_ms, accurate=accurate, from_start=from_start)
    vf = video_filters(f, height=height, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                       no_tonemap=no_tonemap)
    return [*before, *input_threads(threads), *device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap),
            "-i", f.path, *after,
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", vf + ",scale=out_range=pc",      # JPEG is full range; newer encoders refuse limited range
            "-fps_mode", "passthrough",             # else a keyframe seek makes FFmpeg pad the timeline with copies
            "-frames:v", "1", "-q:v", "3", "-update", "1", *output_threads(threads), "-y", out]
