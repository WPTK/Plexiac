from __future__ import annotations

from plexiac.crawler.coverage import NO_SOURCE, bucket_items, coverage
from test_crawler_support import add_item, add_library


def test_counts_add_up_to_library_size(con):
    lib = add_library(con)
    other = add_library(con, "Example Shows", "show")
    add_item(con, lib, "A", state="indexed", source="plex")
    add_item(con, lib, "B", state="indexed", source="plex")
    add_item(con, lib, "C", state="indexed", source="embedded")
    add_item(con, lib, "D", state="none")
    add_item(con, lib, "E", state="failed")
    add_item(con, lib, "Gone", state="indexed", source="plex", gone=1)
    add_item(con, other, "F", state="pending", show="Example Show")
    report = {r["title"]: r for r in coverage(con)}
    films = report["Example Films"]
    assert films["total"] == 5
    assert films["states"]["indexed"] == {"total": 3, "sources": {"plex": 2, "embedded": 1}}
    assert films["states"]["none"]["sources"] == {NO_SOURCE: 1}
    assert sum(b["total"] for b in films["states"].values()) == films["total"]
    assert sum(sum(b["sources"].values()) for b in films["states"].values()) == films["total"]
    assert report["Example Shows"]["total"] == 1


def test_bucket_items_filters_and_pages(con):
    lib = add_library(con)
    for t in "ABC":
        add_item(con, lib, t, state="indexed", source="plex")
    add_item(con, lib, "D", state="indexed", source="embedded")
    add_item(con, lib, "E", state="none")
    assert [i["title"] for i in bucket_items(con, lib, "indexed")] == ["A", "B", "C", "D"]
    assert [i["title"] for i in bucket_items(con, lib, "indexed", "embedded")] == ["D"]
    assert [i["title"] for i in bucket_items(con, lib, "none", NO_SOURCE)] == ["E"]
    assert [i["title"] for i in bucket_items(con, lib, "indexed", limit=2, offset=1)] == ["B", "C"]


def test_bucket_items_carry_the_reason(con):
    lib = add_library(con)
    item = add_item(con, lib, "A", state="failed")
    con.execute("UPDATE item SET sub_detail = ? WHERE id = ?", ('{"reason": "It broke."}', item))
    assert bucket_items(con, lib, "failed")[0]["reason"] == "It broke."
