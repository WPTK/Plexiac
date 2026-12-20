"""`?download=1` on the renders and the saved file: attachment instead of inline, with a readable file name."""
from __future__ import annotations

import shutil

import pytest

from test_web_media import BOX, SECRET, env, media_dir  # noqa: F401  (fixtures)

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


async def test_download_flag_switches_inline_to_attachment_with_readable_names(env):  # noqa: F811
    client, _, ids = env
    meme = {"item": ids["ok"], "t": 2000, "boxes": [BOX]}
    strip = {"panels": [{"item": ids["ok"], "t": 1000, "boxes": [BOX]}, {"item": ids["ok"], "t": 5000, "boxes": []}],
             "width": 300}
    clip = {"item": ids["ok"], "start": 2000, "end": 3000, "format": "mp4", "preset": "small"}
    for path, body, name in (("/api/meme", meme, "Test Show S01E02 Pilot 00m02s.jpg"),
                             ("/api/strip", strip, "Test Show S01E02 Pilot strip 00m01s.jpg"),
                             ("/api/clip", clip, "Test Show S01E02 Pilot 00m02s.mp4")):
        inline = await client.post(path, json=body)
        assert inline.status_code == 200, inline.text
        assert inline.headers["content-disposition"].startswith("inline;")
        assert name in inline.headers["content-disposition"]
        saved = await client.post(path, params={"download": 1}, json=body)
        assert saved.headers["content-disposition"].startswith("attachment;")
        assert name in saved.headers["content-disposition"] and SECRET not in saved.headers["content-disposition"]
    made = await client.post("/api/saved", json={"from": "meme", "title": "My meme", "item": ids["ok"], "t": 2000,
                                                  "boxes": [BOX]})
    entry = made.json()
    inline = await client.get(f"/api/saved/{entry['id']}/file")
    saved = await client.get(f"/api/saved/{entry['id']}/file", params={"download": 1})
    assert inline.headers["content-disposition"].startswith("inline;")
    assert saved.headers["content-disposition"].startswith("attachment;")
    assert "My meme" in saved.headers["content-disposition"]
