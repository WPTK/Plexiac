from __future__ import annotations

from dataclasses import replace

import pytest

from plexiac.media import chains
from plexiac.models import MediaFacts

BASE = MediaFacts(path="/media/x.mkv", duration_ms=600_000, width=1920, height=1080, fps=25.0, codec="h264",
                  interlaced=False, sar=1.0, hdr="SDR", fingerprint="fp")

TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
           "zscale=t=bt709:m=bt709:r=tv")


def facts(**changes) -> MediaFacts:
    return replace(BASE, **changes)


@pytest.mark.parametrize(("changes", "t_ms", "accurate", "expected"), [
    ({}, 65_500, True, (["-ss", "65.500"], [])),
    ({}, 0, True, (["-ss", "0.000"], [])),
    ({"interlaced": True}, 65_500, True, (["-ss", "55.500"], ["-ss", "10.000"])),
    ({"codec": "mpeg2video"}, 65_500, True, (["-ss", "55.500"], ["-ss", "10.000"])),
    ({"codec": "vc1"}, 65_500, True, (["-ss", "55.500"], ["-ss", "10.000"])),
    ({"codec": "mpeg2video"}, 4_000, True, (["-ss", "0.000"], ["-ss", "4.000"])),     # run-in cannot go below zero
    ({"codec": "hevc"}, 65_500, True, (["-ss", "65.500"], [])),
    ({}, 65_500, False, (["-noaccurate_seek", "-ss", "65.500"], [])),
    ({"interlaced": True}, 65_500, False, (["-noaccurate_seek", "-ss", "65.500"], [])),   # preview ignores hybrid
    ({}, -5, True, (["-ss", "0.000"], [])),
    # a transport stream has no seek index: an exact request keeps the file's clock for the trim; a preview keeps the quick seek
    ({"container": "mpegts"}, 65_500, False, (["-noaccurate_seek", "-ss", "65.500"], [])),
    ({"container": "mpegts"}, 65_500, True, (["-copyts"], [])),
    ({"container": "mpegts", "codec": "hevc"}, 599_999, True, (["-copyts"], [])),        # no keyframe known
    ({"container": "mpegts", "interlaced": True}, 4_000, True, (["-copyts"], [])),
    # other containers keep their commands
    ({"container": "matroska,webm"}, 65_500, False, (["-noaccurate_seek", "-ss", "65.500"], [])),
    ({"container": "mov,mp4,m4a,3gp,3g2,mj2"}, 65_500, True, (["-ss", "65.500"], [])),
])
def test_seek_args(changes, t_ms, accurate, expected) -> None:
    assert chains.seek_args(facts(**changes), t_ms, accurate=accurate) == expected


def test_plain_sdr_only_converts_the_pixel_format() -> None:
    assert chains.video_filters(BASE, height=None, crop=None) == "format=yuv420p"


def test_scale_down_never_up() -> None:
    assert chains.video_filters(BASE, height=720, crop=None) == "scale=-2:720,format=yuv420p"
    assert chains.video_filters(BASE, height=1080, crop=None) == "format=yuv420p"
    assert chains.video_filters(BASE, height=2000, crop=None) == "format=yuv420p"


def test_crop_comes_before_scale_and_sets_the_height_to_compare() -> None:
    assert chains.video_filters(BASE, height=720, crop="1920:800:0:140") == "crop=1920:800:0:140,scale=-2:720,format=yuv420p"
    assert chains.video_filters(BASE, height=800, crop="1920:800:0:140") == "crop=1920:800:0:140,format=yuv420p"


def test_square_pixels_only_when_needed() -> None:
    assert "setsar" not in chains.video_filters(facts(sar=1.0), height=None, crop=None)
    assert "setsar" not in chains.video_filters(facts(sar=1.0004), height=None, crop=None)
    anamorphic = chains.video_filters(facts(sar=32 / 27), height=480, crop=None)
    assert anamorphic == "scale=trunc(iw*1.18519/2)*2:ih,setsar=1,scale=-2:480,format=yuv420p"


def test_full_filter_order() -> None:
    f = facts(interlaced=True, sar=1.5, hdr="HDR10")
    vf = chains.video_filters(f, height=480, crop="1920:800:0:140")
    stages = ["bwdif=", "crop=", "setsar=1", "scale=-2:480", "zscale=t=linear", "format=yuv420p"]
    positions = [vf.index(s) for s in stages]
    assert positions == sorted(positions)
    assert vf.endswith(",format=yuv420p")


@pytest.mark.parametrize("hdr", ["HDR10", "HLG", "DV-HDR10", "DV-HLG"])
def test_tone_mapped_kinds(hdr) -> None:
    assert chains.video_filters(facts(hdr=hdr), height=None, crop=None) == TONEMAP + ",format=yuv420p"


@pytest.mark.parametrize("hdr", ["SDR", "DV-SDR"])
def test_sdr_kinds_are_not_tone_mapped(hdr) -> None:
    assert "zscale" not in chains.video_filters(facts(hdr=hdr), height=None, crop=None)


@pytest.mark.parametrize("curve", ["hable", "mobius", "reinhard"])
def test_tonemap_curve_is_used(curve) -> None:
    vf = chains.video_filters(facts(hdr="HDR10"), height=None, crop=None, tonemap=curve)
    assert f"tonemap=tonemap={curve}:desat=0" in vf


def test_unknown_tonemap_curve_is_refused() -> None:
    with pytest.raises(ValueError):
        chains.video_filters(facts(hdr="HDR10"), height=None, crop=None, tonemap="x,drawtext=text=oops")


def test_dv5_without_placebo_uses_the_plain_tone_map() -> None:
    assert chains.video_filters(facts(hdr="DV5"), height=None, crop=None) == TONEMAP + ",format=yuv420p"


def test_dv5_with_placebo_uses_libplacebo_and_no_zscale() -> None:
    vf = chains.video_filters(facts(hdr="DV5"), height=720, crop=None, dv5_placebo=True)
    assert vf == ("scale=-2:720,libplacebo=tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:"
                  "color_trc=bt709:format=yuv420p,format=yuv420p")
    assert "zscale" not in vf


def test_placebo_flag_is_ignored_for_other_kinds() -> None:
    assert chains.video_filters(BASE, height=None, crop=None, dv5_placebo=True) == "format=yuv420p"


def test_functions_are_pure() -> None:
    args = dict(height=720, crop="1:1:0:0", tonemap="mobius")
    assert chains.still_cmd(BASE, 5000, "o.jpg", **args) == chains.still_cmd(BASE, 5000, "o.jpg", **args)


def test_still_cmd_names_the_media_only_after_dash_i() -> None:
    cmd = chains.still_cmd(facts(codec="mpeg2video"), 65_500, "out.jpg", height=720, crop=None, threads=2)
    assert cmd.count(BASE.path) == 1
    assert cmd[cmd.index(BASE.path) - 1] == "-i"
    assert cmd[cmd.index("-i") - 1] == "2" and cmd[cmd.index("-i") - 2] == "-threads"
    assert cmd.index("-ss") < cmd.index("-i") < len(cmd) - cmd[::-1].index("-ss") - 1       # hybrid: one before, one after
    assert cmd[-1] == "out.jpg"
    assert cmd[cmd.index("-frames:v") + 1] == "1"


# --- the software Vulkan device: the libplacebo filter only finds one the command made itself -------------------

DEVICE = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]


def _has_device(cmd: list[str]) -> bool:
    return any(cmd[i:i + 4] == DEVICE for i in range(len(cmd)))


def test_a_placebo_still_makes_its_own_vulkan_device_before_the_input() -> None:
    cmd = chains.still_cmd(facts(hdr="DV5"), 5000, "o.jpg", height=720, crop=None, dv5_placebo=True)
    at = next(i for i in range(len(cmd)) if cmd[i:i + 4] == DEVICE)
    assert at < cmd.index("-i")
    assert cmd[cmd.index("-threads"):cmd.index("-threads") + 2] == ["-threads", "4"]      # input_threads docstring order


@pytest.mark.parametrize("kwargs", [
    {"dv5_placebo": False}, {"dv5_placebo": True, "no_tonemap": True}])
def test_no_device_unless_the_filter_is_used(kwargs) -> None:
    assert not _has_device(chains.still_cmd(facts(hdr="DV5"), 5000, "o.jpg", height=720, crop=None, **kwargs))


def test_no_device_for_other_kinds_even_when_the_flag_is_set() -> None:
    assert not _has_device(chains.still_cmd(BASE, 5000, "o.jpg", height=720, crop=None, dv5_placebo=True))
    assert not _has_device(chains.still_cmd(facts(hdr="HDR10"), 5000, "o.jpg", height=720, crop=None, dv5_placebo=True))


def test_a_transport_stream_is_sought_before_its_keyframe_and_trimmed_on_the_files_clock() -> None:
    f = facts(container="mpegts", origin_s=1.4)
    seek = chains.TsSeek(keyframe_s=63.4)
    assert chains.seek_args(f, 65_500, seek=seek) == (["-ss", "61.000", "-copyts"], [])
    assert chains.seek_args(f, 500, seek=chains.TsSeek(keyframe_s=1.5)) == (["-copyts"], [])      # read from the start
    assert chains.picture_time(f, 65_500, seek) == "66.900000"          # counted from the start of the file
    cmd = chains.still_cmd(f, 65_500, "o.jpg", height=None, crop=None, seek=seek)
    assert cmd[:5] == ["-ss", "61.000", "-copyts", "-threads", "4"]
    assert cmd[cmd.index("-vf") + 1].startswith("trim=start=66.900000,setpts=PTS-66.900000/TB,")
    assert cmd.count("-ss") == 1


def test_interlaced_and_mpeg2_transport_streams_keep_the_run_in() -> None:
    seek = chains.TsSeek(keyframe_s=64.0)
    for changes in ({"interlaced": True}, {"codec": "mpeg2video"}, {"codec": "vc1"}):
        f = facts(container="mpegts", **changes)
        assert chains.seek_args(f, 65_500, seek=seek) == (["-ss", "55.500", "-copyts"], [])
        assert chains.keyframes_back(f) == 1
    assert chains.keyframes_back(facts(container="mpegts")) == 2           # a flagged H.264 packet may not be clean
    assert chains.keyframes_back(facts(container="mpegts", codec="hevc")) == 1


def test_a_clock_that_jumps_is_not_addressed() -> None:
    f = facts(container="mpegts", origin_s=1.4)
    seek = chains.TsSeek(jumps=True)
    assert chains.seek_args(f, 65_500, seek=seek) == (["-ss", "55.500"], ["-ss", "10.000"])
    assert chains.picture_time(f, 65_500, seek) is None


def test_only_a_transport_stream_is_trimmed() -> None:
    f = facts(container="matroska,webm", origin_s=1.5)
    assert chains.picture_time(f, 1000) is None
    assert "trim" not in " ".join(chains.still_cmd(f, 1000, "o.jpg", height=None, crop=None))
