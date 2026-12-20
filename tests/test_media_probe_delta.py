"""probe.facts is single-flight per item."""
from __future__ import annotations

import asyncio

from test_media_probe import add_item, con, ctx_of, ffprobe_doc  # noqa: F401  (con is a fixture)


class _CountingRunner:
    def __init__(self) -> None:
        self.calls = 0

    async def probe_json(self, args):
        self.calls += 1
        await asyncio.sleep(0.2)
        return ffprobe_doc()


async def test_concurrent_facts_for_one_item_run_one_ffprobe(con, tmp_path) -> None:  # noqa: F811
    from plexiac.media import probe
    source = tmp_path / "a.mkv"
    source.write_bytes(b"x")
    add_item(con, source)
    runner = _CountingRunner()
    ctx = ctx_of(con, runner)
    results = await asyncio.gather(*(probe.facts(ctx, 1) for _ in range(6)))
    assert runner.calls == 1
    assert all(r == results[0] for r in results)
